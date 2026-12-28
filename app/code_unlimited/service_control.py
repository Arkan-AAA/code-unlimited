"""Wrap OpenCode's background service status/restart/stop commands."""
from __future__ import annotations

import os
import subprocess

from . import procs


class ServiceControlError(RuntimeError):
    """Raised when an opencode service command fails."""


def _run(cli: str, action: str, timeout: float) -> str:
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = procs.creationflags(hidden=True, new_group=False)
    try:
        proc = subprocess.run([cli, "service", action], **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ServiceControlError(f"opencode service {action}: {exc}") from exc
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = err or out
        message = f"opencode service {action} exited with {proc.returncode}"
        if detail:
            message += f": {detail}"
        raise ServiceControlError(message)
    return out


def is_running(cli: str, timeout: float = 15.0) -> bool:
    return _run(cli, "status", timeout).startswith("http")


def restart(cli: str, timeout: float = 120.0) -> str:
    return _run(cli, "restart", timeout)


def stop(cli: str, timeout: float = 120.0) -> str:
    return _run(cli, "stop", timeout)
