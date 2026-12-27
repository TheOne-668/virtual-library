"""302 直连的凭据护栏（P2，v2.5.23；哥哥定：302 保留但不暴露 token）。

供源直链常带 ``?api_key=<token>``：直接 302 给播放器等于把供源
凭据写进播放器日志/历史。口径：
- 直链无凭据（自定义直链等）→ 真 302 直连，省家里上行；
- 直链含凭据参数或 URL 内嵌账号 → 登记不透明代理键，302 到
  虚拟服 /emby/StreamProxy/<key>，服务端转发时才带凭据。
  代价：这类流走虚拟服带宽（与 proxy 模式相同），换凭据不外露。
"""
from __future__ import annotations

import urllib.parse
from typing import Optional

CREDENTIAL_PARAMS = {"api_key", "x-emby-token", "token", "access_token",
                     "x-mediabrowser-token", "apikey"}


def url_has_credentials(url: str) -> bool:
    u = urllib.parse.urlparse(str(url or ""))
    if u.username or u.password:
        return True
    qs = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
    return any(k.lower() in CREDENTIAL_PARAMS and v for k, v in qs)


def strip_credentials(url: str) -> str:
    """去掉凭据参数与内嵌账号（日志/展示用，绝不用于实际取流）。"""
    u = urllib.parse.urlparse(str(url or ""))
    qs = [(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True)
          if k.lower() not in CREDENTIAL_PARAMS]
    netloc = u.hostname or ""
    if u.port:
        netloc = f"{netloc}:{u.port}"
    return urllib.parse.urlunparse(
        u._replace(netloc=netloc, query=urllib.parse.urlencode(qs)))


def redirect_target(target_url: str, *, ext: str = "mkv",
                    mode_slug: Optional[str] = None) -> str:
    """算 302 Location：无凭据直连；含凭据换不透明代理键（保留三档前缀）。

    P1-1：云元数据/链路本地/内嵌账号密码一律抛 ValueError 拒绝，
    无凭据也不直连（否则 302 就是把播放器指去打元数据端点）。"""
    from .outbound import validate_stream_upstream_url

    validate_stream_upstream_url(target_url)
    if not url_has_credentials(target_url):
        return target_url
    from .stream_resolver import register_proxy_url

    key = register_proxy_url(target_url, {"kind": "redirect_302_opaque"})
    # v3.5.23 补 av：此前 AV 的 302 不透明键无空间前缀，被无前缀
    # 拦截 410，AV 302 模式播不了
    prefix = f"/{mode_slug}" if mode_slug in ("regular", "full", "midnight", "av") else ""
    safe_ext = "".join(c for c in str(ext or "mkv") if c.isalnum())[:8] or "mkv"
    return f"{prefix}/emby/StreamProxy/{key}/stream.{safe_ext}"
