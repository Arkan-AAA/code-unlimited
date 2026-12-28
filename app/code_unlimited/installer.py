"""Install / uninstall core shared by install.sh and install.ps1.

The shell installers only resolve the release, verify its SHA-256 and run this
module. Everything else (guards, usque/python/opencode downloads, shims, PATH,
autostart, daemon start, doctor) lives here in stdlib Python.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import __version__, pins, procs, service_control, service_env, state
from .config import load_config, save_config
from .lane import control_status, spawn_daemon
from .paths import Paths, bin_name
from .procs import pid_alive, port_open, port_owner, terminate_pid
from .resume import find_real_opencode, is_shim

Log = Callable[[str], None]

PATH_BEGIN = "# >>> code-unlimited >>>"
PATH_END = "# <<< code-unlimited <<<"
BLOCK_RE = re.compile(r"# >>> code-unlimited >>>\n.*?# <<< code-unlimited <<<\n?", re.S)

LEGACY_SCRIPTS = (
    Path(".local") / "share" / "opencode-unlimited" / "scripts" / "zen-guard.sh",
)
LEGACY_UNITS = (
    "usque-warp-proxy.service",
    "opencode-edge-proxy.service",
    "opencode-unlimited-guard.service",
)

UNIT_TEMPLATE = """[Unit]
Description=Code Unlimited - OpenCode free-tier auto-recovery
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={app}
Environment="PYTHONPATH={app}"
ExecStart=/usr/bin/env python3 -m code_unlimited daemon
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
"""

DESKTOP_TEMPLATE = """[Desktop Entry]
Type=Application
Name=Code Unlimited
Comment=OpenCode free-tier auto-recovery
Exec=env PYTHONPATH="{app}" python3 -m code_unlimited daemon
Path={app}
Terminal=false
X-GNOME-Autostart-enabled=true
"""

VBS_TEMPLATE = ('Set sh = CreateObject("WScript.Shell")\r\n'
                'sh.Run """{pythonw}"" -m code_unlimited daemon", 0, False\r\n')


class InstallerError(RuntimeError):
    pass


def _log_default(msg: str) -> None:
    print(msg, flush=True)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _rmtree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def arch_key(machine: Optional[str] = None) -> str:
    m = (machine or platform.machine() or "").lower()
    if m in ("x86_64", "amd64", "x64"):
        return "x64"
    if m in ("aarch64", "arm64"):
        return "arm64"
    raise InstallerError(f"unsupported CPU architecture: {m or 'unknown'}")


def usque_platform(machine: Optional[str] = None) -> str:
    return ("windows_" if os.name == "nt" else "linux_") + (
        "amd64" if arch_key(machine) == "x64" else "arm64")


def opencode_platform(machine: Optional[str] = None) -> str:
    return ("windows_" if os.name == "nt" else "linux_") + arch_key(machine)


def http_get(url: str, dest: Path, timeout: float = 300.0,
             log: Optional[Log] = None) -> None:
    """Download with the system CA store, ignoring environment proxies."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={
        "User-Agent": f"code-unlimited/{__version__}",
        "Accept": "*/*",
    })
    with opener.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        if status != 200:
            raise InstallerError(f"download failed: HTTP {status} for {url}")
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        tmp = dest.with_name(dest.name + ".part")
        with open(tmp, "wb") as fh:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
        os.replace(tmp, dest)
    if log is not None:
        size = dest.stat().st_size if dest.exists() else done
        log(f"downloaded {dest.name} ({size // (1024 * 1024)} MiB)")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_verified(url: str, dest: Path, expected: str,
                      log: Optional[Log] = None, attempts: int = 2) -> None:
    last_error = ""
    for attempt in range(1, max(1, attempts) + 1):
        try:
            http_get(url, dest, log=log)
            actual = sha256_file(dest)
            if actual.lower() == expected.lower():
                return
            last_error = f"SHA-256 mismatch for {url}: got {actual}, want {expected}"
        except (OSError, InstallerError, urllib.error.URLError, http.client.HTTPException) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if log is not None:
            log(f"download attempt {attempt} failed: {last_error}")
        try:
            dest.unlink()
        except OSError:
            pass
    raise InstallerError(last_error or f"could not download {url}")


def _extract_zip_member(archive: Path, candidates: List[str], dest: Path,
                        log: Optional[Log] = None) -> None:
    with zipfile.ZipFile(archive) as zf:
        member = None
        for name in candidates:
            try:
                member = zf.getinfo(name)
                break
            except KeyError:
                continue
        if member is None:
            names = ", ".join(zf.namelist()[:10])
            raise InstallerError(f"{archive.name}: no member {candidates} (has: {names})")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        with zf.open(member) as src, open(tmp, "wb") as out:
            shutil.copyfileobj(src, out, 1024 * 1024)
    os.replace(tmp, dest)
    if os.name != "nt":
        os.chmod(dest, 0o755)
    if log is not None:
        log(f"installed {dest}")


def _extract_tar_member(archive: Path, candidates: List[str], dest: Path,
                        log: Optional[Log] = None) -> None:
    with tarfile.open(archive, "r:*") as tf:
        member = None
        for name in candidates:
            try:
                member = tf.getmember(name)
                break
            except KeyError:
                continue
        if member is None:
            raise InstallerError(f"{archive.name}: no member {candidates}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        src = tf.extractfile(member)
        if src is None:
            raise InstallerError(f"{archive.name}: member {member.name} is not a file")
        with src, open(tmp, "wb") as out:
            shutil.copyfileobj(src, out, 1024 * 1024)
    os.replace(tmp, dest)
    os.chmod(dest, 0o755)
    if log is not None:
        log(f"installed {dest}")


# --------------------------------------------------------------------- guards
def legacy_markers(paths: Paths) -> List[str]:
    found: List[str] = []
    for rel in LEGACY_SCRIPTS:
        p = paths.home / rel
        if p.is_file():
            found.append(str(p))
    for unit in LEGACY_UNITS:
        p = paths.systemd_user_dir / unit
        if p.is_file():
            found.append(str(p))
    return found


def check_legacy(paths: Paths) -> List[str]:
    return legacy_markers(paths)


def port_conflicts(paths: Paths) -> List[Tuple[int, Optional[int]]]:
    """Ports occupied by something that is not our running daemon."""
    if control_status(paths, timeout=1.0) is not None:
        return []
    conflicts: List[Tuple[int, Optional[int]]] = []
    for port in (paths.listen_port, paths.usque_port, paths.control_port):
        if port_open(port):
            conflicts.append((port, port_owner(port)))
    return conflicts


def stop_existing_daemon(paths: Paths, log: Log) -> None:
    status = control_status(paths, timeout=1.0)
    if status is None:
        return
    log(f"stopping the running daemon (pid {status.get('pid')}) for the update")
    try:
        conn = http.client.HTTPConnection("127.0.0.1", paths.control_port, timeout=2)
        try:
            conn.request("POST", "/shutdown")
            conn.getresponse().read()
        finally:
            conn.close()
    except (OSError, http.client.HTTPException):
        pass
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if control_status(paths, timeout=0.3) is None:
            return
        time.sleep(0.2)
    pid = status.get("pid")
    if isinstance(pid, int) and pid_alive(pid):
        log(f"daemon did not stop gracefully — terminating pid {pid}")
        terminate_pid(pid)


# ---------------------------------------------------------------------- install
def install_app(paths: Paths, source_dir: Path, log: Log) -> None:
    source_dir = Path(source_dir)
    src = source_dir / "code_unlimited"
    if not (src / "__init__.py").is_file():
        raise InstallerError(
            f"{source_dir} does not look like a code-unlimited release "
            f"(missing code_unlimited/__init__.py)")
    paths.data.mkdir(parents=True, exist_ok=True)
    for stale in paths.data.glob(".app.old.*"):
        _rmtree(stale)
    staging = paths.data / f".app.new.{os.getpid()}"
    _rmtree(staging)
    staging.mkdir(parents=True)
    shutil.copytree(src, staging / "code_unlimited")
    old = paths.data / f".app.old.{os.getpid()}"
    _rmtree(old)
    if paths.app_dir.exists():
        os.replace(paths.app_dir, old)
    os.replace(staging, paths.app_dir)
    _rmtree(old)
    log(f"installed app {__version__} -> {paths.app_dir}")


def ensure_usque(paths: Paths, cfg: Dict, log: Log) -> None:
    usque_bin = paths.usque_bin
    if usque_bin.is_file():
        if not cfg.get("installed_usque"):
            log(f"keeping existing usque at {usque_bin}")
        return
    plat = usque_platform()
    expected = pins.USQUE_SHA256.get(plat)
    if not expected:
        raise InstallerError(f"no pinned usque build for {plat}")
    asset = pins.USQUE_ASSET.format(platform=plat)
    url = f"{pins.USQUE_BASE_URL}/{asset}"
    log(f"downloading usque {pins.USQUE_VERSION} ({plat})")
    tmp_dir = paths.data / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    archive = tmp_dir / asset
    try:
        download_verified(url, archive, expected, log=log)
        paths.bin_dir.mkdir(parents=True, exist_ok=True)
        _extract_zip_member(archive, ["usque.exe", "usque"], usque_bin, log=log)
    finally:
        try:
            archive.unlink()
        except OSError:
            pass
    cfg["installed_usque"] = True
    cfg["usque_version"] = pins.USQUE_VERSION


def ensure_python(paths: Paths, cfg: Dict, log: Log) -> None:
    if os.name != "nt":
        return
    if paths.python_exe.is_file():
        if not cfg.get("installed_python"):
            log(f"keeping existing embedded Python at {paths.python_dir}")
        return
    plat = usque_platform()
    url = pins.PYTHON_EMBED_URL.get(plat)
    expected = pins.PYTHON_EMBED_SHA256.get(plat)
    if not url or not expected:
        raise InstallerError(f"no pinned embeddable Python for {plat}")
    log(f"downloading embeddable Python {pins.PYTHON_VERSION} ({plat})")
    tmp_dir = paths.data / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    archive = tmp_dir / f"python-{pins.PYTHON_VERSION}-embed-{plat.split('_', 1)[1]}.zip"
    staging = paths.data / f".python.new.{os.getpid()}"
    _rmtree(staging)
    try:
        download_verified(url, archive, expected, log=log)
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(staging)
        _patch_pth(staging)
        _rmtree(paths.python_dir)
        os.replace(staging, paths.python_dir)
    finally:
        try:
            archive.unlink()
        except OSError:
            pass
        _rmtree(staging)
    cfg["installed_python"] = True
    cfg["python_version"] = pins.PYTHON_VERSION
    log(f"installed embedded Python -> {paths.python_dir}")


def _patch_pth(python_dir: Path) -> None:
    pth = next(iter(sorted(python_dir.glob("python*._pth"))), None)
    if pth is None:
        raise InstallerError(f"no python*._pth in {python_dir}")
    # Read/write bytes-level text (newline="") so CRLF line endings survive
    with open(pth, "r", encoding="utf-8", newline="") as fh:
        text = fh.read()
    if "..\\app" in text or "../app" in text:
        return
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    out: List[str] = []
    inserted = False
    for line in lines:
        out.append(line)
        if not inserted and line.strip() == ".":
            out.append("..\\app")
            inserted = True
    if not inserted:
        out.insert(1, "..\\app")
    with open(pth, "w", encoding="utf-8", newline="") as fh:
        fh.write(newline.join(out))


def ensure_opencode(paths: Paths, cfg: Dict, log: Log) -> None:
    existing = find_real_opencode(paths, cfg)
    if existing:
        try:
            if Path(existing).resolve() == paths.vendor_opencode_bin.resolve():
                cfg["installed_opencode"] = True
        except OSError:
            pass
        log(f"keeping existing OpenCode at {existing}")
        return
    plat = opencode_platform()
    asset = pins.OPENCODE_ASSET.get(plat)
    if not asset:
        raise InstallerError(f"no OpenCode build for {plat}")
    url = pins.OPENCODE_LATEST_URL.format(asset=asset)
    log(f"downloading OpenCode ({asset}) from opencode.ai")
    tmp_dir = paths.data / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    archive = tmp_dir / asset
    try:
        http_get(url, archive, log=log)
        if asset.endswith(".zip"):
            _extract_zip_member(archive, ["opencode.exe"], paths.vendor_opencode_bin, log=log)
        else:
            _extract_tar_member(archive, ["opencode", "./opencode"], paths.vendor_opencode_bin, log=log)
    finally:
        try:
            archive.unlink()
        except OSError:
            pass
    cfg["installed_opencode"] = True


def _sh_quote(value: str) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"


def shim_text(paths: Paths, mode: str) -> str:
    app = str(paths.app_dir)
    if paths.windows:
        python = str(paths.python_exe)
        if mode == "opencode":
            return ("@echo off\r\n"
                    "rem code-unlimited-managed shim - do not edit\r\n"
                    f"\"{python}\" -m code_unlimited lane %*\r\n"
                    "exit /b %ERRORLEVEL%\r\n")
        return ("@echo off\r\n"
                "rem code-unlimited-managed shim - do not edit\r\n"
                f"\"{python}\" -m code_unlimited %*\r\n"
                "exit /b %ERRORLEVEL%\r\n")
    quoted_app = _sh_quote(app)
    if mode == "opencode":
        return ("#!/bin/sh\n"
                "# code-unlimited-managed shim - do not edit\n"
                f"APP={quoted_app}\n"
                'PYTHONPATH="$APP${PYTHONPATH:+:$PYTHONPATH}" '
                'exec python3 -m code_unlimited lane "$@"\n')
    return ("#!/bin/sh\n"
            "# code-unlimited-managed shim - do not edit\n"
            f"APP={quoted_app}\n"
            'PYTHONPATH="$APP${PYTHONPATH:+:$PYTHONPATH}" '
            'exec python3 -m code_unlimited "$@"\n')


def _write_shim(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8", newline="")
    if os.name != "nt":
        os.chmod(tmp, 0o755)
    os.replace(tmp, path)


def _displace(path: Path, cfg: Dict, cfg_key: str, log: Log) -> None:
    if not path.exists() or is_shim(path):
        return
    stamp = time.strftime("%Y%m%d%H%M%S")
    backup = path.with_name(path.name + f".bak.{stamp}")
    os.replace(path, backup)
    cfg[cfg_key] = str(backup)
    log(f"backed up the existing {path.name} to {backup.name}")
    if not cfg.get("real_opencode"):
        if os.name == "nt":
            usable = backup.suffix.lower() == ".exe"
        else:
            usable = os.access(backup, os.X_OK)
        if usable:
            cfg["real_opencode"] = str(backup)


def write_shims(paths: Paths, cfg: Dict, log: Log) -> None:
    _displace(paths.shim_path, cfg, "displaced_opencode", log)
    _displace(paths.cli_shim_path, cfg, "displaced_cli", log)
    _write_shim(paths.shim_path, shim_text(paths, "opencode"))
    _write_shim(paths.cli_shim_path, shim_text(paths, "cli"))
    log(f"installed shims in {paths.bin_dir}")


# ------------------------------------------------------------------------- PATH
def _block(fish: bool) -> str:
    body = ('fish_add_path --prepend "$HOME/.local/bin"' if fish
            else 'export PATH="$HOME/.local/bin:$PATH"')
    return f"{PATH_BEGIN}\n{body}\n{PATH_END}\n"


def _upsert_block(path: Path, fish: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    block = _block(fish)
    if PATH_BEGIN in text:
        new_text = BLOCK_RE.sub(block, text)
    else:
        if text and not text.endswith("\n"):
            text += "\n"
        new_text = text + block
    if new_text != text or not path.is_file():
        path.write_text(new_text, encoding="utf-8")


def profile_targets(paths: Paths) -> List[Tuple[Path, bool]]:
    targets: List[Tuple[Path, bool]] = [(paths.home / ".profile", False)]
    for name in (".bashrc", ".bash_profile", ".zshrc", ".zprofile"):
        p = paths.home / name
        if p.is_file():
            targets.append((p, False))
    fish_dir = paths.home / ".config" / "fish"
    if fish_dir.is_dir():
        targets.append((fish_dir / "conf.d" / "code-unlimited.fish", True))
    return targets


def _remove_block(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if PATH_BEGIN not in text:
        return False
    new_text = BLOCK_RE.sub("", text)
    try:
        if new_text.strip() == "" and path.name == "code-unlimited.fish":
            path.unlink()
        else:
            path.write_text(new_text, encoding="utf-8")
    except OSError:
        return False
    return True


def linux_path_add(paths: Paths, cfg: Dict, log: Log) -> None:
    modified: List[str] = []
    for target, fish in profile_targets(paths):
        try:
            _upsert_block(target, fish)
            modified.append(str(target))
        except OSError as exc:
            log(f"warning: could not update {target}: {exc}")
    if modified:
        cfg["path_modified"] = True
        cfg["profile_blocks"] = sorted(set(cfg.get("profile_blocks") or []) | set(modified))
        log("PATH: added the ~/.local/bin block to " + ", ".join(
            p.name for p in map(Path, modified)))


def linux_path_remove(paths: Paths, cfg: Dict, log: Log) -> None:
    files = set(cfg.get("profile_blocks") or [])
    files.update(str(p) for p, _ in profile_targets(paths))
    for raw in sorted(files):
        try:
            if _remove_block(Path(raw)):
                log(f"PATH: removed the code-unlimited block from {raw}")
        except OSError:
            pass
    cfg["profile_blocks"] = []


def windows_path_add(paths: Paths, cfg: Dict, log: Log) -> None:
    import winreg
    key_path = "Environment"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0,
                            winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                raw, typ = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                raw, typ = "", winreg.REG_EXPAND_SZ
            entries = [e for e in str(raw).split(";") if e]
            target = str(paths.bin_dir)
            norm = {os.path.normcase(os.path.expandvars(e)).rstrip("\\/") for e in entries}
            if os.path.normcase(target).rstrip("\\/") in norm:
                log("PATH: ~/.local/bin is already in the user PATH")
                return
            new_value = target + (";" + str(raw) if str(raw) else "")
            winreg.SetValueEx(key, "Path", 0, typ or winreg.REG_EXPAND_SZ, new_value)
    except OSError as exc:
        log(f"warning: could not update the user PATH: {exc}")
        return
    cfg["path_modified"] = True
    os.environ["PATH"] = target + os.pathsep + os.environ.get("PATH", "")
    log("PATH: added ~/.local/bin to the user PATH (open a new terminal)")


def windows_path_remove(paths: Paths, cfg: Dict, log: Log) -> None:
    import winreg
    target = os.path.normcase(str(paths.bin_dir)).rstrip("\\/")
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                raw, typ = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                return
            entries = [e for e in str(raw).split(";") if e]
            kept = [e for e in entries if os.path.normcase(e).rstrip("\\/") != target]
            if len(kept) != len(entries):
                winreg.SetValueEx(key, "Path", 0, typ or winreg.REG_EXPAND_SZ, ";".join(kept))
                log("PATH: removed ~/.local/bin from the user PATH")
    except OSError:
        pass


# -------------------------------------------------------------------- autostart
def _systemctl(args: List[str], timeout: float = 20.0):
    try:
        return subprocess.run(["systemctl", "--user"] + list(args),
                              stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _systemd_install(paths: Paths, log: Log) -> bool:
    unit_dir = paths.systemd_user_dir
    try:
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit = unit_dir / "code-unlimited.service"
        unit.write_text(UNIT_TEMPLATE.format(app=paths.app_dir), encoding="utf-8")
    except OSError as exc:
        log(f"systemd unit could not be written: {exc}")
        return False
    for args in (["daemon-reload"], ["enable", "code-unlimited.service"],
                 ["restart", "code-unlimited.service"]):
        res = _systemctl(args)
        if res is None or res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip() if res is not None else "systemctl unavailable"
            log(f"systemd {' '.join(args)} failed: {detail}")
            return False
    desktop = paths.autostart_dir / "code-unlimited.desktop"
    try:
        if desktop.exists():
            desktop.unlink()
            log("autostart: removed the stale desktop autostart file")
    except OSError:
        pass
    log("autostart: systemd user unit code-unlimited.service is enabled")
    return True


def _desktop_install(paths: Paths, log: Log) -> None:
    target = paths.autostart_dir / "code-unlimited.desktop"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(DESKTOP_TEMPLATE.format(app=paths.app_dir), encoding="utf-8")
        log(f"autostart: desktop file written to {target} "
            "(starts the daemon on graphical login)")
    except OSError as exc:
        log(f"warning: could not write the desktop autostart file: {exc}")


def windows_startup_dir() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return (Path(appdata) / "Microsoft" / "Windows" / "Start Menu"
            / "Programs" / "Startup")


def _windows_startup_install(paths: Paths, log: Log) -> None:
    pythonw = paths.pythonw_exe if paths.pythonw_exe.is_file() else paths.python_exe
    target = windows_startup_dir() / "code-unlimited.vbs"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(VBS_TEMPLATE.format(pythonw=pythonw), encoding="utf-8", newline="")
        log(f"autostart: Startup entry written to {target}")
    except OSError as exc:
        log(f"warning: could not write the Startup entry: {exc}")


def autostart_install(paths: Paths, cfg: Dict, log: Log) -> str:
    if os.name == "nt":
        _windows_startup_install(paths, log)
        return "startup"
    if _systemd_install(paths, log):
        return "systemd"
    _desktop_install(paths, log)
    return "desktop"


def autostart_remove(paths: Paths, log: Log) -> None:
    if os.name == "nt":
        try:
            (windows_startup_dir() / "code-unlimited.vbs").unlink()
        except OSError:
            pass
        return
    unit = paths.systemd_user_dir / "code-unlimited.service"
    if unit.is_file():
        _systemctl(["disable", "--now", "code-unlimited.service"])
        try:
            unit.unlink()
        except OSError:
            pass
        _systemctl(["daemon-reload"])
        log("autostart: systemd unit removed")
    try:
        (paths.autostart_dir / "code-unlimited.desktop").unlink()
    except OSError:
        pass


# ------------------------------------------------------------------ start/stop
def wait_daemon(paths: Paths, timeout: float = 20.0) -> Optional[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = control_status(paths, timeout=0.5)
        if status is not None:
            return status
        time.sleep(0.2)
    return None


def wait_ready(paths: Paths, timeout: float, log: Log) -> Optional[dict]:
    deadline = time.monotonic() + timeout
    last_note = 0.0
    while time.monotonic() < deadline:
        status = control_status(paths, timeout=0.5)
        if status is not None and status.get("ready"):
            return status
        now = time.monotonic()
        if now - last_note >= 10.0:
            last_note = now
            if status is None:
                log("waiting for the daemon...")
            else:
                log("waiting for WARP registration and the first IPv6 egress...")
        time.sleep(0.5)
    return control_status(paths, timeout=0.5)


def start_daemon(paths: Paths, autostart_kind: str, log: Log) -> Optional[dict]:
    if autostart_kind != "systemd":
        log("starting the background daemon")
        if not spawn_daemon(paths):
            return None
    return wait_daemon(paths, timeout=20.0)


def _sync_opencode_service(paths: Paths, cfg: Dict, log: Log) -> None:
    if not cfg.get("service_env"):
        return
    real = find_real_opencode(paths, cfg)
    if not real:
        log("warning: no OpenCode CLI found to check whether its background service needs a restart")
        return
    try:
        running = service_control.is_running(real)
    except service_control.ServiceControlError as exc:
        log(f"warning: could not check the OpenCode background service: {exc}")
        return
    if not running:
        return
    try:
        service_control.restart(real)
    except service_control.ServiceControlError as exc:
        log(f"warning: could not restart the OpenCode background service: {exc}")
        return
    log("restarted the running OpenCode background service to apply the new proxy env")


# ---------------------------------------------------------------------- install
def install(paths: Paths, source_dir: Path, no_autostart: bool = False,
            no_path: bool = False, log: Log = _log_default,
            wait_ready_timeout: Optional[float] = None) -> int:
    log(f"code-unlimited {__version__} installer")
    legacy = check_legacy(paths)
    if legacy:
        log("legacy opencode-unlimited (manual openhop) installation detected:")
        for item in legacy:
            log(f"  - {item}")
        log("Nothing was changed. Remove the old setup manually "
            "(its guard, systemd units and edge-proxy) and run this installer again.")
        return 2
    conflicts = port_conflicts(paths)
    if conflicts:
        log("these ports are already used by another program:")
        for port, pid in conflicts:
            log(f"  - port {port} (pid {pid if pid is not None else '?'})")
        log("Nothing was changed. Stop that program (or choose other ports with "
            "CU_LISTEN_PORT / CU_USQUE_PORT / CU_CONTROL_PORT) and run again.")
        return 2

    stop_existing_daemon(paths, log)
    paths.data.mkdir(parents=True, exist_ok=True)
    paths.bin_dir.mkdir(parents=True, exist_ok=True)
    install_app(paths, source_dir, log)

    cfg = load_config(paths)
    cfg["version"] = __version__
    cfg["updated_at"] = _now()
    if not cfg.get("installed_at"):
        cfg["installed_at"] = cfg["updated_at"]

    ensure_usque(paths, cfg, log)
    ensure_python(paths, cfg, log)
    ensure_opencode(paths, cfg, log)
    write_shims(paths, cfg, log)
    try:
        service_env.apply_service_env(
            paths, cfg, log, persist=lambda: save_config(paths, cfg))
    except service_env.ServiceEnvError as exc:
        log(f"warning: OpenCode service env was not configured: {exc}")

    if no_path:
        log("PATH: skipped (--no-path)")
    elif os.name == "nt":
        windows_path_add(paths, cfg, log)
    else:
        linux_path_add(paths, cfg, log)

    autostart_kind = ""
    if no_autostart:
        log("autostart: skipped (--no-autostart)")
    else:
        autostart_kind = autostart_install(paths, cfg, log)
    cfg["autostart_kind"] = autostart_kind
    save_config(paths, cfg)
    _sync_opencode_service(paths, cfg, log)

    status = start_daemon(paths, autostart_kind, log)
    if status is None:
        log("the daemon did not answer on the control port — check "
            f"{paths.guard_log}")
        return 1

    timeout = wait_ready_timeout
    if timeout is None:
        try:
            timeout = float(os.environ.get("CU_INSTALL_WAIT", "120"))
        except ValueError:
            timeout = 120.0
    status = wait_ready(paths, timeout, log)
    if status is not None and status.get("ready"):
        log(f"daemon is ready (egress: {status.get('current') or '?'})")
    else:
        log("the daemon is running, but WARP registration / IPv6 egress is not ready yet")

    from .doctor import run_doctor
    code = run_doctor(paths)

    log("")
    log("Next steps:")
    log("  1. Open a new terminal (PATH changes apply there).")
    log("  2. Run: opencode    (guaranteed alternative: code-unlimited run)")
    log("     OpenCode Desktop: just open it (restart it once if it was already open).")
    log("  3. Pick a free model and chat.")
    log(f"Logs: {paths.guard_log}")
    log("Uninstall: code-unlimited uninstall")
    return code


# -------------------------------------------------------------------- uninstall
def _looks_like_service_cmdline(text: str) -> bool:
    low = (text or "").lower()
    return "opencode" in low and "serve" in low and "--service" in low


def _process_cmdline(pid: int, windows: Optional[bool] = None) -> str:
    win = os.name == "nt" if windows is None else windows
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return ""
    if pid <= 0:
        return ""
    if win:
        script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            f"(Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\").CommandLine"
        )
        kwargs = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 10.0,
        }
        if os.name == "nt":
            kwargs["creationflags"] = procs.creationflags(hidden=True, new_group=False)
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                **kwargs,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if proc.returncode != 0:
            return ""
        return (proc.stdout or "").strip()
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()


def _is_opencode_service_process(pid: int, windows: Optional[bool] = None) -> bool:
    return _looks_like_service_cmdline(_process_cmdline(pid, windows))


def _stop_opencode_service(paths: Paths, cfg: Dict, log: Log) -> bool:
    real = find_real_opencode(paths, cfg)
    if real:
        try:
            service_control.stop(real)
            log("stopped the OpenCode background service")
            return True
        except service_control.ServiceControlError as exc:
            log(f"warning: could not stop the OpenCode background service: {exc}")
    reg = paths.opencode_service_registration
    try:
        raw = json.loads(reg.read_text(encoding="utf-8"))
        pid = int(raw.get("pid") or 0) if isinstance(raw, dict) else 0
    except (OSError, ValueError, TypeError):
        pid = 0
    if pid <= 0 or not pid_alive(pid):
        return False
    if not _is_opencode_service_process(pid, paths.windows):
        log(f"warning: registration pid {pid} is not an OpenCode service — not terminating it")
        return False
    log(f"stopping the OpenCode background service (pid {pid})")
    terminate_pid(pid)
    return True


def uninstall(paths: Paths, log: Log = _log_default) -> int:
    log(f"code-unlimited {__version__} uninstaller")
    cfg = load_config(paths)
    stop_existing_daemon(paths, log)
    had_service_env = bool(cfg.get("service_env"))
    restore_failed = False
    if had_service_env:
        try:
            service_env.restore_service_env(paths, cfg, log)
        except service_env.ServiceEnvError as exc:
            restore_failed = True
            log(f"warning: could not restore the OpenCode service env: {exc}; "
                f"keeping {paths.config} with the backup")
        _stop_opencode_service(paths, cfg, log)
    autostart_remove(paths, log)

    for path, key in ((paths.shim_path, "displaced_opencode"),
                      (paths.cli_shim_path, "displaced_cli")):
        if path.is_file() and is_shim(path):
            try:
                path.unlink()
                log(f"removed {path}")
            except OSError as exc:
                log(f"warning: could not remove {path}: {exc}")
        displaced = cfg.get(key)
        if displaced and Path(displaced).is_file():
            try:
                os.replace(displaced, path)
                log(f"restored the previous {path.name} from {Path(displaced).name}")
            except OSError as exc:
                log(f"warning: could not restore {displaced}: {exc}")

    if os.name == "nt":
        if cfg.get("path_modified"):
            windows_path_remove(paths, cfg, log)
    else:
        linux_path_remove(paths, cfg, log)

    if cfg.get("installed_usque") and paths.usque_bin.is_file():
        try:
            paths.usque_bin.unlink()
            log(f"removed {paths.usque_bin}")
        except OSError:
            pass

    _rmtree(paths.data)
    if not restore_failed:
        _rmtree(paths.config)
        log("removed the code-unlimited data and config directories")
    else:
        log(f"removed code-unlimited data, but kept {paths.config} with the service env backup")
    log("OpenCode itself, its settings and chats were not touched.")
    return 0


# ------------------------------------------------------------------------- main
def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="code_unlimited.installer")
    ap.add_argument("--source", default="", help="directory containing code_unlimited/")
    ap.add_argument("--no-autostart", action="store_true")
    ap.add_argument("--no-path", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    args = ap.parse_args(argv)
    paths = Paths.from_env()
    try:
        if args.uninstall:
            return uninstall(paths)
        if not args.source:
            print("error: --source is required for install", file=sys.stderr)
            return 2
        return install(paths, Path(args.source), no_autostart=args.no_autostart,
                       no_path=args.no_path)
    except InstallerError as exc:
        print(f"installer error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
