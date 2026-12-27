"""MP 订阅中心 → Virtual Library 单向同步（只增不减）。

触发方式（老板 2026-12-14 定）：
1. 每小时定时（worker 调用，trigger="scheduled"）
2. 事件触发及时同步（MpTtdLink 监听 MP 订阅/整理事件 → POST webhook，
   本模块 coalesce 合并并发触发，trigger="event"）
另有管理台手动按钮（trigger="manual"）。

口径：缺集 = 订阅 total − 虚拟服已登记有资源的集数（不采 MP lack_episode）；
未入库建 intent 作品；MP 删订阅只标 ended 并移出「订阅中心」片单，资产不动；
不回写 MP、不触发下载/转存/扣积分、不参与线路排序。
"""
import threading
import time
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select

from ..connectors.moviepilot import MoviePilotConnector
from ..core import config
from ..db.session import Session
from ..models.schema import (
    AppState,
    AuditEvent,
    Collection,
    CollectionItem,
    Episode,
    IntakeRecord,
    ResourceEpisodeLink,
    ResourceVersion,
    Source,
    SubscriptionIntent,
    SyncRun,
    SyncRunStatus,
    Tombstone,
    Work,
    utcnow,
)
from .sync_engine import _find_or_create_work
from .base_filter import without_base_filter

MP_SOURCE_NAME = "MoviePilot订阅中心"
MP_COLLECTION_NAME = "订阅中心"

_lock = threading.Lock()
_pending_trigger: Optional[str] = None


def _owned_episode_count(s, work: Work, season: Optional[int] = None) -> int:
    """已登记且有 current 资源的集数；MP total 是订阅季总集数，故按季统计。

    订阅季统计为 0 但全剧有资源时回退全剧口径（季号对不齐的长篇国漫）。
    """
    def _count(season_filter):
        stmt = (
            select(func.count(func.distinct(ResourceEpisodeLink.episode_id)))
            .join(ResourceVersion, ResourceVersion.resource_id == ResourceEpisodeLink.resource_id)
            .join(Episode, Episode.episode_id == ResourceEpisodeLink.episode_id)
            .where(Episode.work_id == work.work_id, ResourceVersion.availability == "current")
        )
        if season_filter is not None:
            stmt = stmt.where(Episode.season_number == season_filter)
        return int(s.scalar(stmt) or 0)

    if season:
        by_season = _count(int(season))
        if by_season:
            return by_season
    return _count(None)


def _has_current_resource(s, work: Work) -> bool:
    cnt = s.scalar(
        select(func.count(ResourceVersion.resource_id)).where(
            ResourceVersion.work_id == work.work_id,
            ResourceVersion.availability == "current",
        )
    )
    return bool(cnt)


def _state_label(state: str, lack_calc: int, total: int, media_type: str) -> str:
    if state == "S":
        return "已暂停"
    if media_type == "tv" and total > 0 and lack_calc <= 0:
        return "已完结"
    return "追更中" if media_type == "tv" else "订阅中"


def subscription_scope(detail=None, category: str = "") -> str:
    """订阅来源档：midnight=午夜加入 / regular=常规加入（v2.5.9 对称标记）。

    显式标记优先于作品大类：午夜加入的非午夜大类作品只进午夜/全库，
    常规加入的午夜大类作品只进常规/全库。无标记存量按大类回退
    （午夜大类->midnight，其余->regular），与回填口径一致。
    兼容 v2.5.8 的 vl_adult_mode=only，并新增 vl_scope + exclude 对称值。
    """
    d = detail or {}
    scope = str(d.get("vl_scope") or "").strip().lower()
    if scope in ("midnight", "regular"):
        return scope
    am = str(d.get("vl_adult_mode") or "").strip().lower()
    if am in ("only", "midnight"):
        return "midnight"
    if am in ("exclude", "regular"):
        return "regular"
    if str(category or "") == "午夜剧场":
        return "midnight"
    if category:
        return "regular"
    return "regular"


def _apply_subscription_scope(detail: dict, scope: str) -> dict:
    scope = "midnight" if scope == "midnight" else "regular"
    detail["vl_scope"] = scope
    detail["vl_adult_mode"] = "only" if scope == "midnight" else "exclude"
    return detail


def _scope_for_push(adult_mode, work) -> str:
    am = str(adult_mode or "").strip().lower()
    if am == "only":
        return "midnight"
    if am == "exclude":
        return "regular"
    return subscription_scope(None, getattr(work, "primary_category", "") or "")


def backfill_subscription_scopes(session) -> Dict[str, int]:
    """存量订阅回填来源标记：已有显式标记只规范化，无标记按大类回填。"""
    counts = {"total": 0, "midnight": 0, "regular": 0, "backfilled": 0, "normalized": 0}
    for intent in session.scalars(select(SubscriptionIntent)).all():
        counts["total"] += 1
        d = dict(intent.detail or {})
        had_scope = str(d.get("vl_scope") or "").strip().lower() in ("midnight", "regular")
        had_mark = had_scope or str(d.get("vl_adult_mode") or "").strip().lower() in (
            "only", "exclude", "midnight", "regular")
        w = session.get(Work, intent.work_id) if intent.work_id else None
        scope = subscription_scope(d, getattr(w, "primary_category", "") or "")
        counts[scope] += 1
        before = (d.get("vl_scope"), d.get("vl_adult_mode"))
        _apply_subscription_scope(d, scope)
        if (d.get("vl_scope"), d.get("vl_adult_mode")) != before:
            intent.detail = d
            if had_mark:
                counts["normalized"] += 1
            else:
                counts["backfilled"] += 1
    return counts


@without_base_filter
def sync_mp_subscriptions(trigger: str = "manual") -> Dict[str, Any]:
    """执行一轮同步；并发调用合并为一轮后补跑一轮。"""
    global _pending_trigger
    if not _lock.acquire(blocking=False):
        _pending_trigger = trigger
        return {"ok": True, "queued": True, "trigger": trigger}
    try:
        result = _sync_once(trigger)
        while _pending_trigger:
            nxt, _pending_trigger = _pending_trigger, None
            result = _sync_once(nxt)
        invalidate_mp_subscriptions_cache()
        try:
            from .watch_queue import invalidate_watch_queue_cache
            # MP 同步可新建作品/改订阅状态，属结构性变更：显式级联快照
            invalidate_watch_queue_cache(cascade_snapshot=True)
        except Exception:
            pass
        try:
            from .perf_cache import warm_startup_caches
            warm_startup_caches()  # 同步后后台预热，首访不吃冷重算
        except Exception:
            pass
        return result
    finally:
        _lock.release()


def start_async_mp_sync(trigger: str = "event") -> Dict[str, Any]:
    """事件触发入口：后台线程跑，立即返回（webhook 不阻塞 MP）。"""
    t = threading.Thread(target=lambda: sync_mp_subscriptions(trigger), daemon=True)
    t.start()
    return {"ok": True, "accepted": True, "trigger": trigger}


def push_work_to_mp_subscribe(
    session,
    work: Work,
    season: Optional[int] = None,
    actor: str = "manual",
    adult_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """将指定缺源作品推送至 MoviePilot 创建订阅（带防重校验 + 审计日志 + 异步刷新订阅中心）。"""
    from .classifier import is_av_visible

    if work is None or is_av_visible(work):
        raise ValueError("AV 独立域作品严禁推送至 MoviePilot（请使用 AVDB 订阅中心）")
    if not (config.MP_BASE_URL and config.MP_API_TOKEN):
        raise RuntimeError("尚未配置 MoviePilot 地址或 API Token")
    existing = session.scalar(
        select(SubscriptionIntent).where(
            SubscriptionIntent.work_id == work.work_id,
            SubscriptionIntent.status != "ended",
        )
    )
    if existing:
        # v2.5.23 哥哥定：订阅 scope 保留首次加入档，后续从另一档推送
        # 不改档；仅存量无显式标记时才按本次推送补打。
        d = dict(existing.detail or {})
        if str(d.get("vl_scope") or "").strip().lower() not in ("midnight", "regular"):
            _apply_subscription_scope(d, _scope_for_push(adult_mode, work))
            existing.detail = d
            session.commit()
        invalidate_mp_subscriptions_cache()
        return {"ok": True, "already_subscribed": True, "message": "该作品已在 MoviePilot 订阅列表中"}

    conn = MoviePilotConnector()
    try:
        tid = int(work.tmdb_id) if (work.tmdb_id and str(work.tmdb_id).strip().isdigit()) else None
        eff_season = int(season) if (work.media_type == "tv" and season and int(season) >= 1) else (1 if work.media_type == "tv" else None)
        res = conn.add_subscription(
            name=work.canonical_title or work.original_title or "",
            media_type=work.media_type,
            year=str(work.year or ""),
            tmdb_id=tid,
            douban_id=str(work.douban_id or ""),
            season=eff_season,
        )
    finally:
        conn.close()

    msg = str(res.get("message") or "")
    already = (not res.get("success")) and ("已存在" in msg or "exist" in msg.lower())
    ok = bool(res.get("success") or already)
    session.add(
        AuditEvent(
            kind="mp_subscribe_push",
            actor=actor,
            detail={
                "work_id": str(work.work_id),
                "title": work.canonical_title,
                "tmdb_id": work.tmdb_id,
                "media_type": work.media_type,
                "season": season,
                "ok": ok,
                "already_subscribed": already,
                "message": msg[:200],
            },
        )
    )
    if ok:
        # 同步落本地订阅记录：详情按钮/订阅中心立即正确，不等异步同步周期
        intent = session.scalar(select(SubscriptionIntent).where(
            SubscriptionIntent.tmdb_id == str(work.tmdb_id or ""),
            SubscriptionIntent.media_type == work.media_type)) if work.tmdb_id else None
        if not intent:
            intent = SubscriptionIntent(tmdb_id=str(work.tmdb_id or ""), media_type=work.media_type)
            session.add(intent)
        d = dict(intent.detail or {})
        data = res.get("data")
        mp_id = data.get("id") if isinstance(data, dict) else (data if isinstance(data, int) else None)
        d.update({
            "mp_subscribe_id": mp_id or d.get("mp_subscribe_id"),
            "state": d.get("state") or ("N" if work.media_type == "movie" else "R"),
            "state_label": d.get("state_label") or "订阅中",
            "season": eff_season,
            "title": work.canonical_title or work.original_title or "",
            "year": work.year,
            "in_library": bool(d.get("in_library")),
        })
        if str(d.get("vl_scope") or "").strip().lower() not in ("midnight", "regular"):
            _apply_subscription_scope(d, _scope_for_push(adult_mode, work))
        intent.work_id = work.work_id
        intent.status = "active"
        intent.detail = d
        intent.last_seen_at = utcnow()
    session.commit()
    if ok:
        invalidate_mp_subscriptions_cache()
        start_async_mp_sync("manual")
    return {
        "ok": ok,
        "already_subscribed": already,
        "message": msg or ("已在 MP 订阅列表中" if already else "已成功推送至 MoviePilot 订阅"),
        "data": res.get("data"),
    }


def _sync_once(trigger: str) -> Dict[str, Any]:
    conn = MoviePilotConnector()
    try:
        subs = conn.list_subscriptions()
    except Exception as err:
        _record_status(trigger, ok=False, error=str(err)[:500])
        return {"ok": False, "trigger": trigger, "error": str(err)[:500]}
    finally:
        conn.close()

    counts = {"total": len(subs), "matched_owned": 0, "intent": 0, "created": 0,
              "ended": 0, "skipped_tombstone": 0, "no_tmdb": 0}
    seen_intent_ids = set()
    collection_rows: List[Dict[str, Any]] = []

    with Session() as s:
        src = s.scalar(select(Source).where(Source.name == MP_SOURCE_NAME))
        if not src:
            src = Source(kind="mp", name=MP_SOURCE_NAME, base_url=config.MP_BASE_URL,
                         secret_ref="env:MP_API_TOKEN", enabled=True)
            s.add(src)
            s.flush()
        run = SyncRun(source_id=src.source_id, trigger=f"mp_{trigger}", status=SyncRunStatus.RUNNING.value)
        s.add(run)
        s.flush()

        dead = set(s.scalars(select(Tombstone.work_id).where(
            Tombstone.active.is_(True), Tombstone.scope == "work",
            Tombstone.work_id.is_not(None))).all())

        for sub in subs:
            tmdb_id = str(sub.get("media_id") or "").strip()
            if not tmdb_id or str(sub.get("media_source") or "") not in ("themoviedb", ""):
                counts["no_tmdb"] += 1
                continue
            media_type = "movie" if str(sub.get("type") or "") in ("电影", "movie") else "tv"
            title = str(sub.get("name") or "").strip()
            year = None
            try:
                year = int(str(sub.get("year") or "")[:4])
            except Exception:
                year = None
            # 已有作品优先（含 owned）；没有才建 intent
            existing = s.scalar(select(Work).where(
                Work.tmdb_id == tmdb_id, Work.media_type == media_type,
                Work.merged_into_work_id.is_(None)))
            w, is_new = _find_or_create_work(
                s, media_type=media_type, title=title, year=year,
                overview=str(sub.get("description") or ""),
                rating=float(sub["vote"]) if sub.get("vote") is not None else None,
                tmdb_id=tmdb_id, intake_kind="mp_subscribe",
                intake_label="MP 订阅中心",
                asset_status="intent" if existing is None else existing.asset_status,
                dead_work_ids=dead,
            )
            if w is None:
                counts["skipped_tombstone"] += 1
                continue
            if is_new:
                counts["created"] += 1
            if sub.get("poster") and not w.poster_path:
                w.poster_path = str(sub["poster"])
            if sub.get("backdrop") and not w.backdrop_path:
                w.backdrop_path = str(sub["backdrop"])

            total = int(sub.get("total_episode") or 0)
            if media_type == "tv":
                owned_eps = _owned_episode_count(s, w, sub.get("season"))
                lack_calc = max(0, total - owned_eps) if total else int(sub.get("lack_episode") or 0)
                in_library = owned_eps > 0
            else:
                owned_eps = 1 if _has_current_resource(s, w) else 0
                lack_calc = 0 if owned_eps else 1
                in_library = bool(owned_eps)
            if in_library:
                counts["matched_owned"] += 1
                if w.asset_status == "intent":
                    w.asset_status = "owned"
            else:
                counts["intent"] += 1

            state = str(sub.get("state") or "R")
            detail = {
                "mp_subscribe_id": sub.get("id"),
                "state": state,
                "state_label": _state_label(state, lack_calc, total, media_type),
                "season": sub.get("season"),
                "total_episode": total,
                "owned_episodes": owned_eps,
                "lack_episodes": lack_calc,
                "mp_lack_episode": sub.get("lack_episode"),
                "in_library": in_library,
                "best_version": bool(sub.get("best_version")),
                "current_priority": sub.get("current_priority"),
                "last_search": sub.get("last_search"),
                "poster": sub.get("poster") or "",
                "year": year,
                "title": title,
                "trigger": trigger,
            }
            intent = s.scalar(select(SubscriptionIntent).where(
                SubscriptionIntent.tmdb_id == tmdb_id,
                SubscriptionIntent.media_type == media_type))
            if not intent:
                intent = SubscriptionIntent(tmdb_id=tmdb_id, media_type=media_type)
                s.add(intent)
            # 同步保留来源标记不被覆盖；无标记存量按大类回填（v2.5.9）
            _apply_subscription_scope(
                detail, subscription_scope(intent.detail or {}, w.primary_category or ""))
            intent.work_id = w.work_id
            intent.status = "paused" if state == "S" else "active"
            intent.detail = detail
            intent.last_seen_at = utcnow()
            s.flush()
            seen_intent_ids.add(intent.id)

            rec = s.scalar(select(IntakeRecord).where(
                IntakeRecord.work_id == w.work_id,
                IntakeRecord.intake_kind == "mp_subscribe",
                IntakeRecord.intake_key == str(sub.get("id") or tmdb_id)))
            if not rec:
                rec = IntakeRecord(work_id=w.work_id, intake_kind="mp_subscribe",
                                   intake_key=str(sub.get("id") or tmdb_id),
                                   label="MP 订阅中心")
                s.add(rec)
            rec.detail = detail
            rec.last_seen_at = utcnow()

            # 片单排序：未入库最前 → 追更 → 暂停 → 已完结沉底
            if not in_library:
                rank = 0
            elif detail["state_label"] == "已完结":
                rank = 3
            elif state == "S":
                rank = 2
            else:
                rank = 1
            collection_rows.append({"work_id": w.work_id, "rank": rank, "title": title})

        # MP 已删订阅：标 ended（资产不动），移出片单
        for intent in s.scalars(select(SubscriptionIntent)).all():
            if intent.id not in seen_intent_ids and intent.status != "ended":
                intent.status = "ended"
                d = dict(intent.detail or {})
                d["ended_at"] = utcnow().isoformat()
                d["state_label"] = "已结束"
                intent.detail = d
                counts["ended"] += 1

        # 自动维护「订阅中心」片单
        from .collection_identity import resolve_collection
        col = resolve_collection(s, name=MP_COLLECTION_NAME)
        if not col:
            col = Collection(name=MP_COLLECTION_NAME,
                             description="MoviePilot 订阅中心自动同步（每小时+事件触发）")
            s.add(col)
            s.flush()
        want = {r["work_id"]: i for i, r in enumerate(
            sorted(collection_rows, key=lambda r: (r["rank"], r["title"])))}
        for ci in s.scalars(select(CollectionItem).where(
                CollectionItem.collection_id == col.collection_id)).all():
            if ci.work_id not in want:
                s.delete(ci)
            else:
                ci.sort_order = want.pop(ci.work_id)
        for wid, order in want.items():
            s.add(CollectionItem(collection_id=col.collection_id, work_id=wid, sort_order=order))

        src.health_status = "ok"
        src.last_success_at = utcnow()
        src.last_error = ""
        run.status = SyncRunStatus.SUCCEEDED.value
        run.complete = True
        run.finished_at = utcnow()
        run.counts = counts
        counts["scope_backfill"] = backfill_subscription_scopes(s)
        s.add(AuditEvent(kind="mp_subscribe_sync", actor=trigger, detail=counts))
        s.merge(AppState(key="mp_sync_status", value={
            "ok": True, "trigger": trigger, "at": utcnow().isoformat(),
            "counts": counts, "error": "",
        }))
        s.commit()
    return {"ok": True, "trigger": trigger, "counts": counts}


def _record_status(trigger: str, ok: bool, error: str = "") -> None:
    try:
        with Session() as s:
            src = s.scalar(select(Source).where(Source.name == MP_SOURCE_NAME))
            if src:
                src.health_status = "error" if not ok else "ok"
                src.last_error = error
            s.merge(AppState(key="mp_sync_status", value={
                "ok": ok, "trigger": trigger, "at": utcnow().isoformat(),
                "counts": {}, "error": error,
            }))
            s.commit()
    except Exception:
        pass


_wall_cache = {"at": 0.0, "shows": {}}


def _mpttd_wall_shows() -> Dict[str, Any]:
    """照搬海报墙播出日口径：读 MpTtdLink 快照 shows（air_dates/已播缺集/待播），
    60 秒缓存；插件不可用时返回空，海报墙回退虚拟服自身数据，不影响同步。"""
    import time as _time
    now = _time.time()
    if now - _wall_cache["at"] < 60:
        return _wall_cache["shows"]
    shows: Dict[str, Any] = {}
    try:
        import httpx as _httpx
        r = _httpx.get(config.MP_BASE_URL.rstrip("/") + "/api/v1/plugin/MpTtdLink/snapshot",
                       headers={"X-API-KEY": config.MP_API_TOKEN}, timeout=15.0)
        r.raise_for_status()
        data = (r.json() or {}).get("data") or {}
        for sh in data.get("shows") or []:
            if isinstance(sh, dict) and sh.get("sid") is not None:
                shows[str(sh["sid"])] = sh
    except Exception:
        shows = _wall_cache["shows"]
        # 失败不占满 60 秒缓存，10 秒后重试，避免海报墙/日历长时间无播出日
        _wall_cache.update(at=now - 50, shows=shows)
        return shows
    _wall_cache.update(at=now, shows=shows)
    return shows


# 订阅列表现算含逐条 N+1 查询 + 海报墙快照 HTTP；日历/订阅子片单/订阅页
# 反复调用：60 秒进程内缓存 + 单飞锁（与日历/海报墙既有 60 秒缓存同口径），
# 同步完成后主动失效。v2.4.30 去 deepcopy：返回浅拷贝（顶层 dict + items
# 列表 + status dict 复制，行 dict 只读共享）；调用方改行须先 dict(row)
# 复制（routes 订阅中心已如此），不得原地改行污染缓存。
_mp_subs_cache: Dict[str, Any] = {"at": 0.0, "data": None, "refreshing": False}
_mp_subs_lock = threading.Lock()


def invalidate_mp_subscriptions_cache() -> None:
    with _mp_subs_lock:
        _mp_subs_cache.update(at=0.0, data=None)
    _cal_cache.update(at=0.0, date="", data=None)
    try:
        from .perf_cache import invalidate_response_keys
        invalidate_response_keys("mp-subs:")
    except Exception:
        pass


def _mp_subs_shallow(data: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(data or {})
    out["items"] = list(out.get("items") or [])
    out["status"] = dict(out.get("status") or {})
    return out


def _refresh_mp_subscriptions_bg() -> None:
    try:
        data = _get_mp_subscriptions_uncached()
        with _mp_subs_lock:
            if _mp_subs_cache["data"] is not None:
                _mp_subs_cache.update(at=time.time(), data=data)
    except Exception:
        pass
    finally:
        with _mp_subs_lock:
            _mp_subs_cache["refreshing"] = False


def cancel_work_mp_subscribe(session, work: Work, actor: str = "manual") -> Dict[str, Any]:
    """取消指定作品在 MoviePilot 的订阅（二次确认由前端负责）。"""
    if not (config.MP_BASE_URL and config.MP_API_TOKEN):
        raise RuntimeError("尚未配置 MoviePilot 地址或 API Token")
    intent = session.scalar(select(SubscriptionIntent).where(
        SubscriptionIntent.work_id == work.work_id,
        SubscriptionIntent.status != "ended"))
    sub_id = (intent.detail or {}).get("mp_subscribe_id") if intent else None
    conn = MoviePilotConnector()
    try:
        if not sub_id:
            for sub in conn.list_subscriptions():
                sid = str(sub.get("media_id") or sub.get("tmdbid") or "")
                if work.tmdb_id and sid == str(work.tmdb_id):
                    sub_id = sub.get("id"); break
        if not sub_id:
            return {"ok": False, "message": "MoviePilot 订阅列表中未找到该作品，未取消"}
        res = conn.delete_subscription(sub_id)
    finally:
        conn.close()
    ok = bool(res.get("success"))
    if ok and intent:
        intent.status = "ended"
    session.add(AuditEvent(kind="mp_subscribe_cancel", actor=actor, detail={
        "work_id": str(work.work_id), "title": work.canonical_title,
        "tmdb_id": work.tmdb_id, "mp_subscribe_id": sub_id, "ok": ok,
        "message": str(res.get("message") or "")[:200]}))
    session.commit()
    if ok:
        invalidate_mp_subscriptions_cache()
        start_async_mp_sync("manual")
    return {"ok": ok, "message": res.get("message") or ("已取消 MP 订阅" if ok else "MoviePilot 拒绝取消订阅")}


def get_mp_subscriptions() -> Dict[str, Any]:
    now = time.time()
    data = _mp_subs_cache["data"]
    if data is not None:
        if now - _mp_subs_cache["at"] >= 60:
            with _mp_subs_lock:
                if not _mp_subs_cache["refreshing"] and _mp_subs_cache["data"] is not None \
                        and time.time() - _mp_subs_cache["at"] >= 60:
                    _mp_subs_cache["refreshing"] = True
                    threading.Thread(target=_refresh_mp_subscriptions_bg, daemon=True).start()
        return _mp_subs_shallow(data)
    with _mp_subs_lock:
        data = _mp_subs_cache["data"]
        if data is not None:
            return _mp_subs_shallow(data)
        data = _get_mp_subscriptions_uncached()
        _mp_subs_cache.update(at=time.time(), data=data)
        return _mp_subs_shallow(data)


def _get_mp_subscriptions_uncached() -> Dict[str, Any]:
    with Session() as s:
        status_row = s.get(AppState, "mp_sync_status")
        wall_shows = _mpttd_wall_shows()
        rows = []
        # 订阅中心列表只显示活跃+暂停（老板 2026-12-14 定）：已结束记录保留在库不删、不展示，
        # 与侧边栏计数（status != ended）同口径。
        for intent in s.scalars(select(SubscriptionIntent).where(
                SubscriptionIntent.status != "ended")).all():
            d = dict(intent.detail or {})
            w = s.get(Work, intent.work_id) if intent.work_id else None
            # 海报墙字段（照搬 MpTtdLink PosterWall 口径）：评分/类型/上映日期/
            # 订阅季播出日/最新已播/库内最新集/待播集数，读时现算不改结构
            wall = {"rating": (w.rating if w else None), "genres": (w.genres or []) if w else [],
                    "release_date": "", "seasons_total": (w.season_count or 0) if w else 0,
                    "air_dates": {}, "max_aired": 0, "max_have_ep": 0, "unaired_eps": 0,
                    "have_list": []}
            if w:
                wall["release_date"] = str((w.meta_json or {}).get("premiere_date") or "")[:10]
                if intent.media_type == "tv":
                    from datetime import date as _date
                    today = _date.today().isoformat()
                    season = d.get("season")
                    have = set()
                    for ep_no, meta in s.execute(
                            select(Episode.episode_number, Episode.meta_json)
                            .join(ResourceEpisodeLink, ResourceEpisodeLink.episode_id == Episode.episode_id)
                            .join(ResourceVersion, ResourceVersion.resource_id == ResourceEpisodeLink.resource_id)
                            .where(Episode.work_id == w.work_id,
                                   ResourceVersion.availability == "current",
                                   *([Episode.season_number == int(season)] if season else []))).all():
                        have.add(int(ep_no))
                    wall["max_have_ep"] = max(have) if have else 0
                    wall["have_list"] = sorted(have)  # 1.9.8 今日缺集角标需已入库集号清单
                    for ep_no, meta in s.execute(
                            select(Episode.episode_number, Episode.meta_json)
                            .where(Episode.work_id == w.work_id,
                                   *([Episode.season_number == int(season)] if season else []))).all():
                        ds = str((meta or {}).get("premiere_date") or "")[:10]
                        if ds:
                            wall["air_dates"][str(int(ep_no))] = ds
                            if ds <= today:
                                wall["max_aired"] = max(wall["max_aired"], int(ep_no))
                            else:
                                wall["unaired_eps"] += 1
                    if not wall["max_aired"]:
                        wall["max_aired"] = wall["max_have_ep"]
            _scope = subscription_scope(d, getattr(w, "primary_category", "") or "")
            rows.append({
                "work_id": str(intent.work_id) if intent.work_id else "",
                "title": (w.canonical_title if w else d.get("title") or ""),
                "media_type": intent.media_type,
                "tmdb_id": intent.tmdb_id,
                "status": intent.status,
                "asset_status": w.asset_status if w else "",
                "category": getattr(w, "primary_category", "") or "",
                "poster_url": f"/emby/Items/{w.work_id.hex}/Images/Primary" if w else (d.get("poster") or ""),
                **d, **wall,
                "vl_scope": _scope,
                "vl_adult_mode": "only" if _scope == "midnight" else "exclude",
                "provider_availability": str(((w.meta_json or {}).get("provider_availability") or "")) if w and isinstance(w.meta_json, dict) else "",
                "is_favorite": bool(w.is_favorite) if w else False,
                "favorite_intent": (str((w.meta_json or {}).get("favorite_intent") or "").lower() if w and isinstance(w.meta_json, dict) else ""),
            })
            sh = wall_shows.get(str(d.get("mp_subscribe_id")))
            if sh:  # 海报墙口径覆盖：已播缺集/待播/播出日/上映日期与联动一致
                rows[-1].update({
                    "missing_eps": sh.get("missing_eps"), "unaired_eps": sh.get("unaired_eps") or 0,
                    "air_dates": sh.get("air_dates") or {}, "max_aired": sh.get("max_aired") or 0,
                    "have_eps": sh.get("have_eps"), "range_eps": sh.get("range_eps"),
                    "seasons_total": sh.get("seasons_total") or rows[-1]["seasons_total"],
                    "genres": sh.get("genres") or rows[-1]["genres"],
                    "rating": sh.get("rating") if sh.get("rating") is not None else rows[-1]["rating"],
                    "release_date": sh.get("release_date") or rows[-1]["release_date"],
                    "movie_obtained": bool(sh.get("movie_obtained")),
                    "max_have_ep": max([int(x) for x in (sh.get("have_list") or [])] or [rows[-1]["max_have_ep"]]),
                    # 1.9.8：快照 have_list 原样传前端算今日播出未入库集数；快照无此字段才回退虚拟服自身 have 集合
                    "have_list": [int(x) for x in sh["have_list"]] if isinstance(sh.get("have_list"), list) else rows[-1]["have_list"],
                })
        order = {"active": 0, "paused": 1, "ended": 2}
        rows.sort(key=lambda r: (order.get(r["status"], 3), not r.get("in_library") is False,
                                 r.get("title") or ""))
        # 未入库排前（active 内）
        rows.sort(key=lambda r: (order.get(r["status"], 3),
                                 0 if not r.get("in_library") else 1,
                                 r.get("title") or ""))
        return {
            "status": dict(status_row.value or {}) if status_row else {},
            "configured": bool(config.MP_API_TOKEN),
            "interval_minutes": config.MP_SYNC_INTERVAL_MINUTES,
            "items": rows,
        }


WEEKDAY_LABELS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
_cal_cache = {"at": 0.0, "date": "", "data": None}


def subscription_calendar() -> Dict[str, Any]:
    """今日更新 + 播出日历（老板 2026-12-14 定）。

    口径与订阅中心海报墙一致：只算追更中（state=R）的剧集；
    今日更新 = 最新已播集播出日为今天；播出日历按周一到周日归类，
    今天播的归今天的星期，其余按下一集播出日的星期归类（周更剧即固定播出日）。
    读时现算（60 秒缓存），每小时+事件同步后自动刷新，不改大结构。
    """
    import time as _time
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone(timedelta(hours=8))).date()
    if (_cal_cache["data"] is not None and _cal_cache["date"] == today.isoformat()
            and _time.time() - _cal_cache["at"] < 60):
        return _cal_cache["data"]
    days: List[List[Dict[str, Any]]] = [[] for _ in range(7)]
    today_rows: List[Dict[str, Any]] = []
    for r in get_mp_subscriptions().get("items") or []:
        if r.get("status") == "ended" or r.get("media_type") == "movie" or r.get("state") != "R":
            continue
        latest_ep, latest_date, next_ep, next_date = 0, None, 0, None
        for k, v in (r.get("air_dates") or {}).items():
            try:
                ep = int(k)
                ds = str(v or "")[:10]
                d = datetime.strptime(ds, "%Y-%m-%d").date()
            except Exception:
                continue
            if d <= today and ep > latest_ep:
                latest_ep, latest_date = ep, d
            if d > today and (not next_ep or ep < next_ep):
                next_ep, next_date = ep, d
        is_today = latest_date == today
        weekday = today.weekday() if is_today else (next_date.weekday() if next_date else None)
        if weekday is None:
            continue
        row = {
            "work_id": r.get("work_id") or "",
            "title": r.get("title") or "",
            "weekday": weekday,
            "is_today": is_today,
            "latest_ep": latest_ep,
            "latest_date": latest_date.isoformat() if latest_date else "",
            "next_ep": next_ep,
            "next_date": next_date.isoformat() if next_date else "",
        }
        days[weekday].append(row)
        if is_today:
            today_rows.append(row)
    for lst in days:
        lst.sort(key=lambda x: (x["next_date"] or today.isoformat(), x["title"]))
    today_rows.sort(key=lambda x: x["title"])
    data = {
        "date": today.isoformat(),
        "today": today_rows,
        "days": days,
        "weekday_labels": WEEKDAY_LABELS,
        "calendar_total": sum(len(x) for x in days),
    }
    _cal_cache.update(at=_time.time(), date=today.isoformat(), data=data)
    return data
