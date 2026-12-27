"""待观看 / 观看中派生判定层（v1.9.11，老板 2026-12-14 按推荐落地）。

原则：来源决定入池，证据决定分区，人工决定覆盖，同步只增不减。
不改大表结构：复用 subscription_intents / favorites(is_favorite) /
intake_records / episodes 集级证据；人工加入/移除/搁置存 intake_records
(kind="watch_queue")，避免 watch_state 被源同步 merge 覆盖而丢失人工决定。
不回写 MP，不触发下载/转存/扣积分。订阅不自动点收藏。
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import or_, select
from sqlalchemy.orm import load_only

from ..models.schema import (
    Episode,
    IntakeRecord,
    ResourceEpisodeLink,
    ResourceVersion,
    SubscriptionIntent,
    Work,
    utcnow,
)

# 误触阈值：进度 <2 分钟且 <2% 不算开看
MIN_PROGRESS_TICKS = 120 * 10_000_000
CST = timezone(timedelta(hours=8))

BUCKET_LABELS = {
    "queued": "待观看",
    "watching": "观看中",
    "caught_up": "等待更新",
    "finished": "已看完",
    "dismissed": "已移出",
    "snoozed": "已搁置",
    "none": "未追踪",
}
GROUP_LABELS = {
    "ready": "可立即看",
    "not_in_library": "缺源",  # 分组语义=源池全无不可播；未入库另按主库标注
    "paused": "已暂停订阅",
    "new": "有新集",
    "continue": "继续看",
    "waiting": "等待更新",
    "stale": "久未看",
}
QUEUED_GROUPS = ["ready", "not_in_library", "paused"]
WATCHING_GROUPS = ["new", "continue", "waiting", "stale"]
SOURCE_LABELS = {
    "subscription": "订阅",
    "favorite": "收藏",
    "external_favorite": "外部收藏",
    "want": "想看",
    "manual": "手动加入",
    "started": "已开看",
}


def _today() -> date:
    return datetime.now(CST).date()


def _premiere(ep: Any) -> str:
    meta = ep.meta_json if isinstance(getattr(ep, "meta_json", None), dict) else {}
    return str(meta.get("premiere_date") or "")[:10]


def _progress_started(ticks: int, runtime_ticks: int = 0) -> bool:
    ticks = int(ticks or 0)
    if ticks <= 0:
        return False
    if ticks >= MIN_PROGRESS_TICKS:
        return True
    return bool(runtime_ticks and ticks / runtime_ticks >= 0.02)


def resolve_bucket(
    work: Any,
    episodes: List[Any],
    ep_resource_ids: set,
    sources: List[str],
    subscription: Optional[Dict[str, Any]] = None,
    override: str = "",
    playable: bool = False,
    external_playable: bool = False,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """纯判定：给定作品+集+来源，返回分区与卡片证据。便于单测。"""
    today = today or _today()
    today_s = today.isoformat()
    sub = subscription or {}
    tracked = bool(sources)
    meta = work.meta_json if isinstance(getattr(work, "meta_json", None), dict) else {}
    runtime = int(meta.get("runtime_ticks") or 0)
    pos = int(getattr(work, "playback_position_ticks", 0) or 0)
    known_aired_total = max(
        int(meta.get("trakt_aired_episodes") or 0),
        int(meta.get("tmdb_aired_episodes") or 0),
    )

    eps = [e for e in episodes if int(e.season_number or 0) >= 1]
    eps.sort(key=lambda e: (int(e.season_number), int(e.episode_number)))

    def aired(e: Any) -> bool:
        if e.episode_id in ep_resource_ids:
            return True
        pd = _premiere(e)
        return pd <= today_s if pd else True

    aired_eps = [e for e in eps if aired(e)]
    unaired_eps = [e for e in eps if not aired(e)]
    played_eps = [e for e in eps if e.is_played]
    progress_eps = [
        e for e in eps
        if not e.is_played and _progress_started(
            int(e.playback_position_ticks or 0),
            int((e.meta_json or {}).get("runtime_ticks") or 0) if isinstance(e.meta_json, dict) else 0,
        )
    ]
    remaining_eps = [e for e in aired_eps if not e.is_played]

    if work.media_type == "movie":
        started = bool(work.is_played) or _progress_started(pos, runtime)
        finished = bool(work.is_played) or bool(runtime and pos / runtime >= 0.9)
    else:
        # 剧集只认集级证据；整剧 is_played 单独不算（武神主宰 126/717 误标教训）。
        # Trakt 仅返回已看集时，若已知总已播集数 > 已看集数，绝不误判已看完。
        started = bool(played_eps or progress_eps or _progress_started(pos, runtime))
        if not eps and work.is_played:
            started = True
        finished = False
        has_unregistered_aired = known_aired_total > 0 and len(played_eps) < known_aired_total
        if started and eps and not remaining_eps and not progress_eps and not has_unregistered_aired:
            finished = True
        if started and not eps and work.is_played and not has_unregistered_aired:
            finished = True

    any_playable = bool(playable or external_playable)
    playable_source = "pool" if (playable or external_playable) else "none"  # v2.3.77 源池聚合，不分主库/外服

    # v3.5.23 两轴标记：此前 info 只写 is_midnight（且只认大类），
    # filter 的 av/all 分支因 is_av 缺失恒真，待观看/观看中三空间串台
    from .classifier import is_av_visible as _is_av_wq
    from .classifier import is_midnight_visible as _is_mid_wq
    is_av = _is_av_wq(work)
    is_midnight = _is_mid_wq(work)
    is_pending = getattr(work, "review_status", "") == "pending"

    # 人工覆盖优先（永久抑制自动加回，直到手动恢复）
    if override == "dismissed":
        bucket, reason = "dismissed", "人工移出，同步不自动加回"
    elif override == "snoozed":
        bucket, reason = "snoozed", "人工搁置"
    elif not started:
        if tracked:
            bucket, reason = "queued", "已追踪且未开看"
        else:
            bucket, reason = "none", "未追踪且未开看"
    elif finished:
        # 追平已播集但仍有后续（未播集 / 订阅追更中）=> 等待更新，不算已看完
        sub_active = sub.get("status") == "active"
        if work.media_type != "movie" and (unaired_eps or sub_active):
            bucket, reason = "caught_up", "已追平已播集，等待更新"
        else:
            bucket, reason = "finished", "已看完"
    else:
        bucket, reason = "watching", "已开看未看完"

    # 分组
    group = ""
    if bucket == "queued":
        if sub.get("status") == "paused":
            group = "paused"
        elif not any_playable:
            group = "not_in_library"
        else:
            group = "ready"
    elif bucket == "caught_up":
        group = "waiting"
    elif bucket == "watching":
        has_new = any(
            (not e.is_played) and e.episode_id in ep_resource_ids
            and _premiere(e) and (today - timedelta(days=7)).isoformat() <= _premiere(e) <= today_s
            for e in aired_eps
        )
        last_played = _last_played_at(work, eps)
        if has_new:
            group = "new"
        elif last_played is not None and (datetime.now(timezone.utc) - last_played).days > 90:
            group = "stale"
        else:
            group = "continue"
    else:
        has_new = False

    current_ep = None
    if progress_eps:
        current_ep = max(progress_eps, key=lambda e: (int(e.season_number), int(e.episode_number)))
    last_watched_ep = None
    if played_eps:
        last_watched_ep = max(played_eps, key=lambda e: (int(e.season_number), int(e.episode_number)))

    # 下一集口径（老板 2026-12-14 定稿）：最高已看集 + 1（追更最自然；追平末集后才回退未播集或前面漏集）
    next_ep = None
    synthetic_next_ep = None
    if last_watched_ep is not None:
        lw_key = (int(last_watched_ep.season_number), int(last_watched_ep.episode_number))
        after_aired = [e for e in remaining_eps if (int(e.season_number), int(e.episode_number)) > lw_key]
        if after_aired:
            next_ep = after_aired[0]
        elif unaired_eps:
            after_unaired = [e for e in unaired_eps if (int(e.season_number), int(e.episode_number)) > lw_key]
            next_ep = after_unaired[0] if after_unaired else unaired_eps[0]
        elif known_aired_total > 0 and len(played_eps) < known_aired_total:
            synthetic_next_ep = {
                "season": int(last_watched_ep.season_number),
                "episode": int(last_watched_ep.episode_number) + 1,
                "label": f"S{int(last_watched_ep.season_number):02d}E{int(last_watched_ep.episode_number) + 1:02d}",
                "has_resource": external_playable,
                "premiere_date": None,
                "is_played": False,
            }
        elif remaining_eps:
            next_ep = remaining_eps[0]
    else:
        next_ep = remaining_eps[0] if remaining_eps else (unaired_eps[0] if unaired_eps else None)

    eff_aired_total = max(len(aired_eps), known_aired_total) if work.media_type != "movie" else 0
    if work.media_type == "movie":
        pct = round(min(99.0, pos * 100.0 / runtime), 1) if (runtime and pos and not finished) else (100.0 if finished else 0.0)
    else:
        pct = round(min(100.0, len(played_eps) * 100.0 / eff_aired_total), 1) if eff_aired_total else 0.0

    def ep_out(e: Any) -> Optional[Dict[str, Any]]:
        if e is None:
            return None
        return {
            "season": int(e.season_number),
            "episode": int(e.episode_number),
            "label": f"S{int(e.season_number):02d}E{int(e.episode_number):02d}",
            "has_resource": e.episode_id in ep_resource_ids,
            "premiere_date": _premiere(e) or None,
            "is_played": bool(e.is_played),
        }

    last_played = _last_played_at(work, eps)
    label = BUCKET_LABELS.get(bucket, bucket)
    if bucket == "watching" and work.media_type != "movie" and last_watched_ep is not None:
        label = f"观看中 · 看到 S{int(last_watched_ep.season_number):02d}E{int(last_watched_ep.episode_number):02d}"
    elif bucket == "watching" and work.media_type == "movie" and pct:
        label = f"观看中 · {pct:.0f}%"

    return {
        "bucket": bucket,
        "is_midnight": is_midnight,
        "is_av": is_av,
        "is_pending": is_pending,
        "bucket_label": BUCKET_LABELS.get(bucket, bucket),
        "watch_label": label,
        "group": group,
        "group_label": GROUP_LABELS.get(group, ""),
        "reason": reason,
        "sources": list(sources),
        "source_labels": [SOURCE_LABELS.get(s, s) for s in sources],
        "tracked": tracked,
        "started": started,
        "playable": any_playable,
        "in_library": bool(playable),
        "external_playable": bool(external_playable),
        "playable_source": playable_source,
        "subscription_status": sub.get("status") or "",
        "subscription_state_label": (sub.get("detail") or {}).get("state_label") or "",
        "ep_registered": len(eps),
        "ep_aired": eff_aired_total,
        "ep_played": len(played_eps),
        "ep_remaining": max(len(remaining_eps), max(0, eff_aired_total - len(played_eps))),
        "ep_unaired": len(unaired_eps),
        "next_episode": ep_out(next_ep) if next_ep is not None else synthetic_next_ep,
        "current_episode": ep_out(current_ep),
        "last_watched_episode": ep_out(last_watched_ep),
        "progress_pct": pct,
        "has_new": bool(group == "new"),
        # v2.5.97 哥哥定：有新集不标已看、没看完不标。is_finished 只给真看完
        # 且无未播集/订阅追更待更（caught_up 等待更新不算看完）。
        "is_finished": bool(finished and not (
            work.media_type != "movie" and (unaired_eps or sub.get("status") == "active"))),
        "last_played_at": last_played.isoformat() if last_played else None,
        "override": override or "",
    }


def _last_played_at(work: Any, eps: List[Any]) -> Optional[datetime]:
    # v2.6.7 进度观测时刻纳入最近观看排序（无日期进度补时间是保守
    # 下界，只靠它真最近看的剧在观看中/继续播放里排不进前排）
    cands = [getattr(work, "last_played_at", None)]
    cands += [e.last_played_at for e in eps if getattr(e, "last_played_at", None)]
    for o in [work, *eps]:
        meta = getattr(o, "meta_json", None)
        raw = meta.get("progress_observed_at") if isinstance(meta, dict) else None
        if raw:
            try:
                cands.append(datetime.fromisoformat(str(raw).replace("Z", "+00:00")))
            except Exception:
                pass
    cands = [c for c in cands if c is not None]
    if not cands:
        return None
    out = max(cands)
    if out.tzinfo is None:
        out = out.replace(tzinfo=timezone.utc)
    return out


# 全库派生约 2 秒（1512 作品 + 1.8 万集全量 ORM 现算），映射设置/仪表盘/Views
# 并发调用会互相拖慢并占满线程池：60 秒进程内缓存 + 单飞锁（与日历/子片单
# 既有 60 秒缓存同口径）。指定作品的现算不走缓存；人工动作后由调用方失效。
_wq_cache: Dict[str, Dict[str, Any]] = {}  # 多用户分桶
_wq_generation = 0  # 失效代际：后台刷新跨失效完成不得覆盖


def _wq_bucket():
    from .users import user_cache_prefix

    return _wq_cache.setdefault(user_cache_prefix(), {"at": 0.0, "data": None, "refreshing": False})
_wq_lock = threading.Lock()


def invalidate_watch_queue_cache(cascade_snapshot: bool = False, hard: bool = False) -> None:
    """失效追看队列缓存。v2.4.30 分级失效：默认只把队列标记过期
    （SWR 保留旧分区先回、后台单飞重算），不再连带整库作品快照/
    历史/全部响应（收藏等轻操作曾因此让 dashboard 重算 ~5.9s）；
    入库/删库等结构性变更显式 cascade_snapshot=True（整桶清空+
    快照失效）或走 invalidate_all_read_caches。单部轻操作优先
    refresh_watch_queue_entry 就地更新该部，分区计数立即准确。"""
    global _wq_generation
    with _wq_lock:
        _wq_generation += 1
        if hard or cascade_snapshot:
            _wq_cache.clear()
        else:
            for bucket in _wq_cache.values():
                bucket["at"] = 0.0
                bucket["refreshing"] = False
    if cascade_snapshot:
        try:
            from .perf_cache import invalidate_works_snapshot
            invalidate_works_snapshot()
        except Exception:
            pass


def refresh_watch_queue_entry(session, work_id) -> bool:
    """单部轻操作后就地更新追看缓存里该部分区（现算单部，毫秒级），
    避免整队过期重算；缓存未热时不做事（下次全量现算即最新）。"""
    bucket = _wq_bucket()
    if bucket.get("data") is None:
        return False
    try:
        infos = _compute_watch_queue_uncached(session, [work_id])
    except Exception:
        return False
    info = infos.get(work_id)
    with _wq_lock:
        if bucket.get("data") is not None and info is not None:
            bucket["data"][work_id] = info
            return True
    return False


def _refresh_watch_queue_bg(bucket, user_ctx, generation: int, has_user_ctx: bool = True) -> None:
    try:
        from ..db.session import Session
        from .users import set_current_user

        if has_user_ctx:
            set_current_user(user_ctx)
        with Session() as s:
            data = _compute_watch_queue_uncached(s, None)
        with _wq_lock:
            if bucket["data"] is not None and generation == _wq_generation:
                bucket.update(at=time.time(), data=data)
                try:
                    from .perf_cache import expire_response_keys
                    expire_response_keys("dashboard:", "works:", "mp-subs:")
                except Exception:
                    pass
    except Exception:
        pass
    finally:
        with _wq_lock:
            if generation == _wq_generation:
                bucket["refreshing"] = False


def filter_watch_queue_by_mode(
    infos: Dict[uuid.UUID, Dict[str, Any]],
    adult_mode: str = "exclude",
) -> Dict[uuid.UUID, Dict[str, Any]]:
    """按三空间视角过滤队列：exclude(仅常规，手加除外) | only(仅午夜) | av(仅AV) | all(非AV兼容)。"""
    mode = (adult_mode or "exclude").strip().lower()
    if mode == "av":
        return {wid: info for wid, info in infos.items() if info.get("is_av")}
    if mode == "all":
        return {wid: info for wid, info in infos.items() if not info.get("is_av")}
    if mode == "only":
        return {wid: info for wid, info in infos.items() if info.get("is_midnight") and not info.get("is_av")}
    # exclude：常规模式隐藏午夜/AV/待审核（仅手工显式加入的午夜除外，
    # AV 与待审核手工加入也不进常规，v3.5.23）
    out: Dict[uuid.UUID, Dict[str, Any]] = {}
    for wid, info in infos.items():
        if info.get("is_av"):
            continue
        if info.get("is_pending") or (
                info.get("is_midnight")
                and "manual" not in (info.get("sources") or [])):
            cp = dict(info)
            cp["bucket"] = "none"
            cp["group"] = ""
            cp["reason"] = "常规模式隐藏午夜剧场/待审核"
            out[wid] = cp
        else:
            out[wid] = info
    return out


def compute_watch_queue(
    session,
    work_ids: Optional[Iterable[uuid.UUID]] = None,
    adult_mode: str = "exclude",
    force_uncached: bool = False,
) -> Dict[uuid.UUID, Dict[str, Any]]:
    if work_ids is not None:
        wanted_list = list(work_ids)
        if not wanted_list:
            return {}
        if not force_uncached:
            # 优先直接命中全库热缓存切片（<1ms），避免首页/详情反复全表扫 1.8 万条集资源关联；
            # 冷缓存预热后必须读取未过滤的全空间 bucket["data"]，防止 AV 作品被 adult_mode="all" 误滤空！
            cached_all = _wq_bucket()["data"]
            if cached_all is None:
                compute_watch_queue(session, None, adult_mode="all")
                cached_all = _wq_bucket()["data"] or {}
            sub = {wid: cached_all[wid] for wid in wanted_list if wid in cached_all}
            return filter_watch_queue_by_mode(sub, adult_mode)
        raw = _compute_watch_queue_uncached(session, wanted_list)
        return filter_watch_queue_by_mode(raw, adult_mode)
    import contextvars as _ctxvars
    from .users import _current_user, _NO_CONTEXT

    bucket = _wq_bucket()
    now = time.time()
    data = bucket["data"]
    if data is not None:
        if now - bucket["at"] >= 60:
            with _wq_lock:
                if not bucket["refreshing"] and bucket["data"] is not None \
                        and time.time() - bucket["at"] >= 60:
                    bucket["refreshing"] = True
                    raw_u = _current_user.get()
                    has_u = raw_u is not _NO_CONTEXT
                    u_ctx = raw_u if has_u else None
                    _ctx = _ctxvars.copy_context()
                    threading.Thread(
                        target=lambda _u=u_ctx, _h=has_u: _ctx.run(
                            _refresh_watch_queue_bg, bucket, _u, _wq_generation, _h),
                        daemon=True).start()
        return filter_watch_queue_by_mode(data, adult_mode)
    with _wq_lock:
        data = bucket["data"]
        if data is not None:
            return filter_watch_queue_by_mode(data, adult_mode)
        data = _compute_watch_queue_uncached(session, None)
        bucket.update(at=time.time(), data=data)
        return filter_watch_queue_by_mode(data, adult_mode)


def _compute_watch_queue_uncached(session, work_ids: Optional[Iterable[uuid.UUID]] = None) -> Dict[uuid.UUID, Dict[str, Any]]:
    """全库（或指定作品）派生分区。"""
    wanted = list(work_ids) if work_ids is not None else None
    if wanted is not None and not wanted:
        return {}
    from .users import is_super, personalize_episodes

    _is_admin = is_super()
    # 复用作品快照（已含墓碑过滤与普通用户 overlay），不再全表查 works；
    # 写操作同时失效快照与追看缓存，口径与原 60s SWR 一致。
    from .perf_cache import get_alive_works_snapshot
    from ..db.session import id_in

    alive, _by_id, _dead = get_alive_works_snapshot()
    if wanted is not None:
        wanted_set = set(wanted)
        works = [w for w in alive if w.work_id in wanted_set]
    else:
        works = list(alive)
    if not works:
        return {}
    ids = [w.work_id for w in works]

    eps_by_work: Dict[uuid.UUID, List[Episode]] = defaultdict(list)
    _eps = personalize_episodes(
        session, session.scalars(
            select(Episode).options(load_only(
                Episode.episode_id, Episode.work_id, Episode.season_number,
                Episode.episode_number, Episode.is_played,
                Episode.playback_position_ticks, Episode.last_played_at,
                Episode.meta_json,
            )).where(id_in(Episode.work_id, ids, session))).all())
    for e in _eps:
        eps_by_work[e.work_id].append(e)

    ep_resource_ids = set(
        session.scalars(
            select(ResourceEpisodeLink.episode_id)
            .join(ResourceVersion, ResourceVersion.resource_id == ResourceEpisodeLink.resource_id)
            .join(Episode, Episode.episode_id == ResourceEpisodeLink.episode_id)
            .where(ResourceVersion.availability == "current",
                   id_in(Episode.work_id, ids, session))
        ).all()
    )
    playable_works = set(
        session.scalars(
            select(ResourceVersion.work_id).where(
                ResourceVersion.availability == "current",
                id_in(ResourceVersion.work_id, ids, session),
            )
        ).all()
    )

    subs: Dict[uuid.UUID, Dict[str, Any]] = {}
    for intent in ([] if not _is_admin else session.scalars(
        select(SubscriptionIntent).options(load_only(
            SubscriptionIntent.work_id, SubscriptionIntent.status,
            SubscriptionIntent.detail)).where(
            id_in(SubscriptionIntent.work_id, ids, session),
            SubscriptionIntent.status.in_(("active", "paused")),
        )
    ).all()):
        if intent.work_id:
            subs[intent.work_id] = {"status": intent.status, "detail": dict(intent.detail or {})}

    sources_by_work: Dict[uuid.UUID, List[str]] = defaultdict(list)
    overrides: Dict[uuid.UUID, str] = {}
    for rec in ([] if not _is_admin else session.scalars(
            select(IntakeRecord).options(load_only(
                IntakeRecord.work_id, IntakeRecord.intake_kind,
                IntakeRecord.intake_key, IntakeRecord.label,
            )).where(
                id_in(IntakeRecord.work_id, ids, session),
                or_(
                    IntakeRecord.intake_kind.in_((
                        "watch_queue", "emby_favorite", "vidora_favorite",
                        "trakt_watchlist")),
                    IntakeRecord.label.like("%想看%"),
                    IntakeRecord.label.ilike("%watchlist%"),
                ),
            )).all()):
        kind = rec.intake_kind or ""
        label = rec.label or ""
        if kind == "watch_queue":
            key = rec.intake_key or ""
            if key == "manual":
                _add_source(sources_by_work[rec.work_id], "manual")
            elif key in ("dismissed", "snoozed"):
                # dismissed 优先于 snoozed
                if overrides.get(rec.work_id) != "dismissed":
                    overrides[rec.work_id] = key
            continue
        if kind in ("emby_favorite", "vidora_favorite"):
            _add_source(sources_by_work[rec.work_id], "external_favorite")
            if kind == "emby_favorite":
                playable_works.add(rec.work_id)  # 外部收藏服可跨服播
        elif kind == "trakt_watchlist" or "想看" in label or "watchlist" in label.lower():
            _add_source(sources_by_work[rec.work_id], "want")

    if not _is_admin:
        from ..models.schema import UserWorkState
        from .users import current_user_id

        for st in session.scalars(select(UserWorkState).options(load_only(
                UserWorkState.work_id, UserWorkState.queue_manual,
                UserWorkState.queue_override, UserWorkState.is_favorite,
                UserWorkState.favorite_intent)).where(
                UserWorkState.user_id == current_user_id(),
                id_in(UserWorkState.work_id, ids, session))).all():
            if st.queue_manual:
                _add_source(sources_by_work[st.work_id], "manual")
            if st.queue_override in ("dismissed", "snoozed"):
                overrides[st.work_id] = st.queue_override
            if st.is_favorite and st.favorite_intent == "want":
                _add_source(sources_by_work[st.work_id], "want")

    out: Dict[uuid.UUID, Dict[str, Any]] = {}
    for w in works:
        sources = list(sources_by_work.get(w.work_id) or [])
        if w.work_id in subs:
            sources = ["subscription"] + [s for s in sources if s != "subscription"]
        if is_want_favorite(w):
            _add_source(sources, "want")  # want 只进待观看（v2.5.23）
        elif w.is_favorite and "favorite" not in sources:
            # 收藏排在订阅之后、其余来源之前
            idx = 1 if sources and sources[0] == "subscription" else 0
            sources.insert(idx, "favorite")
        eps = eps_by_work.get(w.work_id) or []
        main_playable = w.work_id in playable_works or any(e.episode_id in ep_resource_ids for e in eps)
        wmeta = w.meta_json if isinstance(w.meta_json, dict) else {}
        ext_playable = str(wmeta.get("provider_availability") or "") == "available"
        info = resolve_bucket(
            w, eps, ep_resource_ids, sources,
            subscription=subs.get(w.work_id),
            override=overrides.get(w.work_id, ""),
            playable=main_playable,
            external_playable=ext_playable,
        )
        if info["bucket"] in ("watching", "caught_up") and not sources:
            info["sources"] = ["started"]
            info["source_labels"] = [SOURCE_LABELS["started"]]
        out[w.work_id] = info
    return out


def _add_source(lst: List[str], src: str) -> None:
    if src not in lst:
        lst.append(src)


def bucket_ids(infos: Dict[uuid.UUID, Dict[str, Any]], bucket: str) -> List[uuid.UUID]:
    """bucket=watching 含等待更新（观看中页/侧边栏口径）。"""
    if bucket == "watching":
        return [wid for wid, i in infos.items() if i["bucket"] in ("watching", "caught_up")]
    return [wid for wid, i in infos.items() if i["bucket"] == bucket]


def queue_counts(infos: Dict[uuid.UUID, Dict[str, Any]]) -> Dict[str, Any]:
    counts: Dict[str, Any] = {
        "queued": 0, "watching": 0, "caught_up": 0, "finished": 0,
        "dismissed": 0, "snoozed": 0,
        "queued_groups": {g: 0 for g in QUEUED_GROUPS},
        "watching_groups": {g: 0 for g in WATCHING_GROUPS},
        "by_source": {},
    }
    for info in infos.values():
        b = info["bucket"]
        if b in counts:
            counts[b] += 1
        if b == "queued" and info["group"] in counts["queued_groups"]:
            counts["queued_groups"][info["group"]] += 1
        if b in ("watching", "caught_up") and info["group"] in counts["watching_groups"]:
            counts["watching_groups"][info["group"]] += 1
        if b in ("queued", "watching", "caught_up"):
            for src in info["sources"]:
                counts["by_source"][src] = counts["by_source"].get(src, 0) + 1
    counts["watching_total"] = counts["watching"] + counts["caught_up"]
    return counts


def sort_queue_items(items: List[Dict[str, Any]], bucket: str) -> List[Dict[str, Any]]:
    """items 需带 watch 信息与 rating/title/last_played_at。"""
    if bucket == "queued":
        order = {g: i for i, g in enumerate(QUEUED_GROUPS)}
        return sorted(
            items,
            key=lambda x: (
                order.get(x["watch"]["group"], 9),
                0 if "subscription" in x["watch"]["sources"] else 1,
                -(x.get("rating") or 0),
                x.get("title") or "",
            ),
        )
    order = {g: i for i, g in enumerate(WATCHING_GROUPS)}
    return sorted(
        items,
        key=lambda x: (
            order.get(x["watch"]["group"], 9),
            _neg_ts(x["watch"].get("last_played_at")),
            -(x.get("rating") or 0),
            x.get("title") or "",
        ),
    )


def _neg_ts(iso: Optional[str]) -> float:
    if not iso:
        return 0.0
    try:
        return -datetime.fromisoformat(iso).timestamp()
    except Exception:
        return 0.0


def _patch_snapshot_favorite(work: Work) -> None:
    """收藏轻操作就地补丁共享快照单部字段，免整库失效（v2.4.30）。
    调用方随后 commit；补丁与落库同值，事务异常时快照至多 60s SWR 自愈。"""
    try:
        from .perf_cache import patch_work_snapshot
        patch_work_snapshot(work.work_id, {
            "is_favorite": bool(work.is_favorite),
            "meta_json": dict(work.meta_json or {}),
        })
    except Exception:
        pass


def favorite_intent_of(work) -> str:
    """收藏意图统一口径（v2.5.23）：meta_json.favorite_intent，want|loved|''。
    普通用户个性化副本由 personalize_works 把个人 intent 写进副本 meta。"""
    meta = getattr(work, "meta_json", None)
    if isinstance(meta, dict):
        return str(meta.get("favorite_intent") or "").strip().lower()
    return ""


def is_loved_favorite(work) -> bool:
    """真收藏（进影视收藏/计数）：want 只进待观看，不进影视收藏（哥哥定）。"""
    return bool(getattr(work, "is_favorite", False)) and favorite_intent_of(work) != "want"


def is_want_favorite(work) -> bool:
    return bool(getattr(work, "is_favorite", False)) and favorite_intent_of(work) == "want"


def ensure_want_intent(work) -> None:
    """播放器/外服收藏=想看 want（v2.5.90 哥哥定）：未开看进待观看、
    有进度进观看中；不降级已有真收藏 loved，VL 内再点才升级真收藏。"""
    if favorite_intent_of(work) in ("loved", "want"):
        return
    meta = dict(work.meta_json or {}) if isinstance(work.meta_json, dict) else {}
    meta["favorite_intent"] = "want"
    work.meta_json = meta


def ensure_loved_intent(work) -> None:
    """同步/恢复路径补写真收藏标记（v2.5.29 定、v2.5.30 补强）：
    Trakt 收藏/高分、Emby 收藏同步进来的，一律算真收藏 loved，
    空 intent 与旧 want 都升级；Trakt 想看（watchlist）不走这里，
    只进待观看。"""
    if favorite_intent_of(work) == "loved":
        return
    meta = dict(work.meta_json or {}) if isinstance(work.meta_json, dict) else {}
    meta["favorite_intent"] = "loved"
    work.meta_json = meta


def backfill_empty_favorite_intent(session) -> int:
    """存量空 intent 收藏回填 loved（v2.5.29，幂等，启动时跑）：
    早期 Trakt/Emby 同步只写 is_favorite 没写 intent，显示算真收藏、
    清理却会误清；哥哥定这批（含 Trakt 想看/示范残留）全部加入真收藏。
    只补空缺，want/loved 不动。返回回填部数（超管作品 + 普通用户状态）。"""
    from ..models.schema import UserWorkState

    n = 0
    for work in session.scalars(select(Work).where(Work.is_favorite.is_(True))).all():
        if not favorite_intent_of(work):
            ensure_loved_intent(work)
            n += 1
    for st in session.scalars(
        select(UserWorkState).where(UserWorkState.is_favorite.is_(True))
    ).all():
        if not str(st.favorite_intent or "").strip():
            st.favorite_intent = "loved"
            n += 1
    if n:
        session.commit()
    return n


def upgrade_want_favorite_to_loved(session) -> int:
    """存量 want 收藏升级真收藏 loved（v2.5.30，幂等，启动时跑）：
    虚拟服/Vidora 点收藏=真收藏定版后，旧 want（未看完点收藏记的想看）
    一并升级；Trakt 想看不点收藏、不在此列。返回升级部数。"""
    from ..models.schema import UserWorkState

    n = 0
    for work in session.scalars(select(Work).where(Work.is_favorite.is_(True))).all():
        if favorite_intent_of(work) == "want":
            ensure_loved_intent(work)
            n += 1
    for st in session.scalars(
        select(UserWorkState).where(UserWorkState.is_favorite.is_(True))
    ).all():
        if str(st.favorite_intent or "").strip().lower() == "want":
            st.favorite_intent = "loved"
            n += 1
    if n:
        session.commit()
    return n


def apply_work_favorite(session, work: Work, fav: bool, note: str = "", auto: bool = False, loved: bool = False) -> str:
    """收藏口径（v2.5.90 哥哥定）：
    - 播放器（虚拟服/Vidora/外服 Emby）点收藏 = 想看 want：未开看进
      待观看，有进度进观看中，不算真收藏、不进影视收藏计数；
    - VL 内再点收藏（loved=True）升级真收藏 loved；VL 管理台/批量/
      人物页/评分≥8 自动收藏直接 loved，看完不自动取消；
    - want 不降级已有 loved；取消收藏清除 is_favorite 与 intent。
    返回 'loved' | 'want' | ''。
    """
    from ..models.schema import Favorite
    from .users import current_user, get_work_state

    _u = current_user()
    if _u is not None and _u.get("role") != "super_admin":
        st = get_work_state(session, work.work_id)
        if fav:
            st.is_favorite = True
            st.favorite_intent = "loved" if (loved or st.favorite_intent == "loved") else "want"
            if not auto:
                st.favorite_suppressed = False
            session.flush()
            return st.favorite_intent
        st.is_favorite = False
        st.favorite_intent = ""
        st.favorite_suppressed = True
        session.flush()
        return ""

    meta = dict(work.meta_json or {}) if isinstance(work.meta_json, dict) else {}
    if fav:
        work.is_favorite = True
        intent = "loved" if (loved or favorite_intent_of(work) == "loved") else "want"
        meta["favorite_intent"] = intent
        if not auto:
            # 手动收藏清除评分自动收藏的 optout，之后评分规则恢复生效
            meta.pop("rating_fav_optout", None)
        work.meta_json = meta
        _fav_row = session.get(Favorite, work.work_id)
        if not _fav_row:
            session.add(Favorite(work_id=work.work_id, note=note or ("真爱收藏" if intent == "loved" else "待观看想看")))
        elif loved and _fav_row.note in ("待观看想看", "Vidora/Emby 收藏"):
            # 再点收藏把存量想看升级为真收藏，来源备注同步更新
            _fav_row.note = note or "真爱收藏"
        _patch_snapshot_favorite(work)
        return intent
    work.is_favorite = False
    meta.pop("favorite_intent", None)
    # 手动取消收藏记 optout：之后改评分不再强行加回（手动再收藏可解除）
    meta["rating_fav_optout"] = True
    work.meta_json = meta
    row = session.get(Favorite, work.work_id)
    if row:
        session.delete(row)
    _patch_snapshot_favorite(work)
    return ""


def maybe_rating_auto_favorite(session, work: Work) -> bool:
    """老板 2026-12-15 定：手动评分 >=8 自动加入收藏（真收藏 loved）。
    已收藏不重复；手动取消过（rating_fav_optout）不强行加回；
    评分降到 8 以下不自动取消收藏（收藏去留归手动）。返回是否本次新加。"""
    from .users import current_user, get_work_state

    _u = current_user()
    if _u is not None and _u.get("role") != "super_admin":
        st = get_work_state(session, work.work_id)
        if int(st.personal_rating or 0) < 8 or (st.is_favorite and st.favorite_intent != "want") or st.favorite_suppressed:
            return False
        apply_work_favorite(session, work, True, note="评分8分以上自动收藏", auto=True, loved=True)
        return True
    if int(work.personal_rating or 0) < 8 or is_loved_favorite(work):
        return False
    meta = work.meta_json if isinstance(work.meta_json, dict) else {}
    if meta.get("rating_fav_optout"):
        return False
    apply_work_favorite(session, work, True, note="评分8分以上自动收藏", auto=True, loved=True)
    return True


def clear_want_favorite_on_finished(session, work: Work) -> bool:
    """作品真正「看完」时，自动清理未看时点的临时想看红心（favorite_intent=='want'）；
    看完之后再次点的真收藏（'loved'）永久保留不动；追更中仍在订阅的剧集不误清。
    """
    from ..models.schema import Favorite
    from .users import current_user, get_work_state

    _u = current_user()
    if _u is not None and _u.get("role") != "super_admin":
        st = get_work_state(session, work.work_id)
        if not st.is_favorite or st.favorite_intent != "want":
            # 只清想看 want；loved 与空 intent（存量真收藏）看完不自动取消（v2.5.29）
            return False
        st.is_favorite = False
        st.favorite_intent = ""
        session.flush()
        return True
    if not work.is_favorite:
        return False
    meta = dict(work.meta_json or {}) if isinstance(work.meta_json, dict) else {}
    intent = str(meta.get("favorite_intent") or "").strip().lower()
    if intent != "want":
        # 只清想看 want；loved 与空 intent（存量真收藏）看完不自动取消（v2.5.29）
        return False
    # 剧集若仍有活跃 MP 订阅或未播集，属于「等待更新」而非「真正看完」，保留不误清
    if work.media_type == "tv":
        active_sub = session.scalar(
            select(SubscriptionIntent).where(
                SubscriptionIntent.work_id == work.work_id,
                SubscriptionIntent.status == "active",
            )
        )
        if active_sub:
            return False
    work.is_favorite = False
    meta.pop("favorite_intent", None)
    work.meta_json = meta
    row = session.get(Favorite, work.work_id)
    if row:
        session.delete(row)
    _patch_snapshot_favorite(work)
    return True


def apply_watch_queue_action(session, work: Work, action: str) -> Dict[str, Any]:
    """人工加入/移除/搁置/恢复。只动 intake_records 追踪标记，不删作品、
    不取消 MP 订阅、不动收藏。移除永久抑制自动加回，直到 resume/join。"""
    if action not in ("join", "remove", "snooze", "resume"):
        raise ValueError(f"bad action: {action}")
    from .users import current_user, get_work_state

    _u = current_user()
    if _u is not None and _u.get("role") != "super_admin":
        st = get_work_state(session, work.work_id)
        if action == "join":
            st.queue_manual = True
            st.queue_override = ""
        elif action == "remove":
            st.queue_manual = False
            st.queue_override = "dismissed"
        elif action == "snooze":
            st.queue_override = "snoozed"
        elif action == "resume":
            st.queue_override = ""
        session.flush()
        infos = compute_watch_queue(session, [work.work_id], force_uncached=True)
        return infos.get(work.work_id) or {}
    rows = {
        r.intake_key: r
        for r in session.scalars(
            select(IntakeRecord).where(
                IntakeRecord.work_id == work.work_id,
                IntakeRecord.intake_kind == "watch_queue",
            )
        ).all()
    }

    def ensure(key: str, label: str) -> None:
        if key in rows:
            rows[key].last_seen_at = utcnow()
        else:
            session.add(IntakeRecord(
                work_id=work.work_id, intake_kind="watch_queue",
                intake_key=key, label=label, detail={"action_at": utcnow().isoformat()},
            ))

    def drop(key: str) -> None:
        if key in rows:
            session.delete(rows[key])

    if action == "join":
        drop("dismissed"); drop("snoozed"); ensure("manual", "手动加入待观看")
    elif action == "remove":
        drop("manual"); drop("snoozed"); ensure("dismissed", "人工移出待观看/观看中")
    elif action == "snooze":
        ensure("snoozed", "人工搁置")
    elif action == "resume":
        drop("dismissed"); drop("snoozed")
    session.flush()
    infos = compute_watch_queue(session, [work.work_id], force_uncached=True)
    return infos.get(work.work_id) or {}
