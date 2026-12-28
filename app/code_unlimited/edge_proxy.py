"""edge-proxy — force OpenCode API traffic onto WARP's rotating IPv6 /64.

Listens on 127.0.0.1:40000 in front of usque (127.0.0.1:40001). For
opencode.ai and *.opencode.ai it rewrites the CONNECT target to a live
Cloudflare IPv6 edge (AAAA), so the tunnel uses WARP's rotating IPv6 /64
(each MASQUE connection gets a fresh /64) instead of the shared WARP IPv4
egress. TLS SNI and all bytes after the CONNECT header pass through untouched.
Other hosts are forwarded unchanged.
"""
from __future__ import annotations

import os
import random
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

FORCE_V6_DOMAINS = ("opencode.ai",)
FALLBACK_AAAA = {
    "opencode.ai": ["2606:4700::6812:a42", "2606:4700::6812:b42"],
}
MAX_HEADER = 64 * 1024
CACHE_TTL = 300
EDGE_TRACE_ENV = "CU_EDGE_TRACE"


def enable_nodelay(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


def should_log_connects() -> bool:
    return os.environ.get(EDGE_TRACE_ENV, "").strip().lower() in ("1", "true", "yes", "on")

_log_lock = threading.Lock()
_cache_lock = threading.Lock()
_cache: dict = {}


def log_line(log_path, msg: str) -> None:
    if not log_path:
        return
    try:
        p = Path(log_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with _log_lock:
            try:
                if p.exists() and p.stat().st_size > 512 * 1024:
                    os.replace(p, p.with_name(p.name + ".1"))
            except OSError:
                pass
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(time.strftime("%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def needs_v6(host: str) -> bool:
    h = (host or "").lower().rstrip(".")
    return any(h == d or h.endswith("." + d) for d in FORCE_V6_DOMAINS)


def split_hostport(target: str) -> Tuple[str, str]:
    if target.startswith("["):
        host, _, rest = target[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else "443"
        return host, port
    if target.count(":") == 1:
        host, port = target.rsplit(":", 1)
        return host, port
    return target, "443"


def _fallback_for(host: str) -> List[str]:
    h = (host or "").lower().rstrip(".")
    for domain in FORCE_V6_DOMAINS:
        if h == domain or h.endswith("." + domain):
            return list(FALLBACK_AAAA.get(domain, []))
    return []


def resolve_v6(host: str, cache: Optional[dict] = None, lock=None,
               resolver: Optional[Callable[[str], List[str]]] = None) -> List[str]:
    now = time.time()
    cache = _cache if cache is None else cache
    lock = _cache_lock if lock is None else lock
    with lock:
        hit = cache.get(host)
        if hit and hit[0] > now:
            return hit[1]
    addrs: List[str] = []
    try:
        if resolver is not None:
            addrs = [str(a).split("%")[0] for a in (resolver(host) or [])]
        else:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET6, socket.SOCK_STREAM)
            addrs = sorted({i[4][0].split("%")[0] for i in infos})
    except (OSError, ValueError):
        addrs = []
    if not addrs:
        addrs = _fallback_for(host)
    if addrs:
        with lock:
            cache[host] = (now + CACHE_TTL, addrs)
    return addrs


def send_502(client: socket.socket) -> None:
    try:
        client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
    except OSError:
        pass


def pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client: socket.socket, upstream: Tuple[str, int], log_path,
           resolve: Optional[Callable[[str], List[str]]] = None) -> None:
    upstream_sock = None
    try:
        client.settimeout(20)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = client.recv(65536)
            if not chunk:
                return
            buf += chunk
            if len(buf) > MAX_HEADER:
                send_502(client)
                return
        head, _, extra = buf.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        try:
            method, target, version = lines[0].decode("latin1").split(" ", 2)
        except ValueError:
            send_502(client)
            return

        if method == "CONNECT":
            host, port = split_hostport(target)
            if needs_v6(host):
                resolve_fn = resolve or resolve_v6
                addrs = resolve_fn(host)
                if not addrs:
                    log_line(log_path, f"ERROR no AAAA for {host} — refusing IPv4 fallback")
                    send_502(client)
                    return
                addr = random.choice(addrs)
                new_target = f"[{addr}]:{port}"
                out = [f"{method} {new_target} {version}".encode("latin1")]
                for ln in lines[1:]:
                    if ln.lower().startswith(b"host:"):
                        out.append(f"Host: {new_target}".encode("latin1"))
                    else:
                        out.append(ln)
                head = b"\r\n".join(out)
                if should_log_connects():
                    log_line(log_path, f"v6 {host}:{port} -> {new_target}")

        try:
            upstream_sock = socket.create_connection(upstream, timeout=15)
        except OSError as exc:
            log_line(log_path, f"ERROR upstream {upstream}: {exc}")
            send_502(client)
            return
        enable_nodelay(upstream_sock)
        client.settimeout(None)
        upstream_sock.settimeout(None)
        try:
            upstream_sock.sendall(head + b"\r\n\r\n" + extra)
        except OSError:
            return

        t = threading.Thread(target=pipe, args=(client, upstream_sock), daemon=True)
        t.start()
        pipe(upstream_sock, client)
        t.join(timeout=5)
    except OSError:
        pass
    finally:
        for s in (client, upstream_sock):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass


class EdgeProxyServer:
    def __init__(self, listen: Tuple[str, int], upstream: Tuple[str, int],
                 log_path=None, resolver: Optional[Callable[[str], List[str]]] = None):
        self.listen = (str(listen[0]), int(listen[1]))
        self.upstream = (str(upstream[0]), int(upstream[1]))
        self.log_path = log_path
        self._resolver = resolver
        self._cache: dict = {}
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    def _resolve(self, host: str) -> List[str]:
        return resolve_v6(host, cache=self._cache, lock=self._lock, resolver=self._resolver)

    def start(self) -> None:
        if self.alive:
            return
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(self.listen)
            srv.listen(128)
            srv.settimeout(0.5)
        except OSError:
            try:
                srv.close()
            except OSError:
                pass
            raise
        self._sock = srv
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, name="edge-proxy", daemon=True)
        self._thread.start()
        log_line(self.log_path, f"edge-proxy listening on {self.listen[0]}:{self.listen[1]} "
                                f"-> usque {self.upstream[0]}:{self.upstream[1]}")

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                client, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            enable_nodelay(client)
            threading.Thread(target=handle, args=(client, self.upstream, self.log_path, self._resolve),
                             daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    @property
    def alive(self) -> bool:
        return self._sock is not None and self._thread is not None and self._thread.is_alive()


def main(argv=None) -> int:
    import argparse
    from . import paths as paths_mod

    paths = paths_mod.Paths.from_env()
    ap = argparse.ArgumentParser(description="Code Unlimited edge-proxy")
    ap.add_argument("--listen", default=f"{paths.listen_addr[0]}:{paths.listen_addr[1]}")
    ap.add_argument("--upstream", default=f"{paths.usque_addr[0]}:{paths.usque_addr[1]}")
    ap.add_argument("--log", default=str(paths.edge_log))
    args = ap.parse_args(argv)
    lhost, lport = args.listen.rsplit(":", 1)
    uhost, uport = args.upstream.rsplit(":", 1)
    srv = EdgeProxyServer((lhost, int(lport)), (uhost, int(uport)), args.log)
    srv.start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
