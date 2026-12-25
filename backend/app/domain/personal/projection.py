"""M2 写时投影纯领域计算（“一剧一条”唯一真相 + 诚实排序时间）。

彻底根治：
1. 《雪中悍刀行》E01/E02/E04 同时有断点在 Resume 散落三条 -> 强聚合为 1 条代表集；
2. 118 部存量无时间/sync 补时间电影挤占前排 -> 仅认 observed_at / watched_at，严禁 or utcnow()，严格 NULLS LAST。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Sequence

from app.domain.types import FavoriteState, Space

_MIN_DT = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class WorkStateInput:
    is_played: bool = False
    ticks: int = 0
    watched_at: datetime | None = None
    observed_at: datetime | None = None
    last_played_source: str = ""
    favorite_state: FavoriteState = FavoriteState.NONE


@dataclass(frozen=True, slots=True)
class EpisodeStateInput:
    episode_id: str
    season_number: int
    episode_number: int
    is_played: bool = False
    ticks: int = 0
    watched_at: datetime | None = None
    observed_at: datetime | None = None
    last_played_source: str = ""


@dataclass(frozen=True, slots=True)
class WorkProjectionResult:
    work_id: str
    space: Space
    in_resume: bool
    resume_episode_id: str | None
    resume_ticks: int
    resume_sort_at: datetime | None
    watch_state: str  # unwatched | watching | watched
    favorite_state: FavoriteState
    watched_episode_count: int
    total_episode_count: int


def honest_resume_sort_time(
    *,
    observed_at: datetime | None,
    watched_at: datetime | None,
    last_played_source: str = "",
) -> datetime | None:
    """诚实排序时间：真实进度观测时间 > 真实观看时间；sync/migration 补时间一律返回 None（绝不伪造）。"""
    obs = _aware(observed_at)
    if obs is not None:
        return obs
    src = str(last_played_source or "").strip().lower()
    if src in ("sync", "migration", "import", "derived", "unknown"):
        return None
    return _aware(watched_at)


def compute_work_projection(
    *,
    work_id: str,
    media_type: str,
    space: Space,
    work_state: WorkStateInput,
    episode_states: Sequence[EpisodeStateInput] = (),
) -> WorkProjectionResult:
    """计算单部作品唯一读投影行（剧集严格选出最多 1 个代表集进 Resume）。"""
    mt = str(media_type or "movie").strip().lower()

    if mt != "tv":
        in_resume = (not work_state.is_played) and int(work_state.ticks or 0) > 0
        sort_at = (
            honest_resume_sort_time(
                observed_at=work_state.observed_at,
                watched_at=work_state.watched_at,
                last_played_source=work_state.last_played_source,
            )
            if in_resume
            else None
        )
        watch_state = "watched" if work_state.is_played else ("watching" if in_resume else "unwatched")
        return WorkProjectionResult(
            work_id=work_id,
            space=space,
            in_resume=in_resume,
            resume_episode_id=None,
            resume_ticks=int(work_state.ticks or 0) if in_resume else 0,
            resume_sort_at=sort_at,
            watch_state=watch_state,
            favorite_state=work_state.favorite_state,
            watched_episode_count=1 if work_state.is_played else 0,
            total_episode_count=1,
        )

    total_eps = len(episode_states)
    watched_eps = sum(1 for e in episode_states if e.is_played)
    unfinished_with_ticks = [e for e in episode_states if (not e.is_played) and int(e.ticks or 0) > 0]

    # 整剧已看或已无未看完断点集 -> 移出 Resume
    if work_state.is_played or not unfinished_with_ticks:
        watch_state = (
            "watched"
            if (work_state.is_played or (total_eps > 0 and watched_eps >= total_eps))
            else ("watching" if watched_eps > 0 else "unwatched")
        )
        return WorkProjectionResult(
            work_id=work_id,
            space=space,
            in_resume=False,
            resume_episode_id=None,
            resume_ticks=0,
            resume_sort_at=None,
            watch_state=watch_state,
            favorite_state=work_state.favorite_state,
            watched_episode_count=watched_eps,
            total_episode_count=total_eps,
        )

    # 一剧一条核心：按（是否有诚实时间、诚实时间降序、季号降序、集号降序）选出唯一代表集
    def _ep_rank(ep: EpisodeStateInput):
        st = honest_resume_sort_time(
            observed_at=ep.observed_at,
            watched_at=ep.watched_at,
            last_played_source=ep.last_played_source,
        )
        return (st is not None, st or _MIN_DT, int(ep.season_number), int(ep.episode_number))

    best_ep = max(unfinished_with_ticks, key=_ep_rank)
    best_sort = honest_resume_sort_time(
        observed_at=best_ep.observed_at,
        watched_at=best_ep.watched_at,
        last_played_source=best_ep.last_played_source,
    )
    return WorkProjectionResult(
        work_id=work_id,
        space=space,
        in_resume=True,
        resume_episode_id=best_ep.episode_id,
        resume_ticks=int(best_ep.ticks or 0),
        resume_sort_at=best_sort,
        watch_state="watching",
        favorite_state=work_state.favorite_state,
        watched_episode_count=watched_eps,
        total_episode_count=total_eps,
    )


def sort_resume_projections(rows: Sequence[WorkProjectionResult]) -> list[WorkProjectionResult]:
    """严格 NULLS LAST 降序排序：无诚实时间的存量项永远沉底，绝不用 utcnow() 顶到前排。"""
    active = [r for r in rows if r.in_resume]
    return sorted(
        active,
        key=lambda r: (r.resume_sort_at is not None, _aware(r.resume_sort_at) or _MIN_DT),
        reverse=True,
    )
