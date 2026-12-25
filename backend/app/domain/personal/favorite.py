"""M2 收藏双层状态机（none / want / loved）与手动取消持续抑制（纯领域逻辑）。

核心口径：
- 播放器点收藏 = want（想看），绝不降级已有 loved；
- VL 内收藏 / 批量 / 评分 ≥8 = loved（真收藏）；
- 手动取消收藏 -> (NONE, suppressed=True)，不删账本、不写墓碑；
- suppressed=True 时，Emby/Trakt 同步、对账、改评分 ≥8 均不得自动复活收藏；
- 仅用户显式重新点收藏（explicit_user_want / explicit_user_loved）才释放抑制；
- 看完自动清除 want，但保留 loved。
"""
from __future__ import annotations

from dataclasses import dataclass

from app.domain.types import FavoriteState


@dataclass(frozen=True, slots=True)
class FavoriteDecision:
    state: FavoriteState
    suppressed: bool
    changed: bool
    reason: str


def resolve_favorite_transition(
    current: FavoriteState,
    suppressed: bool,
    event_kind: str,
    *,
    rating: int | None = None,
) -> FavoriteDecision:
    """确定性收藏流转。

    event_kind:
      - explicit_user_want    : 用户在播放器显式点收藏
      - explicit_user_loved   : 用户在 VL 显式点真收藏
      - explicit_user_unfavorite : 用户显式取消收藏（建立持续抑制）
      - sync_want             : Emby/Trakt 自动同步拉回想看
      - sync_loved            : Emby/Trakt 自动同步拉回收藏
      - rating_auto_favorite  : 评分 ≥8 触发自动真收藏
      - finished_watching     : 看完作品自动清理想看（真收藏保留）
    """
    kind = str(event_kind or "").strip().lower()

    if kind == "explicit_user_unfavorite":
        return FavoriteDecision(
            state=FavoriteState.NONE,
            suppressed=True,
            changed=(current != FavoriteState.NONE or not suppressed),
            reason="manual_unfavorite_suppressed",
        )

    if kind == "explicit_user_loved":
        return FavoriteDecision(
            state=FavoriteState.LOVED,
            suppressed=False,
            changed=(current != FavoriteState.LOVED or suppressed),
            reason="explicit_loved_released_suppression",
        )

    if kind == "explicit_user_want":
        # 已有真收藏时，播放器再点想看绝不降级 loved
        target = FavoriteState.LOVED if current == FavoriteState.LOVED else FavoriteState.WANT
        return FavoriteDecision(
            state=target,
            suppressed=False,
            changed=(target != current or suppressed),
            reason="explicit_want_released_suppression",
        )

    if kind == "finished_watching":
        if current == FavoriteState.WANT:
            return FavoriteDecision(
                state=FavoriteState.NONE,
                suppressed=suppressed,
                changed=True,
                reason="cleared_want_on_finished",
            )
        return FavoriteDecision(
            state=current,
            suppressed=suppressed,
            changed=False,
            reason="kept_non_want_on_finished",
        )

    if kind in ("sync_want", "sync_loved", "rating_auto_favorite"):
        if suppressed:
            return FavoriteDecision(
                state=current,
                suppressed=True,
                changed=False,
                reason="blocked_by_continuous_suppression",
            )
        if kind == "rating_auto_favorite":
            if rating is None or int(rating) < 8:
                return FavoriteDecision(state=current, suppressed=False, changed=False, reason="rating_below_8")
            return FavoriteDecision(
                state=FavoriteState.LOVED,
                suppressed=False,
                changed=(current != FavoriteState.LOVED),
                reason="auto_loved_from_rating_ge_8",
            )
        if kind == "sync_want":
            target = FavoriteState.LOVED if current == FavoriteState.LOVED else FavoriteState.WANT
            return FavoriteDecision(
                state=target,
                suppressed=False,
                changed=(target != current),
                reason="synced_want",
            )
        # sync_loved
        return FavoriteDecision(
            state=FavoriteState.LOVED,
            suppressed=False,
            changed=(current != FavoriteState.LOVED),
            reason="synced_loved",
        )

    raise ValueError(f"未知收藏流转事件: {event_kind}")
