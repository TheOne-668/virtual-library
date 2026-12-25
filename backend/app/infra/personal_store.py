"""M2 全员单轨个人状态、收藏抑制、写时投影与切线审计仓储（infra/personal_store.py）。

职责：
- 含 super_admin 在内的全部用户统一写入 user_work_state / user_episode_state；
- 每次写入都在同一事务内增量重算 user_work_projection（“一剧一条”唯一真相源）；
- 维护 favorite_suppressions（手动取消持续抑制）及合片迁移；
- 记录 playback_events 幂等审计与 playback_routing_logs 切线审计。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.personal.arbiter import (
    ArbitrationResult,
    IncomingProgressEvent,
    ProgressSnapshot,
    arbitrate_progress,
)
from app.domain.personal.favorite import FavoriteDecision, resolve_favorite_transition
from app.domain.personal.projection import (
    EpisodeStateInput,
    WorkProjectionResult,
    WorkStateInput,
    compute_work_projection,
    sort_resume_projections,
)
from app.domain.routing.audit import build_routing_audit
from app.domain.types import FavoriteState, Space, TimeProvenance
from app.models.schema import (
    Episode,
    FavoriteSuppression,
    PlaybackEvent,
    PlaybackRoutingLog,
    UserEpisodeState,
    UserWorkProjection,
    UserWorkState,
    Work,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _work_space(work: Work) -> Space:
    cs = str(getattr(work, "classification_state", "") or "").strip().lower()
    cat = str(getattr(work, "primary_category", "") or "")
    if cs == "av" or cat == "AV":
        return Space.AV
    if cs == "midnight" or cat == "午夜剧场":
        return Space.MIDNIGHT
    return Space.REGULAR


def _parse_fav_state(uws: UserWorkState | None) -> FavoriteState:
    if uws is None or not uws.is_favorite:
        return FavoriteState.NONE
    intent = str(uws.favorite_intent or "").strip().lower()
    return FavoriteState.WANT if intent == "want" else FavoriteState.LOVED


def _get_or_create_uws(session: Session, user_id: uuid.UUID, work_id: uuid.UUID) -> UserWorkState:
    row = session.get(UserWorkState, (user_id, work_id))
    if row is None:
        row = UserWorkState(user_id=user_id, work_id=work_id)
        session.add(row)
        session.flush()
    return row


def _get_or_create_ues(session: Session, user_id: uuid.UUID, episode_id: uuid.UUID) -> UserEpisodeState:
    row = session.get(UserEpisodeState, (user_id, episode_id))
    if row is None:
        row = UserEpisodeState(user_id=user_id, episode_id=episode_id)
        session.add(row)
        session.flush()
    return row


def refresh_work_projection(session: Session, user_id: uuid.UUID, work_id: uuid.UUID) -> WorkProjectionResult | None:
    """在当前事务内重算并持久化 (user_id, work_id) 的唯一读投影行。"""
    work = session.get(Work, work_id)
    if work is None:
        return None
    uws = session.get(UserWorkState, (user_id, work_id))
    work_input = WorkStateInput(
        is_played=bool(uws.is_played) if uws else False,
        ticks=int(uws.playback_position_ticks or 0) if uws else 0,
        watched_at=uws.watched_at if uws else None,
        observed_at=uws.observed_at if uws else None,
        last_played_source=(uws.last_played_source or "") if uws else "",
        favorite_state=_parse_fav_state(uws),
    )

    ep_inputs: list[EpisodeStateInput] = []
    if work.media_type == "tv":
        eps = session.scalars(select(Episode).where(Episode.work_id == work_id)).all()
        ep_ids = [e.episode_id for e in eps]
        ues_map: dict[uuid.UUID, UserEpisodeState] = {}
        if ep_ids:
            for st in session.scalars(
                select(UserEpisodeState).where(
                    UserEpisodeState.user_id == user_id,
                    UserEpisodeState.episode_id.in_(ep_ids),
                )
            ).all():
                ues_map[st.episode_id] = st
        for e in eps:
            st = ues_map.get(e.episode_id)
            ep_inputs.append(
                EpisodeStateInput(
                    episode_id=str(e.episode_id),
                    season_number=int(e.season_number or 0),
                    episode_number=int(e.episode_number or 0),
                    is_played=bool(st.is_played) if st else False,
                    ticks=int(st.playback_position_ticks or 0) if st else 0,
                    watched_at=st.watched_at if st else None,
                    observed_at=st.observed_at if st else None,
                    last_played_source=(st.last_played_source or "") if st else "",
                )
            )

    res = compute_work_projection(
        work_id=str(work_id),
        media_type=work.media_type,
        space=_work_space(work),
        work_state=work_input,
        episode_states=ep_inputs,
    )

    proj = session.get(UserWorkProjection, (user_id, work_id))
    now = _utcnow()
    res_ep_uuid = uuid.UUID(res.resume_episode_id) if res.resume_episode_id else None
    if proj is None:
        proj = UserWorkProjection(
            user_id=user_id,
            work_id=work_id,
            space=res.space.value,
            in_resume=res.in_resume,
            resume_episode_id=res_ep_uuid,
            resume_ticks=res.resume_ticks,
            resume_sort_at=res.resume_sort_at,
            watch_state=res.watch_state,
            favorite_state=res.favorite_state.value,
            watched_episode_count=res.watched_episode_count,
            total_episode_count=res.total_episode_count,
            updated_at=now,
        )
        session.add(proj)
    else:
        proj.space = res.space.value
        proj.in_resume = res.in_resume
        proj.resume_episode_id = res_ep_uuid
        proj.resume_ticks = res.resume_ticks
        proj.resume_sort_at = res.resume_sort_at
        proj.watch_state = res.watch_state
        proj.favorite_state = res.favorite_state.value
        proj.watched_episode_count = res.watched_episode_count
        proj.total_episode_count = res.total_episode_count
        proj.updated_at = now
    session.flush()
    return res


def apply_progress_event_single_track(
    session: Session,
    *,
    user_id: uuid.UUID,
    work_id: uuid.UUID,
    idempotency_key: str,
    incoming: IncomingProgressEvent,
    episode_id: uuid.UUID | None = None,
    known_echo_origin_ids: frozenset[str] = frozenset(),
) -> ArbitrationResult:
    """幂等处理单条进度/已看事件，全员写单轨状态并同步刷新写时投影。"""
    dup = session.scalar(select(PlaybackEvent).where(PlaybackEvent.idempotency_key == idempotency_key))
    if dup is not None:
        if episode_id is not None:
            st = _get_or_create_ues(session, user_id, episode_id)
        else:
            st = _get_or_create_uws(session, user_id, work_id)
        snap = ProgressSnapshot(
            is_played=bool(st.is_played),
            ticks=int(st.playback_position_ticks or 0),
            manual_locked=bool(st.manual_locked),
            watched_at=st.watched_at,
            observed_at=st.observed_at,
            synced_at=st.synced_at,
            last_played_source=st.last_played_source or "",
        )
        return ArbitrationResult(outcome="duplicate", next_state=snap, changed=False)

    if episode_id is not None:
        target = _get_or_create_ues(session, user_id, episode_id)
    else:
        target = _get_or_create_uws(session, user_id, work_id)

    cur_snap = ProgressSnapshot(
        is_played=bool(target.is_played),
        ticks=int(target.playback_position_ticks or 0),
        manual_locked=bool(target.manual_locked),
        watched_at=target.watched_at,
        observed_at=target.observed_at,
        synced_at=target.synced_at,
        last_played_source=target.last_played_source or "",
    )
    res = arbitrate_progress(cur_snap, incoming, known_echo_origin_ids=known_echo_origin_ids)

    now = _utcnow()
    if res.changed:
        ns = res.next_state
        target.is_played = ns.is_played
        target.playback_position_ticks = ns.ticks
        target.manual_locked = ns.manual_locked
        if ns.manual_locked and target.manual_locked_at is None:
            target.manual_locked_at = now
        target.watched_at = ns.watched_at
        target.observed_at = ns.observed_at
        target.synced_at = ns.synced_at
        target.last_played_source = ns.last_played_source
        target.last_played_at = ns.watched_at or target.last_played_at
        target.updated_at = now
        # 若为单集事件且已看完所有集，不强行覆盖整剧手动锁，但刷新投影
        session.flush()

    action_name = (
        "played"
        if incoming.is_played is True
        else ("unplayed" if incoming.is_played is False else "progress")
    )
    session.add(
        PlaybackEvent(
            idempotency_key=idempotency_key,
            user_id=user_id,
            work_id=work_id,
            episode_id=episode_id,
            source_kind=incoming.provenance.value,
            action=action_name,
            ticks=int(incoming.ticks or 0),
            is_played=incoming.is_played,
            event_at=incoming.event_at,
            origin_event_id=incoming.origin_event_id,
            outcome=res.outcome,
            created_at=now,
        )
    )
    session.flush()
    refresh_work_projection(session, user_id, work_id)
    return res


def apply_favorite_event_single_track(
    session: Session,
    *,
    user_id: uuid.UUID,
    work_id: uuid.UUID,
    event_kind: str,
    rating: int | None = None,
) -> FavoriteDecision:
    """全员单轨收藏双层状态流转与持续抑制持久化。"""
    uws = _get_or_create_uws(session, user_id, work_id)
    sup_row = session.get(FavoriteSuppression, (user_id, work_id))
    is_sup = (sup_row is not None) or bool(uws.favorite_suppressed)
    cur_state = _parse_fav_state(uws)

    dec = resolve_favorite_transition(cur_state, is_sup, event_kind, rating=rating)
    now = _utcnow()
    uws.is_favorite = (dec.state != FavoriteState.NONE)
    uws.favorite_intent = "" if dec.state == FavoriteState.NONE else dec.state.value
    uws.favorite_suppressed = dec.suppressed
    uws.updated_at = now

    if dec.suppressed and sup_row is None:
        session.add(
            FavoriteSuppression(
                user_id=user_id,
                work_id=work_id,
                reason="manual_unfavorite",
                suppressed_at=now,
            )
        )
    elif (not dec.suppressed) and sup_row is not None:
        session.delete(sup_row)
    session.flush()
    refresh_work_projection(session, user_id, work_id)
    return dec


def migrate_suppression_on_work_merge(
    session: Session,
    *,
    from_work_id: uuid.UUID,
    to_work_id: uuid.UUID,
) -> int:
    """作品身份合并时迁移 favorite_suppressions，防止合并后旧收藏回流复活。"""
    rows = session.scalars(
        select(FavoriteSuppression).where(FavoriteSuppression.work_id == from_work_id)
    ).all()
    migrated = 0
    for r in rows:
        existing = session.get(FavoriteSuppression, (r.user_id, to_work_id))
        if existing is None:
            session.add(
                FavoriteSuppression(
                    user_id=r.user_id,
                    work_id=to_work_id,
                    reason=r.reason,
                    suppressed_at=r.suppressed_at,
                )
            )
            migrated += 1
        uws_to = _get_or_create_uws(session, r.user_id, to_work_id)
        uws_to.favorite_suppressed = True
        session.delete(r)
    session.flush()
    return migrated


def query_resume_projections(
    session: Session,
    *,
    user_id: uuid.UUID,
    space: Space,
    limit: int = 20,
) -> list[WorkProjectionResult]:
    """查询指定用户在指定空间的“一剧一条”继续观看投影列表（严格 NULLS LAST）。"""
    rows = session.scalars(
        select(UserWorkProjection).where(
            UserWorkProjection.user_id == user_id,
            UserWorkProjection.space == space.value,
            UserWorkProjection.in_resume.is_(True),
        )
    ).all()
    converted = [
        WorkProjectionResult(
            work_id=str(r.work_id),
            space=Space(r.space),
            in_resume=bool(r.in_resume),
            resume_episode_id=str(r.resume_episode_id) if r.resume_episode_id else None,
            resume_ticks=int(r.resume_ticks or 0),
            resume_sort_at=r.resume_sort_at,
            watch_state=r.watch_state,
            favorite_state=FavoriteState(r.favorite_state),
            watched_episode_count=int(r.watched_episode_count or 0),
            total_episode_count=int(r.total_episode_count or 0),
        )
        for r in rows
    ]
    return sort_resume_projections(converted)[: max(1, limit)]


def record_routing_log(
    session: Session,
    *,
    user_id: uuid.UUID,
    space: Space,
    work_id: uuid.UUID,
    requested_line: str,
    actual_line: str,
    fallback_reason: str = "",
    episode_id: uuid.UUID | None = None,
    result: str = "ok",
) -> PlaybackRoutingLog:
    entry = build_routing_audit(
        user_id=str(user_id),
        space=space,
        work_id=str(work_id),
        requested_line=requested_line,
        actual_line=actual_line,
        fallback_reason=fallback_reason,
        episode_id=str(episode_id) if episode_id else None,
        result=result,
    )
    row = PlaybackRoutingLog(
        user_id=user_id,
        space=entry.space.value,
        work_id=work_id,
        episode_id=episode_id,
        requested_line=entry.requested_line,
        actual_line=entry.actual_line,
        is_fallback=entry.is_fallback,
        fallback_reason=entry.fallback_reason,
        result=entry.result,
        played_at=entry.played_at,
    )
    session.add(row)
    session.flush()
    return row
