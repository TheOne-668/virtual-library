"""多用户系统核心（v2.4.15；v2.4.17 三级权限，老板定）。

口径：
- 超级管理员唯一（现有 TheOne）：最高权限，管管理员与系统；存量个人数据
  （works 个人字段、片单、观看历史、映射、封面）全部归超级管理员、零迁移；
  内网免登与旧播放器 token 继续以超级管理员身份工作，不打扰老板。
- 管理员：管普通用户与日常同步/配置，不能动超级管理员与其他管理员；
  个人数据与普通用户一样独立隔离，不串超级管理员存量。
- 普通用户：收藏/评分/片单/待观看/历史/映射/封面上传按用户隔离
  （user_work_state overlay + 片单 owner + app_state 命名空间 + 封面 scope 前缀），
  基本盘作品库共享只记一份。
- 密码 PBKDF2-HMAC-SHA256 加盐哈希；会话 token 只存 sha256；登录失败限流。
- 当前用户经 contextvar 贯穿请求（中间件解析 cookie/Bearer/Emby token）。
"""
from __future__ import annotations

import contextvars
import copy
import hashlib
import hmac
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import select

from ..core import config
from ..models.schema import UserEpisodeState, UserWorkState, VlSession, VlUser

ADMIN_USERNAME = "TheOne"
SESSION_COOKIE = "vl_session"
SESSION_DAYS = 90
ADMIN_CACHE_EPOCH = 0  # 超级管理员改名/改密时递增，main 的内网自动进入缓存据此失效


def bump_admin_cache_epoch() -> None:
    """失效超级管理员缓存。改名/改密提交前后各调一次，防并发请求
    在事务未提交时把旧用户名/旧无密码状态按新 epoch 缓存住。"""
    global ADMIN_CACHE_EPOCH
    ADMIN_CACHE_EPOCH += 1
    with _token_cache_lock:
        _token_cache.clear()

_NO_CONTEXT = object()  # 无请求上下文（worker/同步/后台）：存量链路按超级管理员
_current_user: contextvars.ContextVar = contextvars.ContextVar("vl_current_user", default=_NO_CONTEXT)


def set_current_user(user: Optional[Dict[str, Any]]):
    return _current_user.set(user)


def reset_current_user(token) -> None:
    _current_user.reset(token)


def current_user() -> Optional[Dict[str, Any]]:
    u = _current_user.get()
    return None if u is _NO_CONTEXT else u


def is_super(user: Optional[Dict[str, Any]] = None) -> bool:
    """超级管理员（存量数据主人）。

    无请求上下文（worker/同步/后台，从未 set 过）按超级管理员，存量链路不变；
    请求上下文里未登录（中间件显式 set None）绝不算超级管理员（v2.5.11 审计高1）。
    """
    if user is not None:
        return user.get("role") == "super_admin"
    u = _current_user.get()
    if u is _NO_CONTEXT:
        return True
    return bool(u) and u.get("role") == "super_admin"


def is_privileged(user: Optional[Dict[str, Any]] = None) -> bool:
    """系统权限：超级管理员 + 管理员（日常同步/配置/管普通用户）。未登录请求不算。"""
    if user is not None:
        return user.get("role") in ("super_admin", "admin")
    u = _current_user.get()
    if u is _NO_CONTEXT:
        return True
    return bool(u) and u.get("role") in ("super_admin", "admin")


def is_admin(user: Optional[Dict[str, Any]] = None) -> bool:
    """存量个人数据口径 = 超级管理员（历史命名保留，数据路径专用；系统权限用 is_privileged）。"""
    return is_super(user)


def current_user_id() -> Optional[uuid.UUID]:
    u = current_user()
    if not u:
        return None
    try:
        return uuid.UUID(str(u["user_id"]))
    except Exception:
        return None


def user_cache_prefix() -> str:
    u = current_user()
    if u:
        return f"u:{u['user_id']}:"
    # ARCH-09 fail-closed：未登录请求不得共用超管缓存命名空间
    return "u:admin:" if _current_user.get() is _NO_CONTEXT else "u:anon:"


def state_key(base: str) -> str:
    """个人 app_state 命名空间：超级管理员沿用旧 key，其余用户 key:<uid>。"""
    u = current_user()
    if u is not None and u.get("role") != "super_admin":
        return f"{base}:{u['user_id']}"
    if u is None and _current_user.get() is not _NO_CONTEXT:
        return f"{base}:anonymous"  # ARCH-09：未登录隔离命名空间，绝不落超管
    return base


def cover_scope(scope: str) -> str:
    """封面 scope 用户维度：超级管理员沿用旧 scope，其余用户加前缀隔离。"""
    u = current_user()
    if u is not None and u.get("role") != "super_admin":
        return f"u{str(u['user_id'])[:8]}_{scope}"
    if u is None and _current_user.get() is not _NO_CONTEXT:
        return f"uanon_{scope}"  # ARCH-09 fail-closed
    return scope


# ---------------- 密码 ----------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", (password or "").encode(), salt, 200_000)
    return f"pbkdf2$200000${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if not stored:
        return not (password or "")
    try:
        _algo, rounds, salt_hex, dk_hex = stored.split("$", 3)
        dk = hashlib.pbkdf2_hmac("sha256", (password or "").encode(),
                                 bytes.fromhex(salt_hex), int(rounds))
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


# ---------------- 登录限流 ----------------

_fail_lock = threading.Lock()
_failures: Dict[str, List[float]] = {}


_FAIL_WINDOW = 600
_FAIL_MAX_KEYS = 10000


def _prune_failures(now: float) -> None:
    for k in [k for k, v in _failures.items()
              if not v or now - v[-1] >= _FAIL_WINDOW]:
        _failures.pop(k, None)
    while len(_failures) > _FAIL_MAX_KEYS:
        _failures.pop(next(iter(_failures)), None)


def login_rate_limited(key: str) -> bool:
    """限流键由调用方给 IP 与 IP:用户名两把（v2.5.12）：换用户名也绕不过 IP 计数。"""
    now = time.time()
    with _fail_lock:
        _prune_failures(now)
        hits = [t for t in _failures.get(key, []) if now - t < _FAIL_WINDOW]
        if hits:
            _failures[key] = hits
        else:
            _failures.pop(key, None)
        # IP 总计数阈值放宽（家人共用出口），单账号仍 10 次
        limit = 30 if key.startswith("ip:") else 10
        return len(hits) >= limit


def note_login_failure(key: str) -> None:
    now = time.time()
    with _fail_lock:
        _prune_failures(now)
        _failures.setdefault(key, []).append(now)


def clear_login_failures(key: str) -> None:
    with _fail_lock:
        _failures.pop(key, None)


# ---------------- 用户 CRUD ----------------

_USERNAME_RE = re.compile(r"^[\w\u4e00-\u9fff][\w\u4e00-\u9fff.\-]{0,63}$")


def valid_username(name: str) -> bool:
    return bool(_USERNAME_RE.match((name or "").strip()))


def user_public(u: VlUser) -> Dict[str, Any]:
    return {
        "user_id": str(u.user_id),
        "username": u.username,
        "display_name": u.display_name or u.username,
        "role": u.role,
        "enabled": bool(u.enabled),
        "has_password": bool(u.password_hash),
        "created_at": u.created_at.isoformat() if u.created_at else None,
        "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
    }


def ensure_admin(session) -> VlUser:
    """登记唯一超级管理员 TheOne：已有 super 直接用；旧版最早的 admin 升超级管理员。"""
    admin = session.scalar(select(VlUser).where(VlUser.role == "super_admin").order_by(VlUser.created_at))
    if admin is not None:
        return admin
    legacy = session.scalar(select(VlUser).where(VlUser.role == "admin").order_by(VlUser.created_at))
    if legacy is not None:
        legacy.role = "super_admin"
        legacy.enabled = True
        session.flush()
        return legacy
    if admin is None:
        # 管理员名以页面覆盖的挂载用户名为准（TheOne），环境变量默认值不算
        name = (config.EMBY_USERNAME or "").strip()
        try:
            from ..models.schema import AppState

            row = session.get(AppState, "runtime_config")
            if row and isinstance(row.value, dict) and str(row.value.get("emby_username") or "").strip():
                name = str(row.value["emby_username"]).strip()
        except Exception:
            pass
        if not name or name == "owner":
            name = ADMIN_USERNAME
        admin = VlUser(
            username=name,
            display_name=name,
            password_hash=hash_password(config.EMBY_PASSWORD) if config.EMBY_PASSWORD else "",
            role="super_admin",
            enabled=True,
        )
        session.add(admin)
        session.flush()
    return admin


def admin_user_dict(session) -> Dict[str, Any]:
    return user_public(ensure_admin(session))


def find_user(session, username: str) -> Optional[VlUser]:
    name = (username or "").strip()
    if not name:
        return None
    rows = session.scalars(select(VlUser)).all()
    for u in rows:
        if u.username.lower() == name.lower():
            return u
    return None


def sync_super_identity(session, username: Optional[str] = None,
                        password: Optional[str] = None) -> VlUser:
    """超级管理员改自己用户名/密码（v2.4.20，老板定）。

    只改唯一 super_admin 这一行，user_id 不变，存量收藏/评分/片单/历史/
    映射/封面全部原地保留；新用户名同步 runtime_config 的 emby_username
    （挂载指南/播放器登录名同源），密码只存哈希并清掉旧明文覆盖。
    """
    admin = ensure_admin(session)
    if username is not None:
        name = (username or "").strip()
        if not valid_username(name):
            raise ValueError("用户名只能用字母数字中文._-，最长 64")
        for other in session.scalars(select(VlUser)).all():
            if other.user_id != admin.user_id and other.username.lower() == name.lower():
                raise ValueError("用户名已存在")
        old = admin.username
        admin.username = name
        if not admin.display_name or admin.display_name == old:
            admin.display_name = name
        config.EMBY_USERNAME = name
    if password is not None:
        if password and len(password) < 4:
            raise ValueError("密码至少 4 位")
        admin.password_hash = hash_password(password) if password else ""
        config.EMBY_PASSWORD = ""
    if username is not None or password is not None:
        from ..models.schema import AppState
        row = session.get(AppState, "runtime_config")
        overrides = dict(row.value) if row and isinstance(row.value, dict) else {}
        if username is not None:
            overrides["emby_username"] = admin.username
        if password is not None:
            overrides.pop("emby_password", None)
        session.merge(AppState(key="runtime_config", value=overrides))
        session.flush()
        bump_admin_cache_epoch()
    return admin


_DUMMY_HASH = ""


def authenticate(session, username: str, password: str,
                 allow_empty_password: bool = False) -> Optional[VlUser]:
    global _DUMMY_HASH
    u = find_user(session, username)
    if u is None or not u.enabled or not u.password_hash:
        # 用户不存在/停用/无密码也跑一遍 pbkdf2，防时序枚举用户名（v2.5.12）
        if not _DUMMY_HASH:
            _DUMMY_HASH = hash_password(secrets.token_hex(16))
        verify_password(password or "", _DUMMY_HASH)
        if u is None or not u.enabled:
            return None
        # SEC-02（v2.5.21）：空密码账号只允许可信网段（本机/局域网/
        # Tailscale）登录，远程一律拒绝，fail-closed。
        if password or not allow_empty_password:
            return None
    elif not verify_password(password or "", u.password_hash or ""):
        return None
    u.last_login_at = datetime.now(timezone.utc)
    return u


# ---------------- 会话 ----------------

_token_cache: Dict[str, Any] = {}
_token_cache_lock = threading.Lock()


def _token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def create_session(session, user: VlUser, kind: str = "web", device: str = "") -> str:
    token = secrets.token_urlsafe(32)
    session.add(VlSession(
        token_hash=_token_hash(token),
        user_id=user.user_id,
        kind=kind,
        device=(device or "")[:256],
        expires_at=datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS),
    ))
    session.flush()
    return token


def resolve_token(session, token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    th = _token_hash(token)
    now = time.time()
    with _token_cache_lock:
        hit = _token_cache.get(th)
        if hit and now - hit[0] < 60:
            return hit[1]
    row = session.get(VlSession, th)
    result = None
    if row is not None:
        exp = row.expires_at
        if exp is not None and exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp is None or exp > datetime.now(timezone.utc):
            u = session.get(VlUser, row.user_id)
            if u is not None and u.enabled:
                result = user_public(u)
    with _token_cache_lock:
        _token_cache[th] = (now, result)
        if len(_token_cache) > 2000:
            _token_cache.clear()
    return result


def revoke_token(session, token: str) -> None:
    if not token:
        return
    th = _token_hash(token)
    row = session.get(VlSession, th)
    if row is not None:
        session.delete(row)
    with _token_cache_lock:
        _token_cache.pop(th, None)


def revoke_user_sessions(session, user_id: uuid.UUID, keep_token: str = "") -> None:
    keep = _token_hash(keep_token) if keep_token else ""
    for row in session.scalars(select(VlSession).where(VlSession.user_id == user_id)).all():
        if keep and row.token_hash == keep:
            continue
        session.delete(row)
    with _token_cache_lock:
        _token_cache.clear()


# ---------------- 个人状态 overlay ----------------

_PERSONAL_DEFAULTS = {
    "is_favorite": False,
    "is_played": False,
    "playback_position_ticks": 0,
    "last_played_at": None,
    "personal_rating": None,
    "rewatch_worthy": False,
    "rewatch_count": 0,
    "personal_tags": [],
    "personal_note": "",
    "is_pinned": False,
    "pinned_at": None,
}


def _detached_copy(obj):
    """ORM 对象转纯属性副本：copy.copy 会共享 SQLAlchemy 状态、flush 时爆，
    用 SimpleNamespace 承载全部列值，读路径只读属性不受影响。"""
    from types import SimpleNamespace

    data = {k: v for k, v in vars(obj).items() if not k.startswith("_sa_")}
    return SimpleNamespace(**data)


def personalize_works(session, works: Iterable[Any]) -> List[Any]:
    """普通用户读作品时 overlay 个人字段到副本；管理员原样返回（零开销）。"""
    rows = list(works)
    u = current_user()
    if u is None or u.get("role") == "super_admin" or not rows:
        return rows
    uid = current_user_id()
    ids = [w.work_id for w in rows]
    states = {}
    if session is not None:
        for st in session.scalars(
            select(UserWorkState).where(UserWorkState.user_id == uid,
                                        UserWorkState.work_id.in_(ids))
        ).all():
            states[st.work_id] = st
    out = []
    for w in rows:
        cp = _detached_copy(w)
        for k, v in _PERSONAL_DEFAULTS.items():
            setattr(cp, k, list(v) if isinstance(v, list) else v)
        st = states.get(w.work_id)
        # 个人收藏意图写进副本 meta，want/loved 统一口径不串超管存量
        _meta = dict(cp.meta_json) if isinstance(getattr(cp, "meta_json", None), dict) else {}
        _meta.pop("favorite_intent", None)
        if st is not None and st.is_favorite and str(st.favorite_intent or "").strip():
            _meta["favorite_intent"] = str(st.favorite_intent).strip().lower()
        cp.meta_json = _meta
        if st is not None:
            cp.is_favorite = bool(st.is_favorite)
            cp.is_played = bool(st.is_played)
            cp.playback_position_ticks = int(st.playback_position_ticks or 0)
            cp.last_played_at = st.last_played_at
            cp.personal_rating = st.personal_rating
            cp.personal_rating_updated_at = st.personal_rating_updated_at
            cp.rewatch_worthy = bool(st.rewatch_worthy)
            cp.rewatch_count = int(st.rewatch_count or 0)
            cp.personal_tags = list(st.personal_tags or [])
            cp.personal_note = st.personal_note or ""
            cp.is_pinned = bool(st.is_pinned)
            cp.pinned_at = st.pinned_at
        out.append(cp)
    return out


def personalize_episodes(session, episodes: Iterable[Any]) -> List[Any]:
    rows = list(episodes)
    u = current_user()
    if u is None or u.get("role") == "super_admin" or not rows:
        return rows
    uid = current_user_id()
    ids = [e.episode_id for e in rows]
    states = {}
    if session is not None:
        for st in session.scalars(
            select(UserEpisodeState).where(UserEpisodeState.user_id == uid,
                                           UserEpisodeState.episode_id.in_(ids))
        ).all():
            states[st.episode_id] = st
    out = []
    for e in rows:
        cp = _detached_copy(e)
        cp.is_played = False
        cp.playback_position_ticks = 0
        cp.last_played_at = None
        st = states.get(e.episode_id)
        if st is not None:
            cp.is_played = bool(st.is_played)
            cp.playback_position_ticks = int(st.playback_position_ticks or 0)
            cp.last_played_at = st.last_played_at
        out.append(cp)
    return out


def get_work_state(session, work_id: uuid.UUID) -> UserWorkState:
    uid = current_user_id()
    st = session.get(UserWorkState, (uid, work_id))
    if st is None:
        st = UserWorkState(user_id=uid, work_id=work_id)
        session.add(st)
        session.flush()
    return st


def get_episode_state(session, episode_id: uuid.UUID) -> UserEpisodeState:
    uid = current_user_id()
    st = session.get(UserEpisodeState, (uid, episode_id))
    if st is None:
        st = UserEpisodeState(user_id=uid, episode_id=episode_id)
        session.add(st)
        session.flush()
    return st


