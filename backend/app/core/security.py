"""鉴权与内网信任判断：Web API + Emby 客户端鉴权头 + 多用户会话（v2.4.15）。

当前用户由 main 的 UserContextMiddleware 解析（cookie/Bearer/Emby token 会话）；
无会话时仅超级管理员未设密码才内网自动进入；设了密码内网也必须登录。旧 API token 仍按超级管理员。
"""
import hmac
import ipaddress
import os
import re

from fastapi import Header, HTTPException, Request

from . import config

# SEC-03（v2.5.21）：可信网段收紧。默认只认本机回环、家庭局域网
# 192.168/16 与 Tailscale 100.64/10；不再默认信任 10/8、172.16/12
# （含 Docker 桥网关，源 IP 被掩盖）、fc00::/7、fe80::/10。
# 特殊拓扑可用 VL_TRUSTED_NETS 逗号分隔 CIDR 显式覆盖（非法条目忽略，
# 全部非法时回落默认，fail-closed 不放宽）。
_DEFAULT_TRUSTED = ("127.0.0.0/8", "192.168.0.0/16", "100.64.0.0/10", "::1/128")


def _load_trusted_nets():
    raw = os.environ.get("VL_TRUSTED_NETS", "").strip()
    nets = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue
    if nets:
        return nets
    return [ipaddress.ip_network(n) for n in _DEFAULT_TRUSTED]


TRUSTED_NETS = _load_trusted_nets()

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


def _enforce_v3_emby_authorize(request: Request) -> None:
    """M1 单一守门员接入：所有带 V3 凭据（VlSession/ApiToken/AdminToken）的 Emby 请求
    必须通过 domain/auth/authorize.py 校验（防 AdminToken 播片、防换前缀跨空间穿透）。"""
    from ..domain.auth.authorize import AuthorizationError, authorize
    from ..domain.auth.space_routes import legacy_emby_mode_to_space
    from ..domain.types import Action, CredentialType

    resolved = request.scope.get("vl_resolved_cred")
    if resolved is None:
        return
    req_mode_str = request.scope.get("vl_emby_mode")
    req_space = legacy_emby_mode_to_space(req_mode_str)
    # 若为 AdminToken，不论走哪个 Emby 端点一律 403 拦截
    if resolved.ctx.cred_type == CredentialType.ADMIN_TOKEN:
        try:
            authorize(
                resolved.ctx,
                requested_mode=req_space,
                action=Action.READ,
                grant=resolved.grant,
                current_permission_version=resolved.current_permission_version,
                revoked_at=resolved.revoked_at,
                expires_at=resolved.expires_at,
            )
        except AuthorizationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    # 若凭据绑定了单 mode_scope（M1 空间凭据），必须与请求空间严格匹配
    if resolved.ctx.mode_scope is not None:
        act = Action.READ if request.method in ("GET", "HEAD") else Action.WRITE_STATE
        if "/Videos/" in request.url.path or "/StreamProxy/" in request.url.path or "/PlaybackInfo" in request.url.path:
            act = Action.PLAY
        try:
            authorize(
                resolved.ctx,
                requested_mode=req_space,
                action=act,
                grant=resolved.grant,
                current_permission_version=resolved.current_permission_version,
                revoked_at=resolved.revoked_at,
                expires_at=resolved.expires_at,
            )
        except AuthorizationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def require_api_auth(request: Request, authorization: str = Header(default="")) -> None:
    from ..domain.types import CredentialType

    resolved = request.scope.get("vl_resolved_cred")
    if resolved is not None:
        # C5 契约：物理独立的 AdminToken 仅限管理接口（/api/admin/* 或显式 require_admin），
        # 禁止冒充普通用户调用个人写操作或播片接口；单空间凭据允许通过基础鉴权并由
        # enforce_web_space_access 校验其 mode_scope。
        if resolved.ctx.cred_type == CredentialType.ADMIN_TOKEN:
            path = str(request.url.path or "")
            if not (path.startswith("/api/admin/") or path.startswith("/api/v1/admin/")):
                if request.method not in ("GET", "HEAD") and any(
                    seg in path for seg in ("/favorite", "/played", "/quick-rate", "/review", "/watch-queue", "/persons/works/want")
                ):
                    raise HTTPException(status_code=403, detail="管理凭据禁止修改个人观影状态")
        if _session_user_ok(request):
            return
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
    if request.scope.get("vl_resolved_cred") is not None:
        _enforce_v3_emby_authorize(request)
        return
    if request.scope.get("vl_token_supplied") and not _session_user_ok(request):
        raise HTTPException(status_code=401, detail="unauthorized")
    if _session_user_ok(request) or _trusted_super_ok(request):
        return
    tok = extract_emby_token(request)
    if _api_token_ok(tok):
        return
    raise HTTPException(status_code=401, detail="unauthorized")


def require_admin(request: Request) -> None:
    """系统设置类接口：超级管理员 + 管理员（普通用户 403）。先过基础鉴权再判角色。

    M1 硬约束：绑定了单空间 mode_scope 的客户端凭据（Emby 会话 / 空间 ApiToken）
    严禁调用管理接口，一律返回 403。
    """
    from ..domain.types import CredentialType

    resolved = request.scope.get("vl_resolved_cred")
    if resolved is not None:
        if resolved.ctx.cred_type == CredentialType.ADMIN_TOKEN:
            return
        if resolved.ctx.mode_scope is not None:
            raise HTTPException(status_code=403, detail="空间凭据禁止调用管理接口")

    require_api_auth(request)
    from ..services.users import current_user

    u = current_user()
    # P2-1 fail-closed：基础鉴权过了却没有当前用户（中间件未注入/
    # 会话解析异常等）绝不默认放行管理员接口，按未登录 401。
    if u is None:
        raise HTTPException(status_code=401, detail="unauthorized")
    if u.get("role") not in ("super_admin", "admin"):
        raise HTTPException(status_code=403, detail="仅管理员可操作")


def get_user_allowed_spaces(session, user_id, role: str = "user") -> list[str]:
    """查询账号当前在 user_mode_grants 中的有效授权空间列表（按 regular/midnight/av 顺序）。"""
    import uuid as _uuid
    from sqlalchemy import select as _select
    from ..domain.types import Space
    from ..infra.auth_store import ensure_super_grants
    from ..models.schema import UserModeGrant, VlUser

    try:
        uid = user_id if isinstance(user_id, _uuid.UUID) else _uuid.UUID(str(user_id))
    except Exception:
        return []
    if role == "super_admin":
        u_obj = session.get(VlUser, uid)
        if u_obj is not None:
            ensure_super_grants(session, u_obj)
    rows = session.scalars(
        _select(UserModeGrant).where(
            UserModeGrant.user_id == uid,
            UserModeGrant.revoked_at.is_(None),
        )
    ).all()
    granted = {str(r.mode or "").strip().lower() for r in rows}
    ordered = [sp.value for sp in (Space.REGULAR, Space.MIDNIGHT, Space.AV) if sp.value in granted]
    if not ordered and role == "super_admin":
        return ["regular", "midnight", "av"]
    return ordered


def enforce_web_space_access(adult_mode: str, session=None, *, request: Request | None = None) -> None:
    """V3.2 / C5 按账号空间授权与凭据 mode_scope 硬校验（前后端双层闭环）：无对应空间授权禁止查询数据。"""
    from ..services.users import current_user

    u = current_user()
    if u is None:
        return  # 单元测试 override 鉴权且未注入用户上下文时放行；线上由 require_api_auth 先拦 401
    amode = str(adult_mode or "exclude").strip().lower()
    want_space = {"exclude": "regular", "only": "midnight", "av": "av"}.get(amode, "regular")
    if request is not None:
        resolved = request.scope.get("vl_resolved_cred")
        if resolved is not None and resolved.ctx.mode_scope is not None:
            cred_scope = resolved.ctx.mode_scope.value
            if amode == "all" or cred_scope != want_space:
                raise HTTPException(status_code=403, detail=f"当前空间凭据仅限访问 {cred_scope} 空间")
    uid = u.get("user_id")
    role = str(u.get("role") or "user")
    if session is not None:
        allowed = get_user_allowed_spaces(session, uid, role)
    else:
        from ..db.session import Session as _Session
        with _Session() as _s:
            allowed = get_user_allowed_spaces(_s, uid, role)
    if amode == "all":
        if "regular" not in allowed or "midnight" not in allowed:
            raise HTTPException(status_code=403, detail="当前账号无权跨空间查询（需要常规与午夜双授权）")
        return
    if want_space not in allowed:
        raise HTTPException(status_code=403, detail=f"当前账号未获授权访问 {want_space} 空间")


def enforce_work_space_access(work, session=None, *, request: Request | None = None) -> None:
    """C1 契约：单作品接口按作品实际归属空间复核当前账号授权，防跨空间 ID 直查。"""
    if work is None:
        return
    from ..services.classifier import is_av_visible, is_midnight_visible
    if is_av_visible(work):
        amode = "av"
    elif is_midnight_visible(work):
        amode = "only"
    else:
        amode = "exclude"
    enforce_web_space_access(amode, session=session, request=request)
