"""M2 115 / CD2 读空与骤降自动熔断器（sync/circuit_breaker.py）。

机制化替代人工规矩：
- 扫描前要求基础健康探针通过（连接正常、库列表非空）；
- 若上次完整扫描条目数 >= min_baseline（默认 50），本次扫描读到 0 条（读空）
  或环比骤降 >= drop_threshold（默认 30%），立即返回 aborted_circuit_open，
  禁止推进任何资源的 missing_streak 或 suspected_missing。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ScanHealthProbe:
    connected: bool
    library_count: int
    pagination_complete: bool = True
    error: str = ""


@dataclass(frozen=True, slots=True)
class CircuitDecision:
    aborted: bool
    status: str  # ok | aborted_health_probe | aborted_circuit_open
    allow_missing_streak_advance: bool
    drop_ratio: float
    reason: str


def evaluate_scan_circuit(
    *,
    probe: ScanHealthProbe,
    prev_complete_count: int,
    current_count: int,
    min_baseline: int = 50,
    drop_threshold: float = 0.30,
) -> CircuitDecision:
    """判定本次采集扫描是否安全可推进缺失计数，否则立即熔断刹车。"""
    if not probe.connected or probe.library_count <= 0 or not probe.pagination_complete:
        return CircuitDecision(
            aborted=True,
            status="aborted_health_probe",
            allow_missing_streak_advance=False,
            drop_ratio=1.0 if prev_complete_count > 0 else 0.0,
            reason=probe.error or "源站健康探针失败或媒体库列表为空/分页不完整",
        )

    prev = max(0, int(prev_complete_count or 0))
    cur = max(0, int(current_count or 0))
    if prev < min_baseline:
        return CircuitDecision(
            aborted=False,
            status="ok",
            allow_missing_streak_advance=True,
            drop_ratio=0.0,
            reason="baseline_below_threshold",
        )

    if cur == 0:
        return CircuitDecision(
            aborted=True,
            status="aborted_circuit_open",
            allow_missing_streak_advance=False,
            drop_ratio=1.0,
            reason=f"疑似 115/CD2 读空：上次 {prev} 条，本次 0 条，已触发自动熔断",
        )

    drop_ratio = max(0.0, (prev - cur) / prev)
    if drop_ratio >= drop_threshold:
        return CircuitDecision(
            aborted=True,
            status="aborted_circuit_open",
            allow_missing_streak_advance=False,
            drop_ratio=round(drop_ratio, 4),
            reason=f"库条目骤降 {drop_ratio * 100:.1f}%（{prev} -> {cur}，阈值 {drop_threshold * 100:.0f}%），禁止推进缺失计数",
        )

    return CircuitDecision(
        aborted=False,
        status="ok",
        allow_missing_streak_advance=True,
        drop_ratio=round(drop_ratio, 4),
        reason="healthy",
    )
