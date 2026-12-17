from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import threading
import time
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple


FAKE_IP_PREFIXES = ("198.18.", "198.19.")
DOH_ENDPOINTS = (
    "https://223.5.5.5/resolve",
    "https://1.12.12.12/dns-query",
)


def is_fake_ip(ip: str) -> bool:
    return bool(ip) and ip.startswith(FAKE_IP_PREFIXES)


def is_fake_ip_dns_active(probe_host: str = "onlineweb.zhihuishu.com") -> bool:
    """Detect whether a VPN TUN adapter is returning 198.18.x.x/198.19.x.x Fake-IPs."""
    try:
        ip = socket.gethostbyname(probe_host)
        return is_fake_ip(ip)
    except OSError:
        return False


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


class DirectDnsResolver:
    """Resolves hostnames to real domestic IPs via AliDNS/DNSPod IP-DoH when Fake-IP is detected."""

    def __init__(self, force_doh: bool = False) -> None:
        self.force_doh = force_doh
        self._lock = threading.RLock()
        self._cache: Dict[str, Tuple[float, List[str]]] = {}
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def resolve(self, host: str) -> List[str]:
        clean = (host or "").strip().lower()
        if not clean or clean in ("localhost", "127.0.0.1", "::1") or _is_ip_literal(clean):
            return [clean]

        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(clean)
            if cached and cached[0] > now and cached[1]:
                return list(cached[1])

        ips: List[str] = []
        ttl = 180

        if not self.force_doh:
            try:
                infos = socket.getaddrinfo(clean, None, socket.AF_INET, socket.SOCK_STREAM)
                os_ips = []
                for info in infos:
                    ip = info[4][0]
                    if ip not in os_ips:
                        os_ips.append(ip)
                if os_ips and not any(is_fake_ip(ip) for ip in os_ips):
                    ips = os_ips
            except OSError:
                pass

        if not ips:
            ips, ttl = self._resolve_via_doh(clean)

        if not ips:
            ips = [clean]
            ttl = 15

        with self._lock:
            self._cache[clean] = (now + max(30, min(ttl, 600)), ips)
        return list(ips)

    def _resolve_via_doh(self, host: str) -> Tuple[List[str], int]:
        qname = urllib.parse.quote(host, safe="")
        for endpoint in DOH_ENDPOINTS:
            try:
                req = urllib.request.Request(
                    f"{endpoint}?name={qname}&type=A",
                    headers={"Accept": "application/dns-json"},
                )
                with self._opener.open(req, timeout=3.0) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                ips: List[str] = []
                min_ttl = 180
                for ans in data.get("Answer") or []:
                    if ans.get("type") == 1:
                        ip = str(ans.get("data", "")).strip()
                        if ip and not is_fake_ip(ip) and ip not in ips:
                            ips.append(ip)
                            try:
                                min_ttl = min(min_ttl, int(ans.get("TTL", 180)))
                            except (TypeError, ValueError):
                                pass
                if ips:
                    return ips, min_ttl
            except Exception:
                continue
        return [], 30


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


class DirectForwardProxy:
    """Local 127.0.0.1 HTTP/HTTPS forward proxy that bypasses VPN TUN Fake-IP DNS."""

    def __init__(self, force_doh: bool = True) -> None:
        self.resolver = DirectDnsResolver(force_doh=force_doh)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._port: int = 0
        self._error: Optional[BaseException] = None

    @property
    def port(self) -> int:
        return self._port

    @property
    def proxy_url(self) -> str:
        return f"http://127.0.0.1:{self._port}" if self._port else ""

    def start(self) -> str:
        if self._thread is not None and self._thread.is_alive() and self._port:
            return self.proxy_url
        self._ready.clear()
        self._error = None
        self._thread = threading.Thread(
            target=self._run_loop, name="direct-doh-proxy", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=5.0)
        if self._error is not None:
            raise RuntimeError(f"无法启动内置国内直连转发器：{self._error}") from self._error
        if not self._port:
            raise RuntimeError("内置国内直连转发器启动超时")
        return self.proxy_url

    def stop(self) -> None:
        loop = self._loop
        server = self._server
        thread = self._thread
        self._loop = None
        self._server = None
        self._thread = None
        self._port = 0
        if loop and not loop.is_closed():
            def _shutdown() -> None:
                async def _close_all() -> None:
                    if server is not None:
                        server.close()
                        try:
                            await server.wait_closed()
                        except Exception:
                            pass
                    current = asyncio.current_task(loop)
                    pending = [t for t in asyncio.all_tasks(loop) if t is not current and not t.done()]
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    loop.stop()

                asyncio.ensure_future(_close_all(), loop=loop)

            try:
                loop.call_soon_threadsafe(_shutdown)
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            server = loop.run_until_complete(
                asyncio.start_server(self._handle_client, "127.0.0.1", 0)
            )
            self._server = server
            self._port = int(server.sockets[0].getsockname()[1])
        except BaseException as exc:
            self._error = exc
            self._ready.set()
            loop.close()
            return
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                if self._server is not None:
                    self._server.close()
                    loop.run_until_complete(self._server.wait_closed())
            except Exception:
                pass
            loop.close()

    async def _connect_direct(
        self, host: str, port: int
    ) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        ips = await asyncio.to_thread(self.resolver.resolve, host)
        last_err: Optional[Exception] = None
        for ip in ips[:3]:
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(ip, port), timeout=5.0
                )
            except Exception as exc:
                last_err = exc
        raise last_err or OSError(f"Cannot connect to {host}:{port}")

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            first_line = await asyncio.wait_for(reader.readline(), timeout=15.0)
            if not first_line:
                writer.close()
                return
            parts = first_line.decode("latin-1", errors="ignore").strip().split()
            if len(parts) < 3:
                writer.close()
                return
            method, target, version = parts[0], parts[1], parts[2]

            header_lines: List[bytes] = []
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=15.0)
                if not line or line == b"\r\n":
                    break
                header_lines.append(line)

            if method.upper() == "CONNECT":
                host, _, port_s = target.rpartition(":")
                if not host:
                    host, port_s = target, "443"
                host = host.strip("[]")
                port = int(port_s or 443)
                rr, rw = await self._connect_direct(host, port)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await asyncio.gather(_pipe(reader, rw), _pipe(rr, writer))
                return

            # Plain HTTP proxy request forwarding
            parsed = urllib.parse.urlsplit(target)
            host = parsed.hostname or ""
            port = parsed.port or 80
            if not host:
                writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                await writer.drain()
                writer.close()
                return
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"

            rr, rw = await self._connect_direct(host, port)
            rw.write(f"{method} {path} {version}\r\n".encode("latin-1"))
            for hl in header_lines:
                if hl.lower().startswith(b"proxy-connection:"):
                    continue
                rw.write(hl)
            rw.write(b"\r\n")
            await rw.drain()
            await asyncio.gather(_pipe(reader, rw), _pipe(rr, writer))
        except Exception:
            try:
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                await writer.drain()
            except Exception:
                pass
            try:
                writer.close()
            except Exception:
                pass
