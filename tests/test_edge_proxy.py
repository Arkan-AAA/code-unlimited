import socket
import threading
import time
import unittest
from unittest import mock

from helpers import TempCase, free_port

from code_unlimited import edge_proxy as ep


class EdgeUnitTest(unittest.TestCase):
    def test_needs_v6(self):
        self.assertTrue(ep.needs_v6("opencode.ai"))
        self.assertTrue(ep.needs_v6("api.opencode.ai"))
        self.assertTrue(ep.needs_v6("OPENCODE.AI."))
        self.assertFalse(ep.needs_v6("notopencode.ai"))
        self.assertFalse(ep.needs_v6("opencode.ai.evil.com"))
        self.assertFalse(ep.needs_v6("example.com"))
        self.assertFalse(ep.needs_v6(""))

    def test_split_hostport(self):
        self.assertEqual(ep.split_hostport("opencode.ai:443"), ("opencode.ai", "443"))
        self.assertEqual(ep.split_hostport("opencode.ai"), ("opencode.ai", "443"))
        self.assertEqual(ep.split_hostport("[2606:4700::1]:8443"), ("2606:4700::1", "8443"))
        self.assertEqual(ep.split_hostport("[2606:4700::1]"), ("2606:4700::1", "443"))

    def test_resolve_v6_fallback_and_cache(self):
        calls = []

        def resolver(host):
            calls.append(host)
            return []

        cache = {}
        lock = threading.Lock()
        addrs = ep.resolve_v6("opencode.ai", cache=cache, lock=lock, resolver=resolver)
        self.assertEqual(addrs, ep.FALLBACK_AAAA["opencode.ai"])
        ep.resolve_v6("opencode.ai", cache=cache, lock=lock, resolver=resolver)
        self.assertEqual(len(calls), 1)

        cache2 = {}
        res2 = ep.resolve_v6("example.com", cache=cache2, lock=lock, resolver=lambda h: ["2001:db8::1"])
        self.assertEqual(res2, ["2001:db8::1"])
        self.assertEqual(ep.resolve_v6("example.com", cache=cache2, lock=lock, resolver=lambda h: []),
                         ["2001:db8::1"])


class EdgeIntegrationTest(TempCase):
    def _start_fake_upstream(self):
        lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        lsock.bind(("127.0.0.1", 0))
        lsock.listen(4)
        port = lsock.getsockname()[1]
        received = []
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    lsock.settimeout(0.2)
                    conn, _ = lsock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    data = b""
                    conn.settimeout(2)
                    while b"\r\n\r\n" not in data:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    received.append(data)
                    conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    time.sleep(0.05)
                except OSError:
                    pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()

        def shutdown():
            stop.set()
            try:
                lsock.close()
            except OSError:
                pass

        return port, received, shutdown

    def _send(self, port, request):
        with socket.create_connection(("127.0.0.1", port), timeout=3) as c:
            c.settimeout(3)
            c.sendall(request)
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            except socket.timeout:
                pass
            return data

    def test_connect_rewrite_and_passthrough(self):
        upstream_port, received, shutdown = self._start_fake_upstream()
        try:
            resolver_calls = []
            listen = free_port()
            srv = ep.EdgeProxyServer(
                ("127.0.0.1", listen), ("127.0.0.1", upstream_port),
                log_path=self.paths.edge_log,
                resolver=lambda host: (resolver_calls.append(host) or ["2606:4700::6812:a42"]),
            )
            srv.start()
            self.assertTrue(srv.alive)
            try:
                resp = self._send(listen, (
                    b"CONNECT opencode.ai:443 HTTP/1.1\r\n"
                    b"Host: opencode.ai:443\r\n"
                    b"Proxy-Connection: keep-alive\r\n\r\n"))
                self.assertIn(b"200", resp)
                deadline = time.time() + 3
                while not received and time.time() < deadline:
                    time.sleep(0.01)
                self.assertTrue(received)
                head = received[0]
                self.assertTrue(head.startswith(b"CONNECT [2606:4700::6812:a42]:443 HTTP/1.1\r\n"), head)
                self.assertIn(b"Host: [2606:4700::6812:a42]:443", head)
                self.assertEqual(resolver_calls, ["opencode.ai"])

                resp2 = self._send(listen, (
                    b"CONNECT example.org:443 HTTP/1.1\r\n"
                    b"Host: example.org:443\r\n\r\n"))
                self.assertIn(b"200", resp2)
                deadline = time.time() + 3
                while len(received) < 2 and time.time() < deadline:
                    time.sleep(0.01)
                self.assertEqual(len(received), 2)
                self.assertTrue(received[1].startswith(b"CONNECT example.org:443 HTTP/1.1\r\n"))
                self.assertEqual(resolver_calls, ["opencode.ai"])
            finally:
                srv.stop()
            self.assertFalse(srv.alive)
        finally:
            shutdown()

    def test_502_when_no_aaaa(self):
        upstream_port, received, shutdown = self._start_fake_upstream()
        try:
            listen = free_port()
            with mock.patch.dict(ep.FALLBACK_AAAA, clear=True):
                srv = ep.EdgeProxyServer(("127.0.0.1", listen), ("127.0.0.1", upstream_port),
                                         log_path=self.paths.edge_log, resolver=lambda h: [])
                srv.start()
                try:
                    resp = self._send(listen, b"CONNECT opencode.ai:443 HTTP/1.1\r\nHost: opencode.ai:443\r\n\r\n")
                    self.assertIn(b"502", resp)
                    time.sleep(0.05)
                    self.assertEqual(received, [])
                finally:
                    srv.stop()
        finally:
            shutdown()

    def test_bind_conflict_raises(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        try:
            srv = ep.EdgeProxyServer(("127.0.0.1", port), ("127.0.0.1", free_port()))
            with self.assertRaises(OSError):
                srv.start()
            self.assertFalse(srv.alive)
        finally:
            blocker.close()


if __name__ == "__main__":
    unittest.main()
