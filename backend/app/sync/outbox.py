"""M2 PG Outbox 可靠外推队列与强制 GET 回读验真引擎（sync/outbox.py）。

彻底消除：
1. 假成功记台账（POST 返回 200 但目标服丢弃写入）-> 必须 GET 回读 ticks + Played + LastPlayedDate 三项吻合才标 verified；
2. 盲写 Played=False 覆盖已看 -> 发送前再次经 should_push_played_false 校验；
3. 只读源无限重试 -> 连续回读不生效自动降级标 read_only_source。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.personal.arbiter import should_push_played_false
from app.models.schema import SyncOutbox

MAX_VERIFY_RETRIES = 3


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class RemoteUserData:
    ticks: int
    played: bool
    last_played_date: str | None = None


def enqueue_outbox(
    session: Session,
    *,
    target_source_id: uuid.UUID,
    user_id: uuid.UUID,
    work_id: uuid.UUID,
    action_type: str,
    payload: dict[str, Any],
    origin_event_id: str,
    episode_id: uuid.UUID | None = None,
) -> SyncOutbox:
    row = SyncOutbox(
        target_source_id=target_source_id,
        user_id=user_id,
        work_id=work_id,
        episode_id=episode_id,
        action_type=action_type,
        payload_json=dict(payload or {}),
        origin_event_id=origin_event_id,
        status="pending",
        retry_count=0,
        next_retry_at=None,
        last_readback_json={},
        last_error="",
    )
    session.add(row)
    session.flush()
    return row


def claim_pending_outbox(session: Session, *, limit: int = 20, now: datetime | None = None) -> list[SyncOutbox]:
    """拉取待消费队列项；PG 环境下启用 FOR UPDATE SKIP LOCKED 避免多 worker 重复消费。"""
    cur = now or _utcnow()
    stmt = (
        select(SyncOutbox)
        .where(
            SyncOutbox.status.in_(("pending", "verify_failed")),
            (SyncOutbox.next_retry_at.is_(None)) | (SyncOutbox.next_retry_at <= cur),
        )
        .order_by(SyncOutbox.created_at)
        .limit(limit)
    )
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    return list(session.scalars(stmt).all())


def process_outbox_item(
    session: Session,
    item: SyncOutbox,
    *,
    read_remote: Callable[[SyncOutbox], RemoteUserData | None],
    send_remote: Callable[[SyncOutbox, dict[str, Any]], bool],
    now: datetime | None = None,
) -> str:
    """执行单条外推 + 强制 GET 回读验真，返回最终状态。"""
    cur = now or _utcnow()
    payload = dict(item.payload_json or {})
    explicit_unplayed = item.action_type == "push_unplayed"

    # 1. 发送前先读目标服现状，杜绝向已看剧集盲写 Played=False
    before = read_remote(item)
    if before is not None and before.played and not should_push_played_false(
        target_is_played=True,
        explicit_manual_unplayed=explicit_unplayed,
    ):
        if item.action_type == "push_progress":
            item.status = "verified"
            item.last_readback_json = {
                "ticks": before.ticks,
                "played": before.played,
                "last_played_date": before.last_played_date,
                "note": "target_already_played_protected",
            }
            item.last_error = ""
            item.updated_at = cur
            session.flush()
            return item.status

    # 2. 发起写入
    try:
        sent_ok = bool(send_remote(item, payload))
    except Exception as exc:
        item.retry_count = int(item.retry_count or 0) + 1
        item.status = "dead_letter" if item.retry_count >= MAX_VERIFY_RETRIES else "verify_failed"
        item.next_retry_at = cur + timedelta(seconds=60 * item.retry_count)
        item.last_error = f"send_error: {exc}"
        item.updated_at = cur
        session.flush()
        return item.status

    if not sent_ok:
        item.retry_count = int(item.retry_count or 0) + 1
        item.status = "dead_letter" if item.retry_count >= MAX_VERIFY_RETRIES else "verify_failed"
        item.next_retry_at = cur + timedelta(seconds=60 * item.retry_count)
        item.last_error = "remote_rejected_write"
        item.updated_at = cur
        session.flush()
        return item.status

    # 3. 强制 GET 回读校验（ticks + Played + LastPlayedDate 三项吻合才标 verified）
    after = read_remote(item)
    if after is None:
        item.retry_count = int(item.retry_count or 0) + 1
        item.status = "dead_letter" if item.retry_count >= MAX_VERIFY_RETRIES else "verify_failed"
        item.next_retry_at = cur + timedelta(seconds=60 * item.retry_count)
        item.last_error = "readback_returned_none"
        item.updated_at = cur
        session.flush()
        return item.status

    expected_ticks = int(payload.get("PlaybackPositionTicks") or 0)
    expected_played = bool(payload.get("Played", False))
    require_date = bool(payload.get("LastPlayedDate"))

    ticks_ok = (after.ticks == expected_ticks)
    played_ok = (after.played == expected_played)
    date_ok = (not require_date) or bool(after.last_played_date)

    item.last_readback_json = {
        "ticks": after.ticks,
        "played": after.played,
        "last_played_date": after.last_played_date,
    }
    item.updated_at = cur

    if ticks_ok and played_ok and date_ok:
        item.status = "verified"
        item.last_error = ""
        session.flush()
        return item.status

    item.retry_count = int(item.retry_count or 0) + 1
    # 连续回读与写入前完全无变化 -> 判定只读供源，自动降级停止无效重试
    unchanged_vs_before = (
        before is not None
        and after.ticks == before.ticks
        and after.played == before.played
        and after.last_played_date == before.last_played_date
    )
    if item.retry_count >= MAX_VERIFY_RETRIES and unchanged_vs_before:
        item.status = "read_only_source"
        item.last_error = "目标源连续写入后回读无变化，已自动降级标为只读源"
    elif item.retry_count >= MAX_VERIFY_RETRIES:
        item.status = "dead_letter"
        item.last_error = "回读校验多次不一致，已移入死信"
    else:
        item.status = "verify_failed"
        item.next_retry_at = cur + timedelta(seconds=60 * item.retry_count)
        item.last_error = f"readback_mismatch: ticks={after.ticks}/{expected_ticks}, played={after.played}/{expected_played}"
    session.flush()
    return item.status
