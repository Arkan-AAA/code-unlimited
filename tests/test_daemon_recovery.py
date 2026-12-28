"""Regression tests for tunnel self-healing in the code-unlimited daemon."""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from code_unlimited import daemon as daemon_mod
from code_unlimited.daemon import Daemon
from code_unlimited.paths import Paths

KEY_LINE = (
    "2026/12/24 15:44:04 +05 Failed to connect tunnel: failed to dial connect-ip: "
    "CRYPTO_ERROR 0x12a (local): x509: no valid chains built: remote endpoint has "
    "a different public key than what we trust in config.json\n"
)
CERT_LINE = (
    "2026/12/24 13:54:31 +05 Failed to connect tunnel: failed to dial connect-ip: "
    "CRYPTO_ERROR 0x174 (remote): tls: certificate required\n"
)
NET_LINE = (
    "2026/12/24 18:38:48 +05 Failed to connect tunnel: failed to dial connect-ip: "
    "INTERNAL_ERROR (local): write udp [::]:45350->162.159.198.2:443: "
    "sendmsg: network is unreachable\n"
)
NEW_IP = "2a09:bac5:47ec:2432::39b:b0"
NEW_IP2 = "2a09:bac5:47ec:9999::39b:b9"


class FakeUsque:
    def __init__(self, running=True):
        self.running = running
        self.starts = 0
        self.stops = 0
        self.transport = ""
        self.sni = ""

    def set_transport(self, transport="", sni=""):
        self.transport = transport
        self.sni = sni

    def alive(self):
        return self.running

    def start(self):
        self.starts += 1
        self.running = True

    def stop(self):
        self.stops += 1
        self.running = False


class FakeResumer:
    def __init__(self):
        self.calls = []
        self.fallbacks = []

    def resume(self, mode="proxy", *, allow_fallback=True):
        self.calls.append(mode)
        self.fallbacks.append(allow_fallback)


class StatusEdge:
    alive = True


class DaemonRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.paths = Paths(
            home=self.root,
            data=self.root / "data",
            config=self.root / "config",
            bin_dir=self.root / "bin",
            opencode_data=self.root / "opencode",
            opencode_config_dir=self.root / ".config" / "opencode",
            opencode_state_dir=self.root / ".local" / "state" / "opencode",
            listen_port=41000,
            usque_port=41001,
            control_port=41009,
        )
        self.logs = []
        self.registers = []
        self.register_result = True
        self.usque_state = FakeUsque(True)
        self.probe_values = []
        self.resumer = FakeResumer()
        self.paths.usque_config.parent.mkdir(parents=True, exist_ok=True)
        self.paths.usque_config.write_text("{}", encoding="utf-8")
        for target in ("wait_port_open", "wait_port_closed"):
            patcher = patch.object(daemon_mod, target, return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.daemon = self.make_daemon()

    def fake_register(self, bin_path, config_path, log=None):
        self.registers.append((str(bin_path), str(config_path)))
        return self.register_result

    def probe(self):
        return self.probe_values.pop(0) if self.probe_values else ""

    def make_daemon(self, **kwargs):
        params = dict(
            logger=self.logs.append,
            resumer=self.resumer,
            usque_factory=lambda p: self.usque_state,
            register_fn=self.fake_register,
            v6_probe=self.probe,
            tick_interval=0.01,
            scan_interval=9999,
            startup_trace_timeout=0.05,
            hop_trace_timeout=0.05,
            hop_trace_interval=0.005,
            usque_start_timeout=0.05,
            post_hop_delay=0.0,
        )
        params.update(kwargs)
        daemon = Daemon(self.paths, **params)
        daemon.usque = self.usque_state
        daemon.edge = StatusEdge()
        return daemon

    def append_usque_log(self, text):
        self.paths.guard_dir.mkdir(parents=True, exist_ok=True)
        with open(self.paths.usque_log, "a", encoding="utf-8") as fh:
            fh.write(text)

    def test_classify_usque_error(self):
        self.assertEqual(
            daemon_mod.classify_usque_error(KEY_LINE),
            daemon_mod.PINNED_KEY_ERROR,
        )
        self.assertEqual(
            daemon_mod.classify_usque_error(CERT_LINE),
            daemon_mod.PINNED_KEY_ERROR,
        )
        self.assertEqual(
            daemon_mod.classify_usque_error(NET_LINE),
            daemon_mod.NETWORK_ERROR,
        )
        self.assertEqual(
            daemon_mod.classify_usque_error("HTTP proxy listening on 127.0.0.1:40001\n"),
            "",
        )

    def test_drain_only_reports_new_log_errors(self):
        self.append_usque_log(KEY_LINE)
        daemon = self.make_daemon()
        daemon._init_usque_log_offset()
        self.assertEqual(daemon._drain_usque_errors(), "")
        self.append_usque_log("HTTP proxy listening on 127.0.0.1:40001\n")
        self.assertEqual(daemon._drain_usque_errors(), "")
        self.append_usque_log(KEY_LINE)
        self.assertEqual(daemon._drain_usque_errors(), daemon_mod.PINNED_KEY_ERROR)
        self.assertEqual(daemon.last_tunnel_error, daemon_mod.PINNED_KEY_ERROR)
        self.assertEqual(daemon._drain_usque_errors(), "")

    def test_status_exposes_egress_and_tunnel_error(self):
        daemon = self.make_daemon()
        daemon.egress_ok = True
        daemon.last_tunnel_error = daemon_mod.PINNED_KEY_ERROR
        status = daemon.status()
        self.assertTrue(status["egress_ok"])
        self.assertEqual(status["last_tunnel_error"], daemon_mod.PINNED_KEY_ERROR)
        self.assertTrue(status["ready"])

    def test_tick_schedules_repair_after_repeated_probe_failures(self):
        daemon = self.make_daemon()
        daemon.egress_ok = False
        daemon._next_egress_retry = 0.0
        daemon._next_repair = 0.0
        self.append_usque_log(KEY_LINE)
        daemon._tick()
        self.assertFalse(daemon._rot_event.is_set())
        self.assertEqual(daemon._egress_failures, 1)
        self.assertEqual(daemon.last_tunnel_error, daemon_mod.PINNED_KEY_ERROR)
        daemon._next_egress_retry = 0.0
        daemon._tick()
        self.assertTrue(daemon._rot_event.is_set())
        self.assertEqual(daemon._rot_reason, "repair")

    def test_repair_reregisters_on_pinned_key_error_and_restores_egress(self):
        daemon = self.make_daemon()
        daemon.egress_ok = False
        daemon.last_tunnel_error = daemon_mod.PINNED_KEY_ERROR
        daemon._repair_resume = True
        self.probe_values = [NEW_IP]
        self.assertTrue(daemon.repair())
        self.assertEqual(len(self.registers), 1)
        self.assertTrue(daemon.egress_ok)
        self.assertEqual(daemon.last_tunnel_error, "")
        self.assertEqual(daemon.state_snapshot()["current"], NEW_IP)
        self.assertEqual(self.resumer.calls, ["proxy"])
        self.assertTrue(any("fresh WARP identity" in line for line in self.logs))

    def test_repair_reconnects_without_register_when_not_key_error(self):
        daemon = self.make_daemon()
        daemon.egress_ok = False
        daemon.last_tunnel_error = daemon_mod.NETWORK_ERROR
        self.probe_values = [NEW_IP]
        self.assertTrue(daemon.repair())
        self.assertEqual(self.registers, [])
        self.assertGreaterEqual(self.usque_state.stops, 1)
        self.assertGreaterEqual(self.usque_state.starts, 1)
        self.assertTrue(daemon.egress_ok)
        self.assertEqual(self.resumer.calls, [])

    def test_repair_failure_keeps_egress_down_and_schedules_retry(self):
        daemon = self.make_daemon()
        daemon.egress_ok = False
        daemon.last_tunnel_error = daemon_mod.PINNED_KEY_ERROR
        before = time.monotonic()
        self.assertFalse(daemon.repair())
        self.assertFalse(daemon.egress_ok)
        self.assertGreater(daemon._next_egress_retry, before)

    def test_hop_reregisters_once_on_pinned_key_error(self):
        daemon = self.make_daemon()
        self.append_usque_log(KEY_LINE)

        def probe():
            return NEW_IP if self.registers else ""

        daemon._v6_probe = probe
        value = daemon._hop_once()
        self.assertEqual(value, NEW_IP)
        self.assertEqual(len(self.registers), 1)
        self.assertTrue(any("fresh WARP identity" in line for line in self.logs))

    def test_rotate_breaks_early_when_key_mismatch_persists(self):
        def register(bin_path, config_path, log=None):
            self.registers.append((str(bin_path), str(config_path)))
            self.append_usque_log(KEY_LINE)
            return True

        daemon = self.make_daemon(register_fn=register)
        self.append_usque_log(KEY_LINE)
        daemon.rotate("limit")
        self.assertEqual(len(self.registers), 1)
        self.assertFalse(any(line.startswith("try 2:") for line in self.logs))
        self.assertTrue(any("endpoint key mismatch persists" in line for line in self.logs))
        self.assertFalse(daemon.egress_ok)
        self.assertTrue(daemon._repair_resume)
        self.assertGreater(daemon._next_egress_retry, 0.0)
        self.assertGreaterEqual(daemon._egress_failures, daemon_mod.EGRESS_REPAIR_AFTER - 1)

    def test_rotate_success_clears_tunnel_error_and_resets_repair_state(self):
        daemon = self.make_daemon()
        daemon.egress_ok = False
        daemon.last_tunnel_error = daemon_mod.PINNED_KEY_ERROR
        daemon._egress_failures = 3
        daemon._repair_backoff = 120.0
        self.probe_values = [NEW_IP, NEW_IP2]
        daemon.rotate("limit")
        self.assertTrue(daemon.egress_ok)
        self.assertEqual(daemon.last_tunnel_error, "")
        self.assertEqual(daemon._egress_failures, 0)
        self.assertEqual(daemon._repair_backoff, daemon_mod.REPAIR_BACKOFF_MIN)
        self.assertEqual(daemon.state_snapshot()["current"], NEW_IP2)
        self.assertEqual(daemon.state_snapshot()["hops"], 1)
        self.assertEqual(self.resumer.calls, ["proxy"])

    def test_repair_switches_to_http2_on_network_timeout(self):
        daemon = self.make_daemon()
        daemon.last_tunnel_error = daemon_mod.NETWORK_ERROR
        self.probe_values = [NEW_IP]
        self.assertTrue(daemon.repair())
        self.assertEqual(self.usque_state.transport, "http2")
        self.assertEqual(self.usque_state.sni, "cloudflare.com")
        self.assertEqual(daemon.state_snapshot()["current"], NEW_IP)
        self.assertEqual(daemon.last_tunnel_error, "")
        self.assertEqual(daemon.status()["usque_transport"], "http2")
        self.assertTrue(any("HTTP/2" in line for line in self.logs))

    def test_repair_uses_persisted_http2_after_restart(self):
        st = daemon_mod.state.default_state()
        st["usque_transport"] = "http2"
        daemon_mod.state.save_state(self.paths.state_file, st)
        daemon = self.make_daemon()
        daemon._start_usque()
        self.assertEqual(self.usque_state.transport, "http2")
        self.assertEqual(self.usque_state.sni, "cloudflare.com")
        self.assertEqual(daemon.status()["usque_transport"], "http2")

    def test_repair_does_not_switch_on_pinned_key_error(self):
        daemon = self.make_daemon()
        daemon.last_tunnel_error = daemon_mod.PINNED_KEY_ERROR
        self.probe_values = [NEW_IP]
        self.assertTrue(daemon.repair())
        self.assertEqual(self.usque_state.transport, "")
        self.assertEqual(daemon.status()["usque_transport"], "quic")

    def test_health_marks_egress_down_when_usque_is_dead(self):
        self.paths.usque_config.parent.mkdir(parents=True, exist_ok=True)
        self.paths.usque_config.write_text("{}", encoding="utf-8")
        daemon = self.make_daemon()
        daemon.egress_ok = True
        self.usque_state.running = False
        daemon._health(time.monotonic())
        self.assertFalse(daemon.egress_ok)
        self.assertTrue(self.usque_state.running)
        self.assertGreaterEqual(self.usque_state.starts, 1)

    def test_defaults_favor_fast_recovery(self):
        import inspect

        params = inspect.signature(Daemon.__init__).parameters
        self.assertEqual(params["scan_interval"].default, 3.0)
        self.assertEqual(params["hop_trace_timeout"].default, 15.0)
        self.assertEqual(params["post_hop_delay"].default, 1.5)

    def test_quota_re_matches_free_limit_only(self):
        real = (
            'timestamp=2026-12-26T00:30:20.876Z level=ERROR run=abc '
            'message="Failed to drain Session" '
            'cause="AI.Error: Free usage limit reached. Free models work in OpenCode"'
        )
        self.assertTrue(daemon_mod.QUOTA_RE.search(real))
        self.assertTrue(daemon_mod.QUOTA_RE.search("QuotaExceeded"))
        self.assertFalse(daemon_mod.QUOTA_RE.search('level=WARN message="Rate limit: 10 req/s"'))
        self.assertFalse(daemon_mod.QUOTA_RE.search("upstream returned status=429 for GET /models"))
        self.assertFalse(daemon_mod.QUOTA_RE.search("too many requests"))

    def test_hop_once_switches_to_http2_on_network_timeout(self):
        daemon = self.make_daemon()
        self.append_usque_log(NET_LINE)

        def probe():
            return NEW_IP if self.usque_state.transport == "http2" else ""

        daemon._v6_probe = probe
        self.assertEqual(daemon._hop_once(), NEW_IP)
        self.assertEqual(self.usque_state.transport, "http2")
        self.assertEqual(self.usque_state.sni, "cloudflare.com")
        self.assertFalse(daemon._enable_http2_fallback("again"))

    def test_rotate_stops_early_on_network_error(self):
        daemon = self.make_daemon()
        self.append_usque_log(NET_LINE)
        daemon.rotate("limit")
        self.assertEqual(self.registers, [])
        self.assertFalse(any(line.startswith("try 2:") for line in self.logs))
        self.assertTrue(any("network is unreachable" in line for line in self.logs))
        self.assertFalse(daemon.egress_ok)
        self.assertTrue(daemon._repair_resume)
        self.assertEqual(daemon.last_tunnel_error, daemon_mod.NETWORK_ERROR)

    def test_rotate_without_recent_wall_disables_resume_fallback(self):
        daemon = self.make_daemon()
        self.probe_values = [NEW_IP, NEW_IP2]
        daemon.rotate("manual")
        self.assertEqual(self.resumer.fallbacks, [False])

    def test_rotate_after_recent_wall_allows_resume_fallback(self):
        daemon = self.make_daemon()
        daemon._last_wall_at = time.time()
        self.probe_values = [
            "2a09:bac5:47ec:aaaa::1",
            "2a09:bac5:47ec:bbbb::1",
        ]
        daemon.rotate("limit")
        self.assertEqual(self.resumer.fallbacks, [True])

    def test_status_reports_repair_stats(self):
        daemon = self.make_daemon()
        daemon.egress_ok = False
        daemon.last_tunnel_error = daemon_mod.PINNED_KEY_ERROR
        self.probe_values = [NEW_IP]
        self.assertTrue(daemon.repair())
        status = daemon.status()
        self.assertEqual(status["repairs"], 1)
        self.assertEqual(status["reregistrations"], 1)
        self.assertEqual(status["repair_failures"], 0)
        self.assertGreater(status["last_repair"], 0)

        failed = self.make_daemon()
        failed.egress_ok = False
        failed.last_tunnel_error = daemon_mod.PINNED_KEY_ERROR
        self.assertFalse(failed.repair())
        status = failed.status()
        self.assertEqual(status["repairs"], 0)
        self.assertEqual(status["repair_failures"], 1)
        self.assertGreater(status["last_repair"], 0)

    def test_startup_wait_falls_back_to_http2_and_restores_egress(self):
        daemon = self.make_daemon(startup_trace_timeout=0.05)
        daemon._init_usque_log_offset()
        self.append_usque_log(NET_LINE)

        def probe():
            return NEW_IP if self.usque_state.transport == "http2" else ""

        daemon._v6_probe = probe
        daemon._startup_egress_wait()
        self.assertTrue(daemon.egress_ok)
        self.assertEqual(daemon.last_tunnel_error, "")
        self.assertEqual(self.usque_state.transport, "http2")
        self.assertEqual(daemon.state_snapshot()["current"], NEW_IP)
        self.assertTrue(any("HTTP/2" in line for line in self.logs))

    def test_startup_wait_detects_pinned_key_mismatch(self):
        daemon = self.make_daemon(startup_trace_timeout=0.02)
        daemon._init_usque_log_offset()
        self.append_usque_log(KEY_LINE)
        daemon.egress_ok = True
        daemon._startup_egress_wait()
        self.assertFalse(daemon.egress_ok)
        self.assertEqual(daemon.last_tunnel_error, daemon_mod.PINNED_KEY_ERROR)
        self.assertGreaterEqual(
            daemon._egress_failures, daemon_mod.EGRESS_REPAIR_AFTER - 1
        )


if __name__ == "__main__":
    unittest.main()
