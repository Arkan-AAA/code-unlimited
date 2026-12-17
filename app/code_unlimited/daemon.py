"""Single supervisor daemon: usque + edge-proxy + guard loop + control API."""
from __future__ import annotations

import json
import os
import re
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional

from . import __version__, state, trace, usque
from .edge_proxy import EdgeProxyServer
from .logs import Logger
from .paths import Paths
from .procs import port_open, wait_port_closed, wait_port_open
from .resume import Resumer

QUOTA_RE = re.compile(
    r"QuotaExceeded|quota_exceeded|Free usage limit|usage limit reached|Rate limit|"
    r"rate_limit|too many requests|status=429|\"status\":\s*429|credits exhausted|"
    r"free-tier usage",
    re.IGNORECASE,
)
MAX_SCAN_BYTES = 50_000_000
EGRESS_RETRY = 30.0


class _ControlHandler(BaseHTTPRequestHandler):
    server_version = f"code-unlimited/{__version__}"

    def log_message(self, *args):
        pass

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self):
        daemon = getattr(self.server, "daemon", None)
        path = self.path.split("?", 1)[0]
        if daemon is None:
            self._send(500, {"error": "daemon not attached"})
        elif path == "/status":
            self._send(200, daemon.status())
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        daemon = getattr(self.server, "daemon", None)
        path = self.path.split("?", 1)[0]
        if daemon is None:
            self._send(500, {"error": "daemon not attached"})
            return
        if path == "/hop":
            if daemon.request_rotation("manual"):
                self._send(202, {"accepted": True, "hops": daemon.state_snapshot()["hops"]})
            else:
                self._send(409, {"accepted": False, "error": "rotation already in progress"})
        elif path == "/shutdown":
            daemon.request_shutdown()
            self._send(200, {"stopping": True})
        else:
            self._send(404, {"error": "not found"})


class Daemon:
    def __init__(self, paths: Optional[Paths] = None, logger=None, resumer=None,
                 usque_factory: Optional[Callable] = None,
                 register_fn: Optional[Callable] = None,
                 v6_probe: Optional[Callable[[], str]] = None,
                 tick_interval: float = 1.0, scan_interval: float = 10.0,
                 startup_trace_timeout: float = 40.0, hop_trace_timeout: float = 30.0,
                 hop_trace_interval: float = 2.0, usque_start_timeout: float = 15.0,
                 post_hop_delay: float = 3.0):
        self.paths = paths or Paths.from_env()
        if logger is None:
            self._logger = Logger(self.paths.guard_log, stream=sys.stderr)
            self.log = self._logger.log
        elif hasattr(logger, "log"):
            self._logger = logger
            self.log = logger.log
        else:
            self._logger = None
            self.log = logger
        self.state = state.load_state(self.paths.state_file)
        self._state_lock = threading.Lock()
        self.stop_event = threading.Event()
        self._rot_lock = threading.Lock()
        self._rot_event = threading.Event()
        self._rot_reason = "limit"
        self.rotating = False
        self._rot_thread: Optional[threading.Thread] = None

        self.edge: Optional[EdgeProxyServer] = None
        self.usque = None
        self._usque_factory = usque_factory or (
            lambda p: usque.UsqueProcess(p, log=self.log))
        self._register = register_fn or usque.register
        self._v6_probe = v6_probe or (lambda: trace.current_v6(self.paths.proxy_url))
        self._resumer = resumer or Resumer(self.paths, logger=self.log)

        self.tick_interval = tick_interval
        self.scan_interval = scan_interval
        self.startup_trace_timeout = startup_trace_timeout
        self.hop_trace_timeout = hop_trace_timeout
        self.hop_trace_interval = hop_trace_interval
        self.usque_start_timeout = usque_start_timeout
        self.post_hop_delay = post_hop_delay

        self._last_scan = 0.0
        self._next_edge_retry = 0.0
        self._next_usque_retry = 0.0
        self._next_register_retry = 0.0
        self._next_egress_retry = 0.0
        self._edge_backoff = 2.0
        self._usque_backoff = 2.0
        self.egress_ok = False
        self.server: Optional[ThreadingHTTPServer] = None
        self._server_thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ API
    def state_snapshot(self) -> dict:
        with self._state_lock:
            keys = ("current", "hops", "failed_hops", "last_hop", "last_ok_hop",
                    "blacklist", "offset")
            return {k: (list(self.state[k]) if k == "blacklist" else self.state[k]) for k in keys}

    def is_rotating(self) -> bool:
        with self._rot_lock:
            return self.rotating

    def status(self) -> dict:
        snap = self.state_snapshot()
        edge_alive = bool(self.edge is not None and self.edge.alive)
        usque_alive = bool(self.usque is not None and self.usque.alive())
        rotating = self.is_rotating()
        return {
            "service": "code-unlimited",
            "version": __version__,
            "pid": os.getpid(),
            "current": snap["current"],
            "hops": snap["hops"],
            "failed_hops": snap["failed_hops"],
            "last_hop": snap["last_hop"],
            "last_ok_hop": snap["last_ok_hop"],
            "blacklist_count": len([x for x in snap["blacklist"] if x]),
            "usque_alive": usque_alive,
            "edge_alive": edge_alive,
            "rotating": rotating,
            "ready": bool(self.egress_ok and edge_alive and usque_alive and not rotating),
        }

    def request_rotation(self, reason: str = "limit") -> bool:
        with self._rot_lock:
            if self.rotating or self._rot_event.is_set():
                return False
            self._rot_reason = reason
            self._rot_event.set()
        return True

    def request_shutdown(self) -> None:
        self.stop_event.set()

    # -------------------------------------------------------------- state
    def _save_state(self) -> None:
        with self._state_lock:
            state.save_state(self.paths.state_file, self.state)

    # ------------------------------------------------------------ lifecycle
    def run(self) -> int:
        paths = self.paths
        paths.guard_dir.mkdir(parents=True, exist_ok=True)
        paths.router_dir.mkdir(parents=True, exist_ok=True)
        if not paths.state_file.exists():
            offset = 0
            try:
                if paths.opencode_log.is_file():
                    offset = paths.opencode_log.stat().st_size
            except OSError:
                offset = 0
            with self._state_lock:
                self.state["offset"] = offset
                state.save_state(paths.state_file, self.state)

        try:
            server = ThreadingHTTPServer(paths.control_addr, _ControlHandler)
        except OSError as exc:
            self.log(f"control port {paths.control_port} is busy ({exc}); "
                     "another daemon may already be running")
            return 1
        server.daemon = self
        server.daemon_threads = True
        self.server = server
        self._server_thread = threading.Thread(target=server.serve_forever,
                                               name="control", daemon=True)
        self._server_thread.start()
        try:
            paths.pid_file.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass
        self.log(f"daemon up (pid {os.getpid()}, version {__version__}, "
                 f"control 127.0.0.1:{paths.control_port})")

        old_handlers = {}
        if threading.current_thread() is threading.main_thread():
            for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
                if sig is None:
                    continue
                try:
                    old_handlers[sig] = signal.signal(sig, lambda *a: self.request_shutdown())
                except (OSError, ValueError):
                    pass

        self._rot_thread = threading.Thread(target=self._rotation_worker,
                                            name="rotation", daemon=True)
        self._rot_thread.start()

        try:
            self._ensure_config_and_start(initial=True)
            self._start_edge()
            self._startup_egress_wait()
            self._startup_stuck_check()
            while not self.stop_event.wait(self.tick_interval):
                self._tick()
        except Exception as exc:
            self.log(f"daemon loop crashed: {exc!r}")
            self.request_shutdown()
            return_code = 1
        else:
            return_code = 0
        finally:
            self._shutdown()
            for sig, handler in old_handlers.items():
                try:
                    signal.signal(sig, handler)
                except (OSError, ValueError):
                    pass
        return return_code

    def _shutdown(self) -> None:
        self.stop_event.set()
        self.log("daemon stopping")
        self._rot_event.set()
        if self._rot_thread is not None and self._rot_thread is not threading.current_thread():
            self._rot_thread.join(timeout=10.0)
        self._stop_usque()
        if self.edge is not None:
            try:
                self.edge.stop()
            except Exception:
                pass
            self.edge = None
        if self.server is not None:
            try:
                self.server.shutdown()
            except Exception:
                pass
            try:
                self.server.server_close()
            except Exception:
                pass
            self.server = None
        if self._server_thread is not None and self._server_thread is not threading.current_thread():
            self._server_thread.join(timeout=2.0)
            self._server_thread = None
        try:
            if self.paths.pid_file.is_file() and self.paths.pid_file.read_text().strip() == str(os.getpid()):
                self.paths.pid_file.unlink()
        except OSError:
            pass
        self._save_state()
        self.log("daemon stopped")

    # -------------------------------------------------------------- startup
    def _startup_egress_wait(self) -> None:
        if not (self.usque is not None and self.usque.alive()):
            return
        self.log("checking the WARP IPv6 egress")
        value = trace.wait_for_v6(
            self.paths.proxy_url, timeout=self.startup_trace_timeout,
            interval=min(2.0, max(0.1, self.hop_trace_interval)),
            probe=self._v6_probe, stop_event=self.stop_event,
        )
        if value:
            with self._state_lock:
                self.state["current"] = value
                state.save_state(self.paths.state_file, self.state)
            self.egress_ok = True
            self.log(f"OpenCode egress is IPv6 WARP: {value}")
        else:
            self.egress_ok = False
            self._next_egress_retry = time.monotonic() + EGRESS_RETRY
            self.log("WARP IPv6 egress is not ready yet — will keep checking")

    def _startup_stuck_check(self) -> None:
        if self.stop_event.is_set():
            return
        now = time.time()
        sids = state.stuck(self.paths.opencode_db, now=now)
        with self._state_lock:
            last_hop = int(self.state["last_hop"] or 0)
        if sids and now - last_hop >= state.COOLDOWN:
            self.log("chats were already stopped at the free limit when the daemon started "
                     "— getting a new IP")
            if not self.request_rotation("startup"):
                self.log("rotation already in progress")

    # --------------------------------------------------------------- health
    def _start_edge(self) -> bool:
        if self.edge is not None and self.edge.alive:
            return True
        if self.edge is not None:
            try:
                self.edge.stop()
            except Exception:
                pass
        try:
            self.edge = EdgeProxyServer(self.paths.listen_addr, self.paths.usque_addr,
                                        self.paths.edge_log)
            self.edge.start()
            self.log(f"edge-proxy is listening on 127.0.0.1:{self.paths.listen_port}")
            self._edge_backoff = 2.0
            return True
        except OSError as exc:
            self.edge = None
            self.log(f"edge-proxy failed to start: {exc}")
            self._next_edge_retry = time.monotonic() + self._edge_backoff
            self._edge_backoff = min(self._edge_backoff * 2, 20.0)
            return False

    def _start_usque(self) -> bool:
        if self.usque is None:
            self.usque = self._usque_factory(self.paths)
        if self.usque.alive():
            return True
        try:
            self.usque.start()
        except Exception as exc:
            self.log(f"usque start failed: {exc}")
        if self.usque.alive():
            self.log(f"usque http-proxy starting on 127.0.0.1:{self.paths.usque_port}")
            return True
        return False

    def _stop_usque(self) -> None:
        if self.usque is not None:
            try:
                self.usque.stop()
            except Exception:
                pass

    def _ensure_config_and_start(self, initial: bool = False) -> None:
        if self.stop_event.is_set():
            return
        if not self.paths.usque_config.is_file():
            now = time.monotonic()
            if now < self._next_register_retry:
                return
            self.log("registering a fresh WARP identity")
            ok = self._register(self.paths.usque_bin, self.paths.usque_config, log=self.log)
            if not ok:
                self.log("WARP registration failed — will retry")
                self._next_register_retry = now + 30.0
                return
        if not self._start_usque():
            return
        if initial:
            if wait_port_open(self.paths.usque_port, timeout=self.usque_start_timeout,
                              stop_event=self.stop_event):
                self.log(f"usque proxy is listening on 127.0.0.1:{self.paths.usque_port}")
            else:
                self.log("usque proxy did not open its port yet")

    def _health(self, now: float) -> None:
        if self.is_rotating():
            return
        if not (self.edge is not None and self.edge.alive):
            if now >= self._next_edge_retry:
                self._start_edge()
        if not (self.usque is not None and self.usque.alive()):
            if now >= self._next_usque_retry:
                self.log("usque is down — restarting")
                self._ensure_config_and_start()
                if self.usque is not None and self.usque.alive():
                    self._usque_backoff = 2.0
                else:
                    self._next_usque_retry = now + self._usque_backoff
                    self._usque_backoff = min(self._usque_backoff * 2, 20.0)

    def _tick(self) -> None:
        now = time.monotonic()
        self._health(now)
        if now - self._last_scan >= self.scan_interval:
            self._last_scan = now
            self._scan_log()
        if (not self.egress_ok and now >= self._next_egress_retry
                and self.usque is not None and self.usque.alive()):
            value = self._v6_probe()
            if value:
                with self._state_lock:
                    self.state["current"] = value
                    state.save_state(self.paths.state_file, self.state)
                self.egress_ok = True
                self.log(f"OpenCode egress is IPv6 WARP: {value}")
            else:
                self.egress_ok = False
                self._next_egress_retry = now + EGRESS_RETRY

    # --------------------------------------------------------------- guard
    def _scan_log(self) -> None:
        log_path = self.paths.opencode_log
        if not log_path.is_file():
            return
        try:
            size = log_path.stat().st_size
        except OSError:
            return
        with self._state_lock:
            offset = int(self.state["offset"] or 0)
        if size < offset:
            offset = 0
        if size == offset:
            return
        new_bytes = size - offset
        wall = False
        if new_bytes <= MAX_SCAN_BYTES:
            try:
                with open(log_path, "rb") as fh:
                    fh.seek(offset)
                    data = fh.read(new_bytes)
                wall = bool(QUOTA_RE.search(data.decode("utf-8", "replace")))
            except OSError:
                return
        with self._state_lock:
            self.state["offset"] = size
            state.save_state(self.paths.state_file, self.state)
        if not wall:
            return

        now_ts = time.time()
        with self._state_lock:
            action, msgs = state.note_wall(self.state, now_ts)
            last_hop = int(self.state["last_hop"] or 0)
            state.save_state(self.paths.state_file, self.state)
        for msg in msgs:
            self.log(msg)
        if action == "pause":
            return
        age = now_ts - last_hop
        if age >= state.COOLDOWN or (action == "hunt" and age >= state.HUNT_GAP):
            if action == "hunt" and age < state.COOLDOWN:
                self.log("that address was already used up — trying the next one right away")
            if not self.request_rotation("limit"):
                self.log("rotation already in progress")
        else:
            self.log(f"wall seen but in cooldown ({int(age)}s < {state.COOLDOWN}s) — waiting")

    # ------------------------------------------------------------ rotation
    def _rotation_worker(self) -> None:
        while not self.stop_event.is_set():
            if not self._rot_event.wait(0.2):
                continue
            self._rot_event.clear()
            if self.stop_event.is_set():
                break
            with self._rot_lock:
                self.rotating = True
            try:
                self.rotate(self._rot_reason)
            except Exception as exc:
                self.log(f"rotation crashed: {exc!r}")
            finally:
                with self._rot_lock:
                    self.rotating = False

    def _hop_once(self) -> str:
        if self.stop_event.is_set():
            return ""
        self._stop_usque()
        wait_port_closed(self.paths.usque_port, timeout=3.0)
        if self.stop_event.is_set():
            return ""
        # Cloudflare assigns a new egress IPv6 /64 per MASQUE connection, so a
        # plain reconnect rotates the address without another registration.
        self.log("reconnecting the WARP tunnel")
        ok = False
        if self.paths.usque_config.is_file():
            ok = self._start_usque() and wait_port_open(
                self.paths.usque_port, timeout=self.usque_start_timeout,
                stop_event=self.stop_event)
        if not ok:
            if self.stop_event.is_set():
                return ""
            self.log("WARP tunnel did not come up — registering a fresh identity")
            self._stop_usque()
            if not self._register(self.paths.usque_bin, self.paths.usque_config, log=self.log):
                self.log("registration failed — keeping the previous config")
                return ""
            if not self._start_usque() or not wait_port_open(
                    self.paths.usque_port, timeout=self.usque_start_timeout,
                    stop_event=self.stop_event):
                if not self.stop_event.is_set():
                    self.log("usque proxy did not open its port after registration")
                return ""
        self.log("waiting for the new WARP IPv6 egress")
        value = trace.wait_for_v6(
            self.paths.proxy_url, timeout=self.hop_trace_timeout,
            interval=self.hop_trace_interval, probe=self._v6_probe,
            stop_event=self.stop_event,
        )
        if value:
            self.log(f"new egress: {value}")
        else:
            self.log("the new address did not come up in time")
        return value

    def rotate(self, reason: str = "limit") -> None:
        if self.stop_event.is_set():
            return
        now = time.time()
        old = self._v6_probe()
        if self.stop_event.is_set():
            return
        if reason == "manual":
            self.log("manual hop requested — rotating WARP /64")
        else:
            self.log(f"wall detected — rotating WARP /64 (was: {old or '?'})")
        old64 = state.m64(old) if old else ""

        new = ""
        got_value = False
        attempt = 0
        while attempt < state.MAX_HOP_TRIES and not self.stop_event.is_set():
            attempt += 1
            value = self._hop_once()
            if not value:
                self.log(f"try {attempt}: tunnel repair failed")
                continue
            got_value = True
            with self._state_lock:
                already = ((old64 and state.m64(value) == old64)
                           or state.burnt(self.state, value, time.time()))
            if already:
                self.log(f"try {attempt}: cloudflare returned a used-up /64 ({value}) — again")
                continue
            new = value
            break

        if not new and got_value and not self.stop_event.is_set():
            self.log("every address tried is used up until the daily reset — "
                     "reusing the one that resets first")
            with self._state_lock:
                state.recycle(self.state)
                state.save_state(self.paths.state_file, self.state)
            value = self._hop_once()
            if value:
                new = value

        if new:
            with self._state_lock:
                if old:
                    state.burn(self.state, old, time.time())
                hops = state.hopped(self.state, new, time.time())
                state.save_state(self.paths.state_file, self.state)
            self.egress_ok = True
            self.log(f"rotated #{hops}: {old or '?'} -> {new} ✓")
            if self.stop_event.wait(self.post_hop_delay):
                return
            self._resumer.resume("proxy")
        elif not self.stop_event.is_set():
            with self._state_lock:
                state.failed(self.state, time.time())
                state.save_state(self.paths.state_file, self.state)
            self.log("rotation failed — will try again on the next limit")
