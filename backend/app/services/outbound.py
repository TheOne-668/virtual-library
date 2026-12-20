"""统一出站网关（P2，v2.5.23）：所有出站 HTTP 的共同护栏。

分三类目标，口径不同不一刀切：
1. 固定公网服务（TMDB/Trakt）：主机白名单 + https，逐跳复检重定向，
   跨主机重定向剥离 Authorization/X-Emby-Token 等凭据头；
2. 用户可控公网 URL（片单导入/海报直拉）：走 http_guard.fetch_capped
   （https + DNS 全公网 + 限大小）；
3. 用户自配内网服务（Emby/MP/WebDAV，LAN/Tailscale 是正常形态）：
   允许 http/内网，但拒绝云元数据地址与 URL 内嵌凭据，防 SSRF
   打 169.254.169.254 / metadata.google.internal。
"""
from __future__ import annotations

import ipaddress
import urllib.parse
from typing import Iterable, Optional

import threading

import httpx

from .http_guard import fetch_capped, validate_public_https_url

TMDB_HOSTS = ("api.themoviedb.org", "image.tmdb.org")
TRAKT_HOSTS = ("api.trakt.tv", "trakt.tv")

_METADATA_HOSTS = {"metadata.google.internal", "metadata", "instance-data"}
_METADATA_IPS = {"169.254.169.254", "169.254.170.2", "fd00:ec2::254"}
_FETCH_SEMAPHORE = threading.BoundedSemaphore(8)  # 出站并发治理：固定服务抓取上限
_CREDENTIAL_HEADERS = {"authorization", "x-emby-token", "x-mediabrowser-token",
                       "cookie", "x-api-key"}


def validate_user_service_url(url: str, *, allow_http: bool = True) -> str:
    """用户自配服务地址校验：scheme/主机合法、无内嵌凭据、非云元数据。"""
    u = urllib.parse.urlparse(str(url or "").strip())
    schemes = ("http", "https") if allow_http else ("https",)
    if u.scheme not in schemes or not u.hostname:
        raise ValueError("服务地址须是 http(s):// 开头的完整地址")
    if u.username or u.password:
        raise ValueError("服务地址不要内嵌账号密码")
    host = u.hostname.lower().rstrip(".")
    if host in _METADATA_HOSTS or host in _METADATA_IPS:
        raise ValueError("服务地址指向云元数据端点，已拒绝")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_link_local or ip.is_multicast or ip.is_unspecified):
        raise ValueError("服务地址指向链路本地/组播地址，已拒绝")
    return u.geturl().rstrip("/")


def strip_cross_host_credentials(headers: dict, from_url: str, to_url: str) -> dict:
    """跨主机重定向时剥离凭据头，同主机保留。"""
    a = urllib.parse.urlparse(from_url).hostname or ""
    b = urllib.parse.urlparse(to_url).hostname or ""
    if a.lower() == b.lower():
        return dict(headers or {})
    return {k: v for k, v in (headers or {}).items()
            if k.lower() not in _CREDENTIAL_HEADERS}


def fetch_fixed_service(url: str, *, allowed_hosts: Iterable[str],
                        headers: Optional[dict] = None,
                        max_bytes: int = 5 * 1024 * 1024,
                        timeout: float = 15.0):
    """固定公网服务抓取：白名单 + 逐跳复检 + 跨主机剥凭据 + 限大小。

    返回 (body_bytes, content_type, final_url)。与 http_guard.fetch_capped
    的区别：重定向跨主机时主动剥凭据头（fetch_capped 的 headers 会被
    httpx 原样带到新主机）。
    """
    cur = validate_public_https_url(url, allowed_hosts)
    hdrs = dict(headers or {})
    with _FETCH_SEMAPHORE:
        return _fetch_fixed_inner(cur, allowed_hosts, hdrs, max_bytes, timeout)


def _fetch_fixed_inner(cur, allowed_hosts, hdrs, max_bytes, timeout):
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        for _ in range(6):
            with client.stream("GET", cur, headers=hdrs) as r:
                if r.status_code in (301, 302, 303, 307, 308):
                    loc = r.headers.get("location") or ""
                    if not loc:
                        raise ValueError("重定向缺少 Location")
                    nxt = validate_public_https_url(
                        urllib.parse.urljoin(cur, loc), allowed_hosts)
                    hdrs = strip_cross_host_credentials(hdrs, cur, nxt)
                    cur = nxt
                    continue
                r.raise_for_status()
                chunks, total = [], 0
                for chunk in r.iter_bytes(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError("响应内容过大，已拒绝")
                    chunks.append(chunk)
                return b"".join(chunks), (r.headers.get("content-type") or ""), cur
    raise ValueError("重定向次数过多")


def fetch_user_url(url: str, **kwargs):
    """用户可控公网 URL：统一走 http_guard（SSRF 防护 + 限大小）。"""
    return fetch_capped(url, **kwargs)
