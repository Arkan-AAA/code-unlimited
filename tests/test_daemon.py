import http.client
import json
import os
import socket
import threading
import time
import unittest
from unittest import mock

from helpers import TempCase, free_port, make_paths

from code_unlimited import daemon as daemon_mod
from code_unlimited import lane as lane_mod
from code_unlimited.paths import Paths


def free_ports(n):
    socks = []
    ports = []
    try:
        for _ in range(n):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            socks.append(s)
            ports.append(s.getsockname()[1])
    finally:
        for s in socks:
            s.close()
    return ports


def http_req(port, method, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, json.loads(body.decode("utf-8") or "{}")
    finally:
        conn.close()


class FakeUsque:
    def __init__(self, paths, on_start=None):
        self.paths = paths
        self.on_start = on_start
        self.starts = 0
        self._sock = None

    def start(self):
        if self.alive():
            return
        self.starts += 1
        if self.on_start is not None and not self.on_start(self.starts):
            return
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", self.paths.usque_port))
        s.listen(8)
        self._sock = s

    def alive(self):
        return self._sock is not None

    def stop(self):
        s, self._sock = self._sock, None
        if s is not None:
            try:
                s.close()
            except OSError:
                pass


class FakeResumer:
    def __init__(self):
        self.calls = []

    def resume(self, mode="proxy", *, allow_fallback=True):
        self.calls.append(mode)


class DaemonTestBase(TempCase):
    def setUp(self):
        super().setUp()
        listen, usque_port, control = free_ports(3)
        self.paths = make_paths(self.home, listen_port=listen, usque_port=usque_port,
                                control_port=control)
        self.paths.usque_config.parent.mkdir(parents=True, exist_ok=True)
        self.paths.usque_config.write_text("{}")
        self.logs = []
        self.resumer = FakeResumer()
        self.net = {"current": "2a09:bac5:47ee:0001::1",
                    "next": ["2a09:bac5:47ef:0002::1"],
                    "register_ok": True,
                    "register_calls": 0,
                    "usque_starts": 0}

    def register_fn(self, usque_bin, config, log=None):
        self.net["register_calls"] += 1
        if not self.net["register_ok"]:
            return False
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("{}")
        return True

    def usque_started(self, nth):
        self.net["usque_starts"] = nth
        fail_after = self.net.get("usque_fail_after")
        if fail_after is not None and nth > fail_after:
            return False
        # a reconnect gives a new egress /64, like Cloudflare does
        if nth > 1 and self.net["next"]:
            self.net["current"] = self.net["next"].pop(0)
        return True

    def make_daemon(self, **kwargs):
        defaults = dict(
            logger=self.logs.append, resumer=self.resumer,
            usque_factory=lambda p: FakeUsque(p, on_start=self.usque_started),
            register_fn=self.register_fn,
            v6_probe=lambda: self.net["current"],
            tick_interval=0.02, scan_interval=0.01,
            startup_trace_timeout=2.0, hop_trace_timeout=1.0,
            hop_trace_interval=0.01, usque_start_timeout=1.0,
            post_hop_delay=0.0,
        )
        defaults.update(kwargs)
        return daemon_mod.Daemon(self.paths, **defaults)

    def start_daemon(self, **kwargs):
        d = self.make_daemon(**kwargs)
        result = []
        t = threading.Thread(target=lambda: result.append(d.run()), daemon=True)
        t.start()
        deadline = time.monotonic() + 5
        status = None
        while time.monotonic() < deadline:
            status = lane_mod.control_status(self.paths, timeout=0.3)
            if status is not None:
                break
            time.sleep(0.02)
        self.assertIsNotNone(status, "daemon did not expose control API")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = lane_mod.control_status(self.paths, timeout=0.3)
            if status and status.get("ready"):
                break
            time.sleep(0.02)
        return d, t, result, status

    def stop_daemon(self, d, t, result):
        try:
            http_req(self.paths.control_port, "POST", "/shutdown")
        except OSError:
            pass
        t.join(timeout=5)
        self.assertFalse(t.is_alive(), "daemon did not stop")
        self.assertEqual(result, [0])

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False


class DaemonControlTest(DaemonTestBase):
    def test_status_manual_hop_and_shutdown(self):
        d, t, result, status = self.start_daemon()
        try:
            self.assertEqual(status["service"], "code-unlimited")
            self.assertEqual(status["version"], "0.1.1")
            self.assertTrue(status["usque_alive"])
            self.assertTrue(status["edge_alive"])
            self.assertTrue(status["ready"])
            self.assertEqual(status["hops"], 0)
            self.assertEqual(status["current"], "2a09:bac5:47ee:0001::1")

            code, payload = http_req(self.paths.control_port, "POST", "/hop")
            self.assertEqual(code, 202)
            self.assertTrue(payload["accepted"])
            self.assertTrue(self.wait_for(lambda: d.state["hops"] == 1))
            self.assertEqual(d.state["current"], "2a09:bac5:47ef:0002::1")
            self.assertTrue(self.wait_for(lambda: len(self.resumer.calls) == 1))
            self.assertEqual(self.resumer.calls, ["proxy"])
            self.assertEqual(self.net["register_calls"], 0)
            self.assertTrue(any("reconnecting the WARP tunnel" in m for m in self.logs))
            status = lane_mod.control_status(self.paths)
            self.assertTrue(status["ready"])
            self.assertEqual(status["hops"], 1)
            self.assertEqual(status["blacklist_count"], 1)

            code, payload = http_req(self.paths.control_port, "POST", "/hop")
            self.assertEqual(code, 202)
            self.assertTrue(self.wait_for(lambda: d.state["hops"] == 2))
            self.assertTrue(self.wait_for(lambda: len(self.resumer.calls) == 2))

            code, payload = http_req(self.paths.control_port, "GET", "/nope")
            self.assertEqual(code, 404)
            code, payload = http_req(self.paths.control_port, "POST", "/nope")
            self.assertEqual(code, 404)
        finally:
            self.stop_daemon(d, t, result)
        self.assertIsNone(lane_mod.control_status(self.paths, timeout=0.3))

    def test_log_wall_triggers_rotation(self):
        d, t, result, status = self.start_daemon()
        try:
            self.paths.opencode_log.parent.mkdir(parents=True, exist_ok=True)
            self.paths.opencode_log.write_text("hello\n", encoding="utf-8")
            with open(self.paths.opencode_log, "a", encoding="utf-8") as fh:
                fh.write("AI_APICallError: Free usage limit reached\n")
            self.assertTrue(self.wait_for(lambda: d.state["hops"] == 1))
            self.assertEqual(d.state["current"], "2a09:bac5:47ef:0002::1")
            self.assertEqual(d.state["offset"], self.paths.opencode_log.stat().st_size)
            self.assertTrue(self.wait_for(lambda: len(self.resumer.calls) == 1))
            self.assertEqual(self.resumer.calls, ["proxy"])
            self.assertEqual(d.state["blacklist"], ["2a09:bac5:47ee:0001"])
            self.assertTrue(any("wall detected" in m for m in self.logs))
        finally:
            self.stop_daemon(d, t, result)

    def test_log_wall_in_cooldown_does_not_rotate(self):
        self.paths.state_file.parent.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        self.paths.state_file.write_text(json.dumps({
            "last_hop": now - 5, "last_ok_hop": now - 5, "offset": 0,
            "hops": 0, "blacklist": [], "burnt_until": {}, "failed_hops": 0,
            "backoff_until": 0, "hop_counted": 0, "current": "2a09:bac5:47ee:0001::1",
        }))
        d, t, result, status = self.start_daemon()
        try:
            self.paths.opencode_log.parent.mkdir(parents=True, exist_ok=True)
            self.paths.opencode_log.write_text("Free usage limit reached\n", encoding="utf-8")
            time.sleep(0.2)
            self.assertEqual(d.state["hops"], 0)
            self.assertTrue(any("in cooldown" in m for m in self.logs))
        finally:
            self.stop_daemon(d, t, result)

    def test_startup_ignores_old_log_and_rescues_stuck_chats(self):
        # old log content must not be replayed
        self.paths.opencode_log.parent.mkdir(parents=True, exist_ok=True)
        self.paths.opencode_log.write_text("Free usage limit from long ago\n", encoding="utf-8")
        d, t, result, status = self.start_daemon()
        try:
            time.sleep(0.2)
            self.assertEqual(d.state["hops"], 0)
        finally:
            self.stop_daemon(d, t, result)

    def test_startup_stuck_chat_rotates(self):
        con, db = self.make_open_db()
        now_ms = int(time.time() * 1000)
        con.execute("INSERT INTO session_message VALUES (?,?,?,?,?)",
                    ("ses_stuck", 1, "idle", now_ms, '{"error":"provider.free-limit"}'))
        con.commit()
        con.close()
        d, t, result, status = self.start_daemon()
        try:
            self.assertTrue(self.wait_for(lambda: d.state["hops"] == 1))
            self.assertTrue(self.wait_for(lambda: len(self.resumer.calls) == 1))
            self.assertEqual(self.resumer.calls, ["proxy"])
        finally:
            self.stop_daemon(d, t, result)

    def test_rotation_failure_is_reported(self):
        self.net["usque_fail_after"] = 1
        self.net["register_ok"] = False
        d, t, result, status = self.start_daemon()
        try:
            code, _ = http_req(self.paths.control_port, "POST", "/hop")
            self.assertEqual(code, 202)
            self.assertTrue(self.wait_for(lambda: not d.is_rotating() and d.state["failed_hops"] >= 0
                                          and any("rotation failed" in m for m in self.logs)))
            self.assertEqual(d.state["hops"], 0)
            self.assertEqual(self.resumer.calls, [])
            self.assertEqual(d.state["blacklist"], [])
        finally:
            self.stop_daemon(d, t, result)

    def test_hop_retries_when_cloudflare_returns_burnt_address(self):
        self.net["next"] = ["2a09:bac5:47ee:0001::1", "2a09:bac5:47ef:0002::1"]
        d, t, result, status = self.start_daemon()
        try:
            code, _ = http_req(self.paths.control_port, "POST", "/hop")
            self.assertEqual(code, 202)
            self.assertTrue(self.wait_for(lambda: d.state["hops"] == 1))
            self.assertEqual(d.state["current"], "2a09:bac5:47ef:0002::1")
            self.assertTrue(any("used-up /64" in m for m in self.logs))
            self.assertEqual(self.net["register_calls"], 0)
        finally:
            self.stop_daemon(d, t, result)

    def test_shutdown_never_rotates(self):
        d, t, result, status = self.start_daemon()
        d.stop_event.set()
        d._rot_event.set()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(result, [0])
        self.assertEqual(d.state["hops"], 0)
        self.assertEqual(d.state["blacklist"], [])
        self.assertFalse(any("rotating WARP" in m for m in self.logs))
        self.assertEqual(self.net["usque_starts"], 1)

    def test_single_instance_control_port(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", self.paths.control_port))
        blocker.listen(1)
        try:
            d = self.make_daemon()
            self.assertEqual(d.run(), 1)
            self.assertTrue(any("control port" in m and "busy" in m for m in self.logs))
        finally:
            blocker.close()


class LaneTest(TempCase):
    def test_ensure_daemon_existing_and_spawned(self):
        p = self.paths
        status = {"service": "code-unlimited", "ready": True}
        self.assertEqual(lane_mod.ensure_daemon(p, status_fn=lambda: status), status)
        seq = [None, None, status]
        calls = []
        result = lane_mod.ensure_daemon(
            p, wait=1.0,
            status_fn=lambda: seq.pop(0) if seq else status,
            spawn_fn=lambda: calls.append(1) or True,
        )
        self.assertEqual(result, status)
        self.assertEqual(calls, [1])
        result = lane_mod.ensure_daemon(p, wait=0.05, status_fn=lambda: None,
                                        spawn_fn=lambda: False)
        self.assertIsNone(result)

    def test_wait_ready(self):
        p = make_paths(self.home, listen_port=free_port())
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", p.listen_port))
        listener.listen(1)
        try:
            status = {"service": "code-unlimited", "ready": True}
            self.assertEqual(lane_mod.wait_ready(p, status, timeout=0.2,
                                                 status_fn=lambda: status), status)
            self.assertIsNone(lane_mod.wait_ready(p, {"ready": False}, timeout=0.05,
                                                  status_fn=lambda: {"ready": False}))
            self.assertIsNone(lane_mod.wait_ready(p, {"ready": False}, timeout=0.2,
                                                  status_fn=lambda: None))
        finally:
            listener.close()

    def test_lane_fail_closed_without_daemon(self):
        import io
        p = self.paths
        err = io.StringIO()
        with mock.patch.object(lane_mod, "ensure_daemon", return_value=None), \
                mock.patch("sys.stderr", err):
            code = lane_mod.lane_main(["--version"], paths=p)
        self.assertEqual(code, 1)
        self.assertIn("did not start", err.getvalue())

    def test_lane_missing_opencode(self):
        import io
        p = self.paths
        err = io.StringIO()
        status = {"service": "code-unlimited", "ready": True}
        with mock.patch.object(lane_mod, "ensure_daemon", return_value=status), \
                mock.patch.object(lane_mod, "wait_ready", return_value=status), \
                mock.patch("sys.stderr", err):
            code = lane_mod.lane_main(["--version"], paths=p, env={"PATH": ""})
        self.assertEqual(code, 127)
        self.assertIn("not found", err.getvalue())

    def test_lane_execs_with_proxy_env(self):
        p = self.paths
        real = p.vendor_opencode_bin
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_bytes(b"fake")
        if os.name != "nt":
            os.chmod(real, 0o755)
        status = {"service": "code-unlimited", "ready": True}
        seen = {}
        if os.name == "nt":
            def fake_run(cmd, env=None, **kwargs):
                seen["cmd"] = cmd
                seen["env"] = env
                return type("P", (), {"returncode": 7})()
            target = "subprocess.run"
        else:
            def fake_exec(file, args, env):
                seen["file"] = file
                seen["args"] = args
                seen["env"] = env
                raise SystemExit(0)
            target = "os.execvpe"
        with mock.patch.object(lane_mod, "ensure_daemon", return_value=status), \
                mock.patch.object(lane_mod, "wait_ready", return_value=status), \
                mock.patch(target, side_effect=fake_run if os.name == "nt" else fake_exec):
            if os.name == "nt":
                code = lane_mod.lane_main(["--version"], paths=p, env={"PATH": ""})
                self.assertEqual(code, 7)
                self.assertEqual(seen["cmd"][0], str(real))
            else:
                with self.assertRaises(SystemExit):
                    lane_mod.lane_main(["--version"], paths=p, env={"PATH": ""})
                self.assertEqual(seen["file"], str(real))
                self.assertEqual(seen["args"][0], str(real))
        self.assertEqual(seen["env"]["HTTPS_PROXY"], p.proxy_url)
        self.assertNotIn("ALL_PROXY", seen["env"])


if __name__ == "__main__":
    unittest.main()
