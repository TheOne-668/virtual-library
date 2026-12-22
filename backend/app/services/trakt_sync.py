"""Trakt 全量数据导入引擎：将 Trakt 观看历史（含逐集）、想看、收藏、高分与自定义片单只增不减合并进 Virtual Library。"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select

from ..connectors.trakt import TraktConnector, parse_trakt_dt
from ..core import config as _cfg
from ..db.session import Session
from ..models.schema import (
    AppState,
    AuditEvent,
    Collection,
    CollectionItem,
    Episode,
    Favorite,
    IntakeRecord,
    Tombstone,
    WatchEvent,
    WatchState,
    Work,
    utcnow,
)
from .base_filter import without_base_filter
from .sync_engine import _find_or_create_work
from .tmdb_enricher import enrich_work_with_tmdb, get_tmdb_api_key

_TRAKT_SYNC_LOCK = threading.Lock()
_TRAKT_ASYNC_STATE: Dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "last_result": None,
}


_TRAKT_SECRET_FIELDS = ("client_secret", "access_token", "refresh_token")


def get_trakt_settings_raw(session) -> Dict[str, Any]:
    row = session.get(AppState, "trakt_settings")
    if row and isinstance(row.value, dict):
        from .secret_vault import decrypt_fields

        return decrypt_fields(dict(row.value), _TRAKT_SECRET_FIELDS)
    return {}


def save_trakt_settings_raw(session, data: Dict[str, Any]) -> None:
    from .secret_vault import encrypt_fields

    from .app_state import merge_state
    merge_state(session, "trakt_settings",
                encrypt_fields(data, _TRAKT_SECRET_FIELDS))
    session.commit()


def effective_trakt_credentials(cfg: Dict[str, Any]) -> Tuple[str, str, str]:
    """一键授权凭据解析：页面自填优先，其次项目内置（环境注入）。返回 (client_id, client_secret, source)。"""
    cid = str(cfg.get("client_id") or "").strip()
    csec = str(cfg.get("client_secret") or "").strip()
    if cid:
        return cid, csec, "custom"
    if _cfg.TRAKT_CLIENT_ID:
        return _cfg.TRAKT_CLIENT_ID, _cfg.TRAKT_CLIENT_SECRET, "builtin"
    return "", "", "none"



_TRAKT_DEVICE_POLL_THREADS: Dict[str, threading.Thread] = {}
_TRAKT_DEVICE_POLL_LOCK = threading.Lock()


def _save_authorized_token(cfg, tok, cid):
    cfg["access_token"] = str(tok.get("access_token") or "")
    cfg["refresh_token"] = str(tok.get("refresh_token") or "")
    cfg["expires_at"] = time.time() + float(tok.get("expires_in") or 7776000)
    cfg.pop("pending_device", None)
    try:
        conn = TraktConnector(client_id=cid, access_token=cfg["access_token"])
        try:
            me = conn.get_me()
            u = str(((me.get("user") or {}).get("username")) or "").strip()
            if u:
                cfg["username"] = u
        finally:
            conn.close()
    except Exception:
        pass
    with Session() as s:
        save_trakt_settings_raw(s, cfg)


def start_server_device_poll(device_code, interval=5, expires_in=600):
    """后端持续轮询设备授权：前端刷新/关闭页面也不丢授权，成功自动保存并同步。"""
    device_code = str(device_code or "").strip()
    if not device_code:
        return False
    with _TRAKT_DEVICE_POLL_LOCK:
        t = _TRAKT_DEVICE_POLL_THREADS.get(device_code)
        if t and t.is_alive():
            return True
        def _runner():
            deadline = time.time() + max(60, float(expires_in or 600))
            wait = max(5, float(interval or 5))
            while time.time() < deadline:
                time.sleep(wait)
                try:
                    with Session() as s:
                        cfg = get_trakt_settings_raw(s)
                    if str(cfg.get("access_token") or "").strip():
                        return
                    pending = cfg.get("pending_device") or {}
                    if str(pending.get("device_code") or "") != device_code:
                        return  # 已被新验证码取代
                    cid, csec, _src = effective_trakt_credentials(cfg)
                    if not cid:
                        return
                    res = TraktConnector.poll_device_token(cid, csec, device_code)
                    if res.get("status") == "authorized":
                        _save_authorized_token(cfg, res["token"], cid)
                        start_async_trakt_sync()
                        return
                    if res.get("status") == "failed":
                        cfg.pop("pending_device", None)
                        with Session() as s:
                            save_trakt_settings_raw(s, cfg)
                        return
                    if res.get("status") == "slow_down":
                        wait += 5
                except Exception:
                    continue
        t = threading.Thread(target=_runner, daemon=True, name="trakt-device-poll")
        _TRAKT_DEVICE_POLL_THREADS[device_code] = t
        t.start()
        return True


def resume_pending_device_poll(cfg):
    pending = cfg.get("pending_device") or {}
    code = str(pending.get("device_code") or "").strip()
    if code and not str(cfg.get("access_token") or "").strip():
        left = float(pending.get("expires_at") or 0) - time.time()
        if left > 0:
            start_server_device_poll(code, pending.get("interval") or 5, left)

def get_trakt_public_status(session) -> Dict[str, Any]:
    """对外展示状态：严禁返回 client_secret / access_token / refresh_token 明文。"""
    cfg = get_trakt_settings_raw(session)
    resume_pending_device_poll(cfg)
    _cid, _csec, _src = effective_trakt_credentials(cfg)
    return {
        "configured": bool(_cid),
        "has_secret": bool(_csec),
        "credential_source": _src,
        "builtin_available": bool(_cfg.TRAKT_CLIENT_ID),
        "authorized": bool(str(cfg.get("access_token") or "").strip()),
        "username": str(cfg.get("username") or "").strip(),
        "auto_sync": bool(cfg.get("auto_sync", True)),
        "writeback_enabled": bool(cfg.get("writeback_enabled", True)),
        "sync_lists": bool(cfg.get("sync_lists", False)),
        "last_sync_at": cfg.get("last_sync_at"),
        "last_result": cfg.get("last_result"),
        "sync_state": dict(_TRAKT_ASYNC_STATE),
    }


def _trakt_ids_payload(work: Work) -> Dict[str, Any]:
    ids: Dict[str, Any] = {}
    if work.tmdb_id and str(work.tmdb_id).isdigit():
        ids["tmdb"] = int(work.tmdb_id)
    if work.imdb_id:
        ids["imdb"] = str(work.imdb_id).strip()
    return ids


def _open_writeback_connector() -> Optional[TraktConnector]:
    with Session() as s:
        cfg = get_trakt_settings_raw(s)
    if not cfg.get("writeback_enabled", True):
        return None
    cid, csec, _ = effective_trakt_credentials(cfg)
    tok = str(cfg.get("access_token") or "").strip()
    if not cid or not tok:
        return None
    return TraktConnector(client_id=cid, access_token=tok, client_secret=csec, timeout=12.0)


def push_trakt_watched_async(work_id: uuid.UUID, episode_id: Optional[uuid.UUID] = None) -> None:
    """后台静默回写已看记录到 Trakt（失败静默不阻塞播放/操作）。"""
    def _run():
        try:
            conn = _open_writeback_connector()
            if not conn:
                return
            try:
                with Session() as s:
                    w = s.get(Work, work_id)
                    if not w:
                        return
                    ids = _trakt_ids_payload(w)
                    if not ids:
                        return
                    now_s = utcnow().isoformat().replace("+00:00", "Z")
                    if w.media_type == "movie":
                        conn.add_history({"movies": [{"ids": ids, "watched_at": now_s}]})
                    elif episode_id:
                        ep = s.get(Episode, episode_id)
                        if ep and int(ep.season_number or 0) >= 1 and int(ep.episode_number or 0) >= 1:
                            conn.add_history({
                                "shows": [{
                                    "ids": ids,
                                    "seasons": [{
                                        "number": int(ep.season_number),
                                        "episodes": [{"number": int(ep.episode_number), "watched_at": now_s}],
                                    }],
                                }]
                            })
                    else:
                        conn.add_history({"shows": [{"ids": ids, "watched_at": now_s}]})
            finally:
                conn.close()
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True, name="vl-trakt-wb-watch").start()


def push_trakt_rating_async(work_id: uuid.UUID, rating: int, rated_at=None) -> None:
    """后台静默回写 1~10 个人评分到 Trakt（失败静默不阻塞）。

    rated_at 传本地评分修改时刻（v2.5.26 最新为准），不传则用当前时刻。"""
    if not (1 <= int(rating or 0) <= 10):
        return
    def _run():
        try:
            conn = _open_writeback_connector()
            if not conn:
                return
            try:
                with Session() as s:
                    w = s.get(Work, work_id)
                    if not w:
                        return
                    ids = _trakt_ids_payload(w)
                    if not ids:
                        return
                    _ra = rated_at or w.personal_rating_updated_at or utcnow()
                    now_s = _ra.isoformat().replace("+00:00", "Z")
                    key = "movies" if w.media_type == "movie" else "shows"
                    conn.add_ratings({key: [{"rating": int(rating), "rated_at": now_s, "ids": ids}]})
            finally:
                conn.close()
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True, name="vl-trakt-wb-rate").start()


def push_trakt_rating_remove_async(work_id: uuid.UUID) -> None:
    """后台静默删除 Trakt 个人评分（本地清分同步，防下次拉取复活；失败静默）。"""
    def _run():
        try:
            conn = _open_writeback_connector()
            if not conn:
                return
            try:
                with Session() as s:
                    w = s.get(Work, work_id)
                    if not w:
                        return
                    ids = _trakt_ids_payload(w)
                    if not ids:
                        return
                    key = "movies" if w.media_type == "movie" else "shows"
                    conn.remove_ratings({key: [{"ids": ids}]})
            finally:
                conn.close()
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True, name="vl-trakt-wb-rate-rm").start()


def _extract_trakt_meta(obj: Dict[str, Any], media_type: str) -> Tuple[str, Optional[int], str, str]:
    title = str(obj.get("title") or "").strip()
    year = int(obj["year"]) if obj.get("year") and str(obj["year"]).isdigit() else None
    ids = obj.get("ids") or {}
    tmdb = str(ids.get("tmdb") or "").strip()
    imdb = str(ids.get("imdb") or "").strip()
    return title, year, tmdb, imdb


@without_base_filter
def import_trakt_snapshot(
    watched_movies: List[Dict[str, Any]] = (),
    watched_shows: List[Dict[str, Any]] = (),
    watchlist_movies: List[Dict[str, Any]] = (),
    watchlist_shows: List[Dict[str, Any]] = (),
    collection_movies: List[Dict[str, Any]] = (),
    collection_shows: List[Dict[str, Any]] = (),
    rated_movies: List[Dict[str, Any]] = (),
    rated_shows: List[Dict[str, Any]] = (),
    custom_lists: List[Dict[str, Any]] = (),
    history_events: List[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    """将拉取到的 Trakt 全量数据只增不减合并进虚拟库（严格拦截墓碑）。"""
    t0 = time.monotonic()
    stats = {
        "works_created": 0,
        "works_updated": 0,
        "episodes_played_synced": 0,
        "movies_played_synced": 0,
        "watchlist_synced": 0,
        "collection_synced": 0,
        "lists_synced": 0,
        "history_events_synced": 0,
        "skipped_tombstone": 0,
        "enriched": 0,
        "ratings_from_trakt": 0,
        "ratings_local_newer": 0,
        "_rating_pushbacks": [],
    }
    new_work_ids: List[uuid.UUID] = []

    with Session() as s:
        dead_works = set(
            s.scalars(
                select(Tombstone.work_id).where(
                    Tombstone.active.is_(True), Tombstone.scope == "work", Tombstone.work_id.is_not(None)
                )
            ).all()
        )

        _upsert_cache: Dict[tuple, Optional[Work]] = {}

        def _upsert(media_type: str, obj: Dict[str, Any], intake_label: str) -> Optional[Work]:
            title, year, tmdb_id, imdb_id = _extract_trakt_meta(obj, media_type)
            if not title and not tmdb_id and not imdb_id:
                return None
            # 历史日志逐集数万条、同一部剧反复出现：缓存命中免重复查库（stats 只计首次）
            _ck = (media_type, tmdb_id, imdb_id, title, year)
            if _ck in _upsert_cache:
                return _upsert_cache[_ck]
            w, is_new = _find_or_create_work(
                s,
                media_type=media_type,
                title=title or f"TMDB-{tmdb_id}",
                year=year,
                tmdb_id=tmdb_id,
                imdb_id=imdb_id,
                intake_kind="trakt",
                intake_label=intake_label,
                asset_status="intent",
                dead_work_ids=dead_works,
            )
            if w is None:
                stats["skipped_tombstone"] += 1
                _upsert_cache[_ck] = None
                return None
            if is_new:
                stats["works_created"] += 1
                new_work_ids.append(w.work_id)
            else:
                stats["works_updated"] += 1
            _upsert_cache[_ck] = w
            return w

        def _mark_fav(w: Work, note: str) -> None:
            if not w.is_favorite:
                w.is_favorite = True
            from .watch_queue import ensure_loved_intent
            ensure_loved_intent(w)  # Trakt 收藏/高分=真收藏（v2.5.29），空与旧 want 都升级
            if not s.get(Favorite, w.work_id):
                s.add(Favorite(work_id=w.work_id, note=note))

        # 1. 电影观看历史
        for row in watched_movies or []:
            movie = row.get("movie") if isinstance(row, dict) else None
            if not isinstance(movie, dict):
                continue
            w = _upsert("movie", movie, "Trakt 观看历史")
            if not w:
                continue
            lp = parse_trakt_dt(row.get("last_watched_at")) or utcnow()
            if not w.is_played:
                w.is_played = True
                w.playback_position_ticks = 0
                stats["movies_played_synced"] += 1
            if not w.last_played_at or lp > w.last_played_at:
                w.last_played_at = lp
            s.merge(WatchState(work_id=w.work_id, status="watched", progress_seconds=0))

        # 2. 剧集观看历史（精确到逐季逐集）
        for row in watched_shows or []:
            show = row.get("show") if isinstance(row, dict) else None
            if not isinstance(show, dict):
                continue
            w = _upsert("tv", show, "Trakt 观看历史")
            if not w:
                continue
            aired_eps_cnt = int(show.get("aired_episodes") or 0)
            if aired_eps_cnt > 0:
                wm = dict(w.meta_json or {})
                if int(wm.get("trakt_aired_episodes") or 0) != aired_eps_cnt:
                    wm["trakt_aired_episodes"] = aired_eps_cnt
                    w.meta_json = wm
            show_lp = parse_trakt_dt(row.get("last_watched_at"))
            if show_lp and (not w.last_played_at or show_lp > w.last_played_at):
                w.last_played_at = show_lp
            ep_map = {
                (e.season_number, e.episode_number): e
                for e in s.scalars(select(Episode).where(Episode.work_id == w.work_id)).all()
            }
            seasons = row.get("seasons") or []
            max_season = w.season_count or 0
            for sea in seasons:
                if not isinstance(sea, dict):
                    continue
                snum = int(sea.get("number") or 0)
                if snum > max_season:
                    max_season = snum
                for ep_raw in sea.get("episodes") or []:
                    if not isinstance(ep_raw, dict):
                        continue
                    enum = int(ep_raw.get("number") or 0)
                    if enum <= 0:
                        continue
                    ep_lp = parse_trakt_dt(ep_raw.get("last_watched_at")) or show_lp or utcnow()
                    ep = ep_map.get((snum, enum))
                    if not ep:
                        ep = Episode(
                            work_id=w.work_id,
                            season_number=snum,
                            episode_number=enum,
                            title=f"第 {enum} 集",
                            is_played=True,
                            last_played_at=ep_lp,
                            identity_status="confirmed",
                        )
                        s.add(ep)
                        ep_map[(snum, enum)] = ep
                        stats["episodes_played_synced"] += 1
                    else:
                        if not ep.is_played:
                            ep.is_played = True
                            ep.playback_position_ticks = 0
                            stats["episodes_played_synced"] += 1
                        if not ep.last_played_at or ep_lp > ep.last_played_at:
                            ep.last_played_at = ep_lp
            if max_season > (w.season_count or 0):
                w.season_count = max_season
            if len(ep_map) > (w.episode_count or 0):
                w.episode_count = len(ep_map)

        # 3. Watchlist（想看 -> 精准记入 trakt_watchlist 进「待观看」，不强行点收藏；在 Trakt 移出想看时自动撤出待观看但保留资产）
        active_wl_wids = set()
        for mt, rows in (("movie", watchlist_movies), ("tv", watchlist_shows)):
            key = "movie" if mt == "movie" else "show"
            for row in rows or []:
                obj = row.get(key) if isinstance(row, dict) else None
                if not isinstance(obj, dict):
                    continue
                w = _upsert(mt, obj, "Trakt 想看")
                if w:
                    active_wl_wids.add(w.work_id)
                    ex_ir = s.scalar(
                        select(IntakeRecord).where(
                            IntakeRecord.work_id == w.work_id,
                            IntakeRecord.intake_kind == "trakt_watchlist",
                        )
                    )
                    if not ex_ir:
                        s.add(
                            IntakeRecord(
                                work_id=w.work_id,
                                intake_kind="trakt_watchlist",
                                intake_key=f"wl:{w.work_id.hex}",
                                label="Trakt 想看",
                            )
                        )
                    stats["watchlist_synced"] += 1
        # 若用户在 Trakt 取消了某些条目的想看，则仅撤出待观看队列（绝不删作品资产）
        if watchlist_movies is not None or watchlist_shows is not None:
            for old_ir in s.scalars(select(IntakeRecord).where(IntakeRecord.intake_kind == "trakt_watchlist")).all():
                if old_ir.work_id not in active_wl_wids:
                    s.delete(old_ir)

        # 4. Collection（收藏库）
        for mt, rows in (("movie", collection_movies), ("tv", collection_shows)):
            key = "movie" if mt == "movie" else "show"
            for row in rows or []:
                obj = row.get(key) if isinstance(row, dict) else None
                if not isinstance(obj, dict):
                    continue
                w = _upsert(mt, obj, "Trakt 收藏")
                if w:
                    _mark_fav(w, "Trakt 收藏")
                    stats["collection_synced"] += 1

        # 5. Ratings（v2.5.26 最新修改为准：Trakt rated_at vs 本地
        #    personal_rating_updated_at，谁新用谁；本地更新（含已清分）则
        #    收集 pushback 由 sync 层反推 Trakt 收敛，不再只填空缺）
        for mt, rows in (("movie", rated_movies), ("tv", rated_shows)):
            key = "movie" if mt == "movie" else "show"
            for row in rows or []:
                obj = row.get(key) if isinstance(row, dict) else None
                if not isinstance(obj, dict):
                    continue
                score = int(row.get("rating") or 0)
                w = _upsert(mt, obj, "Trakt 评分")
                if not (w and 1 <= score <= 10):
                    continue
                rated_at = parse_trakt_dt(row.get("rated_at"))
                local_ts = w.personal_rating_updated_at
                if local_ts is not None and local_ts.tzinfo is None:
                    local_ts = local_ts.replace(tzinfo=timezone.utc)
                if w.personal_rating == score:
                    # 分数一致：时间戳取新收敛，不重复触发收藏联动
                    if rated_at and (local_ts is None or rated_at > local_ts):
                        w.personal_rating_updated_at = rated_at
                    continue
                if local_ts is not None and (rated_at is None or local_ts >= rated_at):
                    # 本地更新（含清分为 None）：保留本地，反推 Trakt
                    stats["ratings_local_newer"] += 1
                    stats["_rating_pushbacks"].append({
                        "work_id": str(w.work_id),
                        "rating": w.personal_rating,
                        "rated_at": local_ts.isoformat(),
                    })
                    continue
                # Trakt 更新（或本地无时间戳）：承接 Trakt 分
                w.personal_rating = score
                w.personal_rating_updated_at = rated_at or utcnow()
                stats["ratings_from_trakt"] += 1
                if score >= 8:
                    _mark_fav(w, f"Trakt 高分 ({score}/10)")
                if score == 10:
                    w.rewatch_worthy = True

        # 6. Custom Lists（同步为自定义片单 -> Emby BoxSet）
        for cl in custom_lists or []:
            cname = str(cl.get("name") or "").strip()
            citems = cl.get("items") or []
            if not cname or not citems:
                continue
            from .collection_identity import resolve_collection
            col = resolve_collection(s, name=cname)
            if not col:
                col = Collection(name=cname, description=str(cl.get("description") or "来源：Trakt 片单"))
                s.add(col)
                s.flush()
            added_any = False
            for row in citems:
                if not isinstance(row, dict):
                    continue
                rtype = str(row.get("type") or "")
                if rtype == "movie" and isinstance(row.get("movie"), dict):
                    w = _upsert("movie", row["movie"], f"Trakt 片单：{cname}")
                elif rtype == "show" and isinstance(row.get("show"), dict):
                    w = _upsert("tv", row["show"], f"Trakt 片单：{cname}")
                else:
                    continue
                if w:
                    ex = s.scalar(
                        select(CollectionItem).where(
                            CollectionItem.collection_id == col.collection_id,
                            CollectionItem.work_id == w.work_id,
                        )
                    )
                    if not ex:
                        s.add(CollectionItem(collection_id=col.collection_id, work_id=w.work_id))
                    added_any = True
            if added_any:
                stats["lists_synced"] += 1

        # 7. 精确单次观看日志（Trakt /history -> WatchEvent，支持查看「啥时候看了啥」，幂等防重）
        if history_events:
            existing_hids = set()
            for ev in s.scalars(select(WatchEvent).where(WatchEvent.kind == "trakt_watched")).all():
                hid = str((ev.detail or {}).get("trakt_history_id") or "")
                if hid:
                    existing_hids.add(hid)
            # 单集 ID 一次性预载成字典，避免数万条历史逐条查库 + autoflush 平方级变慢
            _ep_id_by_key = {
                (wid, int(sn or 0), int(en or 0)): eid
                for eid, wid, sn, en in s.execute(
                    select(Episode.episode_id, Episode.work_id,
                           Episode.season_number, Episode.episode_number)
                ).all()
            }
            s.autoflush = False  # 数万条事件批量入队，关 autoflush 防平方级刷盘
            for row in history_events:
                if not isinstance(row, dict):
                    continue
                hid = str(row.get("id") or "").strip()
                if hid and hid in existing_hids:
                    continue
                wat = parse_trakt_dt(row.get("watched_at"))
                if not wat:
                    continue
                rtype = str(row.get("type") or "")
                if rtype == "movie" and isinstance(row.get("movie"), dict):
                    w = _upsert("movie", row["movie"], "Trakt 观看历史")
                    if w:
                        s.add(
                            WatchEvent(
                                work_id=w.work_id,
                                kind="trakt_watched",
                                detail={"trakt_history_id": hid, "source": "Trakt"},
                                created_at=wat,
                            )
                        )
                        if hid:
                            existing_hids.add(hid)
                        stats["history_events_synced"] += 1
                elif rtype == "episode" and isinstance(row.get("show"), dict):
                    w = _upsert("tv", row["show"], "Trakt 观看历史")
                    ep_raw = row.get("episode") or {}
                    if w:
                        snum = int(ep_raw.get("season") or 0)
                        enum = int(ep_raw.get("number") or 0)
                        s.add(
                            WatchEvent(
                                work_id=w.work_id,
                                episode_id=_ep_id_by_key.get((w.work_id, snum, enum)),
                                kind="trakt_watched",
                                detail={
                                    "trakt_history_id": hid,
                                    "source": "Trakt",
                                    "season": snum,
                                    "episode": enum,
                                    "ep_title": str(ep_raw.get("title") or ""),
                                },
                                created_at=wat,
                            )
                        )
                        if hid:
                            existing_hids.add(hid)
                        stats["history_events_synced"] += 1

        s.autoflush = True
        s.add(AuditEvent(kind="trakt_sync", actor="trakt", detail=stats))
        s.commit()

    # 若已配置 TMDB API Key，自动为新建条目补全海报/评分/中文简介（最多 30 条防超时）
    if new_work_ids:
        with Session() as s:
            tkey = get_tmdb_api_key(s)
            if tkey:
                for wid in new_work_ids[:30]:
                    w_obj = s.get(Work, wid)
                    if w_obj and (not w_obj.overview or w_obj.rating is None):
                        if enrich_work_with_tmdb(s, w_obj, tkey):
                            stats["enriched"] += 1
                s.commit()

    try:
        # Trakt 导入写入 WatchEvent 且可新建作品：结构性失效 + 历史失效
        from .perf_cache import invalidate_all_read_caches, warm_startup_caches
        invalidate_all_read_caches(history=True)
        warm_startup_caches()
    except Exception:
        pass
    stats["seconds"] = round(time.monotonic() - t0, 2)
    stats["ok"] = True
    return stats


@without_base_filter
def _trakt_id_keys(rows, obj_key):
    keys = set()
    for row in rows or []:
        obj = row.get(obj_key) if isinstance(row, dict) else None
        if not isinstance(obj, dict):
            continue
        ids = obj.get("ids") or {}
        if ids.get("tmdb"):
            keys.add(("tmdb", str(ids["tmdb"])))
        if ids.get("imdb"):
            keys.add(("imdb", str(ids["imdb"]).lower()))
    return keys


def _work_id_keys(work):
    keys = set()
    if work.tmdb_id:
        keys.add(("tmdb", str(work.tmdb_id).strip()))
    if work.imdb_id:
        keys.add(("imdb", str(work.imdb_id).strip().lower()))
    return keys


def _push_trakt_diff(conn, wm, ws, wlm, wls, cm, cs) -> Dict[str, Any]:
    """月度手动双向的推出侧（v2.5.41 哥哥批准）：VL 已看/收藏差集推 Trakt。
    电影历史、逐集历史、真收藏->collection、想看->watchlist；无 TMDB/IMDb
    过滤；只增不删，取消/未看不传播。分批 100，失败计数不静默吞。"""
    out = {"history_movies_pushed": 0, "history_episodes_pushed": 0,
           "collection_pushed": 0, "watchlist_pushed": 0, "push_errors": 0}
    watched_movie_keys = _trakt_id_keys(wm, "movie")
    watched_ep_keys = set()
    for row in ws or []:
        show = row.get("show") if isinstance(row, dict) else None
        if not isinstance(show, dict):
            continue
        ids = show.get("ids") or {}
        idk = [("tmdb", str(ids["tmdb"]))] if ids.get("tmdb") else []
        if ids.get("imdb"):
            idk.append(("imdb", str(ids["imdb"]).lower()))
        for sea in row.get("seasons") or []:
            for ep in (sea.get("episodes") or []) if isinstance(sea, dict) else []:
                for k in idk:
                    watched_ep_keys.add((k, int(sea.get("number") or 0),
                                         int(ep.get("number") or 0)))
    collection_keys = _trakt_id_keys(cm, "movie") | _trakt_id_keys(cs, "show")
    watchlist_keys = _trakt_id_keys(wlm, "movie") | _trakt_id_keys(wls, "show")
    from .watch_queue import favorite_intent_of
    now_s = utcnow().isoformat().replace("+00:00", "Z")

    def _ts(dt):
        return dt.isoformat().replace("+00:00", "Z") if dt else now_s

    def _post_batches(fn, key, items, counter):
        for i in range(0, len(items), 100):
            batch = items[i:i + 100]
            try:
                fn({key: batch})
                out[counter] += len(batch)
            except Exception:
                out["push_errors"] += len(batch)

    with Session() as s:
        works = s.scalars(select(Work).where(
            Work.merged_into_work_id.is_(None))).all()
        played_eps = s.execute(select(Episode, Work).join(
            Work, Work.work_id == Episode.work_id).where(
            Episode.is_played.is_(True),
            Work.merged_into_work_id.is_(None))).all()
    movie_hist, coll_m, coll_s, watch_m, watch_s = [], [], [], [], []
    for w in works:
        ids = _trakt_ids_payload(w)
        if not ids:
            continue  # 无 TMDB/IMDb 直接过滤
        keys = _work_id_keys(w)
        if w.media_type == "movie" and w.is_played and not (keys & watched_movie_keys):
            movie_hist.append({"ids": ids, "watched_at": _ts(w.last_played_at)})
        if w.is_favorite:
            if favorite_intent_of(w) == "want":
                if not (keys & watchlist_keys):
                    (watch_m if w.media_type == "movie" else watch_s).append({"ids": ids})
            elif not (keys & collection_keys):
                (coll_m if w.media_type == "movie" else coll_s).append({"ids": ids})
    shows_hist: Dict[str, Dict[str, Any]] = {}
    ep_count = 0
    for ep, w in played_eps:
        ids = _trakt_ids_payload(w)
        if not ids or int(ep.season_number or 0) < 1 or int(ep.episode_number or 0) < 1:
            continue
        if any((k, int(ep.season_number), int(ep.episode_number)) in watched_ep_keys
               for k in _work_id_keys(w)):
            continue
        key = str(w.work_id)
        rec = shows_hist.setdefault(key, {"ids": ids, "seasons": {}})
        sea = rec["seasons"].setdefault(int(ep.season_number),
                                        {"number": int(ep.season_number), "episodes": []})
        sea["episodes"].append({"number": int(ep.episode_number),
                                "watched_at": _ts(ep.last_played_at)})
        ep_count += 1
    show_items = [{"ids": r["ids"], "seasons": list(r["seasons"].values())}
                  for r in shows_hist.values()]
    _post_batches(conn.add_history, "movies", movie_hist, "history_movies_pushed")
    for i in range(0, len(show_items), 20):
        batch = show_items[i:i + 20]
        try:
            conn.add_history({"shows": batch})
            out["history_episodes_pushed"] += sum(
                len(sea["episodes"]) for r in batch for sea in r["seasons"])
        except Exception:
            out["push_errors"] += sum(
                len(sea["episodes"]) for r in batch for sea in r["seasons"])
    _post_batches(conn.add_collection, "movies", coll_m, "collection_pushed")
    _post_batches(conn.add_collection, "shows", coll_s, "collection_pushed")
    _post_batches(conn.add_watchlist, "movies", watch_m, "watchlist_pushed")
    _post_batches(conn.add_watchlist, "shows", watch_s, "watchlist_pushed")
    return out


def sync_trakt_account() -> Dict[str, Any]:
    """连接 Trakt API v2，自动刷新过期 Token，拉取观看历史/想看/收藏/评分/自定义片单并只增不减入库。"""
    if not _TRAKT_SYNC_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "Trakt 同步正在进行中，请稍候"}
    try:
        with Session() as s:
            cfg = get_trakt_settings_raw(s)
        cid, csec, _src = effective_trakt_credentials(cfg)
        tok = str(cfg.get("access_token") or "").strip()
        rtok = str(cfg.get("refresh_token") or "").strip()
        uname = str(cfg.get("username") or "").strip()
        exp = float(cfg.get("expires_at") or 0)

        if not cid:
            return {"ok": False, "error": "Trakt 尚未配置：点「一键授权 Trakt」即可（内置应用未注入时在高级选项自填）"}
        if not tok and not uname:
            return {"ok": False, "error": "请先完成 Trakt 设备授权，或填写公开 Trakt 用户名"}

        # Token 临近过期时自动刷新
        if tok and rtok and exp > 0 and time.time() > exp - 3600:
            refreshed = TraktConnector.refresh_access_token(cid, csec, rtok)
            if refreshed and refreshed.get("access_token"):
                tok = str(refreshed["access_token"])
                cfg["access_token"] = tok
                cfg["refresh_token"] = str(refreshed.get("refresh_token") or rtok)
                cfg["expires_at"] = time.time() + float(refreshed.get("expires_in") or 7776000)
                with Session() as s:
                    save_trakt_settings_raw(s, cfg)

        conn = TraktConnector(client_id=cid, access_token=tok, client_secret=csec)
        try:
            # 授权模式下自动同步一下 Trakt 用户名展示
            if tok and not uname:
                try:
                    me = conn.get_me()
                    u = str(((me.get("user") or {}).get("username")) or "").strip()
                    if u:
                        cfg["username"] = u
                        uname = u
                except Exception:
                    pass
            target_u = "" if tok else uname
            wm = conn.watched_movies(target_u)
            ws = conn.watched_shows(target_u)
            wlm = conn.watchlist("movies", target_u)
            wls = conn.watchlist("shows", target_u)
            cm = conn.collection("movies", target_u)
            cs = conn.collection("shows", target_u)
            rm = conn.ratings("movies", target_u)
            rs = conn.ratings("shows", target_u)
            try:
                hist = conn.history(target_u)  # 分页全量，避免历史只剩最近 300 条
            except Exception:
                hist = []
            custom_lists: List[Dict[str, Any]] = []
            if bool(cfg.get("sync_lists", False)):
                try:
                    raw_lists = conn.lists(target_u)
                    for ls in raw_lists[:25]:
                        slug = str(((ls.get("ids") or {}).get("slug")) or ((ls.get("ids") or {}).get("trakt")) or "")
                        if not slug:
                            continue
                        try:
                            items = conn.list_items(slug, target_u)
                            custom_lists.append(
                                {"name": ls.get("name") or slug, "description": ls.get("description") or "", "items": items}
                            )
                        except Exception:
                            continue
                except Exception:
                    pass
        finally:
            conn.close()

        res = import_trakt_snapshot(
            watched_movies=wm,
            watched_shows=ws,
            watchlist_movies=wlm,
            watchlist_shows=wls,
            collection_movies=cm,
            collection_shows=cs,
            rated_movies=rm,
            rated_shows=rs,
            custom_lists=custom_lists,
            history_events=hist,
        )
        # v2.5.26 本地评分更新的反推收敛（需授权 token；公开用户名模式只读跳过）
        pushbacks = res.pop("_rating_pushbacks", []) if isinstance(res, dict) else []
        pushed = 0
        if pushbacks and tok:
            try:
                conn2 = TraktConnector(client_id=cid, access_token=tok, client_secret=csec)
                try:
                    with Session() as s:
                        for pb in pushbacks:
                            try:
                                w = s.get(Work, uuid.UUID(str(pb.get("work_id"))))
                                if not w:
                                    continue
                                ids = _trakt_ids_payload(w)
                                if not ids:
                                    continue
                                key = "movies" if w.media_type == "movie" else "shows"
                                if pb.get("rating"):
                                    conn2.add_ratings({key: [{
                                        "rating": int(pb["rating"]),
                                        "rated_at": str(pb.get("rated_at") or "").replace("+00:00", "Z"),
                                        "ids": ids,
                                    }]})
                                else:
                                    conn2.remove_ratings({key: [{"ids": ids}]})
                                pushed += 1
                            except Exception:
                                continue
                finally:
                    conn2.close()
            except Exception:
                pass
        if isinstance(res, dict):
            res["ratings_pushed_back"] = pushed
            # v2.5.41 月度手动双向：历史/收藏差集推出（需授权+回写开）
            if tok and cfg.get("writeback_enabled", True):
                try:
                    conn3 = TraktConnector(client_id=cid, access_token=tok,
                                           client_secret=csec)
                    try:
                        res.update(_push_trakt_diff(conn3, wm, ws, wlm, wls, cm, cs))
                    finally:
                        conn3.close()
                except Exception as exc:
                    res["push_errors"] = res.get("push_errors", 0) + 1
                    res["push_error"] = str(exc)[:200]
        cfg["last_sync_at"] = datetime.now(timezone.utc).isoformat()
        cfg["last_result"] = res
        with Session() as s:
            save_trakt_settings_raw(s, cfg)
        return res
    except Exception as exc:
        err = {"ok": False, "error": str(exc)}
        with Session() as s:
            cfg = get_trakt_settings_raw(s)
            cfg["last_result"] = err
            save_trakt_settings_raw(s, cfg)
        return err
    finally:
        _TRAKT_SYNC_LOCK.release()


def start_async_trakt_sync() -> Dict[str, Any]:
    if _TRAKT_ASYNC_STATE.get("running"):
        return {"started": False, "running": True, "message": "Trakt 同步正在后台运行中"}
    _TRAKT_ASYNC_STATE.update(
        {"running": True, "started_at": utcnow().isoformat(), "finished_at": None, "last_result": None}
    )

    def _runner():
        try:
            _TRAKT_ASYNC_STATE["last_result"] = sync_trakt_account()
        except Exception as exc:
            _TRAKT_ASYNC_STATE["last_result"] = {"ok": False, "error": str(exc)}
        finally:
            _TRAKT_ASYNC_STATE["running"] = False
            _TRAKT_ASYNC_STATE["finished_at"] = utcnow().isoformat()

    threading.Thread(target=_runner, daemon=True, name="vl-trakt-sync").start()
    return {"started": True, "running": True}
