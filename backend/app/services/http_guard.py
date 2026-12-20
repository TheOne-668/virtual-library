"""出站抓取 SSRF 防护（v2.5.12 审计中4）。

片单导入/海报直拉等用户可控 URL：仅 https、主机白名单（可选）、
DNS 解析结果必须全为公网地址（防打内网/云元数据）、重定向逐跳复检、
响应体上限。注：DNS 复检与实际连接之间仍有 rebinding 窗口，内网部署
场景下配合白名单/公网校验已足够；不做 IP 直连钉扎（会破 TLS SNI）。
"""
from __future__ import annotations

import ipaddress
import socket
import urllib.parse
from typing import Iterable, Optional, Tuple

import httpx


def _host_allowed(host: str, allowed_hosts: Optional[Iterable[str]]) -> bool:
    if not allowed_hosts:
        return True
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in allowed_hosts)


def validate_public_https_url(url: str, allowed_hosts: Optional[Iterable[str]] = None) -> str:
    """校验 URL 可安全出站抓取，返回规范化 URL；不安全抛 ValueError。"""
    u = urllib.parse.urlparse((url or "").strip())
    if u.scheme != "https":
        raise ValueError("仅支持 https 链接")
    host = (u.hostname or "").lower()
    if not host or u.username or u.password:
        raise ValueError("链接主机无效")
    if u.port not in (None, 443):
        raise ValueError("链接端口不允许")
    if not _host_allowed(host, allowed_hosts):
        raise ValueError("该站点不在允许导入的名单内")
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise ValueError(f"域名解析失败：{exc}") from exc
    if not infos:
        raise ValueError("域名解析为空")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError("链接指向非公网地址，已拒绝")
    return u.geturl()


def fetch_capped(url: str, *, headers: Optional[dict] = None,
                 allowed_hosts: Optional[Iterable[str]] = None,
                 max_bytes: int = 5 * 1024 * 1024,
                 timeout: float = 20.0) -> Tuple[bytes, str, str]:
    """抓取 URL（逐跳校验重定向、限大小），返回 (body, content_type, final_url)。"""
    cur = validate_public_https_url(url, allowed_hosts)
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        for _ in range(6):
            with client.stream("GET", cur, headers=headers or {}) as r:
                if r.status_code in (301, 302, 303, 307, 308):
                    loc = r.headers.get("location") or ""
                    if not loc:
                        raise ValueError("重定向缺少 Location")
                    cur = validate_public_https_url(
                        urllib.parse.urljoin(cur, loc), allowed_hosts)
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
