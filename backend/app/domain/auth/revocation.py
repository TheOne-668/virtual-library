"""M1 凭据撤权水位判定与强空间分区缓存键（纯领域逻辑）。"""
from __future__ import annotations

from datetime import datetime, timezone

from app.domain.types import Space


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def is_credential_revoked(
    *,
    revoked_at: datetime | None,
    expires_at: datetime | None,
    cred_permission_version: int,
    current_permission_version: int,
    now: datetime | None = None,
) -> bool:
    """统一撤权判定：显式撤销、过期、或 permission_version 落后任一命中即判失效。"""
    if revoked_at is not None:
        return True
    if int(cred_permission_version) != int(current_permission_version):
        return True
    exp = _aware(expires_at)
    if exp is not None:
        cur = _aware(now) or datetime.now(timezone.utc)
        if exp <= cur:
            return True
    return False


def scoped_cache_key(mode: Space, user_id: str, permission_version: int, key: str) -> str:
    """强制四元组分区缓存键，从构造层面消灭跨空间/跨用户/旧权限缓存串档。"""
    if not isinstance(mode, Space):
        raise ValueError(f"缓存键必须绑定合法三空间 Space，收到: {mode!r}")
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("缓存键缺少 user_id")
    k = str(key or "").strip()
    if not k:
        raise ValueError("缓存键缺少子键名")
    return f"{mode.value}:{uid}:pv{int(permission_version)}:{k}"
