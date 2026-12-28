"""Auto-resume: find the real opencode binary and send `continue` to stuck chats."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import procs, state
from .config import load_config
from .paths import Paths

SHIM_MARKERS = (b"code-unlimited-managed", b"code-unlimited-shim", b"zen-lane.sh")


def is_shim(path) -> bool:
    p = Path(path)
    if not p.is_file():
        return False
    try:
        with open(p, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    return any(marker in head for marker in SHIM_MARKERS)


def _is_desktop_gui_at(path: Path, windows: bool) -> bool:
    if windows:
        if path.name.lower() == "opencode-desktop.exe":
            return True
        parent = path.parent
        if (
            (parent / "resources" / "opencode-cli.exe").exists()
            or (parent / "opencode-desktop.dll").exists()
            or (parent / "Uninstall OpenCode.exe").exists()
        ):
            return True
        parts = [part.lower() for part in path.parts]
        for first, second, third in zip(parts, parts[1:], parts[2:]):
            if first == "local" and second == "programs" and third.startswith("opencode"):
                return True
        return False
    name = path.name
    if name not in ("opencode", "opencode-dev", "opencode-dev-local"):
        return False
    if path.parent.name != "bin":
        return False
    share = path.parent.parent / "share" / name
    return (share / "apparmor-profile").exists() or (share / "opencode-cli").exists()


def is_desktop_gui(path, windows: Optional[bool] = None) -> bool:
    win = os.name == "nt" if windows is None else windows
    p = Path(path)
    candidates = [p]
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    if resolved != p:
        candidates.append(resolved)
    return any(_is_desktop_gui_at(candidate, win) for candidate in candidates)


def _is_executable(path: Path, windows: bool) -> bool:
    if not path.is_file():
        return False
    if windows and path.suffix.lower() != ".exe":
        return False
    if os.name == "nt":
        return not is_desktop_gui(path, windows)
    if not (os.access(path, os.X_OK) and not is_shim(path)):
        return False
    return not is_desktop_gui(path, windows)


def _scan_path(env_path: str, windows: bool, excluded: set) -> List[str]:
    names = ["opencode.exe"] if windows else ["opencode"]
    out: List[str] = []
    for entry in (env_path or "").split(os.pathsep):
        if not entry:
            continue
        for name in names:
            cand = Path(entry) / name
            try:
                key = str(cand.resolve())
            except OSError:
                key = str(cand)
            if key in excluded:
                continue
            if _is_executable(cand, windows):
                out.append(str(cand))
    return out


def find_real_opencode(paths: Paths, config: Optional[Dict[str, Any]] = None,
                       env: Optional[dict] = None) -> str:
    env = os.environ if env is None else env
    cfg = load_config(paths) if config is None else config
    windows = paths.windows
    exe = ".exe" if windows else ""

    cands: List[str] = []
    if paths.real_bin_env:
        cands.append(paths.real_bin_env)
    if cfg.get("real_opencode"):
        cands.append(str(cfg["real_opencode"]))
    cands += [
        str(paths.home / ".opencode" / "bin" / ("opencode" + exe)),
        str(paths.vendor_opencode_bin),
        str(paths.bin_dir / ("opencode" + exe)),
    ]
    excluded = set()
    try:
        excluded.add(str(paths.shim_path.resolve()))
    except OSError:
        pass
    cands += _scan_path(env.get("PATH", ""), windows, excluded)

    seen = set()
    for raw in cands:
        if not raw:
            continue
        p = Path(raw).expanduser()
        try:
            key = str(p.resolve())
        except OSError:
            key = str(p)
        if key in seen:
            continue
        seen.add(key)
        if key in excluded:
            continue
        if _is_executable(p, windows):
            return str(p)
    return ""


def build_proxy_env(base_env: Optional[dict], proxy_url: str) -> dict:
    env = dict(os.environ if base_env is None else base_env)
    for key in ("ALL_PROXY", "all_proxy"):
        env.pop(key, None)
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        env[key] = proxy_url
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    return env


@dataclass
class ResumeResult:
    sent: int = 0
    sessions: List[str] = field(default_factory=list)
    fallback: bool = False


class Resumer:
    def __init__(self, paths: Paths, logger=None, config: Optional[Dict[str, Any]] = None,
                 popen_factory: Optional[Callable] = None,
                 pid_alive_fn: Optional[Callable[[int], bool]] = None,
                 terminate_fn: Optional[Callable[[int], None]] = None,
                 clock: Callable[[], float] = time.time,
                 base_env: Optional[dict] = None):
        self.paths = paths
        self.log = self._normalize_log(logger)
        self.config = load_config(paths) if config is None else config
        self._popen_factory = popen_factory
        self.pid_alive = pid_alive_fn or procs.pid_alive
        self.terminate = terminate_fn or procs.terminate_pid
        self.clock = clock
        self.base_env = base_env
        self._lock = threading.Lock()
        self._active: Dict[str, dict] = {}

    @staticmethod
    def _normalize_log(logger) -> Callable[[str], None]:
        if logger is None:
            return lambda msg: None
        if hasattr(logger, "log"):
            return logger.log
        return logger

    def _popen(self, cmd: List[str], cwd: Optional[str], env: dict):
        if self._popen_factory is not None:
            return self._popen_factory(cmd, cwd=cwd, env=env)
        kwargs: Dict[str, Any] = {
            "cwd": cwd, "env": env,
            "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL, "close_fds": True,
        }
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        return subprocess.Popen(cmd, **kwargs)

    def _load_tracking(self) -> Dict[str, dict]:
        try:
            raw = json.loads(self.paths.resuming_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass
        return {}

    def _save_tracking(self, data: Dict[str, dict]) -> None:
        try:
            self.paths.resuming_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.paths.resuming_file.with_name(
                self.paths.resuming_file.name + f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.paths.resuming_file)
        except OSError:
            pass

    def _kill_stale(self, sids: List[str]) -> None:
        with self._lock:
            tracked = self._load_tracking()
            now = self.clock()
            keep: Dict[str, dict] = {}
            for key, info in tracked.items():
                try:
                    pid = int(info.get("pid") or 0)
                    started = float(info.get("started") or 0)
                except (TypeError, ValueError):
                    continue
                alive = pid > 0 and self.pid_alive(pid)
                if not alive:
                    continue
                too_old = now - started > state.CONTINUE_MAX_AGE
                if key in sids or too_old:
                    self.log(f"[auto-resume] stopping stale continue pid {pid} ({key[:12]})")
                    self.terminate(pid)
                    self._active.pop(key, None)
                else:
                    keep[key] = {"pid": pid, "started": started}
            # in-memory processes not in the file (or file write failed)
            for key, info in list(self._active.items()):
                pid = int(info.get("pid") or 0)
                started = float(info.get("started") or 0)
                if pid <= 0 or not self.pid_alive(pid):
                    self._active.pop(key, None)
                    continue
                if key in keep:
                    continue
                too_old = now - started > state.CONTINUE_MAX_AGE
                if key in sids or too_old:
                    self.log(f"[auto-resume] stopping stale continue pid {pid} ({key[:12]})")
                    self.terminate(pid)
                    self._active.pop(key, None)
                else:
                    keep[key] = {"pid": pid, "started": started}
            self._save_tracking(keep)

    def _watch(self, key: str, proc) -> None:
        try:
            proc.wait()
        except Exception:
            pass
        with self._lock:
            info = self._active.get(key)
            if info is not None and info.get("proc") is proc:
                self._active.pop(key, None)
                pid = info.get("pid")
                tracked = self._load_tracking()
                if tracked.get(key, {}).get("pid") == pid:
                    tracked.pop(key, None)
                    self._save_tracking(tracked)

    def _launch(self, key: str, cmd: List[str], cwd: Optional[str], env: dict) -> bool:
        try:
            proc = self._popen(cmd, cwd=cwd, env=env)
        except Exception as exc:
            self.log(f"[auto-resume] {key[:12]}: {exc}")
            return False
        pid = int(getattr(proc, "pid", 0) or 0)
        if pid:
            now = self.clock()
            with self._lock:
                tracked = self._load_tracking()
                tracked[key] = {"pid": pid, "started": now}
                self._save_tracking(tracked)
                self._active[key] = {"pid": pid, "started": now, "proc": proc}
            if hasattr(proc, "wait"):
                threading.Thread(target=self._watch, args=(key, proc), daemon=True).start()
        return True

    def resume(self, mode: str = "proxy", *, allow_fallback: bool = True) -> ResumeResult:
        state.clear_drafts(self.paths.opencode_drafts)
        search_env = os.environ if self.base_env is None else self.base_env
        oc = find_real_opencode(self.paths, self.config, env=search_env)
        if not oc:
            self.log("[auto-resume] the opencode binary wasn't found, so no 'continue' was sent")
            return ResumeResult()

        env = dict(search_env)
        if mode != "warp":
            env = build_proxy_env(env, self.paths.proxy_url)

        now = self.clock()
        sids = state.stuck(self.paths.opencode_db, now=now)
        self._kill_stale(sids)
        dirs = state.session_dirs(self.paths.opencode_db, sids)

        if sids:
            sent = 0
            for sid in sids:
                cmd = [oc, "run", "--session", sid, "continue"]
                if self._launch(sid, cmd, dirs.get(sid), env):
                    sent += 1
            self.log(f"[auto-resume] new IP -> sent 'continue' to {sent} of {len(sids)} "
                     "chat(s) stopped at the limit")
            return ResumeResult(sent=sent, sessions=list(sids), fallback=False)

        if not allow_fallback:
            self.log("[auto-resume] no chats stopped at the limit — nothing to continue")
            return ResumeResult()

        try:
            ok = self._launch("@latest", [oc, "run", "--continue", "continue"], None, env)
        except Exception as exc:
            self.log(f"[auto-resume] {exc}")
            return ResumeResult()
        if ok:
            self.log("[auto-resume] new IP -> sent 'continue' to the latest chat")
        return ResumeResult(sent=1 if ok else 0, sessions=[], fallback=True)
