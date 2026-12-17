"""`code-unlimited` command line."""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import time
from typing import List, Optional

from . import __version__
from .doctor import run_doctor
from .installer import uninstall as installer_uninstall, wait_daemon, _systemctl
from .lane import control_status, lane_main, spawn_daemon
from .paths import Paths
from .procs import terminate_pid

USAGE = """code-unlimited - OpenCode free-tier auto-recovery

usage: code-unlimited <command> [args...]

commands:
  run [args...]   launch OpenCode through the proxy lane (bypasses PATH shims)
  status          print the daemon status (JSON)
  hop             rotate the WARP identity now
  doctor          run health checks
  start           start the background daemon
  stop            stop the background daemon
  restart         restart the background daemon
  uninstall       remove code-unlimited (OpenCode itself is kept)
  version         print the version

internal:
  daemon          run the supervisor in the foreground
  lane [args...]  shim entry point (used by the opencode shim)
"""


def _fail(msg: str) -> int:
    print(msg, file=sys.stderr)
    return 1


def cmd_status(paths: Paths) -> int:
    status = control_status(paths, timeout=2.0)
    if status is None:
        return _fail(f"code-unlimited: the daemon is not responding on "
                     f"127.0.0.1:{paths.control_port}. Start it with 'code-unlimited start'.")
    print(json.dumps(status, indent=2, ensure_ascii=False))
    return 0


def _post(paths: Paths, route: str, timeout: float = 5.0):
    conn = http.client.HTTPConnection("127.0.0.1", paths.control_port, timeout=timeout)
    try:
        conn.request("POST", route)
        resp = conn.getresponse()
        body = resp.read()
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except ValueError:
            payload = {}
        return resp.status, payload
    finally:
        conn.close()


def cmd_hop(paths: Paths, wait: float = 90.0) -> int:
    status = control_status(paths, timeout=2.0)
    if status is None:
        return _fail("code-unlimited: the daemon is not running. Start it with "
                     "'code-unlimited start'.")
    baseline = int(status.get("hops") or 0)
    try:
        code, payload = _post(paths, "/hop")
    except OSError as exc:
        return _fail(f"code-unlimited: could not reach the daemon: {exc}")
    if code not in (202, 409):
        return _fail(f"code-unlimited: /hop returned HTTP {code}: {payload}")
    if code == 409:
        print("a rotation is already in progress, waiting for it...")
    deadline = time.monotonic() + wait
    last = status
    saw_rotation = False
    idle_since: Optional[float] = None
    while time.monotonic() < deadline:
        time.sleep(0.5)
        last = control_status(paths, timeout=2.0)
        if last is None:
            return _fail("code-unlimited: the daemon disappeared during the rotation")
        if int(last.get("hops") or 0) > baseline:
            print(f"rotated: {last.get('current') or '?'} (hop #{last.get('hops')})")
            return 0
        if last.get("rotating"):
            saw_rotation = True
            idle_since = None
        elif saw_rotation:
            return _fail("code-unlimited: the rotation finished without a new address "
                         f"(current: {last.get('current') or '?'}); see the guard log")
        else:
            now = time.monotonic()
            if idle_since is None:
                idle_since = now
            elif now - idle_since > 3.0:
                return _fail("code-unlimited: the rotation did not start; see the guard log")
    return _fail(f"code-unlimited: no new address within {int(wait)}s "
                 f"(current: {last.get('current') or '?'}); see the guard log")


def _unit_present(paths: Paths) -> bool:
    return (paths.systemd_user_dir / "code-unlimited.service").is_file()


def cmd_start(paths: Paths) -> int:
    status = control_status(paths, timeout=1.5)
    if status is not None:
        print(f"code-unlimited is already running (pid {status.get('pid')})")
        return 0
    if os.name != "nt" and _unit_present(paths):
        res = _systemctl(["start", "code-unlimited.service"])
        if res is not None and res.returncode == 0:
            status = wait_daemon(paths, timeout=20.0)
            if status is not None:
                print(f"started via systemd (pid {status.get('pid')})")
                return 0
            return _fail("code-unlimited: systemd started the unit but the control "
                         "port did not answer; check 'systemctl --user status code-unlimited'")
    if not spawn_daemon(paths):
        return _fail("code-unlimited: could not spawn the daemon")
    status = wait_daemon(paths, timeout=20.0)
    if status is None:
        return _fail("code-unlimited: the daemon did not come up; check the logs at "
                     f"{paths.guard_log}")
    print(f"started (pid {status.get('pid')})")
    return 0


def cmd_stop(paths: Paths) -> int:
    status = control_status(paths, timeout=1.5)
    if status is None:
        print("code-unlimited is not running")
        return 0
    if os.name != "nt" and _unit_present(paths):
        res = _systemctl(["stop", "code-unlimited.service"])
        if res is not None and res.returncode == 0:
            print("stopped via systemd")
            return 0
    try:
        _post(paths, "/shutdown")
    except OSError:
        pass
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if control_status(paths, timeout=0.3) is None:
            print("stopped")
            return 0
        time.sleep(0.2)
    pid = status.get("pid")
    if isinstance(pid, int):
        terminate_pid(pid)
    if control_status(paths, timeout=0.5) is None:
        print("stopped (forced)")
        return 0
    return _fail("code-unlimited: the daemon did not stop")


def cmd_restart(paths: Paths) -> int:
    cmd_stop(paths)
    return cmd_start(paths)


def cmd_uninstall(paths: Paths, args: List[str]) -> int:
    assume_yes = "--yes" in args or "-y" in args
    if not assume_yes:
        if not sys.stdin.isatty():
            return _fail("refusing to uninstall without confirmation; re-run with --yes")
        answer = input("Remove code-unlimited (daemon, shims, app, config)? "
                       "OpenCode itself and your chats are kept. [y/N] ")
        if answer.strip().lower() not in ("y", "yes", "д", "да"):
            print("cancelled")
            return 1
    return installer_uninstall(paths)


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    cmd, rest = argv[0], argv[1:]
    paths = Paths.from_env()
    try:
        if cmd == "daemon":
            from .daemon import Daemon
            return Daemon(paths).run()
        if cmd == "lane":
            return lane_main(rest, paths=paths)
        if cmd == "run":
            return lane_main(rest, paths=paths)
        if cmd == "status":
            return cmd_status(paths)
        if cmd == "hop":
            return cmd_hop(paths)
        if cmd == "doctor":
            return run_doctor(paths)
        if cmd == "start":
            return cmd_start(paths)
        if cmd == "stop":
            return cmd_stop(paths)
        if cmd == "restart":
            return cmd_restart(paths)
        if cmd == "uninstall":
            return cmd_uninstall(paths, rest)
        if cmd == "version" or cmd in ("-V", "--version"):
            print(__version__)
            return 0
    except KeyboardInterrupt:
        return 130
    print(f"code-unlimited: unknown command {cmd!r}\n", file=sys.stderr)
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
