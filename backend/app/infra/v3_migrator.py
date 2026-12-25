"""M4 v2.6.7 -> V3 全员单轨数据收敛与干跑迁移器（infra/v3_migrator.py）。

职责：
1. dry_run=True：零写入预检，输出待收敛作品数、单集数、人工锁保留数、多集并发断点冲突明细；
2. dry_run=False：幂等将 super_admin 散落在 works / episodes 全局字段上的个人状态收敛至
   user_work_state / user_episode_state，补齐 user_mode_grants，并在同一事务内重建
   user_work_projection（“一剧一条”唯一真相源）；
3. 绝不静默丢弃历史数据，不修改原始 works/episodes 主键 UUID。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.types import Space
from app.infra.auth_store import ensure_super_grants
from app.infra.personal_store import refresh_work_projection
from app.models.schema import (
    Episode,
    FavoriteSuppression,
    UserEpisodeState,
    UserModeGrant,
    UserWorkState,
    VlUser,
    Work,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _has_personal_data(w: Work) -> bool:
    return bool(
        w.is_favorite
        or w.is_played
        or int(w.playback_position_ticks or 0) > 0
        or w.personal_rating is not None
        or w.rewatch_worthy
        or int(w.rewatch_count or 0) > 0
        or (w.personal_tags or [])
        or (w.personal_note or "").strip()
        or w.is_pinned
        or (isinstance(w.meta_json, dict) and w.meta_json.get("manual_locked"))
    )


def _has_ep_personal_data(e: Episode) -> bool:
    return bool(
        e.is_played
        or int(e.playback_position_ticks or 0) > 0
        or e.last_played_at is not None
        or (isinstance(e.meta_json, dict) and e.meta_json.get("manual_locked"))
    )


def _extract_observed_at(meta: object) -> datetime | None:
    if not isinstance(meta, dict):
        return None
    raw = meta.get("progress_observed_at")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except Exception:
        return None


def _is_manual_locked_obj(obj) -> bool:
    if str(getattr(obj, "last_played_source", "") or "").strip().lower() == "manual":
        return True
    meta = getattr(obj, "meta_json", None)
    return isinstance(meta, dict) and bool(meta.get("manual_locked"))


@dataclass(frozen=True, slots=True)
class MigrationReport:
    dry_run: bool
    super_admin_username: str
    works_scanned: int
    works_converged: int
    episodes_converged: int
    manual_locks_preserved: int
    grants_bootstrapped: int
    projections_rebuilt: int
    multi_episode_resume_conflicts: tuple[str, ...]


def migrate_legacy_to_v3(session: Session, *, dry_run: bool = True) -> MigrationReport:
    """将 v2.6.7 超管全局字段平滑收敛至 V3 单轨个人状态表与写时投影。"""
    admin = session.scalar(
        select(VlUser).where(VlUser.role == "super_admin").order_by(VlUser.created_at)
    )
    if admin is None:
        raise RuntimeError("未找到 super_admin 账号，请先初始化管理员后再执行迁移")

    works = session.scalars(select(Work).where(Work.merged_into_work_id.is_(None))).all()
    episodes = session.scalars(select(Episode)).all()
    eps_by_work: dict[object, list[Episode]] = {}
    for ep in episodes:
        eps_by_work.setdefault(ep.work_id, []).append(ep)

    existing_grants = {
        g.mode
        for g in session.scalars(
            select(UserModeGrant).where(UserModeGrant.user_id == admin.user_id)
        ).all()
    }
    missing_grants = [sp.value for sp in (Space.REGULAR, Space.MIDNIGHT, Space.AV) if sp.value not in existing_grants]

    works_converged = 0
    episodes_converged = 0
    manual_locks = 0
    projections_rebuilt = 0
    conflicts: list[str] = []
    now = _utcnow()

    for w in works:
        w_eps = eps_by_work.get(w.work_id, [])
        # 检测同剧多集未看完断点冲突（如《雪中悍刀行》E01/E02/E04），报告留痕但不删集级数据
        unfinished_eps = [e for e in w_eps if (not e.is_played) and int(e.playback_position_ticks or 0) > 0]
        if len(unfinished_eps) > 1:
            ep_labels = ",".join(f"S{int(e.season_number or 0):02d}E{int(e.episode_number or 0):02d}" for e in unfinished_eps)
            conflicts.append(f"{w.canonical_title} ({ep_labels})")

        w_has = _has_personal_data(w)
        eps_with_data = [e for e in w_eps if _has_ep_personal_data(e)]
        if not w_has and not eps_with_data:
            continue

        w_locked = _is_manual_locked_obj(w)
        if w_locked:
            manual_locks += 1
        for e in eps_with_data:
            if _is_manual_locked_obj(e):
                manual_locks += 1

        if dry_run:
            works_converged += 1
            episodes_converged += len(eps_with_data)
            projections_rebuilt += 1
            continue

        # 实写模式（幂等 upsert，不覆盖已有单轨较新数据）
        uws = session.get(UserWorkState, (admin.user_id, w.work_id))
        if uws is None:
            src_str = str(w.last_played_source or "").strip().lower()
            obs = _extract_observed_at(w.meta_json)
            watched = None if src_str in ("sync", "migration") else w.last_played_at
            uws = UserWorkState(
                user_id=admin.user_id,
                work_id=w.work_id,
                is_favorite=bool(w.is_favorite),
                favorite_intent="loved" if w.is_favorite else "",
                favorite_suppressed=False,
                is_played=bool(w.is_played),
                playback_position_ticks=int(w.playback_position_ticks or 0),
                last_played_at=w.last_played_at,
                manual_locked=w_locked,
                manual_locked_at=now if w_locked else None,
                last_played_source=w.last_played_source or "",
                watched_at=watched,
                observed_at=obs,
                synced_at=w.last_played_at if src_str == "sync" else None,
                personal_rating=int(round(w.personal_rating)) if w.personal_rating is not None else None,
                rewatch_worthy=bool(w.rewatch_worthy),
                rewatch_count=int(w.rewatch_count or 0),
                personal_tags=list(w.personal_tags or []),
                personal_note=str(w.personal_note or ""),
                is_pinned=bool(w.is_pinned),
                pinned_at=w.pinned_at,
                updated_at=now,
            )
            session.add(uws)
            works_converged += 1

        for e in eps_with_data:
            ues = session.get(UserEpisodeState, (admin.user_id, e.episode_id))
            if ues is None:
                e_locked = _is_manual_locked_obj(e)
                e_src = str(e.last_played_source or "").strip().lower()
                e_obs = _extract_observed_at(e.meta_json)
                e_watched = None if e_src in ("sync", "migration") else e.last_played_at
                session.add(
                    UserEpisodeState(
                        user_id=admin.user_id,
                        episode_id=e.episode_id,
                        is_played=bool(e.is_played),
                        playback_position_ticks=int(e.playback_position_ticks or 0),
                        last_played_at=e.last_played_at,
                        manual_locked=e_locked,
                        manual_locked_at=now if e_locked else None,
                        last_played_source=e.last_played_source or "",
                        watched_at=e_watched,
                        observed_at=e_obs,
                        synced_at=e.last_played_at if e_src == "sync" else None,
                        updated_at=now,
                    )
                )
                episodes_converged += 1

        session.flush()
        refresh_work_projection(session, admin.user_id, w.work_id)
        projections_rebuilt += 1

    if not dry_run:
        ensure_super_grants(session, admin)
        session.flush()

    return MigrationReport(
        dry_run=dry_run,
        super_admin_username=admin.username,
        works_scanned=len(works),
        works_converged=works_converged,
        episodes_converged=episodes_converged,
        manual_locks_preserved=manual_locks,
        grants_bootstrapped=len(missing_grants),
        projections_rebuilt=projections_rebuilt,
        multi_episode_resume_conflicts=tuple(conflicts),
    )
