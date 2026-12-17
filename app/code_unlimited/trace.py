"""Public egress check: HTTPS through our local edge-proxy (ignores NO_PROXY)."""
from __future__ import annotations

import http.client
import threading
import time
import urllib.parse
from typing import Callable, Dict, Optional

from . import __version__

TRACE_HOST = "opencode.ai"
TRACE_PATH = "/cdn-cgi/trace"


def parse_trace(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in (text or "").splitlines():
        if "=" in line:
            key, _, val = line.partition("=")
            key = key.strip()
            if key:
                out[key] = val.strip()
    return out


def valid_ip(text: Optional[str]) -> str:
    info = parse_trace(text or "")
    ip = info.get("ip", "")
    if info.get("warp") == "on" and ":" in ip:
        return ip
    return ""


def fetch_trace(proxy_url: str, timeout: float = 10.0, host: str = TRACE_HOST,
                path: str = TRACE_PATH) -> Optional[str]:
    """GET /cdn-cgi/trace through an HTTP proxy tunnel; never uses env proxies/NO_PROXY."""
    parsed = urllib.parse.urlsplit(proxy_url)
    if parsed.scheme != "http" or not parsed.hostname:
        raise ValueError(f"unsupported proxy url: {proxy_url!r}")
    conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
    try:
        conn.set_tunnel(host, 443)
        conn.request("GET", path, headers={
            "Host": host,
            "User-Agent": f"code-unlimited/{__version__}",
            "Connection": "close",
        })
        resp = conn.getresponse()
        body = resp.read(256 * 1024)
        if resp.status != 200:
            return None
        return body.decode("utf-8", "replace")
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def current_v6(proxy_url: str, timeout: float = 10.0) -> str:
    text = fetch_trace(proxy_url, timeout=timeout)
    return valid_ip(text) if text else ""


def wait_for_v6(proxy_url: str, timeout: float = 30.0, interval: float = 2.0,
                probe: Optional[Callable[[], str]] = None,
                stop_event: Optional[threading.Event] = None,
                on_attempt: Optional[Callable[[int, str], None]] = None) -> str:
    probe = probe or (lambda: current_v6(proxy_url))
    deadline = time.monotonic() + timeout
    attempt = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            return ""
        attempt += 1
        value = probe() or ""
        if value:
            return value
        if on_attempt is not None:
            try:
                on_attempt(attempt, value)
            except Exception:
                pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return ""
        wait = min(interval, remaining)
        if stop_event is not None:
            if stop_event.wait(wait):
                return ""
        else:
            time.sleep(wait)
