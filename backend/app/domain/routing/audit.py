"""M2 播放线路选择与故障切换审计（纯领域逻辑）。

核心铁律：
- 线路可见、手动可选、实际命中可查、绝不静默冒充；
- 当 actual_line != requested_line 时，必须标记 is_fallback=True 且提供非空 fallback_reason。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from app.domain.types import Space


@dataclass(frozen=True, slots=True)
class RoutingAuditEntry:
    user_id: str
    space: Space
    work_id: str
    episode_id: str | None
    requested_line: str
    actual_line: str
    is_fallback: bool
    fallback_reason: str
    result: str  # ok | failed
    played_at: datetime


def build_routing_audit(
    *,
    user_id: str,
    space: Space,
    work_id: str,
    requested_line: str,
    actual_line: str,
    fallback_reason: str = "",
    episode_id: str | None = None,
    result: str = "ok",
    played_at: datetime | None = None,
) -> RoutingAuditEntry:
    req = str(requested_line or "").strip()
    act = str(actual_line or "").strip()
    if not req or not act:
        raise ValueError("requested_line 与 actual_line 不能为空")
    is_fallback = (req != act)
    reason = str(fallback_reason or "").strip()
    if is_fallback and not reason:
        raise ValueError("发生故障切线时必须提供明确的 fallback_reason，禁止静默切线")
    if result not in ("ok", "failed"):
        raise ValueError(f"非法播放结果状态: {result}")
    return RoutingAuditEntry(
        user_id=str(user_id),
        space=space,
        work_id=str(work_id),
        episode_id=str(episode_id) if episode_id else None,
        requested_line=req,
        actual_line=act,
        is_fallback=is_fallback,
        fallback_reason=reason,
        result=result,
        played_at=played_at or datetime.now(timezone.utc),
    )
