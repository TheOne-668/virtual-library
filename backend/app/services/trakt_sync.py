"""Trakt 全量数据导入引擎：将 Trakt 观看历史（含逐集）、想看、收藏、高分与自定义片单只增不减合并进 Virtual Library。

v2.5.49 Trakt 安全口径（哥哥授权自定，首次手动双向同步前落地）：
1. Collection 拉入只认同步开始前已在 VL 的作品，不新建、不爆收藏：
   只记匹配（IntakeRecord trakt_collection），不点真收藏——实证
   点收藏会让收藏 262→677 爆涨，已回滚。VL 真收藏推出照常。
2. 无真实观看/评分时间的历史不推出、绝不伪造「现在」；拉入无时间
   也不写 last_played_at=now。
3. 午夜剧场作品可向 Trakt 推出（v2.5.50 哥哥改定）。
4. 续播断点（playback progress）不推 Trakt；拉入已看清断点按既有
   已看逻辑（远程 last_watched_at >= VL 时间才清，P0-2）。
5. 批量同步只增不删：一边缺失不删另一边（watchlist 撤出、评分清分
   都不在批量同步里传播删除；用户在 VL 明确清分的实时回写除外，
   午夜可推）。
"""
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
from .classifier import is_av_visible
from .time_provenance import may_export_last_played, record_last_played
from .sync_engine import _find_or_create_work
from .tmdb_enricher import enrich_work_with_tmdb, get_tmdb_api_key

_TRAKT_SYNC_LOCK = threading.Lock()
_TRAKT_ASYNC_STATE: Dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "last_result": None,
    # v2.5.49 立即同步进度：真实阶段步数，无步数 percent=None
    "stage": None, "stage_label": None,
    "done_steps": 0, "total_steps": None, "percent": None,
    "error": None,
}
_TRAKT_STAGES = ["拉取已看电影", "拉取已看剧集逐集", "拉取想看",
                 "拉取 Collection", "拉取评分", "拉取观看历史日志",
                 "拉取自定义片单", "合并入库", "推出评分",
                 "推出历史/收藏/评分差集"]


def _set_trakt_stage(idx: int) -> None:
    """idx=已完成步数（0..len），当前阶段为下一步。"""
    total = len(_TRAKT_STAGES)
    _TRAKT_ASYNC_STATE.update(
        done_steps=idx, total_steps=total,
        percent=round(100.0 * idx / total, 1) if total else None,
        stage=_TRAKT_STAGES[idx] if idx < total else "已完成",
        stage_label=_TRAKT_STAGES[idx] if idx < total else "已完成")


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


def _is_midnight_work(work) -> bool:
    """午夜判定（v2.5.49）：大类=午夜剧场，或 meta 带午夜信号。"""
    if work is None:
        return False
    if str(getattr(work, "primary_category", "") or "") == "午夜剧场":
        return True
    meta = work.meta_json if isinstance(getattr(work, "meta_json", None), dict) else {}
    return bool(meta.get("source_midnight") or meta.get("midnight_tier"))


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
                payload = None
                with Session() as s:
                    w = s.get(Work, work_id)
                    if not w or is_av_visible(w):
                        return  # C2 铁律：AV 作品绝不推送至 Trakt
                    ids = _trakt_ids_payload(w)
                    if not ids:
                        return
                    now_s = utcnow().isoformat().replace("+00:00", "Z")
                    if w.media_type == "movie":
                        payload = {"movies": [{"ids": ids, "watched_at": now_s}]}
                    elif episode_id:
                        ep = s.get(Episode, episode_id)
                        if ep and int(ep.season_number or 0) >= 1 and int(ep.episode_number or 0) >= 1:
                            payload = {
                                "shows": [{
                                    "ids": ids,
                                    "seasons": [{
                                        "number": int(ep.season_number),
                                        "episodes": [{"number": int(ep.episode_number), "watched_at": now_s}],
                                    }],
                                }]
                            }
                    else:
                        payload = {"shows": [{"ids": ids, "watched_at": now_s}]}
                # C22 短事务：关闭 DB Session 后再发 Trakt HTTP
                if payload:
                    conn.add_history(payload)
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
                payload = None
                with Session() as s:
                    w = s.get(Work, work_id)
                    if not w or is_av_visible(w):
                        return  # C2 铁律：AV 作品绝不推送评分至 Trakt
                    ids = _trakt_ids_payload(w)
                    if not ids:
                        return
                    _ra = rated_at or w.personal_rating_updated_at
                    if _ra is None:
                        return  # 无真实评分时间不推、不伪造现在
                    now_s = _ra.isoformat().replace("+00:00", "Z")
                    key = "movies" if w.media_type == "movie" else "shows"
                    payload = {key: [{"rating": int(rating), "rated_at": now_s, "ids": ids}]}
                if payload:
                    conn.add_ratings(payload)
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
                payload = None
                with Session() as s:
                    w = s.get(Work, work_id)
                    if not w or is_av_visible(w):
                        return  # C2 铁律：AV 作品绝不向 Trakt 删分
                    ids = _trakt_ids_payload(w)
                    if not ids:
                        return
                    key = "movies" if w.media_type == "movie" else "shows"
                    payload = {key: [{"ids": ids}]}
                if payload:
                    conn.remove_ratings(payload)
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
        "filtered_no_id": 0,
        "favorites_optout_skipped": 0,
        "enriched": 0,
        "ratings_from_trakt": 0,
        "ratings_local_newer": 0,
        "collection_skipped_not_in_vl": 0,
        "watchlist_removals_skipped": 0,
        "ratings_remove_skipped": 0,
        "watched_no_time": 0,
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
        # v2.5.49 Collection 安全口径：只认同步开始前已在 VL 的作品。
        # 本轮被 watched/watchlist/ratings 新建的作品本轮不因 Collection
        # 变收藏，避免分页拉全后数百部 Collection 爆收藏。
        _preexisting_wids = set(s.scalars(select(Work.work_id).where(
            Work.merged_into_work_id.is_(None))).all())

        def _find_existing(media_type: str, obj: Dict[str, Any]) -> Optional[Work]:
            """只查不建（Collection 专用）：TMDB > IMDb > 标题+年份，
            官方 ID 冲突不合并，墓碑拦截；不在 VL 返回 None。"""
            title, year, tmdb_id, imdb_id = _extract_trakt_meta(obj, media_type)
            if not tmdb_id and not imdb_id:
                stats["filtered_no_id"] += 1
                return None
            def _conflict(cand: Work) -> bool:
                if tmdb_id and cand.tmdb_id and str(cand.tmdb_id).strip() != tmdb_id:
                    return True
                if imdb_id and cand.imdb_id and str(cand.imdb_id).strip().lower() != imdb_id.lower():
                    return True
                return False
            cand = None
            if tmdb_id:
                cand = s.scalars(select(Work).where(
                    Work.tmdb_id == tmdb_id, Work.media_type == media_type,
                    Work.merged_into_work_id.is_(None))).first()
            if cand is None and imdb_id:
                c2 = s.scalars(select(Work).where(
                    Work.imdb_id == imdb_id, Work.media_type == media_type,
                    Work.merged_into_work_id.is_(None))).first()
                if c2 is not None and not _conflict(c2):
                    cand = c2
            if cand is None and title and year is not None:
                for c3 in s.scalars(select(Work).where(
                        Work.canonical_title == title, Work.media_type == media_type,
                        Work.year == year,
                        Work.merged_into_work_id.is_(None))).all():
                    if not _conflict(c3):
                        cand = c3
                        break
            if cand is not None and cand.work_id in dead_works:
                stats["skipped_tombstone"] += 1
                return None
            return cand

        def _upsert(media_type: str, obj: Dict[str, Any], intake_label: str) -> Optional[Work]:
            title, year, tmdb_id, imdb_id = _extract_trakt_meta(obj, media_type)
            if not tmdb_id and not imdb_id:
                # P0-3：无 TMDB 且无 IMDb 直接过滤（与 Emby 同步同口径），
                # 不按标题新建/误合并
                _ck0 = (media_type, tmdb_id, imdb_id, title, year)
                if _ck0 not in _upsert_cache:
                    stats["filtered_no_id"] += 1
                    _upsert_cache[_ck0] = None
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

        def _mark_fav(w: Work, note: str) -> bool:
            # P1-4：VL 手动取消过收藏（optout）且未收藏时同步不强行加回
            _meta = w.meta_json if isinstance(w.meta_json, dict) else {}
            if _meta.get("rating_fav_optout") and not w.is_favorite:
                stats["favorites_optout_skipped"] += 1
                return False
            if not w.is_favorite:
                w.is_favorite = True
            from .watch_queue import ensure_loved_intent
            ensure_loved_intent(w)  # Trakt 收藏/高分=真收藏（v2.5.29），空与旧 want 都升级
            if not s.get(Favorite, w.work_id):
                s.add(Favorite(work_id=w.work_id, note=note))
            return True

        # 1. 电影观看历史
        for row in watched_movies or []:
            movie = row.get("movie") if isinstance(row, dict) else None
            if not isinstance(movie, dict):
                continue
            w = _upsert("movie", movie, "Trakt 观看历史")
            if not w:
                continue
            lp_raw = parse_trakt_dt(row.get("last_watched_at"))
            if lp_raw is None:
                stats["watched_no_time"] += 1  # 无真实时间不伪造现在（v2.5.49）
            lp = lp_raw
            # P0-2：清断点仅当 Trakt last_watched_at >= VL last_played_at
            # （无远程时间不清，防旧已看清掉 VL 更新的重看断点）
            _vl_last = w.last_played_at
            if _vl_last is not None and _vl_last.tzinfo is None:
                _vl_last = _vl_last.replace(tzinfo=timezone.utc)
            _clear = lp_raw is not None and (_vl_last is None or lp_raw >= _vl_last)
            if not w.is_played:
                w.is_played = True
                if _clear:
                    w.playback_position_ticks = 0
                stats["movies_played_synced"] += 1
            elif _clear:
                w.playback_position_ticks = 0
            if lp is not None and (_vl_last is None or lp > _vl_last):
                record_last_played(w, lp, "trakt")
            if _clear or int(w.playback_position_ticks or 0) <= 0:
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
            _show_vl = w.last_played_at
            if _show_vl is not None and _show_vl.tzinfo is None:
                _show_vl = _show_vl.replace(tzinfo=timezone.utc)
            if show_lp and (_show_vl is None or show_lp > _show_vl):
                record_last_played(w, show_lp, "trakt")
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
                    ep_lp_raw = parse_trakt_dt(ep_raw.get("last_watched_at")) or show_lp
                    if ep_lp_raw is None:
                        stats["watched_no_time"] += 1
                    ep_lp = ep_lp_raw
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
                        # P0-2 单集同口径：远程时间 >= VL 单集时间才清断点
                        _ep_vl = ep.last_played_at
                        if _ep_vl is not None and _ep_vl.tzinfo is None:
                            _ep_vl = _ep_vl.replace(tzinfo=timezone.utc)
                        _ep_clear = ep_lp_raw is not None and (
                            _ep_vl is None or ep_lp_raw >= _ep_vl)
                        if not ep.is_played:
                            ep.is_played = True
                            if _ep_clear:
                                ep.playback_position_ticks = 0
                            stats["episodes_played_synced"] += 1
                        elif _ep_clear:
                            ep.playback_position_ticks = 0
                        if ep_lp is not None and (_ep_vl is None or ep_lp > _ep_vl):
                            record_last_played(ep, ep_lp, "trakt")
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
                    ex_ir = s.scalars(
                        select(IntakeRecord).where(
                            IntakeRecord.work_id == w.work_id,
                            IntakeRecord.intake_kind == "trakt_watchlist",
                        )
                    ).first()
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
        # v2.5.49 批量同步只增不删：Trakt 取消想看不在批量同步里撤出
        # VL 待观看（只计数对账），防分页/拉取异常误删队列。
        if watchlist_movies is not None or watchlist_shows is not None:
            for old_ir in s.scalars(select(IntakeRecord).where(IntakeRecord.intake_kind == "trakt_watchlist")).all():
                if old_ir.work_id not in active_wl_wids:
                    stats["watchlist_removals_skipped"] += 1

        # 4. Collection（v2.5.49 安全口径）：只认同步前已在 VL 的作品
        # 并记匹配，绝不新建、绝不点真收藏（不爆收藏）；不在 VL /
        # 本轮新建的跳过计数。VL 真收藏推出到 Trakt 仍推。
        for mt, rows in (("movie", collection_movies), ("tv", collection_shows)):
            key = "movie" if mt == "movie" else "show"
            for row in rows or []:
                obj = row.get(key) if isinstance(row, dict) else None
                if not isinstance(obj, dict):
                    continue
                w = _find_existing(mt, obj)
                if w is None or w.work_id not in _preexisting_wids:
                    stats["collection_skipped_not_in_vl"] += 1
                    continue
                ex_ir = s.scalars(select(IntakeRecord).where(
                    IntakeRecord.work_id == w.work_id,
                    IntakeRecord.intake_kind == "trakt_collection")).first()
                if not ex_ir:
                    s.add(IntakeRecord(work_id=w.work_id,
                                       intake_kind="trakt_collection",
                                       intake_key=f"col:{w.work_id.hex}",
                                       label="Trakt Collection"))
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
                    # 本地更新：保留本地。批量同步只增不删（v2.5.49）：
                    # 本地已清分时不反推删除 Trakt 评分（只计数），
                    # 本地有分才反推收敛；午夜可推。
                    stats["ratings_local_newer"] += 1
                    if w.personal_rating is None:
                        stats["ratings_remove_skipped"] += 1
                    else:  # v2.5.50 午夜可推
                        stats["_rating_pushbacks"].append({
                            "work_id": str(w.work_id),
                            "rating": w.personal_rating,
                            "rated_at": local_ts.isoformat(),
                        })
                    continue
                # Trakt 更新（或本地无时间戳）：承接 Trakt 分
                w.personal_rating = score
                if rated_at is not None:
                    w.personal_rating_updated_at = rated_at
                # 无 rated_at 不伪造现在：保留原时间戳（可能为 None）
                stats["ratings_from_trakt"] += 1
                if score >= 8:
                    _mark_fav(w, f"Trakt 高分 ({score} 分)")
                if score >= 9:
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
                    ex = s.scalars(
                        select(CollectionItem).where(
                            CollectionItem.collection_id == col.collection_id,
                            CollectionItem.work_id == w.work_id,
                        )
                    ).first()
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


def _push_trakt_diff(conn, wm, ws, wlm, wls, cm, cs, rm=(), rs=()) -> Dict[str, Any]:
    """月度手动双向的推出侧（v2.5.41 哥哥批准，v2.5.49 安全口径）：
    VL 已看/收藏/评分差集推 Trakt。电影历史、逐集历史、真收藏->
    collection、想看->watchlist、VL 独有评分->ratings；无 TMDB/IMDb
    过滤；只增不删（Collection 满删最老腾位）；无真实观看/评分时间不推不伪造现在；
    续播断点不推。分批 100，失败计数不静默吞。"""
    out = {"history_movies_pushed": 0, "history_episodes_pushed": 0,
           "collection_pushed": 0, "watchlist_pushed": 0,
           "ratings_pushed": 0, "push_errors": 0,
           "history_movies_skipped_no_time": 0,
           "history_episodes_skipped_no_time": 0,
           "ratings_skipped_no_time": 0,
           "midnight_push_skipped": 0, "resume_not_pushed": 0,
           "collection_pruned": 0, "collection_pruned_titles": []}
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
    rating_keys = _trakt_id_keys(rm, "movie") | _trakt_id_keys(rs, "show")
    from .watch_queue import favorite_intent_of

    def _ts(dt):
        # 无真实时间返回 None，调用方跳过推出，绝不伪造现在
        return dt.isoformat().replace("+00:00", "Z") if dt else None

    def _post_batches(fn, key, items, counter, label=""):
        for i in range(0, len(items), 100):
            batch = items[i:i + 100]
            try:
                fn({key: batch})
                out[counter] += len(batch)
            except Exception as exc:
                out["push_errors"] += len(batch)
                _detail = f"{label or key}/{key}: {type(exc).__name__}: {exc}"
                if "420" in str(exc):
                    _detail += " (collection_limit_reached 收藏上限)"
                out.setdefault("push_error_detail", _detail[:300])

    with Session() as s:
        works = s.scalars(select(Work).where(
            Work.merged_into_work_id.is_(None))).all()
        # v2.5.71 历史真假治本：带微秒的 last_played_at 是本地写入特征；
        # 无本地观看事件佐证的（旧同步冒充时间）绝不推出 Trakt，
        # 否则假时间进 Trakt 再拉回变假佐证（2026-12-22 23 点 8 条实证）。
        _event_work_ids = set(s.scalars(select(WatchEvent.work_id).where(
            WatchEvent.kind.in_(("played", "trakt_watched")))).all())
        played_eps = s.execute(select(Episode, Work).join(
            Work, Work.work_id == Episode.work_id).where(
            Episode.is_played.is_(True),
            Work.merged_into_work_id.is_(None))).all()
    movie_hist, coll_m, coll_s, watch_m, watch_s = [], [], [], [], []
    rate_m, rate_s = [], []
    for w in works:
        if is_av_visible(w):
            continue  # C2 铁律：AV 独立域绝不进入 Trakt 差集外推
        if int(w.playback_position_ticks or 0) > 0:
            out["resume_not_pushed"] += 1  # 续播断点不推 Trakt
        ids = _trakt_ids_payload(w)
        if not ids:
            continue  # 无 TMDB/IMDb 直接过滤
        keys = _work_id_keys(w)
        midnight = False  # v2.5.50 哥哥定午夜资源可同步 Trakt
        if w.media_type == "movie" and w.is_played and not (keys & watched_movie_keys):
            if midnight:
                out["midnight_push_skipped"] += 1
            elif not w.last_played_at:
                out["history_movies_skipped_no_time"] += 1
            elif not may_export_last_played(w) and w.work_id not in _event_work_ids:
                out["history_movies_skipped_no_time"] += 1
            else:
                movie_hist.append({"ids": ids, "watched_at": _ts(w.last_played_at)})
        if w.is_favorite:
            if favorite_intent_of(w) == "want":
                if not (keys & watchlist_keys):
                    if midnight:
                        out["midnight_push_skipped"] += 1
                    else:
                        (watch_m if w.media_type == "movie" else watch_s).append({"ids": ids})
            elif not (keys & collection_keys):
                if midnight:
                    out["midnight_push_skipped"] += 1
                else:
                    if w.media_type == "movie":
                        coll_m.append({"ids": ids})
                    else:
                        # 剧集整部推会按全部集数计入 Collection 上限必 420；
                        # 只推 S1E1 一集占位，剧集本身进 Collection（v2.5.50 实证）
                        coll_s.append({"ids": ids, "seasons": [
                            {"number": 1, "episodes": [{"number": 1}]}]})
        # v2.5.49 评分补 VL 独有推出：Trakt 无此评分才推（已有走最新为准）
        if w.personal_rating and 1 <= int(w.personal_rating) <= 10 \
                and not (keys & rating_keys):
            if midnight:
                out["midnight_push_skipped"] += 1
            elif not w.personal_rating_updated_at:
                out["ratings_skipped_no_time"] += 1
            else:
                (rate_m if w.media_type == "movie" else rate_s).append({
                    "rating": int(w.personal_rating),
                    "rated_at": _ts(w.personal_rating_updated_at),
                    "ids": ids,
                })
    shows_hist: Dict[str, Dict[str, Any]] = {}
    for ep, w in played_eps:
        if is_av_visible(w):
            continue  # C2 铁律：AV 独立域绝不进入 Trakt 差集外推
        ids = _trakt_ids_payload(w)
        if not ids or int(ep.season_number or 0) < 1 or int(ep.episode_number or 0) < 1:
            continue
        if any((k, int(ep.season_number), int(ep.episode_number)) in watched_ep_keys
               for k in _work_id_keys(w)):
            continue
        if not ep.last_played_at or not may_export_last_played(ep):
            out["history_episodes_skipped_no_time"] += 1
            continue
        key = str(w.work_id)
        rec = shows_hist.setdefault(key, {"ids": ids, "seasons": {}})
        sea = rec["seasons"].setdefault(int(ep.season_number),
                                        {"number": int(ep.season_number), "episodes": []})
        sea["episodes"].append({"number": int(ep.episode_number),
                                "watched_at": _ts(ep.last_played_at)})
    show_items = [{"ids": r["ids"], "seasons": list(r["seasons"].values())}
                  for r in shows_hist.values()]
    _post_batches(conn.add_history, "movies", movie_hist, "history_movies_pushed", "history")
    for i in range(0, len(show_items), 20):
        batch = show_items[i:i + 20]
        try:
            conn.add_history({"shows": batch})
            out["history_episodes_pushed"] += sum(
                len(sea["episodes"]) for r in batch for sea in r["seasons"])
        except Exception as exc:
            out["push_errors"] += sum(
                len(sea["episodes"]) for r in batch for sea in r["seasons"])
            out.setdefault("push_error_detail", f"shows: {type(exc).__name__}: {exc}"[:300])
    # v2.5.50 哥哥常驻规则：Trakt Collection 满了自动删最老的推最新的。
    # 上限按 998提前腾位；优先删非 VL 真收藏的最老项防来回
    #  churn，只删 Trakt Collection 不动 VL 收藏；420 时再腾位重试。
    _loved_keys = set()
    for w in works:
        if w.is_favorite:
            _loved_keys |= _work_id_keys(w)

    _pruned_keys: set = set()

    def _prune_oldest_collection(n: int) -> int:
        if n <= 0:
            return 0
        rows = []
        for media, key in ((cm, "movie"), (cs, "show")):
            for row in media or []:
                item = row.get(key) if isinstance(row, dict) else None
                if not isinstance(item, dict):
                    continue
                ids = item.get("ids") or {}
                payload_ids = {k: ids[k] for k in ("trakt", "tmdb", "imdb")
                               if ids.get(k)}
                if not payload_ids:
                    continue
                keys = set()
                if ids.get("tmdb"):
                    keys.add(("tmdb", str(ids["tmdb"])))
                if ids.get("imdb"):
                    keys.add(("imdb", str(ids["imdb"]).lower()))
                if (key + "s", str(sorted({k: ids[k] for k in ("trakt", "tmdb", "imdb") if ids.get(k)}.items()))) in _pruned_keys:
                    continue
                rows.append((bool(keys & _loved_keys),
                             str(row.get("collected_at") or ""),
                             key + "s", payload_ids,
                             str(item.get("title") or ""), item.get("year")))
        rows.sort(key=lambda r: (r[0], r[1]))  # 非真收藏优先、时间最老优先
        victims = rows[:n]
        for v in victims:
            _pruned_keys.add((v[2], str(sorted(v[3].items()))))
        done = 0
        for plural in ("movies", "shows"):
            batch = [{"ids": v[3]} for v in victims if v[2] == plural]
            if not batch:
                continue
            try:
                conn.remove_collection({plural: batch})
                done += len(batch)
                out["collection_pruned_titles"].extend(
                    f"{v[4]} ({v[5]})" if v[5] else v[4]
                    for v in victims if v[2] == plural)
            except Exception as exc:
                out["push_errors"] += len(batch)
                out.setdefault("push_error_detail",
                               f"collection_prune/{plural}: {exc}"[:300])
        out["collection_pruned"] += done
        return done

    _need = len(coll_m) + len(coll_s)
    _current = len(cm or []) + len(cs or [])
    if _need and _current + _need > 998:
        _prune_oldest_collection(_current + _need - 998)
    for _key, _items in (("movies", coll_m), ("shows", coll_s)):
        for i in range(0, len(_items), 100):
            batch = _items[i:i + 100]
            try:
                conn.add_collection({_key: batch})
                out["collection_pushed"] += len(batch)
            except Exception as exc:
                if "420" in str(exc) and _prune_oldest_collection(len(batch)):
                    try:
                        conn.add_collection({_key: batch})
                        out["collection_pushed"] += len(batch)
                        continue
                    except Exception as exc2:
                        exc = exc2
                out["push_errors"] += len(batch)
                out.setdefault("push_error_detail",
                               f"collection/{_key}: {type(exc).__name__}: {exc}"[:300])
    _post_batches(conn.add_watchlist, "movies", watch_m, "watchlist_pushed", "watchlist")
    _post_batches(conn.add_watchlist, "shows", watch_s, "watchlist_pushed", "watchlist")
    _post_batches(conn.add_ratings, "movies", rate_m, "ratings_pushed", "ratings")
    _post_batches(conn.add_ratings, "shows", rate_s, "ratings_pushed", "ratings")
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
            _set_trakt_stage(0)
            wm = conn.watched_movies(target_u); _set_trakt_stage(1)
            ws = conn.watched_shows(target_u); _set_trakt_stage(2)
            wlm = conn.watchlist("movies", target_u)
            wls = conn.watchlist("shows", target_u); _set_trakt_stage(3)
            cm = conn.collection("movies", target_u)
            cs = conn.collection("shows", target_u); _set_trakt_stage(4)
            rm = conn.ratings("movies", target_u)
            rs = conn.ratings("shows", target_u); _set_trakt_stage(5)
            try:
                hist = conn.history(target_u)  # 分页全量，避免历史只剩最近 300 条
            except Exception:
                hist = []
            _set_trakt_stage(6)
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

        _set_trakt_stage(7)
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
        _set_trakt_stage(8)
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
                                if not pb.get("rating"):
                                    continue  # 只增不删/午夜不推（v2.5.49）
                                conn2.add_ratings({key: [{
                                    "rating": int(pb["rating"]),
                                    "rated_at": str(pb.get("rated_at") or "").replace("+00:00", "Z"),
                                    "ids": ids,
                                }]})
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
            _set_trakt_stage(9)
            if tok and cfg.get("writeback_enabled", True):
                try:
                    conn3 = TraktConnector(client_id=cid, access_token=tok,
                                           client_secret=csec)
                    try:
                        res.update(_push_trakt_diff(conn3, wm, ws, wlm, wls, cm, cs, rm, rs))
                    finally:
                        conn3.close()
                except Exception as exc:
                    res["push_errors"] = res.get("push_errors", 0) + 1
                    res["push_error"] = str(exc)[:200]
        _set_trakt_stage(10)
        cfg["last_sync_at"] = datetime.now(timezone.utc).isoformat()
        cfg["last_result"] = res
        with Session() as s:
            save_trakt_settings_raw(s, cfg)
        return res
    except Exception as exc:
        err = {"ok": False, "error": str(exc)}
        _TRAKT_ASYNC_STATE.update(error=str(exc)[:300],
                                  finished_at=utcnow().isoformat())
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
        {"running": True, "started_at": utcnow().isoformat(), "finished_at": None,
         "last_result": None, "error": None, "done_steps": 0,
         "total_steps": None, "percent": None, "stage": "准备中",
         "stage_label": "准备中"}
    )

    def _runner():
        try:
            _TRAKT_ASYNC_STATE["last_result"] = sync_trakt_account()
        except Exception as exc:
            _TRAKT_ASYNC_STATE["last_result"] = {"ok": False, "error": str(exc)}
        finally:
            _TRAKT_ASYNC_STATE["running"] = False
            _TRAKT_ASYNC_STATE["finished_at"] = utcnow().isoformat()
            _lr = _TRAKT_ASYNC_STATE.get("last_result") or {}
            if isinstance(_lr, dict) and _lr.get("error"):
                _TRAKT_ASYNC_STATE["error"] = str(_lr["error"])[:300]

    threading.Thread(target=_runner, daemon=True, name="vl-trakt-sync").start()
    return {"started": True, "running": True}
