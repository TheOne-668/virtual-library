"""M2 确定性进度与已看仲裁器（纯领域逻辑，零 FastAPI / DB / Adapter 依赖）。

四大不可妥协铁律：
1. 人工锁最高优先级：manual_locked=True 时，任何自动同步（emby/trakt/vidora_sync）零容忍覆盖；
2. 已看永不自动回退：is_played=True 时，只有人工显式标未看才能改为 False，禁止任何自动同步打回未看；
3. 三时间严格分离：watched_at（真实播放）、observed_at（真实 ticks 变动观测）、synced_at（同步元数据）；
   永不把同步时间写进 watched_at 或 observed_at；
4. 防回声：命中自身外推的 origin_event_id 返回 echo_verified，不重复改状态。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from app.domain.types import TimeProvenance


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class ProgressSnapshot:
    is_played: bool = False
    ticks: int = 0
    manual_locked: bool = False
    watched_at: datetime | None = None
    observed_at: datetime | None = None
    synced_at: datetime | None = None
    last_played_source: str = ""


@dataclass(frozen=True, slots=True)
class IncomingProgressEvent:
    provenance: TimeProvenance
    ticks: int = 0
    is_played: bool | None = None
    event_at: datetime | None = None
    origin_event_id: str = ""
    explicit_manual_unplayed: bool = False
    observed_now: datetime | None = None


@dataclass(frozen=True, slots=True)
class ArbitrationResult:
    outcome: str  # applied | rejected_manual_lock | echo_verified | stale | noop
    next_state: ProgressSnapshot
    changed: bool


def should_push_played_false(*, target_is_played: bool, explicit_manual_unplayed: bool) -> bool:
    """铁律：目标服已看时，除非存在用户显式手动标未看命令，否则绝不允许下发 Played=False。"""
    if explicit_manual_unplayed:
        return True
    return not target_is_played


def arbitrate_progress(
    current: ProgressSnapshot,
    incoming: IncomingProgressEvent,
    *,
    known_echo_origin_ids: frozenset[str] = frozenset(),
) -> ArbitrationResult:
    """确定性仲裁：无副作用，返回新状态与审计结果。"""
    now = _aware(incoming.observed_now) or datetime.now(timezone.utc)
    ev_at = _aware(incoming.event_at)
    cur_watched = _aware(current.watched_at)
    cur_observed = _aware(current.observed_at)
    cur_synced = _aware(current.synced_at)

    # 1. 防回声：命中自身外推的 origin_event_id 直接确认并跳过
    if incoming.origin_event_id and incoming.origin_event_id in known_echo_origin_ids:
        return ArbitrationResult(
            outcome="echo_verified",
            next_state=ProgressSnapshot(
                is_played=current.is_played,
                ticks=current.ticks,
                manual_locked=current.manual_locked,
                watched_at=cur_watched,
                observed_at=cur_observed,
                synced_at=now,
                last_played_source=current.last_played_source,
            ),
            changed=False,
        )

    is_manual = incoming.provenance == TimeProvenance.MANUAL

    # 2. 人工锁最高优先级门禁：非人工事件绝对禁止覆盖已锁定记录
    if current.manual_locked and not is_manual:
        return ArbitrationResult(outcome="rejected_manual_lock", next_state=current, changed=False)

    # 3. 人工显式标记（已看 / 未看）：直接胜出并加人工锁
    if is_manual and incoming.is_played is not None:
        new_played = bool(incoming.is_played)
        new_ticks = 0 if new_played else max(0, int(incoming.ticks or 0))
        new_watched = (ev_at or now) if new_played else cur_watched
        new_observed = now if (not new_played and new_ticks > 0) else None
        return ArbitrationResult(
            outcome="applied",
            next_state=ProgressSnapshot(
                is_played=new_played,
                ticks=new_ticks,
                manual_locked=True,
                watched_at=new_watched,
                observed_at=new_observed,
                synced_at=cur_synced,
                last_played_source="manual",
            ),
            changed=True,
        )

    # 4. 自动来源（vidora / emby / trakt / migration）
    # 4a. 已看永不自动回退
    if current.is_played and incoming.is_played is False:
        return ArbitrationResult(outcome="stale", next_state=current, changed=False)
    if current.is_played and incoming.is_played is None and int(incoming.ticks or 0) > 0:
        # 已看完的作品收到残留断点，绝不打回未看
        return ArbitrationResult(outcome="stale", next_state=current, changed=False)

    # 4b. 自动标记已看（例如播放完 ≥90% 或目标服已看对齐）
    if incoming.is_played is True:
        new_watched = ev_at if (ev_at and (cur_watched is None or ev_at >= cur_watched)) else (cur_watched or ev_at)
        return ArbitrationResult(
            outcome="applied",
            next_state=ProgressSnapshot(
                is_played=True,
                ticks=0,
                manual_locked=current.manual_locked,
                watched_at=new_watched,
                observed_at=None,
                synced_at=now,
                last_played_source=incoming.provenance.value,
            ),
            changed=(not current.is_played or current.ticks != 0 or new_watched != cur_watched),
        )

    # 4c. 自动断点更新（未看状态）
    cand_ticks = max(0, int(incoming.ticks or 0))
    if cand_ticks <= 0:
        return ArbitrationResult(outcome="noop", next_state=current, changed=False)

    # 迁移/导入/未知时间补录：绝不刷新 observed_at，绝不伪造 watched_at
    if incoming.provenance in (TimeProvenance.IMPORT, TimeProvenance.DERIVED, TimeProvenance.UNKNOWN) or ev_at is None:
        if current.ticks > 0 and current.ticks != cand_ticks:
            return ArbitrationResult(outcome="stale", next_state=current, changed=False)
        changed = (cand_ticks != current.ticks)
        return ArbitrationResult(
            outcome="applied" if changed else "noop",
            next_state=ProgressSnapshot(
                is_played=False,
                ticks=cand_ticks,
                manual_locked=current.manual_locked,
                watched_at=cur_watched,
                observed_at=cur_observed,  # 关键：不污染观测时间！
                synced_at=now,
                last_played_source=current.last_played_source or incoming.provenance.value,
            ),
            changed=changed,
        )

    # 有真实 event_at：旧于当前真实观看时间则判 stale
    if cur_watched is not None and ev_at < cur_watched:
        return ArbitrationResult(outcome="stale", next_state=current, changed=False)
    if cur_watched is not None and ev_at == cur_watched and cand_ticks == current.ticks:
        return ArbitrationResult(outcome="noop", next_state=current, changed=False)

    ticks_changed = (cand_ticks != current.ticks)
    new_observed = now if ticks_changed else cur_observed
    return ArbitrationResult(
        outcome="applied",
        next_state=ProgressSnapshot(
            is_played=False,
            ticks=cand_ticks,
            manual_locked=current.manual_locked,
            watched_at=ev_at,
            observed_at=new_observed,
            synced_at=now,
            last_played_source=incoming.provenance.value,
        ),
        changed=True,
    )
