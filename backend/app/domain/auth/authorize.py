"""M1 纯领域鉴权守门员（零 FastAPI / HTTP / DB 依赖）。

所有入口（Emby 网关、管理台、字幕、图片、流、导出）共享唯一 7 步硬防线：
1. 凭据存在、未撤销、未过期（401）
2. permission_version 匹配当前有效撤权水位（401）
3. 凭据分型隔离：admin_token 仅限 ADMIN，client/api 禁止 ADMIN（403）
4. 单标量 mode_scope == requested_mode（换前缀直达一律 404，防止存在性侧信道）
5. user_mode_grants 存在、未撤销且允许对应 Action（403/404）
6. 若涉及具体资源：resource_space == requested_mode（跨空间 ID 直访一律 404）
7. Web adult_mode 参数只允许在 mode_scope 内收窄，禁止越权扩围（403）
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from app.domain.auth.revocation import is_credential_revoked
from app.domain.types import Action, AuthContext, CredentialType, Space


class AuthorizationError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class GrantRecord:
    user_id: str
    mode: Space
    can_read: bool = True
    can_write_state: bool = True
    can_play: bool = True
    can_export: bool = False
    login_alias: str | None = None
    has_space_password: bool = False
    space_permission_version: int = 1
    revoked_at: datetime | None = None


def effective_permission_version(user_pv: int, space_pv: int = 1) -> int:
    """单调递增有效撤权水位：用户级撤权全空间生效，空间级改密仅踢本空间。"""
    return max(1, int(user_pv or 1)) + max(1, int(space_pv or 1)) - 1


def parse_space(raw: str | None) -> Space | None:
    """将 URL/参数字符串严格解析为三空间之一；full/未知值一律返回 None（fail-closed）。"""
    val = str(raw or "").strip().lower()
    mapping = {
        "regular": Space.REGULAR,
        "常规": Space.REGULAR,
        "living_room": Space.REGULAR,
        "midnight": Space.MIDNIGHT,
        "午夜": Space.MIDNIGHT,
        "midnight_only": Space.MIDNIGHT,
        "av": Space.AV,
    }
    return mapping.get(val)


def authorize(
    ctx: AuthContext | None,
    *,
    requested_mode: Space | None,
    action: Action,
    grant: GrantRecord | None = None,
    current_permission_version: int = 1,
    revoked_at: datetime | None = None,
    expires_at: datetime | None = None,
    resource_space: Space | None = None,
    now: datetime | None = None,
) -> None:
    """统一鉴权守门员：任一条件缺失或冲突立即抛 AuthorizationError（失败关闭）。"""
    # 1 & 2. 凭据有效性 + 撤权水位
    if ctx is None:
        raise AuthorizationError(401, "unauthenticated", "未提供有效凭据")
    if is_credential_revoked(
        revoked_at=revoked_at,
        expires_at=expires_at,
        cred_permission_version=ctx.permission_version,
        current_permission_version=current_permission_version,
        now=now or datetime.now(timezone.utc),
    ):
        raise AuthorizationError(401, "credential_revoked_or_expired", "凭据已失效或被撤销")

    # 3. 凭据分型硬隔离
    if ctx.cred_type == CredentialType.ADMIN_TOKEN:
        if action != Action.ADMIN:
            raise AuthorizationError(403, "admin_token_forbidden_on_media", "管理凭据禁止用于播放或个人状态操作")
        return

    if action == Action.ADMIN:
        raise AuthorizationError(403, "client_credential_forbidden_on_admin", "空间凭据禁止调用管理接口")

    # 4. 必须指定合法三空间，且单标量 mode_scope 精确匹配
    if requested_mode is None or ctx.mode_scope is None:
        raise AuthorizationError(404, "invalid_or_missing_space", "目标空间不存在或未绑定空间凭据")
    if ctx.mode_scope != requested_mode:
        raise AuthorizationError(404, "cross_space_denied", "item not found")

    # 5. 显式空间授权校验
    if grant is None or grant.revoked_at is not None:
        raise AuthorizationError(404, "space_grant_revoked", "item not found")
    if grant.user_id != ctx.user_id or grant.mode != requested_mode:
        raise AuthorizationError(404, "space_grant_mismatch", "item not found")

    action_allowed = {
        Action.READ: grant.can_read,
        Action.WRITE_STATE: grant.can_write_state,
        Action.PLAY: grant.can_play,
        Action.EXPORT: grant.can_export,
    }.get(action, False)
    if not action_allowed:
        raise AuthorizationError(403, "action_forbidden", f"当前授权不允许动作: {action.value}")

    # 6. 资源归属硬校验（跨空间作品/字幕/图片/线路 ID 直访一律返回与不存在不可区分的 404）
    if resource_space is not None and resource_space != requested_mode:
        raise AuthorizationError(404, "cross_space_resource_denied", "item not found")


def narrow_web_space(cred_scope: Space, requested_adult_mode: str | None) -> Space:
    """Web 端 adult_mode 参数只允许在 cred_scope 内收窄，严禁越权扩围或合成 full。"""
    raw = str(requested_adult_mode or "").strip().lower()
    if not raw:
        return cred_scope
    # 严禁任何 all / full 跨空间参数
    if raw in ("all", "full", "combined", "merged"):
        raise AuthorizationError(403, "cross_space_param_forbidden", "禁止跨空间聚合查询参数")
    requested_map = {
        "exclude": Space.REGULAR,
        "regular": Space.REGULAR,
        "only": Space.MIDNIGHT,
        "midnight": Space.MIDNIGHT,
        "av": Space.AV,
    }
    target = requested_map.get(raw)
    if target is None or target != cred_scope:
        raise AuthorizationError(403, "space_escalation_forbidden", "请求参数超出凭据空间授权范围")
    return cred_scope


def full_mode_deprecation_payload() -> dict[str, object]:
    """/full 停用过渡固定响应：无论有无 Token 均完全一致，零计数/存在性侧信道。"""
    return {
        "code": "FULL_MODE_DEPRECATED",
        "message": "全库 (/full) 入口已停用，请改用常规 (/regular)、午夜 (/midnight) 或 AV (/AV) 独立入口。",
        "entries": ["/regular", "/midnight", "/AV"],
    }
