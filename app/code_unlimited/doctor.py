"""`code-unlimited doctor` — health checks with actionable output."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from . import __version__, service_env, state, trace
from .config import load_config
from .lane import control_status
from .paths import Paths
from .procs import pid_alive, port_open
from .resume import find_real_opencode, is_shim

OK = "ok"
WARN = "warn"
FAIL = "fail"

MARKERS = {OK: "[ok]  ", WARN: "[warn]", FAIL: "[fail]"}


class Report:
    def __init__(self, out: Optional[Callable[[str], None]] = None):
        self.lines: List[str] = []
        self._out = out
        self.failed = False

    def add(self, level: str, title: str, message: str) -> None:
        line = f"{MARKERS[level]} {title}: {message}"
        self.lines.append(line)
        if self._out is not None:
            self._out(line)
        if level == FAIL:
            self.failed = True

    def ok(self, title: str, message: str) -> None:
        self.add(OK, title, message)

    def warn(self, title: str, message: str) -> None:
        self.add(WARN, title, message)

    def fail(self, title: str, message: str) -> None:
        self.add(FAIL, title, message)


def _systemctl(args: List[str], timeout: float = 10.0):
    try:
        return subprocess.run(
            ["systemctl", "--user"] + list(args),
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _read_usque_version(paths: Paths) -> str:
    usque = paths.usque_bin
    if not usque.is_file():
        return ""
    cmd = [str(usque), "version"]
    if paths.usque_config.is_file():
        cmd += ["-c", str(paths.usque_config)]
    try:
        proc = subprocess.run(
            cmd, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=8,
            creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0),
        )
        text = (proc.stdout or proc.stderr or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for line in lines:
        if "usque version" in line.lower():
            return line[:120]
    return lines[0][:120] if lines else ""


def _which_opencode(paths: Paths) -> str:
    found = shutil.which("opencode")
    if not found:
        return ""
    try:
        return str(Path(found).resolve())
    except OSError:
        return found


def _same(a: str, b: str) -> bool:
    if not a or not b:
        return False
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def run_doctor(paths: Optional[Paths] = None, out: Optional[Callable[[str], None]] = None,
               trace_fn: Optional[Callable[[], str]] = None) -> int:
    paths = paths or Paths.from_env()
    out = out or (lambda line: print(line, flush=True))
    rep = Report(out)
    out(f"code-unlimited {__version__} doctor")
    out(f"home: {paths.home}   app: {paths.app_dir}")

    # --- installation ------------------------------------------------------
    if (paths.package_dir / "__init__.py").is_file():
        rep.ok("app", f"installed at {paths.app_dir}")
    else:
        rep.fail("app", f"package missing at {paths.package_dir} — reinstall")
    cfg = load_config(paths)
    if paths.config_file.is_file():
        rep.ok("config", f"{paths.config_file}")
    else:
        rep.warn("config", "config.json is missing (fresh install?)")

    # --- daemon ------------------------------------------------------------
    status = control_status(paths, timeout=1.5)
    if status is None:
        rep.fail("daemon", "not responding on control port "
                           f"{paths.control_port} — run 'code-unlimited start'")
    else:
        rep.ok("daemon", f"pid {status.get('pid')} v{status.get('version')} "
                         f"(hops {status.get('hops')}, ready={status.get('ready')})")

    # --- ports -------------------------------------------------------------
    listen_open = port_open(paths.listen_port)
    usque_open = port_open(paths.usque_port)
    if listen_open:
        rep.ok(f"port {paths.listen_port}", "edge-proxy is listening")
    else:
        rep.fail(f"port {paths.listen_port}", "edge-proxy is NOT listening")
    if usque_open:
        rep.ok(f"port {paths.usque_port}", "usque http-proxy is listening")
    else:
        rep.fail(f"port {paths.usque_port}", "usque http-proxy is NOT listening")

    # --- egress ------------------------------------------------------------
    probe = trace_fn or (lambda: trace.current_v6(paths.proxy_url))
    try:
        ip = probe()
    except Exception:
        ip = ""
    if ip:
        rep.ok("egress", f"IPv6 WARP is on: {ip}")
    else:
        rep.fail("egress", "opencode.ai does not report warp=on over an IPv6 address "
                           "through the proxy")

    # --- usque -------------------------------------------------------------
    if paths.usque_bin.is_file():
        version = _read_usque_version(paths)
        rep.ok("usque", f"{paths.usque_bin}" + (f" ({version})" if version else ""))
    else:
        rep.fail("usque", f"missing at {paths.usque_bin}")

    # --- state -------------------------------------------------------------
    st = state.load_state(paths.state_file)
    rep.ok("state", f"hops={st['hops']} current={st['current'] or '?'} "
                    f"burnt_/64={len([x for x in st['burnt_until'] if x])} "
                    f"failed_streak={st['failed_hops']}")

    # --- shim / real OpenCode ----------------------------------------------
    shim = paths.shim_path
    if shim.is_file() and is_shim(shim):
        rep.ok("shim", f"{shim}")
    elif shim.is_file():
        rep.warn("shim", f"{shim} exists but is not a code-unlimited shim")
    else:
        rep.fail("shim", f"missing at {shim} — reinstall")

    real = find_real_opencode(paths, cfg)
    if real:
        rep.ok("opencode", f"real binary: {real}")
    else:
        rep.fail("opencode", "real opencode binary was not found — reinstall or install OpenCode")

    ok, detail = service_env.check_service_env(paths)
    if ok:
        rep.ok("service env", detail)
    else:
        rep.fail("service env", detail)

    resolved = _which_opencode(paths)
    if not resolved:
        rep.warn("PATH", "'opencode' is not on PATH in this shell — open a new terminal "
                         "or run 'code-unlimited run'")
    elif _same(resolved, shim):
        rep.ok("PATH", f"'opencode' resolves to the code-unlimited shim ({resolved})")
    else:
        rep.warn("PATH", f"'opencode' resolves to {resolved}, not the shim — "
                         "use 'code-unlimited run' for a guaranteed launch")

    # --- autostart ---------------------------------------------------------
    if os.name == "nt":
        startup = (Path(os.environ.get("APPDATA", str(paths.home / "AppData" / "Roaming")))
                   / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
                   / "code-unlimited.vbs")
        if startup.is_file():
            rep.ok("autostart", f"{startup}")
        else:
            rep.warn("autostart", "Startup entry is missing (run 'code-unlimited start' after login)")
        if paths.python_exe.is_file():
            rep.ok("python", f"embedded Python at {paths.python_exe}")
        else:
            rep.fail("python", f"embedded Python missing at {paths.python_exe} — reinstall")
        if str(paths.bin_dir).lower() not in [
                str(Path(p).resolve()).lower() for p in os.environ.get("PATH", "").split(os.pathsep) if p]:
            rep.warn("PATH dir", f"{paths.bin_dir} is not in this session's PATH — open a new terminal")
    else:
        unit = paths.systemd_user_dir / "code-unlimited.service"
        desktop = paths.autostart_dir / "code-unlimited.desktop"
        if unit.is_file():
            res = _systemctl(["is-active", "code-unlimited.service"])
            state_txt = (res.stdout or "").strip() if res is not None else ""
            if state_txt == "active":
                rep.ok("autostart", "systemd user unit code-unlimited.service is active")
            else:
                rep.warn("autostart", "systemd user unit exists but is "
                                      f"{state_txt or 'inactive'} — run 'systemctl --user start code-unlimited'")
        elif desktop.is_file():
            rep.ok("autostart", f"desktop autostart file: {desktop}")
        else:
            rep.warn("autostart", "not installed — start manually with 'code-unlimited start'")
        if paths.python_dir.is_dir():
            rep.warn("python", "stray embedded Python directory on Linux (ignored)")

    out("")
    if rep.failed:
        out("doctor: critical problems found — see [fail] lines above")
        return 1
    out("doctor: everything looks good")
    return 0


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="code-unlimited doctor")
    ap.add_argument("--json", action="store_true", help="unused (kept for compatibility)")
    ap.parse_args(argv)
    return run_doctor()


if __name__ == "__main__":
    sys.exit(main())
