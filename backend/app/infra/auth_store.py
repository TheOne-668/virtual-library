"""M1 凭据签发、分空间独立账密登录、校验与即时撤权仓储（infra/auth_store.py）。

职责边界：
- 明文凭据仅在签发时返回一次，数据库只存 SHA-256 哈希；
- 签发 client_session / api_token 前强制校验未撤销的 user_mode_grants；
- 支持三空间分空间独立账户别名（login_alias）与独立锁密码（space_password_hash）；
  开启或修改某空间密码仅递增该空间的 space_permission_version 并踢下线该空间旧会话，
  绝不影响其他空间（如客厅常规服）；
- admin_tokens 物理独立，仅限 super_admin / admin 签发；
- 收回 grant 或用户级撤权时递增 vl_users.permission_version，全空间即时失效。
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.auth.authorize import (
    AuthorizationError,
    GrantRecord,
    effective_permission_version,
)
from app.domain.auth.revocation import is_credential_revoked
from app.domain.types import AuthContext, CredentialType, Space
from app.models.schema import AdminToken, ApiToken, UserModeGrant, VlSession, VlUser
from app.services import users as _users

_DUMMY_SPACE_HASH = ""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def hash_secret(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _dummy_verify(password: str) -> None:
    global _DUMMY_SPACE_HASH
    if not _DUMMY_SPACE_HASH:
        _DUMMY_SPACE_HASH = _users.hash_password(secrets.token_hex(16))
    _users.verify_password(password or "", _DUMMY_SPACE_HASH)


@dataclass(frozen=True, slots=True)
class ResolvedCredential:
    ctx: AuthContext
    grant: GrantRecord | None
    current_permission_version: int
    revoked_at: datetime | None
    expires_at: datetime | None


def ensure_super_grants(session: Session, admin: VlUser) -> None:
    """首次初始化时为 super_admin 补齐三空间授权记录（不覆盖已有记录或已撤权记录）。"""
    now = _utcnow()
    for sp in (Space.REGULAR, Space.MIDNIGHT, Space.AV):
        existing = session.get(UserModeGrant, (admin.user_id, sp.value))
        if existing is None:
            session.add(
                UserModeGrant(
                    user_id=admin.user_id,
                    mode=sp.value,
                    can_read=True,
                    can_write_state=True,
                    can_play=True,
                    can_export=True,
                    space_permission_version=1,
                    granted_by="bootstrap",
                    granted_at=now,
                    revoked_at=None,
                )
            )
    session.flush()


def grant_user_mode(
    session: Session,
    user_id: uuid.UUID,
    mode: Space,
    *,
    can_read: bool = True,
    can_write_state: bool = True,
    can_play: bool = True,
    can_export: bool = False,
    login_alias: str | None = None,
    space_password: str | None = None,
    granted_by: str = "owner",
) -> UserModeGrant:
    row = session.get(UserModeGrant, (user_id, mode.value))
    now = _utcnow()
    cleaned_alias = (login_alias or "").strip() or None
    if cleaned_alias is not None and not _users.valid_username(cleaned_alias):
        raise ValueError("空间登录别名只能用字母数字中文._-，最长 64")
    if space_password is not None and space_password != "" and len(space_password) < 4:
        raise ValueError("空间独立密码至少 4 位")
    pw_hash = _users.hash_password(space_password) if space_password else None

    if row is None:
        row = UserModeGrant(
            user_id=user_id,
            mode=mode.value,
            can_read=can_read,
            can_write_state=can_write_state,
            can_play=can_play,
            can_export=can_export,
            login_alias=cleaned_alias,
            space_password_hash=pw_hash,
            space_permission_version=1,
            granted_by=granted_by,
            granted_at=now,
            revoked_at=None,
        )
        session.add(row)
    else:
        row.can_read = can_read
        row.can_write_state = can_write_state
        row.can_play = can_play
        row.can_export = can_export
        if login_alias is not None:
            row.login_alias = cleaned_alias
        if space_password is not None:
            row.space_password_hash = pw_hash
        row.granted_by = granted_by
        row.granted_at = now
        row.revoked_at = None
    session.flush()
    return row


def set_space_lock(
    session: Session,
    user_id: uuid.UUID,
    mode: Space,
    *,
    password: str | None = None,
    login_alias: str | None = None,
    clear_password: bool = False,
    clear_alias: bool = False,
    revoke_existing: bool = True,
) -> UserModeGrant:
    """设置/修改/清除某空间的独立锁密码或登录别名；仅踢下线该空间的旧会话，不影响其他空间。"""
    row = _require_active_grant(session, user_id, mode)
    if clear_password:
        row.space_password_hash = None
    elif password is not None:
        if len(password) < 4:
            raise ValueError("空间独立密码至少 4 位")
        row.space_password_hash = _users.hash_password(password)

    if clear_alias:
        row.login_alias = None
    elif login_alias is not None:
        cleaned = login_alias.strip()
        if cleaned and not _users.valid_username(cleaned):
            raise ValueError("空间登录别名只能用字母数字中文._-，最长 64")
        if cleaned:
            # 同一空间下 login_alias 不得与其他活跃授权重名
            others = session.scalars(
                select(UserModeGrant).where(
                    UserModeGrant.mode == mode.value,
                    UserModeGrant.revoked_at.is_(None),
                )
            ).all()
            for o in others:
                if o.user_id != user_id and (o.login_alias or "").lower() == cleaned.lower():
                    raise ValueError(f"空间 {mode.value} 下登录别名已被占用: {cleaned}")
        row.login_alias = cleaned or None

    if revoke_existing:
        row.space_permission_version = int(row.space_permission_version or 1) + 1
        now = _utcnow()
        for sess in session.scalars(
            select(VlSession).where(
                VlSession.user_id == user_id,
                VlSession.mode_scope == mode.value,
                VlSession.revoked_at.is_(None),
            )
        ).all():
            sess.revoked_at = now
        for tok in session.scalars(
            select(ApiToken).where(
                ApiToken.user_id == user_id,
                ApiToken.mode_scope == mode.value,
                ApiToken.revoked_at.is_(None),
            )
        ).all():
            tok.revoked_at = now
    session.flush()
    _users.bump_admin_cache_epoch()
    return row


def is_space_password_locked(session: Session, user_id: uuid.UUID, mode: Space) -> bool:
    """该用户在此空间是否配置了独立锁密码或主密码（用于在中间件禁止未登直入）。"""
    row = session.get(UserModeGrant, (user_id, mode.value))
    if row is None or row.revoked_at is not None:
        return True
    if row.space_password_hash:
        return True
    user = session.get(VlUser, user_id)
    if user is None or not user.enabled:
        return True
    return bool(user.password_hash)


def authenticate_for_space(
    session: Session,
    mode: Space,
    username: str,
    password: str,
    *,
    allow_empty_password: bool = False,
) -> tuple[VlUser, UserModeGrant] | None:
    """按指定空间执行独立账密校验：

    1. 先匹配该空间下活跃的 user_mode_grants：
       - 若 grant.login_alias 已设置，则仅接受该别名（用主用户名登录该空间会被拒绝！）；
       - 若 grant.login_alias 未设置，则匹配 VlUser.username（大小写不敏感）。
    2. 密码校验优先级：
       - 若 grant.space_password_hash 已设置，必须匹配该空间独立密码（常规密码绝对无效！）；
       - 否则若 VlUser.password_hash 已设置，必须匹配用户主密码；
       - 否则（均未设密），仅当 allow_empty_password=True 且传入空密码时放行。
    """
    uname = (username or "").strip()
    pw = password or ""
    if not uname:
        _dummy_verify(pw)
        return None

    grants = session.scalars(
        select(UserModeGrant).where(
            UserModeGrant.mode == mode.value,
            UserModeGrant.revoked_at.is_(None),
        )
    ).all()

    matched_pair: tuple[VlUser, UserModeGrant] | None = None
    uname_low = uname.lower()
    for g in grants:
        u = session.get(VlUser, g.user_id)
        if u is None or not u.enabled:
            continue
        if g.login_alias:
            if g.login_alias.lower() == uname_low:
                matched_pair = (u, g)
                break
        else:
            if u.username.lower() == uname_low:
                matched_pair = (u, g)
                break

    if matched_pair is None:
        _dummy_verify(pw)
        return None

    user, grant = matched_pair
    if grant.space_password_hash:
        if not _users.verify_password(pw, grant.space_password_hash):
            return None
    elif user.password_hash:
        if not _users.verify_password(pw, user.password_hash):
            return None
    else:
        _dummy_verify(pw)
        if pw or not allow_empty_password:
            return None

    user.last_login_at = _utcnow()
    session.flush()
    return user, grant


def bump_user_permission_version(session: Session, user_id: uuid.UUID) -> int:
    user = session.get(VlUser, user_id)
    if user is None:
        raise AuthorizationError(404, "user_not_found", "用户不存在")
    user.permission_version = int(user.permission_version or 1) + 1
    session.flush()
    _users.bump_admin_cache_epoch()
    return int(user.permission_version)


def revoke_user_mode(session: Session, user_id: uuid.UUID, mode: Space) -> int:
    """收回指定空间授权并递增该空间撤权水位，立即阻断该空间全部旧凭据（不影响其他空间）。"""
    row = session.get(UserModeGrant, (user_id, mode.value))
    now = _utcnow()
    if row is not None:
        if row.revoked_at is None:
            row.revoked_at = now
        row.space_permission_version = int(row.space_permission_version or 1) + 1
    for sess in session.scalars(
        select(VlSession).where(
            VlSession.user_id == user_id,
            VlSession.mode_scope == mode.value,
            VlSession.revoked_at.is_(None),
        )
    ).all():
        sess.revoked_at = now
    session.flush()
    _users.bump_admin_cache_epoch()
    user = session.get(VlUser, user_id)
    return effective_permission_version(
        int(user.permission_version or 1) if user else 1,
        int(row.space_permission_version or 1) if row else 1,
    )


def _require_active_grant(session: Session, user_id: uuid.UUID, mode: Space) -> UserModeGrant:
    grant = session.get(UserModeGrant, (user_id, mode.value))
    if grant is None or grant.revoked_at is not None:
        raise AuthorizationError(403, "missing_space_grant", f"用户无 {mode.value} 空间有效授权")
    return grant


def _locked_space_ttl_hours() -> int:
    """午夜/AV 独立锁空间会话绝对 TTL（小时）：默认 7 天 (168h)，可配区间 12h~30d (12~720h)。"""
    raw = os.environ.get("VL_LOCKED_SPACE_TTL_HOURS", "").strip()
    if raw:
        try:
            val = int(raw)
            return max(12, min(720, val))
        except ValueError:
            pass
    return 168


# ---------------------------------------------------------------------------
# V3.1 双维度登录失败限流（规则 4 / P1-4）：
# 1. (ip, space, login_id): 15 分钟内 5 次失败 -> 锁 15 分钟 (429)
# 2. (space, login_id) 全局聚合: 15 分钟内 10 次失败 -> 锁 15 分钟 (429，防多 IP 轮换爆破)
# ---------------------------------------------------------------------------
_RATE_WINDOW_SEC = 15 * 60
_RATE_LOCK_SEC = 15 * 60
_IP_MAX_FAILS = 5
_GLOBAL_MAX_FAILS = 10


class SpaceLoginRateLimiter:
    def __init__(self) -> None:
        self._ip_fails: dict[tuple[str, str, str], list[float]] = {}
        self._global_fails: dict[tuple[str, str], list[float]] = {}
        self._locked_until: dict[tuple, float] = {}

    def reset(self) -> None:
        self._ip_fails.clear()
        self._global_fails.clear()
        self._locked_until.clear()

    def _prune(self, bucket: list[float], now_ts: float) -> list[float]:
        cutoff = now_ts - _RATE_WINDOW_SEC
        return [t for t in bucket if t >= cutoff]

    def check(self, *, client_ip: str, space: Space, login_id: str, now_ts: float | None = None) -> tuple[bool, int, str]:
        """返回 (allowed, retry_after_seconds, reason)。"""
        import time

        now = float(now_ts if now_ts is not None else time.monotonic())
        ip_k = (str(client_ip or "unknown").strip(), space.value, str(login_id or "").strip().lower())
        gl_k = (space.value, str(login_id or "").strip().lower())
        for k, reason in ((ip_k, "ip_space_rate_limited"), (gl_k, "account_space_rate_limited")):
            until = self._locked_until.get(k, 0.0)
            if until > now:
                return False, max(1, int(until - now)), reason
            elif until:
                self._locked_until.pop(k, None)
        return True, 0, ""

    def record_failure(self, *, client_ip: str, space: Space, login_id: str, now_ts: float | None = None) -> tuple[bool, str]:
        """记录一次失败；若触发任一维度阈值则返回 (locked_now=True, reason)。"""
        import time

        now = float(now_ts if now_ts is not None else time.monotonic())
        ip_k = (str(client_ip or "unknown").strip(), space.value, str(login_id or "").strip().lower())
        gl_k = (space.value, str(login_id or "").strip().lower())

        ip_list = self._prune(self._ip_fails.get(ip_k, []), now)
        ip_list.append(now)
        self._ip_fails[ip_k] = ip_list

        gl_list = self._prune(self._global_fails.get(gl_k, []), now)
        gl_list.append(now)
        self._global_fails[gl_k] = gl_list

        if len(ip_list) >= _IP_MAX_FAILS:
            self._locked_until[ip_k] = now + _RATE_LOCK_SEC
            return True, "ip_space_rate_limited"
        if len(gl_list) >= _GLOBAL_MAX_FAILS:
            self._locked_until[gl_k] = now + _RATE_LOCK_SEC
            return True, "account_space_rate_limited"
        return False, ""

    def clear_success(self, *, client_ip: str, space: Space, login_id: str) -> None:
        ip_k = (str(client_ip or "unknown").strip(), space.value, str(login_id or "").strip().lower())
        gl_k = (space.value, str(login_id or "").strip().lower())
        self._ip_fails.pop(ip_k, None)
        self._global_fails.pop(gl_k, None)
        self._locked_until.pop(ip_k, None)
        self._locked_until.pop(gl_k, None)


_LOGIN_RATE_LIMITER = SpaceLoginRateLimiter()


def get_space_login_rate_limiter() -> SpaceLoginRateLimiter:
    return _LOGIN_RATE_LIMITER


_SECRET_QUERY_RE = re.compile(
    r"([?&](?:api_key|apikey|token|x-emby-token|access_token|password)=)([^&\s]+)",
    re.IGNORECASE,
)
_SECRET_HEADER_RE = re.compile(
    r"((?:Token|Authorization|X-Emby-Token|api_key)\s*[=:]\s*\"?)([^\"',\s&]+)",
    re.IGNORECASE,
)


def redact_sensitive_text(text: str) -> str:
    """脱敏 URL 查询串与请求头中的凭据/Token，防止泄入日志或错误报告（P2-4）。"""
    s = str(text or "")
    s = _SECRET_QUERY_RE.sub(r"\1***REDACTED***", s)
    s = _SECRET_HEADER_RE.sub(r"\1***REDACTED***", s)
    return s


def reset_grants_after_backup_restore(
    session: Session,
    *,
    reset_space_passwords: bool = True,
) -> dict[str, object]:
    """V3.1 恢复安全重置钩子（P0-3 & P1-11）：防止旧备份复活历史空间密码或旧离线凭据。

    1. 逐条按 (user_id, space) 将 user_mode_grants.space_permission_version 提升 +100，
       使恢复前签发的任何离线 Token / 会话全部永久失效；
    2. 严格保留 revoked_at（已撤销授权绝不复活），缺失授权记录保持 fail-closed；
    3. reset_space_passwords=True（默认）时清空旧 space_password_hash，避免旧备份悄悄还原已淘汰锁密；
    4. 同时递增所有用户的 permission_version +100，确保三类 Token 排除后仅允许管理员凭主账号密码
       重新登录 Web 管理台并引导重设午夜/AV 独立锁（绝不开放匿名管理入口）。
    """
    grants = list(session.scalars(select(UserModeGrant)).all())
    users = list(session.scalars(select(VlUser)).all())
    grants_bumped = 0
    passwords_cleared = 0
    revoked_preserved = 0
    for g in grants:
        g.space_permission_version = int(g.space_permission_version or 1) + 100
        grants_bumped += 1
        if g.revoked_at is not None:
            revoked_preserved += 1
        if reset_space_passwords and g.space_password_hash:
            g.space_password_hash = None
            passwords_cleared += 1
    for u in users:
        u.permission_version = int(u.permission_version or 1) + 100
    session.flush()
    _users.bump_admin_cache_epoch()
    return {
        "grants_version_bumped": grants_bumped,
        "users_version_bumped": len(users),
        "space_passwords_cleared": passwords_cleared,
        "revoked_grants_preserved": revoked_preserved,
        "reset_space_passwords": reset_space_passwords,
        "admin_bootstrap_guide": "恢复后请使用管理员主账号密码登录 Web 管理台，在「三空间独立加锁」中重新设定午夜/AV 独立密码（旧会话与旧 Token 均已永久作废）。",
    }


def issue_scoped_session(
    session: Session,
    user: VlUser,
    mode: Space,
    *,
    kind: str = "emby",
    device: str = "",
    ttl_days: int | None = None,
) -> str:
    if not user.enabled:
        raise AuthorizationError(403, "user_disabled", "用户已禁用")
    grant = _require_active_grant(session, user.user_id, mode)
    eff_pv = effective_permission_version(
        int(user.permission_version or 1),
        int(grant.space_permission_version or 1),
    )
    raw = secrets.token_urlsafe(32)
    now = _utcnow()
    # V3.1 显式 TTL 策略（P1-4）：常规 30 天；午夜/AV 默认 7 天绝对过期（可配 12h~30d）
    if ttl_days is not None:
        expires_at = now + timedelta(days=int(ttl_days))
    elif mode in (Space.MIDNIGHT, Space.AV):
        expires_at = now + timedelta(hours=_locked_space_ttl_hours())
    else:
        expires_at = now + timedelta(days=30)
    session.add(
        VlSession(
            token_hash=hash_secret(raw),
            user_id=user.user_id,
            kind=kind,
            mode_scope=mode.value,
            permission_version=eff_pv,
            device=(device or "")[:256],
            created_at=now,
            expires_at=expires_at,
            revoked_at=None,
        )
    )
    session.flush()
    return raw


def issue_api_token(
    session: Session,
    user: VlUser,
    mode: Space,
    *,
    purpose: str = "client",
    ttl_days: int | None = 365,
) -> tuple[uuid.UUID, str]:
    if not user.enabled:
        raise AuthorizationError(403, "user_disabled", "用户已禁用")
    grant = _require_active_grant(session, user.user_id, mode)
    eff_pv = effective_permission_version(
        int(user.permission_version or 1),
        int(grant.space_permission_version or 1),
    )
    raw = f"vla_{secrets.token_urlsafe(32)}"
    now = _utcnow()
    row = ApiToken(
        user_id=user.user_id,
        mode_scope=mode.value,
        purpose=(purpose or "client")[:128],
        token_hash=hash_secret(raw),
        permission_version=eff_pv,
        created_at=now,
        expires_at=(now + timedelta(days=ttl_days)) if ttl_days else None,
        revoked_at=None,
    )
    session.add(row)
    session.flush()
    return row.token_id, raw


def issue_admin_token(
    session: Session,
    user: VlUser,
    *,
    purpose: str = "admin",
    ttl_days: int | None = 180,
) -> tuple[uuid.UUID, str]:
    if not user.enabled or user.role not in ("super_admin", "admin"):
        raise AuthorizationError(403, "admin_role_required", "仅管理员可签发 admin_token")
    raw = f"vladm_{secrets.token_urlsafe(32)}"
    now = _utcnow()
    row = AdminToken(
        user_id=user.user_id,
        purpose=(purpose or "admin")[:128],
        token_hash=hash_secret(raw),
        permission_version=int(user.permission_version or 1),
        created_at=now,
        expires_at=(now + timedelta(days=ttl_days)) if ttl_days else None,
        revoked_at=None,
    )
    session.add(row)
    session.flush()
    return row.token_id, raw


def revoke_session_by_token(session: Session, raw_token: str) -> bool:
    row = session.get(VlSession, hash_secret(raw_token))
    if row is None:
        return False
    row.revoked_at = _utcnow()
    session.flush()
    _users.bump_admin_cache_epoch()
    return True


def revoke_api_token(session: Session, token_id: uuid.UUID) -> bool:
    row = session.get(ApiToken, token_id)
    if row is None:
        return False
    row.revoked_at = _utcnow()
    session.flush()
    _users.bump_admin_cache_epoch()
    return True


def revoke_admin_token(session: Session, token_id: uuid.UUID) -> bool:
    row = session.get(AdminToken, token_id)
    if row is None:
        return False
    row.revoked_at = _utcnow()
    session.flush()
    _users.bump_admin_cache_epoch()
    return True


def _to_grant_record(row: UserModeGrant | None) -> GrantRecord | None:
    if row is None:
        return None
    return GrantRecord(
        user_id=str(row.user_id),
        mode=Space(row.mode),
        can_read=bool(row.can_read),
        can_write_state=bool(row.can_write_state),
        can_play=bool(row.can_play),
        can_export=bool(row.can_export),
        login_alias=row.login_alias,
        has_space_password=bool(row.space_password_hash),
        space_permission_version=int(row.space_permission_version or 1),
        revoked_at=row.revoked_at,
    )


def resolve_credential(session: Session, raw_token: str, *, now: datetime | None = None) -> ResolvedCredential | None:
    """统一解析三类凭据（AdminToken / ApiToken / VlSession），任一异常或禁用立即返回 None。"""
    tok = str(raw_token or "").strip()
    if not tok:
        return None
    th = hash_secret(tok)
    cur_now = now or _utcnow()

    # 1. AdminToken（物理分表）
    adm = session.scalar(select(AdminToken).where(AdminToken.token_hash == th))
    if adm is not None:
        user = session.get(VlUser, adm.user_id)
        if user is None or not user.enabled or user.role not in ("super_admin", "admin"):
            return None
        cur_pv = int(user.permission_version or 1)
        if is_credential_revoked(
            revoked_at=adm.revoked_at,
            expires_at=adm.expires_at,
            cred_permission_version=int(adm.permission_version or 1),
            current_permission_version=cur_pv,
            now=cur_now,
        ):
            return None
        return ResolvedCredential(
            ctx=AuthContext(
                user_id=str(user.user_id),
                cred_type=CredentialType.ADMIN_TOKEN,
                mode_scope=None,
                permission_version=int(adm.permission_version or 1),
                is_owner=(user.role == "super_admin"),
            ),
            grant=None,
            current_permission_version=cur_pv,
            revoked_at=adm.revoked_at,
            expires_at=adm.expires_at,
        )

    # 2. ApiToken（单标量 mode_scope）
    api_tok = session.scalar(select(ApiToken).where(ApiToken.token_hash == th))
    if api_tok is not None:
        user = session.get(VlUser, api_tok.user_id)
        if user is None or not user.enabled:
            return None
        scope = Space(api_tok.mode_scope)
        grant_row = session.get(UserModeGrant, (user.user_id, scope.value))
        cur_pv = effective_permission_version(
            int(user.permission_version or 1),
            int(grant_row.space_permission_version or 1) if grant_row else 1,
        )
        if is_credential_revoked(
            revoked_at=api_tok.revoked_at,
            expires_at=api_tok.expires_at,
            cred_permission_version=int(api_tok.permission_version or 1),
            current_permission_version=cur_pv,
            now=cur_now,
        ):
            return None
        return ResolvedCredential(
            ctx=AuthContext(
                user_id=str(user.user_id),
                cred_type=CredentialType.API_TOKEN,
                mode_scope=scope,
                permission_version=int(api_tok.permission_version or 1),
                is_owner=(user.role == "super_admin"),
            ),
            grant=_to_grant_record(grant_row),
            current_permission_version=cur_pv,
            revoked_at=api_tok.revoked_at,
            expires_at=api_tok.expires_at,
        )

    # 3. VlSession（客户端会话）
    sess = session.get(VlSession, th)
    if sess is not None:
        user = session.get(VlUser, sess.user_id)
        if user is None or not user.enabled:
            return None
        scope = Space(sess.mode_scope) if sess.mode_scope in ("regular", "midnight", "av") else None
        grant_row = session.get(UserModeGrant, (user.user_id, scope.value)) if scope else None
        cur_pv = effective_permission_version(
            int(user.permission_version or 1),
            int(grant_row.space_permission_version or 1) if grant_row else 1,
        )
        if is_credential_revoked(
            revoked_at=sess.revoked_at,
            expires_at=sess.expires_at,
            cred_permission_version=int(sess.permission_version or 1),
            current_permission_version=cur_pv,
            now=cur_now,
        ):
            return None
        return ResolvedCredential(
            ctx=AuthContext(
                user_id=str(user.user_id),
                cred_type=CredentialType.CLIENT_SESSION,
                mode_scope=scope,
                permission_version=int(sess.permission_version or 1),
                is_owner=(user.role == "super_admin"),
            ),
            grant=_to_grant_record(grant_row),
            current_permission_version=cur_pv,
            revoked_at=sess.revoked_at,
            expires_at=sess.expires_at,
        )

    return None
