import unittest
from unittest import mock

from helpers import TempCase

from code_unlimited import trace


class TraceParseTest(unittest.TestCase):
    def test_parse_and_valid(self):
        body = "fl=123\nh=opencode.ai\nip=2a09:bac5:47ee:1::420:1a\nwarp=on\n"
        info = trace.parse_trace(body)
        self.assertEqual(info["warp"], "on")
        self.assertEqual(trace.valid_ip(body), "2a09:bac5:47ee:1::420:1a")
        self.assertEqual(trace.valid_ip("ip=2a09:bac5:47ee:1::1\nwarp=off\n"), "")
        self.assertEqual(trace.valid_ip("ip=1.2.3.4\nwarp=on\n"), "")
        self.assertEqual(trace.valid_ip(""), "")
        self.assertEqual(trace.valid_ip("warp=on\n"), "")
        self.assertEqual(trace.valid_ip(None), "")

    def test_parse_trace_handles_values_with_equals(self):
        info = trace.parse_trace("a=b=c\n\nkey = value \n")
        self.assertEqual(info["a"], "b=c")
        self.assertEqual(info["key"], "value")


class TraceFetchTest(unittest.TestCase):
    class FakeResp:
        def __init__(self, status, body):
            self.status = status
            self._body = body

        def read(self, n=-1):
            return self._body

    def test_fetch_trace_uses_explicit_tunnel(self):
        calls = {}

        class FakeConn:
            def __init__(self, host, port, timeout=None):
                calls["conn"] = (host, port, timeout)

            def set_tunnel(self, host, port):
                calls["tunnel"] = (host, port)

            def request(self, method, path, headers=None):
                calls["request"] = (method, path, dict(headers or {}))

            def getresponse(self):
                return TraceFetchTest.FakeResp(200, b"ip=2a09:bac5:47ee:1::1\nwarp=on\n")

            def close(self):
                calls["closed"] = True

        with mock.patch.object(trace.http.client, "HTTPSConnection", FakeConn):
            body = trace.fetch_trace("http://127.0.0.1:40000", timeout=5)
        self.assertIn("warp=on", body)
        self.assertEqual(calls["conn"][:2], ("127.0.0.1", 40000))
        self.assertEqual(calls["tunnel"], ("opencode.ai", 443))
        self.assertEqual(calls["request"][:2], ("GET", "/cdn-cgi/trace"))
        self.assertEqual(calls["request"][2]["Host"], "opencode.ai")
        self.assertTrue(calls["closed"])

    def test_fetch_trace_errors_return_none(self):
        class BadConn:
            def __init__(self, *a, **k):
                pass

            def set_tunnel(self, *a):
                pass

            def request(self, *a, **k):
                raise OSError("down")

            def close(self):
                pass

        with mock.patch.object(trace.http.client, "HTTPSConnection", BadConn):
            self.assertIsNone(trace.fetch_trace("http://127.0.0.1:1", timeout=1))
        with self.assertRaises(ValueError):
            trace.fetch_trace("socks5://127.0.0.1:1")

    def test_fetch_trace_non_200(self):
        class FakeConn:
            def __init__(self, *a, **k):
                pass

            def set_tunnel(self, *a):
                pass

            def request(self, *a, **k):
                pass

            def getresponse(self):
                return TraceFetchTest.FakeResp(502, b"bad")

            def close(self):
                pass

        with mock.patch.object(trace.http.client, "HTTPSConnection", FakeConn):
            self.assertIsNone(trace.fetch_trace("http://127.0.0.1:40000"))

    def test_current_v6_and_wait_for_v6(self):
        with mock.patch.object(trace, "fetch_trace", return_value="ip=2a09:bac5:1::1\nwarp=on\n"):
            self.assertEqual(trace.current_v6("http://127.0.0.1:40000"), "2a09:bac5:1::1")
        with mock.patch.object(trace, "fetch_trace", return_value="ip=1.2.3.4\nwarp=on\n"):
            self.assertEqual(trace.current_v6("http://127.0.0.1:40000"), "")

        seq = iter(["", "", "2a09:bac5:47ee:1::9"])
        attempts = []
        res = trace.wait_for_v6("http://x", timeout=2, interval=0.001,
                                probe=lambda: next(seq), on_attempt=lambda n, v: attempts.append(n))
        self.assertEqual(res, "2a09:bac5:47ee:1::9")
        self.assertEqual(attempts, [1, 2])

        res = trace.wait_for_v6("http://x", timeout=0.02, interval=0.005, probe=lambda: "")
        self.assertEqual(res, "")

        import threading
        ev = threading.Event()
        ev.set()
        res = trace.wait_for_v6("http://x", timeout=5, interval=0.01, probe=lambda: "a:b", stop_event=ev)
        self.assertEqual(res, "")


if __name__ == "__main__":
    unittest.main()
