"""Tests for edge-proxy latency/logging tweaks."""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from code_unlimited import edge_proxy


class EdgeProxyTests(unittest.TestCase):
    def test_should_log_connects_reads_env(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(edge_proxy.EDGE_TRACE_ENV, None)
            self.assertFalse(edge_proxy.should_log_connects())
            os.environ[edge_proxy.EDGE_TRACE_ENV] = "1"
            self.assertTrue(edge_proxy.should_log_connects())
            os.environ[edge_proxy.EDGE_TRACE_ENV] = "0"
            self.assertFalse(edge_proxy.should_log_connects())

    def test_enable_nodelay_sets_tcp_option(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            client.connect(listener.getsockname())
            accepted, _ = listener.accept()
            try:
                edge_proxy.enable_nodelay(client)
                edge_proxy.enable_nodelay(accepted)
                self.assertEqual(
                    client.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY), 1
                )
                self.assertEqual(
                    accepted.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY), 1
                )
            finally:
                accepted.close()
        finally:
            client.close()
            listener.close()

    def test_connect_logs_only_in_trace_mode(self):
        def run_connect(env_value):
            with tempfile.TemporaryDirectory() as tmp:
                log_path = Path(tmp) / "edge.log"
                a, b = socket.socketpair()
                try:
                    req = (
                        b"CONNECT opencode.ai:443 HTTP/1.1\r\n"
                        b"Host: opencode.ai:443\r\n\r\n"
                    )
                    a.sendall(req)
                    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    probe.bind(("127.0.0.1", 0))
                    dead_port = probe.getsockname()[1]
                    probe.close()
                    env = dict(os.environ)
                    env.pop(edge_proxy.EDGE_TRACE_ENV, None)
                    if env_value is not None:
                        env[edge_proxy.EDGE_TRACE_ENV] = env_value
                    with patch.dict(os.environ, env, clear=True):
                        edge_proxy.handle(
                            b, ("127.0.0.1", dead_port), log_path,
                            resolve=lambda host: ["2606:4700::6812:a42"],
                        )
                    a.settimeout(0.5)
                    response = a.recv(4096)
                finally:
                    a.close()
                    b.close()
                return log_path.read_text(encoding="utf-8"), response

        text, response = run_connect(None)
        self.assertIn(b"502", response)
        self.assertIn("ERROR upstream", text)
        self.assertNotIn("v6 opencode.ai:443", text)

        text, _ = run_connect("1")
        self.assertIn("v6 opencode.ai:443 -> [2606:4700::6812:a42]:443", text)


if __name__ == "__main__":
    unittest.main()
