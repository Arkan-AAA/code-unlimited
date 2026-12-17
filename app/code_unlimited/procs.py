"""Cross-platform process / socket helpers."""
from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import time
from typing import List, Optional

DEVNULL = subprocess.DEVNULL


def creationflags(hidden: bool = True, new_group: bool = True) -> int:
    if os.name != "nt":
        return 0
    flags = 0
    if hidden:
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if new_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return flags


def popen_kwargs(hidden: bool = True, new_group: bool = True) -> dict:
    if os.name == "nt":
        return {"creationflags": creationflags(hidden, new_group)}
    return {"start_new_session": True}


def spawn_detached(args: List[str], env: Optional[dict] = None, cwd: Optional[str] = None) -> subprocess.Popen:
    return subprocess.Popen(
        list(args),
        stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL,
        env=env, cwd=cwd, close_fds=True, **popen_kwargs(),
    )


def pid_alive(pid: int) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def terminate_pid(pid: int, timeout: float = 5.0) -> None:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL,
                timeout=timeout + 5, **({"creationflags": creationflags(True, False)} if os.name == "nt" else {}),
            )
        except (OSError, subprocess.SubprocessError):
            pass
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def wait_port_open(port: int, timeout: float = 15.0, host: str = "127.0.0.1",
                   interval: float = 0.25, stop_event=None) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if stop_event is not None and stop_event.is_set():
            return False
        if port_open(port, host, timeout=0.3):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        wait = min(interval, remaining)
        if stop_event is not None:
            if stop_event.wait(wait):
                return False
        else:
            time.sleep(wait)


def wait_port_closed(port: int, timeout: float = 3.0, host: str = "127.0.0.1",
                     interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not port_open(port, host, timeout=0.2):
            return True
        time.sleep(interval)
    return not port_open(port, host, timeout=0.2)


def port_owner(port: int) -> Optional[int]:
    """Best-effort PID of a local TCP listener (None if unknown)."""
    port = int(port)
    if os.name == "nt":
        try:
            out = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True,
                                 timeout=5, creationflags=creationflags(True, False)).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
                if parts[1].rsplit(":", 1)[-1] == str(port):
                    try:
                        return int(parts[4])
                    except ValueError:
                        pass
        return None
    # POSIX
    try:
        out = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            if f":{port} " in line + " " or f":{port}\t" in line:
                m = re.search(r"pid=(\d+)", line)
                if m:
                    return int(m.group(1))
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                             capture_output=True, text=True, timeout=5).stdout.strip().splitlines()
        for line in out:
            if line.strip().isdigit():
                return int(line.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return None
