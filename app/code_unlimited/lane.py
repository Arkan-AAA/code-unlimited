"""Shim entry point: ensure the daemon, set the proxy env, exec the real OpenCode."""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, List, Optional

from . import procs
from .paths import Paths
from .resume import build_proxy_env, find_real_opencode


def control_status(paths: Paths, timeout: float = 1.0) -> Optional[dict]:
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", paths.control_port, timeout=timeout)
        conn.request("GET", "/status")
        resp = conn.getresponse()
        body = resp.read(65536)
        if resp.status != 200:
            return None
        data = json.loads(body.decode("utf-8"))
        if isinstance(data, dict) and data.get("service") == "code-unlimited":
            return data
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return None


def spawn_daemon(paths: Paths) -> bool:
    env = dict(os.environ)
    app = str(paths.app_dir)
    env["PYTHONPATH"] = app + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if paths.windows:
        exe = paths.pythonw_exe if paths.pythonw_exe.is_file() else Path(sys.executable)
        args = [str(exe), "-m", "code_unlimited", "daemon"]
    else:
        args = [sys.executable, "-m", "code_unlimited", "daemon"]
    try:
        procs.spawn_detached(args, env=env, cwd=app if Path(app).is_dir() else None)
        return True
    except OSError as exc:
        print(f"code-unlimited: could not start the daemon: {exc}", file=sys.stderr)
        return False


def ensure_daemon(paths: Paths, wait: float = 6.0,
                  status_fn: Optional[Callable[[], Optional[dict]]] = None,
                  spawn_fn: Optional[Callable[[], bool]] = None) -> Optional[dict]:
    status_fn = status_fn or (lambda: control_status(paths))
    status = status_fn()
    if status is not None:
        return status
    spawn_fn = spawn_fn or (lambda: spawn_daemon(paths))
    if not spawn_fn():
        return None
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        status = status_fn()
        if status is not None:
            return status
        time.sleep(0.2)
    return None


def wait_ready(paths: Paths, status: Optional[dict], timeout: float = 15.0,
               status_fn: Optional[Callable[[], Optional[dict]]] = None) -> Optional[dict]:
    status_fn = status_fn or (lambda: control_status(paths))
    deadline = time.monotonic() + timeout
    while True:
        if status is not None and status.get("ready") and procs.port_open(paths.listen_port):
            return status
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)
        status = status_fn()
        if status is None:
            return None


def lane_main(argv: List[str], paths: Optional[Paths] = None,
              env: Optional[dict] = None) -> int:
    paths = paths or Paths.from_env()
    env = dict(os.environ if env is None else env)
    status = ensure_daemon(paths)
    if status is None:
        print("code-unlimited: the background daemon did not start. "
              "Run 'code-unlimited doctor' and check the logs.", file=sys.stderr)
        return 1
    status = wait_ready(paths, status)
    if status is None:
        print("code-unlimited: the proxy is not ready (fail-closed, OpenCode was not started). "
              "Run 'code-unlimited doctor' and check the logs.", file=sys.stderr)
        return 1
    real = find_real_opencode(paths, env=env)
    if not real:
        print("code-unlimited: the real opencode binary was not found. "
              "Install OpenCode or run the installer again.", file=sys.stderr)
        return 127
    child_env = build_proxy_env(env, paths.proxy_url)
    cmd = [real] + list(argv)
    if os.name == "nt":
        try:
            proc = subprocess.run(cmd, env=child_env)
            return int(proc.returncode or 0)
        except KeyboardInterrupt:
            return 130
        except OSError as exc:
            print(f"code-unlimited: could not start opencode: {exc}", file=sys.stderr)
            return 127
    try:
        os.execvpe(real, cmd, child_env)
    except OSError as exc:
        print(f"code-unlimited: could not start opencode: {exc}", file=sys.stderr)
        return 127
    return 127
