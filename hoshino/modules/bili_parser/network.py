import asyncio
import ipaddress
import logging
import random
import socket
import struct
import time
from typing import Dict, Iterable, List, Optional, Tuple
import weakref

import httpcore
import httpx


logger = logging.getLogger(__name__)

# 仅在系统 DNS 解析失败后缓存兜底解析结果（秒）
_DNS_CACHE_TTL = 300.0
_DNS_CACHE: Dict[str, Tuple[List[str], float]] = {}
_DNS_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)

_UDP_DNS_SERVERS = ("223.5.5.5", "119.29.29.29", "114.114.114.114", "8.8.8.8")
_DOH_JSON_ENDPOINTS = (
    "https://223.5.5.5/resolve",
    "https://223.6.6.6/resolve",
    "https://1.1.1.1/dns-query",
)


def _is_ip_or_localhost(host: str) -> bool:
    if not host:
        return True
    cleaned = host.strip("[]")
    if cleaned.lower() in ("localhost", "localhost.localdomain"):
        return True
    try:
        ipaddress.ip_address(cleaned)
        return True
    except ValueError:
        return False


def _is_valid_ipv4(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.IPv4Address(ip_str.strip())
    except ValueError:
        return False
    return ip_obj.is_global and not ip_obj.is_multicast


def _get_cached_ips(host: str) -> Optional[List[str]]:
    entry = _DNS_CACHE.get(host.lower())
    if not entry:
        return None
    ips, expires_at = entry
    if time.monotonic() >= expires_at or not ips:
        _DNS_CACHE.pop(host.lower(), None)
        return None
    return list(ips)


def _set_cached_ips(host: str, ips: List[str], ttl: float = _DNS_CACHE_TTL) -> None:
    if ips:
        _DNS_CACHE[host.lower()] = (list(ips), time.monotonic() + ttl)


def _evict_cached_ips(host: str) -> None:
    _DNS_CACHE.pop(host.lower(), None)


def _dedupe_valid_ips(candidates: Iterable[str]) -> List[str]:
    result: List[str] = []
    seen = set()
    for item in candidates:
        ip_str = str(item or "").strip()
        if ip_str and ip_str not in seen and _is_valid_ipv4(ip_str):
            seen.add(ip_str)
            result.append(ip_str)
    return result


def _build_dns_query(host: str, tid: int) -> bytes:
    header = struct.pack("!HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    labels = [
        bytes([len(part.encode("ascii"))]) + part.encode("ascii")
        for part in host.rstrip(".").split(".")
        if part
    ]
    qname = b"".join(labels) + b"\x00"
    return header + qname + struct.pack("!HH", 1, 1)


def _skip_dns_name(data: bytes, offset: int) -> int:
    while offset < len(data):
        length = data[offset]
        if length == 0:
            return offset + 1
        if (length & 0xC0) == 0xC0:
            return offset + 2
        offset += 1 + length
    return offset


def _parse_dns_a_response(data: bytes, expected_tid: int) -> List[str]:
    if len(data) < 12:
        return []
    tid, _flags, qdcount, ancount, _ns, _ar = struct.unpack("!HHHHHH", data[:12])
    if tid != expected_tid or ancount == 0:
        return []
    offset = 12
    for _ in range(qdcount):
        offset = _skip_dns_name(data, offset)
        offset += 4
    ips: List[str] = []
    for _ in range(ancount):
        if offset >= len(data):
            break
        offset = _skip_dns_name(data, offset)
        if offset + 10 > len(data):
            break
        rtype, _rclass, _ttl, rdlength = struct.unpack("!HHIH", data[offset:offset + 10])
        offset += 10
        if rtype == 1 and rdlength == 4 and offset + 4 <= len(data):
            ips.append(socket.inet_ntoa(data[offset:offset + 4]))
        offset += rdlength
    return _dedupe_valid_ips(ips)


async def _query_udp_dns(host: str, server: str, timeout: float = 2.0) -> List[str]:
    tid = random.randint(0, 65535)
    packet = _build_dns_query(host, tid)
    loop = asyncio.get_running_loop()

    def _send_and_recv() -> bytes:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        try:
            sock.sendto(packet, (server, 53))
            data, _ = sock.recvfrom(2048)
            return data
        finally:
            sock.close()

    try:
        data = await asyncio.wait_for(
            loop.run_in_executor(None, _send_and_recv),
            timeout=timeout + 0.5,
        )
        return _parse_dns_a_response(data, tid)
    except Exception:
        return []


async def _query_httpdns_dnspod(host: str, timeout: float = 2.5) -> List[str]:
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.get("http://119.29.29.29/d", params={"dn": host})
            if resp.status_code == 200 and resp.text:
                return _dedupe_valid_ips(resp.text.strip().split(";"))
    except Exception:
        pass
    return []


async def _query_doh_json(host: str, endpoint: str, timeout: float = 2.5) -> List[str]:
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.get(
                endpoint,
                params={"name": host, "type": "A"},
                headers={"Accept": "application/dns-json"},
            )
            if resp.status_code != 200:
                return []
            payload = resp.json()
            answers = payload.get("Answer") or []
            ips = [
                str(ans.get("data") or "")
                for ans in answers
                if isinstance(ans, dict) and int(ans.get("type") or 0) == 1
            ]
            return _dedupe_valid_ips(ips)
    except Exception:
        pass
    return []


async def resolve_host_fallback(host: str, timeout: float = 3.0) -> List[str]:
    """当系统 DNS 解析失败时，并发使用公共 UDP DNS、HTTPDNS 与 DoH 直连 IP 解析域名。"""
    loop = asyncio.get_running_loop()
    loop_locks = _DNS_LOCKS.setdefault(loop, {})
    key = host.lower()
    lock = loop_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        loop_locks[key] = lock

    async with lock:
        cached = _get_cached_ips(host)
        if cached:
            return cached

        tasks = [
            asyncio.create_task(_query_httpdns_dnspod(host, timeout=timeout)),
            *[asyncio.create_task(_query_doh_json(host, ep, timeout=timeout)) for ep in _DOH_JSON_ENDPOINTS],
            *[asyncio.create_task(_query_udp_dns(host, srv, timeout=min(timeout, 2.0))) for srv in _UDP_DNS_SERVERS],
        ]
        try:
            for fut in asyncio.as_completed(tasks):
                try:
                    ips = await fut
                except Exception:
                    ips = []
                if ips:
                    _set_cached_ips(host, ips)
                    return ips
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return []


def _is_dns_failure(exc: BaseException) -> bool:
    current: Optional[BaseException] = exc
    visited = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if isinstance(current, socket.gaierror):
            return True
        msg = str(current).lower()
        if any(
            marker in msg
            for marker in (
                "name resolution",
                "getaddrinfo",
                "name or service not known",
                "nodename nor servname",
                "errno -3",
                "errno -2",
            )
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


class FallbackDNSNetworkBackend(httpcore.AsyncNetworkBackend):
    """在系统 DNS 异常（如 Errno -3）时自动通过 DoH/HTTPDNS/公共 DNS 解析后直连的后端。"""

    def __init__(self, inner: Optional[httpcore.AsyncNetworkBackend] = None) -> None:
        self._inner = inner or httpcore.AutoBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options: Optional[Iterable[Tuple[int, int, int]]] = None,
    ) -> httpcore.AsyncNetworkStream:
        if _is_ip_or_localhost(host):
            return await self._inner.connect_tcp(
                host,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

        # 若系统 DNS 近期对该域名失效并已有可用兜底 IP，优先复用缓存 IP 避免重复卡顿
        cached_ips = _get_cached_ips(host)
        if cached_ips:
            for idx, ip in enumerate(cached_ips[:3]):
                try:
                    stream = await self._inner.connect_tcp(
                        ip,
                        port,
                        timeout=timeout,
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                    if idx > 0:
                        reordered = [ip] + [x for x in cached_ips if x != ip]
                        _set_cached_ips(host, reordered)
                    return stream
                except (httpcore.ConnectError, httpcore.ConnectTimeout):
                    continue
            _evict_cached_ips(host)

        # 优先尝试系统默认连接
        try:
            return await self._inner.connect_tcp(
                host,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )
        except (httpcore.ConnectError, httpcore.ConnectTimeout) as primary_exc:
            if not (isinstance(primary_exc, httpcore.ConnectTimeout) or _is_dns_failure(primary_exc)):
                raise

            logger.warning("系统 DNS/连接解析 %s 失败 (%s)，尝试使用 DoH/公共 DNS 兜底解析", host, primary_exc)
            ips = await resolve_host_fallback(host)
            if not ips:
                raise

            last_exc: BaseException = primary_exc
            for ip in ips[:3]:
                try:
                    stream = await self._inner.connect_tcp(
                        ip,
                        port,
                        timeout=timeout,
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                    reordered = [ip] + [x for x in ips if x != ip]
                    _set_cached_ips(host, reordered)
                    return stream
                except (httpcore.ConnectError, httpcore.ConnectTimeout) as conn_exc:
                    last_exc = conn_exc
                    continue
            raise last_exc from primary_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: Optional[float] = None,
        socket_options: Optional[Iterable[Tuple[int, int, int]]] = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._inner.connect_unix_socket(
            path,
            timeout=timeout,
            socket_options=socket_options,
        )

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _ProxyWithDirectFallbackTransport(httpx.AsyncBaseTransport):
    """当环境变量中的代理不可达或代理域名无法解析时，自动回退到带 DNS 兜底的直连传输层。"""

    def __init__(
        self,
        proxy_transport: httpx.AsyncBaseTransport,
        direct_transport: httpx.AsyncBaseTransport,
    ) -> None:
        self._proxy_transport = proxy_transport
        self._direct_transport = direct_transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self._proxy_transport.handle_async_request(request)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as exc:
            logger.warning("代理连接 %s 失败 (%s)，回退直连重试", request.url.host, exc)
            return await self._direct_transport.handle_async_request(request)

    async def aclose(self) -> None:
        await self._proxy_transport.aclose()

    async def __aenter__(self) -> "_ProxyWithDirectFallbackTransport":
        await self._proxy_transport.__aenter__()
        return self

    async def __aexit__(self, exc_type=None, exc_value=None, traceback=None) -> None:
        await self._proxy_transport.__aexit__(exc_type, exc_value, traceback)


def _install_dns_backend(transport: httpx.AsyncBaseTransport, retries: int = 2) -> None:
    pool = getattr(transport, "_pool", None)
    if pool is None:
        return
    backend = getattr(pool, "_network_backend", None)
    if backend is not None and not isinstance(backend, FallbackDNSNetworkBackend):
        pool._network_backend = FallbackDNSNetworkBackend(backend)
    if hasattr(pool, "_retries"):
        pool._retries = max(int(getattr(pool, "_retries", 0) or 0), retries)


def create_bili_client(
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 10.0,
) -> httpx.AsyncClient:
    """创建具备重试、DoH/公共 DNS 兜底及失效代理自动回退直连能力的 httpx.AsyncClient。"""
    direct_transport = httpx.AsyncHTTPTransport(retries=2, trust_env=False)
    _install_dns_backend(direct_transport, retries=2)

    client = httpx.AsyncClient(
        timeout=timeout,
        headers=headers,
        transport=direct_transport,
        trust_env=True,
    )
    for pattern, tr in list(client._mounts.items()):
        if tr is None:
            continue
        _install_dns_backend(tr, retries=2)
        client._mounts[pattern] = _ProxyWithDirectFallbackTransport(tr, direct_transport)
    return client
