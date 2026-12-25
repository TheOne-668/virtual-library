"""M3 Shadow Diff Runner：对比 v2.6.7 与 V3 双跑只读快照，自动验收零漂移门禁。

检查项：
1. 各空间（regular / midnight / av）作品总数与跨空间泄漏数（必须 = 0）；
2. 人工锁（manual_locked）保留差异数（必须 = 0）；
3. 收藏/已看/评分集合差异明细；
4. Resume 列表同剧重复条数（V3 必须 = 0）；
5. AV 仅记账条目误标可播数（必须 = 0）。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class ShadowSnapshot:
    label: str
    regular_work_ids: frozenset[str]
    midnight_work_ids: frozenset[str]
    av_work_ids: frozenset[str]
    manual_locked_ids: frozenset[str]
    favorite_ids: frozenset[str]
    played_ids: frozenset[str]
    resume_work_ids_sequence: tuple[str, ...]
    av_ledger_only_marked_playable_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ShadowDiffReport:
    passed: bool
    cross_space_leaks: int
    manual_lock_lost: int
    resume_duplicate_series_v3: int
    av_false_playable_count: int
    regular_delta: int
    midnight_delta: int
    favorite_diff_count: int
    played_diff_count: int
    issues: tuple[str, ...] = field(default_factory=tuple)


def run_shadow_diff(legacy: ShadowSnapshot, v3: ShadowSnapshot) -> ShadowDiffReport:
    issues: list[str] = []

    # 1. 跨空间泄漏：V3 三空间集合必须两两互斥
    overlap_rm = v3.regular_work_ids & v3.midnight_work_ids
    overlap_ra = v3.regular_work_ids & v3.av_work_ids
    overlap_ma = v3.midnight_work_ids & v3.av_work_ids
    cross_leaks = len(overlap_rm) + len(overlap_ra) + len(overlap_ma)
    if cross_leaks > 0:
        issues.append(f"发现跨空间重叠作品 {cross_leaks} 部")

    # 2. 人工锁零丢失门禁
    lost_locks = legacy.manual_locked_ids - v3.manual_locked_ids
    if lost_locks:
        issues.append(f"人工锁丢失 {len(lost_locks)} 条")

    # 3. V3 Resume 严格一剧一条（同 work_id 重复数必须 = 0）
    dup_series = len(v3.resume_work_ids_sequence) - len(set(v3.resume_work_ids_sequence))
    if dup_series > 0:
        issues.append(f"V3 Resume 存在同剧重复投影 {dup_series} 条")

    # 4. AV 仅记账误标可播必须 = 0
    false_playable = len(v3.av_ledger_only_marked_playable_ids)
    if false_playable > 0:
        issues.append(f"AV 仅记账条目误标可播 {false_playable} 条")

    # 5. 常规与午夜计数/状态差异统计
    reg_delta = len(v3.regular_work_ids) - len(legacy.regular_work_ids)
    mid_delta = len(v3.midnight_work_ids) - len(legacy.midnight_work_ids)
    fav_diff = len(legacy.favorite_ids ^ v3.favorite_ids)
    played_diff = len(legacy.played_ids ^ v3.played_ids)

    passed = (cross_leaks == 0 and len(lost_locks) == 0 and dup_series == 0 and false_playable == 0)
    return ShadowDiffReport(
        passed=passed,
        cross_space_leaks=cross_leaks,
        manual_lock_lost=len(lost_locks),
        resume_duplicate_series_v3=dup_series,
        av_false_playable_count=false_playable,
        regular_delta=reg_delta,
        midnight_delta=mid_delta,
        favorite_diff_count=fav_diff,
        played_diff_count=played_diff,
        issues=tuple(issues),
    )
