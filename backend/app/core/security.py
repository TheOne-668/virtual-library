"""鉴权与内网信任判断：Web API + Emby 客户端鉴权头 + 多用户会话（v2.4.15）。

当前用户由 main 的 UserContextMiddleware 解析（cookie/Bearer/Emby token 会话）；
无会话时仅超级管理员未设密码才内网自动进入；设了密码内网也必须登录。旧 API token 仍按超级管理员。
"""
import hmac
import ipaddress
import re

from fastapi import Header, HTTPException, Request

from . import config

TRUSTED_NETS = [
    ipaddress.ip_network(n)
    for n in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
]

_EMBY_TOKEN_RE = re.compile(r'Token="([^"]+)"', re.I)


def is_trusted_request(request: Request) -> bool:
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in net for net in TRUSTED_NETS)


def extract_emby_token(request: Request) -> str:
    for h in ("x-emby-token", "x-mediabrowser-token"):
        val = request.headers.get(h, "").strip()
        if val:
            return val
    for q in ("api_key", "X-Emby-Token", "Token"):
        val = request.query_params.get(q, "").strip()
        if val:
            return val
    for h in ("x-emby-authorization", "authorization"):
        raw = request.headers.get(h, "")
        m = _EMBY_TOKEN_RE.search(raw)
        if m:
            return m.group(1).strip()
        if raw.lower().startswith("bearer "):
            return raw[7:].strip()
    return ""


def _session_user_ok(request: Request) -> bool:
    return bool(request.scope.get("vl_auth_ok"))


def _trusted_super_ok(request: Request) -> bool:
    """内网自动进入：中间件已确认超级管理员未设密码才为 True。"""
    return bool(request.scope.get("vl_trusted_super_available"))


def _api_token_ok(tok: str) -> bool:
    """API token 常量时间比较，防时序侧信道（v2.4.46）。"""
    return bool(config.API_TOKEN and tok and hmac.compare_digest(tok, config.API_TOKEN))


def require_api_auth(request: Request, authorization: str = Header(default="")) -> None:
    if _session_user_ok(request) or _trusted_super_ok(request):
        return
    tok = extract_emby_token(request)
    # authorization 直调时可能是 FastAPI Header 默认对象，只认 str
    if _api_token_ok(tok) or (
        config.API_TOKEN and isinstance(authorization, str) and authorization
        and hmac.compare_digest(authorization, f"Bearer {config.API_TOKEN}")
    ):
        return
    raise HTTPException(status_code=401, detail="unauthorized")


def require_emby_auth(request: Request) -> None:
    if _session_user_ok(request) or _trusted_super_ok(request):
        return
    tok = extract_emby_token(request)
    if _api_token_ok(tok):
        return
    raise HTTPException(status_code=401, detail="unauthorized")


def require_admin(request: Request) -> None:
    """系统设置类接口：超级管理员 + 管理员（普通用户 403）。先过基础鉴权再判角色。"""
    require_api_auth(request)
    from ..services.users import current_user

    u = current_user()
    if u is not None and u.get("role") not in ("super_admin", "admin"):
        raise HTTPException(status_code=403, detail="仅管理员可操作")
