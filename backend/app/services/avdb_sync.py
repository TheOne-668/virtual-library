"""AVDB 订阅中心集成服务（AV 独立域专属，与 MoviePilot 彻底双轨隔离）。

职责：
1. 在 sources 表中以 kind="avdb", role="integration", default_sync_domain="av",
   scan_enabled=False, playback_enabled=False 保存配置，密码加密存储不回显明文；
2. 同步 AVDB 订阅列表至 AppState 缓存，并与 VL 自身的 av_work_meta 按番号主码交叉关联，
   产出极简两轴视图（资产轴：飞牛 AV 基本盘可播 / 115 仅记账 / 未入库 × 订阅轴：AVDB 订阅状态）；
3. 透传 AVDB 上游 JavDB 登录状态告警（如登录失效、同步暂停）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.avdb.client import AvdbApiError, AvdbClient
from app.domain.types import AssetState, SourceRole, SubscriptionState, SyncDomain
from app.models.schema import AppState, AvWorkMeta, Source, Work

AVDB_SOURCE_NAME = "AVDB订阅中心"
AVDB_CACHE_KEY = "avdb_subscriptions_cache"


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_avdb_source(session: Session) -> Source | None:
    return session.scalar(select(Source).where(Source.kind == "avdb"))


def get_avdb_public_config(session: Session) -> dict[str, Any]:
    src = get_avdb_source(session)
    if src is None:
        return {
            "configured": False,
            "name": AVDB_SOURCE_NAME,
            "base_url": "",
            "username": "",
            "has_password": False,
            "enabled": False,
            "health_status": "unconfigured",
            "last_success_at": None,
            "last_error": "",
        }
    cfg = src.config_json if isinstance(src.config_json, dict) else {}
    return {
        "configured": bool((src.base_url or "").strip() and (cfg.get("username") or "").strip()),
        "source_id": str(src.source_id),
        "name": str(src.name or AVDB_SOURCE_NAME),
        "base_url": str(src.base_url or ""),
        "username": str(cfg.get("username") or ""),
        "has_password": bool(cfg.get("password_enc")),
        "enabled": bool(src.enabled),
        "health_status": str(src.health_status or "unknown"),
        "last_success_at": src.last_success_at.isoformat() if src.last_success_at else None,
        "last_error": str(src.last_error or ""),
    }


def _build_client(src: Source) -> AvdbClient:
    from app.services.provider_credentials import decrypt_password

    cfg = src.config_json if isinstance(src.config_json, dict) else {}
    username = str(cfg.get("username") or "").strip()
    enc = str(cfg.get("password_enc") or "")
    password = decrypt_password(enc) if enc else ""
    return AvdbClient(base_url=str(src.base_url or ""), username=username, password=password)


def save_avdb_config(
    session: Session,
    *,
    base_url: str,
    username: str,
    password: str | None = None,
    enabled: bool = True,
    test_login: bool = True,
) -> dict[str, Any]:
    from app.services.provider_credentials import decrypt_password, encrypt_password

    clean_url = str(base_url or "").strip().rstrip("/")
    clean_user = str(username or "").strip()
    if not clean_url or not clean_user:
        raise ValueError("请填写 AVDB 地址和用户名")

    src = get_avdb_source(session)
    existing_cfg = dict(src.config_json or {}) if (src and isinstance(src.config_json, dict)) else {}
    if password is not None and password != "":
        raw_pw = password
        pw_enc = encrypt_password(password)
    else:
        pw_enc = str(existing_cfg.get("password_enc") or "")
        raw_pw = decrypt_password(pw_enc) if pw_enc else ""

    account_status: dict[str, Any] = {}
    health = "unknown"
    last_err = ""
    if test_login:
        cli = AvdbClient(base_url=clean_url, username=clean_user, password=raw_pw)
        try:
            cli.login()
            account_status = cli.get_javdb_account_status()
            health = "ok" if account_status.get("javdb_logged_in") else "degraded"
            last_err = str(account_status.get("warning") or "")
        except AvdbApiError as exc:
            raise ValueError(str(exc)) from exc

    cfg = {
        **existing_cfg,
        "username": clean_user,
        "password_enc": pw_enc,
        "javdb_account": account_status,
    }
    if src is None:
        src = Source(
            kind="avdb",
            role=SourceRole.INTEGRATION.value,
            default_sync_domain=SyncDomain.AV.value,
            name=AVDB_SOURCE_NAME,
            base_url=clean_url,
            secret_ref="db:avdb_oauth2",
            enabled=bool(enabled),
            scan_enabled=False,
            playback_enabled=False,
            is_default_base=False,
            config_json=cfg,
            health_status=health,
            last_error=last_err,
        )
        session.add(src)
    else:
        src.role = SourceRole.INTEGRATION.value
        src.default_sync_domain = SyncDomain.AV.value
        src.base_url = clean_url
        src.enabled = bool(enabled)
        src.scan_enabled = False
        src.playback_enabled = False
        src.is_default_base = False
        src.config_json = cfg
        src.health_status = health
        src.last_error = last_err
    session.commit()  # C22 短事务：配置先落库提交，再调 sync_avdb_subscriptions 走网络
    if bool(enabled) and test_login:
        try:
            sync_avdb_subscriptions(session)
            session.commit()
        except Exception:
            session.rollback()
    return {
        "ok": True,
        "config": get_avdb_public_config(session),
        "javdb_account": account_status,
    }


def _is_waiting_resource_msg(err: str) -> bool:
    """区分 AVDB 正常的「等发售/暂无符合条件的资源」与真正报错（网络/登录/下载器故障）。"""
    s = str(err or "").strip()
    if not s:
        return True
    benign_hints = ("暂无符合条件", "暂无资源", "未找到符合条件", "尚未发售", "未发售", "暂无磁力", "暂无可下载")
    return any(h in s for h in benign_hints)


def _format_avdb_cover_url(raw_url: str, *, number: str = "", work_id: str = "") -> str:
    """将 AVDB 原始外链封面统一转为本机代理或本地已入库 AV 海报，彻底解决浏览器直连裂图。"""
    import urllib.parse as _up

    wid = str(work_id or "").strip()
    if wid:
        return f"/AV/emby/Items/{wid.replace('-', '')}/Images/Primary?raw=1"
    u = str(raw_url or "").strip()
    if not u:
        return ""
    if u.startswith("/api/v1/persons/avdb-image") or u.startswith("/AV/emby/"):
        return u
    if u.startswith(("http://", "https://", "/")):
        return f"/api/v1/persons/avdb-image?url={_up.quote(u, safe='')}&number={_up.quote(str(number or '').strip().upper(), safe='')}"
    return ""


def _format_avdb_avatar_url(raw_url: str, *, actor_name: str = "") -> str:
    """将 AVDB 女优头像外链统一转为本机 AV 代理地址，避免跨站防盗链裂图。"""
    import urllib.parse as _up

    u = str(raw_url or "").strip()
    if not u:
        return ""
    if u.startswith("/api/v1/persons/avdb-image") or u.startswith("/AV/emby/"):
        return u
    if u.startswith(("http://", "https://", "/")):
        return f"/api/v1/persons/avdb-image?url={_up.quote(u, safe='')}&number={_up.quote(str(actor_name or '').strip(), safe='')}"
    return ""


def _enrich_avdb_actor_items(session: Session, raw_actors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将 AVDB 女优订阅与本地 AV 账本交叉统计已入库部数，并规范化头像代理地址。"""
    owned_by_actor: dict[str, int] = {}
    for m in session.scalars(select(AvWorkMeta)).all():
        for nm in (m.actresses or []):
            k = str(nm or "").strip().lower()
            if k:
                owned_by_actor[k] = owned_by_actor.get(k, 0) + 1

    out: list[dict[str, Any]] = []
    for row in raw_actors:
        if not isinstance(row, dict):
            continue
        aname = str(row.get("actor_name") or row.get("name") or "").strip()
        aid = str(row.get("actor_id") or "").strip()
        raw_err = str(row.get("last_error") or "").strip()
        is_active = bool(row.get("active", True))
        if raw_err and not _is_waiting_resource_msg(raw_err):
            sub_state = SubscriptionState.SOURCE_ERROR.value
        elif not is_active:
            sub_state = SubscriptionState.PAUSED.value
        else:
            sub_state = SubscriptionState.ACTIVE.value
        out.append({
            "id": row.get("id"),
            "actor_id": aid,
            "actor_name": aname or aid,
            "avatar_url": _format_avdb_avatar_url(str(row.get("avatar_url") or row.get("avatar") or ""), actor_name=aname or aid),
            "mode": str(row.get("mode") or "priority"),
            "quality": str(row.get("quality") or "hd"),
            "require_cnsub": bool(row.get("require_cnsub")),
            "uncensored_mode": row.get("uncensored_mode"),
            "active": is_active,
            "completed": bool(row.get("completed", False)),
            "last_checked_at": row.get("last_checked_at"),
            "last_error": raw_err,
            "owned_count": int(owned_by_actor.get(aname.lower(), 0)) if aname else 0,
            "movie_count": int(row.get("movie_count") or row.get("subscribed_count") or 0),
            "subscription_state": sub_state,
        })
    return out


def _enrich_avdb_items(session: Session, raw_active: list[dict[str, Any]], raw_completed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按番号主码关联 VL 本地 av_work_meta，补齐资产轴与订阅轴双轴状态。"""
    av_by_code: dict[str, AvWorkMeta] = {}
    for m in session.scalars(select(AvWorkMeta).where(AvWorkMeta.canonical_code != "")).all():
        av_by_code[str(m.canonical_code or "").upper()] = m
    # v3.5.10：按番号关联本地 Work.rating，订阅卡右上角显示 JavDB 评分（无分保持 None）
    rating_by_code: dict[str, float] = {}
    for code_u, rating in session.execute(
        select(AvWorkMeta.canonical_code, Work.rating)
        .join(Work, Work.work_id == AvWorkMeta.work_id)
        .where(AvWorkMeta.canonical_code != "", Work.rating.is_not(None))
    ).all():
        if rating:
            rating_by_code[str(code_u or "").upper()] = float(rating)

    out: list[dict[str, Any]] = []

    def _pack(row: dict[str, Any], *, is_completed: bool) -> dict[str, Any]:
        code = str(row.get("number") or "").strip().upper()
        meta = av_by_code.get(code)
        if meta is not None:
            asset_state = AssetState.OWNED_PLAYABLE.value if meta.is_playable else AssetState.LEDGER_ONLY.value
            work_id = str(meta.work_id)
        else:
            asset_state = AssetState.UNTRACKED.value
            work_id = ""
        raw_err = str(row.get("last_error") or "").strip()
        if is_completed:
            sub_state = SubscriptionState.COMPLETED.value
        elif raw_err and not _is_waiting_resource_msg(raw_err):
            sub_state = SubscriptionState.SOURCE_ERROR.value
        elif row.get("active", True) is False:
            sub_state = SubscriptionState.PAUSED.value
        else:
            sub_state = SubscriptionState.ACTIVE.value
        return {
            "id": row.get("id"),
            "movie_id": str(row.get("movie_id") or ""),
            "number": code,
            "title": str(row.get("title") or code),
            "cover_url": _format_avdb_cover_url(str(row.get("cover_url") or ""), number=code, work_id=work_id),
            "release_date": str(row.get("release_date") or ""),
            "mode": str(row.get("mode") or "priority"),
            "quality": str(row.get("quality") or "hd"),
            "require_cnsub": bool(row.get("require_cnsub")),
            "uncensored_mode": row.get("uncensored_mode"),
            "active": bool(row.get("active", True)) and not is_completed,
            "completed": is_completed,
            "last_checked_at": row.get("last_checked_at"),
            "last_downloaded_at": row.get("last_downloaded_at"),
            "last_error": raw_err,
            "last_resource_name": str(row.get("last_resource_name") or ""),
            "work_id": work_id,
            "rating": rating_by_code.get(code),
            "asset_state": asset_state,
            "subscription_state": sub_state,
        }

    for r in raw_active:
        out.append(_pack(r, is_completed=False))
    for r in raw_completed:
        out.append(_pack(r, is_completed=True))
    return out


def sync_avdb_subscriptions(session: Session) -> dict[str, Any]:
    src = get_avdb_source(session)
    if src is None or not (src.base_url or "").strip():
        return {"ok": False, "configured": False, "error": "尚未配置 AVDB 订阅中心"}
    if not src.enabled:
        return {"ok": False, "configured": True, "error": "AVDB 订阅中心已禁用"}

    cli = _build_client(src)
    src_id = src.source_id
    # C22 短事务：AVDB HTTP 登录与分页拉取前结束读事务，防 60s idle-in-transaction 杀连接
    if not session.new and not session.dirty and not session.deleted:
        session.rollback()
    try:
        cli.login()
        account_status = cli.get_javdb_account_status()
        raw = cli.list_subscriptions()
    except AvdbApiError as exc:
        src = session.get(Source, src_id) or src
        src.health_status = "error"
        src.last_error = str(exc)
        session.flush()
        return {"ok": False, "configured": True, "error": str(exc)}

    raw_actors: list[dict[str, Any]] = []
    actor_total = 0
    try:
        raw_a = cli.list_actor_subscriptions()
        raw_actors = list(raw_a.get("items") or [])
        actor_total = int(raw_a.get("total") or len(raw_actors))
    except AvdbApiError:
        raw_actors = []
        actor_total = 0

    src = session.get(Source, src_id) or src

    items = _enrich_avdb_items(session, raw["active_items"], raw["completed_items"])
    actor_items = _enrich_avdb_actor_items(session, raw_actors)
    now_iso = _utcnow_iso()
    counts = {
        "active_total": int(raw["active_total"]),
        "completed_total": int(raw["completed_total"]),
        "loaded_items": len(items),
        "owned_playable": sum(1 for x in items if x["asset_state"] == AssetState.OWNED_PLAYABLE.value),
        "ledger_only": sum(1 for x in items if x["asset_state"] == AssetState.LEDGER_ONLY.value),
        "untracked": sum(1 for x in items if x["asset_state"] == AssetState.UNTRACKED.value),
        "paused": sum(1 for x in items if x["subscription_state"] == SubscriptionState.PAUSED.value),
        "error": sum(1 for x in items if x["subscription_state"] == SubscriptionState.SOURCE_ERROR.value),
        "actor_total": max(actor_total, len(actor_items)),
        "actor_active": sum(1 for x in actor_items if x["subscription_state"] == SubscriptionState.ACTIVE.value),
        "actor_paused": sum(1 for x in actor_items if x["subscription_state"] == SubscriptionState.PAUSED.value),
    }
    payload = {
        "configured": True,
        "synced_at": now_iso,
        "javdb_account": account_status,
        "counts": counts,
        "items": items,
        "actor_items": actor_items,
    }
    session.merge(AppState(key=AVDB_CACHE_KEY, value=payload))
    src.health_status = "ok" if account_status.get("javdb_logged_in") else "degraded"
    src.last_success_at = datetime.now(timezone.utc)
    src.last_error = str(account_status.get("warning") or "")
    cfg = dict(src.config_json or {}) if isinstance(src.config_json, dict) else {}
    cfg["javdb_account"] = account_status
    src.config_json = cfg
    session.flush()
    return {"ok": True, **payload}


def get_cached_avdb_subscriptions(session: Session) -> dict[str, Any]:
    cfg = get_avdb_public_config(session)
    row = session.get(AppState, AVDB_CACHE_KEY)
    if row and isinstance(row.value, dict):
        data = dict(row.value)
        # 兼容历史缓存：实时规范化封面代理 URL 与等种状态，无需用户手动重同步即可立刻生效
        norm_items = []
        err_cnt = 0
        for raw_it in (data.get("items") or []):
            if not isinstance(raw_it, dict):
                continue
            it = dict(raw_it)
            it["cover_url"] = _format_avdb_cover_url(
                str(it.get("cover_url") or ""),
                number=str(it.get("number") or ""),
                work_id=str(it.get("work_id") or ""),
            )
            if not it.get("completed") and it.get("subscription_state") == SubscriptionState.SOURCE_ERROR.value:
                if _is_waiting_resource_msg(str(it.get("last_error") or "")):
                    it["subscription_state"] = SubscriptionState.PAUSED.value if it.get("active") is False else SubscriptionState.ACTIVE.value
            if it.get("subscription_state") == SubscriptionState.SOURCE_ERROR.value:
                err_cnt += 1
            norm_items.append(it)
        data["items"] = norm_items
        norm_actors = []
        for raw_a in (data.get("actor_items") or []):
            if not isinstance(raw_a, dict):
                continue
            a = dict(raw_a)
            a["avatar_url"] = _format_avdb_avatar_url(
                str(a.get("avatar_url") or ""),
                actor_name=str(a.get("actor_name") or a.get("actor_id") or ""),
            )
            norm_actors.append(a)
        data["actor_items"] = norm_actors
        if isinstance(data.get("counts"), dict):
            c = dict(data["counts"])
            c["error"] = err_cnt
            c.setdefault("actor_total", len(norm_actors))
            c.setdefault("actor_active", sum(1 for x in norm_actors if x.get("subscription_state") == SubscriptionState.ACTIVE.value))
            c.setdefault("actor_paused", sum(1 for x in norm_actors if x.get("subscription_state") == SubscriptionState.PAUSED.value))
            data["counts"] = c
        data["configured"] = cfg["configured"]
        data["config"] = cfg
        return data
    return {
        "configured": cfg["configured"],
        "config": cfg,
        "synced_at": None,
        "javdb_account": {},
        "counts": {
            "active_total": 0,
            "completed_total": 0,
            "loaded_items": 0,
            "owned_playable": 0,
            "ledger_only": 0,
            "untracked": 0,
            "paused": 0,
            "error": 0,
            "actor_total": 0,
            "actor_active": 0,
            "actor_paused": 0,
        },
        "items": [],
        "actor_items": [],
    }


def push_av_subscription_to_avdb(
    session: Session,
    *,
    number: str,
    movie_id: str = "",
    title: str = "",
    require_cnsub: bool = True,
    uncensored_mode: str | None = "allow",
    mode: str = "priority",
) -> dict[str, Any]:
    src = get_avdb_source(session)
    if src is None or not src.enabled:
        raise ValueError("AVDB 订阅中心未配置或已禁用")
    cli = _build_client(src)
    res = cli.create_subscription(
        number=number,
        movie_id=movie_id,
        title=title,
        require_cnsub=require_cnsub,
        uncensored_mode=uncensored_mode or "allow",
        mode=mode or "priority",
    )
    # 乐观写入本地缓存，便于列表立即回显已订阅状态
    try:
        row = session.get(AppState, AVDB_CACHE_KEY)
        if row and isinstance(row.value, dict):
            data = dict(row.value)
            items = list(data.get("items") or [])
            code_u = str(number or "").strip().upper()
            if code_u and not any(str(x.get("number") or "").upper() == code_u and not x.get("completed") for x in items):
                new_id = None
                if isinstance(res, dict):
                    d_inner = res.get("data") if isinstance(res.get("data"), dict) else res
                    new_id = d_inner.get("id")
                items.insert(0, {
                    "id": new_id or code_u,
                    "number": code_u,
                    "movie_id": movie_id or code_u,
                    "title": title or code_u,
                    "require_cnsub": bool(require_cnsub),
                    "completed": False,
                    "subscription_state": "active",
                    "asset_state": "untracked",
                })
                data["items"] = items
                row.value = data
                session.flush()
    except Exception:
        pass
    return {"ok": True, "number": number.upper(), "avdb_response": res}


def maybe_auto_subscribe_on_favorite(session: Session, work: Work) -> dict[str, Any]:
    """v3.5.10 哥哥定：AV 模式收藏作品，库里没资源自动加入订阅。

    - 仅 AV 域（classification_state == "av"）且未入库可播（is_playable=False）触发；
    - 走现有 AVDB 订阅链，口径与订阅中心一致：要中字、自动优先级、优先无码
      （require_cnsub=True, uncensored_mode="allow", mode="priority"）；
    - 已有活跃订阅不重复加；取消收藏不连带取消订阅（本函数只在收藏时调用）；
    - 失败不静默：返回 auto_subscribe_error 供前端明确提示，收藏本身不受影响。
    """
    if str(getattr(work, "classification_state", "") or "") != "av":
        return {}
    meta = session.get(AvWorkMeta, work.work_id)
    if meta is None or meta.is_playable:
        return {}
    code = str(meta.canonical_code or "").strip().upper()
    if not code:
        return {"auto_subscribe_error": "该作品无番号，无法自动加入 AVDB 订阅"}
    try:
        for ai in (get_cached_avdb_subscriptions(session).get("items") or []):
            if not ai.get("completed") and str(ai.get("number") or "").strip().upper() == code:
                return {"auto_subscribed": False, "already_subscribed": True,
                        "auto_subscribe_number": code}
    except Exception:
        pass
    try:
        push_av_subscription_to_avdb(
            session,
            number=code,
            title=str(work.canonical_title or code),
            require_cnsub=True,
            uncensored_mode="allow",
            mode="priority",
        )
    except Exception as exc:
        return {"auto_subscribe_error": str(exc), "auto_subscribe_number": code}
    return {"auto_subscribed": True, "auto_subscribe_number": code}


def delete_av_subscription_from_avdb(session: Session, number: str) -> dict[str, Any]:
    """按番号取消 AVDB 中的订阅（先在缓存找 ID，找不到再实时拉 AVDB 活跃订阅匹配）。"""
    code_u = str(number or "").strip().upper()
    if not code_u:
        raise ValueError("番号不能为空")
    src = get_avdb_source(session)
    if src is None or not src.enabled:
        raise ValueError("AVDB 订阅中心未配置或已禁用")
    cli = _build_client(src)

    sub_id = None
    row = session.get(AppState, AVDB_CACHE_KEY)
    if row and isinstance(row.value, dict):
        for it in row.value.get("items") or []:
            if str(it.get("number") or "").strip().upper() == code_u and not it.get("completed"):
                if it.get("id") is not None:
                    sub_id = it.get("id")
                    break
    if sub_id is None:
        live = cli.list_subscriptions(max_pages=10, page_size=100)
        for it in live.get("active_items") or []:
            if str(it.get("number") or "").strip().upper() == code_u and it.get("id") is not None:
                sub_id = it.get("id")
                break
    if sub_id is None:
        return {"ok": False, "number": code_u, "message": "AVDB 活跃订阅列表中未找到该番号"}

    res = cli.delete_subscription(sub_id)
    if row and isinstance(row.value, dict):
        data = dict(row.value)
        items = [x for x in (data.get("items") or []) if str(x.get("number") or "").strip().upper() != code_u or x.get("completed")]
        data["items"] = items
        counts = dict(data.get("counts") or {})
        counts["active_total"] = sum(1 for x in items if not x.get("completed"))
        data["counts"] = counts
        row.value = data
        session.flush()
    return {"ok": True, "number": code_u, "deleted_id": sub_id, "avdb_response": res}


def push_av_actor_subscription_to_avdb(
    session: Session,
    *,
    actor_name: str,
    actor_id: str = "",
    avatar_url: str = "",
    require_cnsub: bool = True,
    uncensored_mode: str | None = "allow",
    mode: str = "priority",
) -> dict[str, Any]:
    """向 AVDB 提交女优（人物）订阅，并乐观写入本地缓存。"""
    src = get_avdb_source(session)
    if src is None or not src.enabled:
        raise ValueError("AVDB 订阅中心未配置或已禁用")
    nm = str(actor_name or "").strip()
    if not nm and not str(actor_id or "").strip():
        raise ValueError("女优姓名不能为空")
    cli = _build_client(src)
    res = cli.create_actor_subscription(
        actor_name=nm,
        actor_id=actor_id,
        avatar_url=avatar_url,
        require_cnsub=require_cnsub,
        uncensored_mode=uncensored_mode or "allow",
        mode=mode or "priority",
    )
    try:
        row = session.get(AppState, AVDB_CACHE_KEY)
        if row and isinstance(row.value, dict):
            data = dict(row.value)
            actors = list(data.get("actor_items") or [])
            d_inner = res.get("data") if isinstance(res, dict) and isinstance(res.get("data"), dict) else (res if isinstance(res, dict) else {})
            new_id = d_inner.get("id") or nm
            eff_aid = str(d_inner.get("actor_id") or actor_id or "")
            eff_name = str(d_inner.get("actor_name") or nm or eff_aid)
            eff_avatar = _format_avdb_avatar_url(str(d_inner.get("avatar_url") or avatar_url or ""), actor_name=eff_name)
            if not any(
                (eff_aid and str(x.get("actor_id") or "") == eff_aid)
                or (eff_name and str(x.get("actor_name") or "").lower() == eff_name.lower())
                for x in actors
            ):
                owned_cnt = 0
                for m in session.scalars(select(AvWorkMeta)).all():
                    if any(str(a or "").strip().lower() == eff_name.lower() for a in (m.actresses or [])):
                        owned_cnt += 1
                actors.insert(0, {
                    "id": new_id,
                    "actor_id": eff_aid,
                    "actor_name": eff_name,
                    "avatar_url": eff_avatar,
                    "mode": mode or "priority",
                    "quality": "hd",
                    "require_cnsub": bool(require_cnsub),
                    "uncensored_mode": uncensored_mode or "allow",
                    "active": True,
                    "completed": False,
                    "last_checked_at": None,
                    "last_error": "",
                    "owned_count": owned_cnt,
                    "movie_count": 0,
                    "subscription_state": SubscriptionState.ACTIVE.value,
                })
                data["actor_items"] = actors
                counts = dict(data.get("counts") or {})
                counts["actor_total"] = len(actors)
                counts["actor_active"] = sum(1 for x in actors if x.get("subscription_state") == SubscriptionState.ACTIVE.value)
                data["counts"] = counts
                row.value = data
                session.flush()
    except Exception:
        pass
    return {"ok": True, "actor_name": nm or actor_id, "avdb_response": res}


def delete_av_actor_subscription_from_avdb(session: Session, target: str) -> dict[str, Any]:
    """按订阅 ID、actor_id 或女优姓名取消 AVDB 中的人物订阅。"""
    key = str(target or "").strip()
    if not key:
        raise ValueError("人物订阅标识不能为空")
    src = get_avdb_source(session)
    if src is None or not src.enabled:
        raise ValueError("AVDB 订阅中心未配置或已禁用")
    cli = _build_client(src)

    sub_id = None
    matched_name = key
    row = session.get(AppState, AVDB_CACHE_KEY)
    if row and isinstance(row.value, dict):
        for it in row.value.get("actor_items") or []:
            if (
                str(it.get("id") or "") == key
                or str(it.get("actor_id") or "") == key
                or str(it.get("actor_name") or "").strip().lower() == key.lower()
            ):
                if it.get("id") is not None:
                    sub_id = it.get("id")
                    matched_name = str(it.get("actor_name") or key)
                    break
    if sub_id is None:
        if key.isdigit():
            sub_id = key
        else:
            live = cli.list_actor_subscriptions(max_pages=10, page_size=100)
            for it in live.get("items") or []:
                if (
                    str(it.get("id") or "") == key
                    or str(it.get("actor_id") or "") == key
                    or str(it.get("actor_name") or "").strip().lower() == key.lower()
                ):
                    if it.get("id") is not None:
                        sub_id = it.get("id")
                        matched_name = str(it.get("actor_name") or key)
                        break
    if sub_id is None:
        return {"ok": False, "target": key, "message": "AVDB 人物订阅列表中未找到该女优"}

    res = cli.delete_actor_subscription(sub_id)
    if row and isinstance(row.value, dict):
        data = dict(row.value)
        actors = [
            x for x in (data.get("actor_items") or [])
            if str(x.get("id") or "") != str(sub_id)
            and str(x.get("actor_name") or "").strip().lower() != matched_name.lower()
        ]
        data["actor_items"] = actors
        counts = dict(data.get("counts") or {})
        counts["actor_total"] = len(actors)
        counts["actor_active"] = sum(1 for x in actors if x.get("subscription_state") == SubscriptionState.ACTIVE.value)
        counts["actor_paused"] = sum(1 for x in actors if x.get("subscription_state") == SubscriptionState.PAUSED.value)
        data["counts"] = counts
        row.value = data
        session.flush()
    return {"ok": True, "target": matched_name, "deleted_id": sub_id, "avdb_response": res}
