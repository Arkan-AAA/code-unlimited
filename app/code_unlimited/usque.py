"""usque (rootless WARP, http-proxy mode): registration and supervised child."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from .paths import Paths

PROXY_ENV_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "all_proxy",
)
TRANSPORT_HTTP2 = "http2"
HTTP2_SNI = "cloudflare.com"


def clean_env(env: Optional[dict] = None) -> dict:
    out = dict(os.environ if env is None else env)
    for key in PROXY_ENV_KEYS:
        out.pop(key, None)
    return out


def register(usque_bin, config_path, *, attempts: int = 3, timeout: float = 45.0,
             retry_sleep: float = 6.0, log: Optional[Callable[[str], None]] = None,
             runner=subprocess.run, sleeper=time.sleep) -> bool:
    """Register a fresh WARP identity, backing up/restoring the previous config."""
    usque_bin = str(usque_bin)
    config_path = Path(config_path)
    prev = config_path.with_name(config_path.name + ".prev")

    def _log(msg: str) -> None:
        if log is not None:
            try:
                log(msg)
            except Exception:
                pass

    config_path.parent.mkdir(parents=True, exist_ok=True)
    if config_path.is_file():
        try:
            shutil.copy2(config_path, prev)
        except OSError:
            pass
        try:
            config_path.unlink()
        except OSError:
            pass

    for attempt in range(1, max(1, attempts) + 1):
        ok = False
        try:
            proc = runner(
                [usque_bin, "register", "-c", str(config_path)],
                input=b"y\n", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=timeout, env=clean_env(), check=False,
            )
            ok = (getattr(proc, "returncode", 1) == 0 and config_path.is_file()
                  and config_path.stat().st_size > 0)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            _log(f"usque register attempt {attempt} failed: {exc}")
        if ok:
            if os.name != "nt":
                try:
                    os.chmod(config_path, 0o600)
                except OSError:
                    pass
            try:
                prev.unlink()
            except OSError:
                pass
            return True
        _log(f"usque register attempt {attempt} of {attempts} failed")
        if attempt < attempts:
            try:
                sleeper(retry_sleep)
            except Exception:
                pass

    if prev.is_file():
        try:
            os.replace(prev, config_path)
        except OSError:
            pass
    else:
        try:
            if config_path.is_file() and config_path.stat().st_size == 0:
                config_path.unlink()
            elif config_path.is_file():
                config_path.unlink()
        except OSError:
            pass
    return False


class UsqueProcess:
    """Runs `usque http-proxy` as a supervised child process."""

    def __init__(self, paths: Paths, popen=subprocess.Popen,
                 log: Optional[Callable[[str], None]] = None,
                 transport: str = "", sni: str = ""):
        self.paths = paths
        self._popen = popen
        self._log = log or (lambda msg: None)
        self.proc = None
        self.transport = transport
        self.sni = sni

    def set_transport(self, transport: str = "", sni: str = "") -> None:
        self.transport = transport
        self.sni = sni

    def command(self):
        cmd = [
            str(self.paths.usque_bin), "http-proxy",
            "-c", str(self.paths.usque_config),
            "-b", "127.0.0.1", "-p", str(self.paths.usque_port),
        ]
        if self.transport == TRANSPORT_HTTP2:
            cmd += ["--http2", "-s", self.sni or HTTP2_SNI]
        elif self.sni:
            cmd += ["-s", self.sni]
        return cmd

    def start(self) -> None:
        if self.alive():
            return
        self.paths.guard_dir.mkdir(parents=True, exist_ok=True)
        self.paths.usque_config.parent.mkdir(parents=True, exist_ok=True)
        kwargs = {
            "stdin": subprocess.DEVNULL, "close_fds": True,
        }
        if os.name == "nt":
            flags = 0
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        try:
            with open(self.paths.usque_log, "ab") as fh:
                self.proc = self._popen(self.command(), stdout=fh, stderr=fh, **kwargs)
        except OSError as exc:
            self._log(f"usque start failed: {exc}")
            self.proc = None

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self, timeout: float = 5.0) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=timeout)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
