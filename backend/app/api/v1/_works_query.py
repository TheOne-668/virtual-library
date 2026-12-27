"""作品列表共享小工具（阶段3拆分 + C25/C29 全局统一口径单一数据源）。

routes.py 与 persons_routes.py 共用，避免子路由模块反向 import routes 造成循环。
"""
from typing import Any, Dict, List, Optional, Tuple

from ...models.schema import Work
from ...services.classifier import is_av_visible, is_midnight_visible, is_regular_visible
from ...services.perf_cache import get_alive_works_snapshot


def _alive_works_list(session) -> List[Work]:
    return get_alive_works_snapshot()[0]


def _filter_works_adult_mode(works: List[Work], adult_mode: str) -> List[Work]:
    m = (adult_mode or "exclude").strip().lower()
    if m == "av":
        return [w for w in works if is_av_visible(w)]
    if m == "only":
        return [w for w in works if is_midnight_visible(w)]
    if m == "all":
        return [w for w in works if not is_av_visible(w)]
    return [w for w in works if is_regular_visible(w)]


def work_space_prefix(work: Any, *, fallback_mode: str = "exclude") -> str:
    """C29 铁律：返回作品严格对应的空间路径前缀（/AV | /midnight | /regular），
    彻底杜绝无前缀 /emby/Items/... 导致 AV 作品触发 C1 404 破图。"""
    if work is not None:
        if is_av_visible(work) or str(getattr(work, "classification_state", "") or "").lower() == "av" or str(getattr(work, "primary_category", "") or "") == "AV":
            return "/AV"
        if str(getattr(work, "primary_category", "") or "") == "午夜剧场" or str(getattr(work, "classification_state", "") or "").lower() == "midnight":
            return "/midnight"
        return "/regular"
    m = str(fallback_mode or "exclude").strip().lower()
    if m == "av":
        return "/AV"
    if m in ("only", "midnight"):
        return "/midnight"
    return "/regular"


def work_image_url(
    work: Any,
    *,
    kind: str = "Primary",
    raw: bool = True,
    fallback_mode: str = "exclude",
) -> str:
    """统一生成带空间前缀的作品图片 URL（C29）。"""
    wid = getattr(work, "work_id", None)
    if wid is None:
        return ""
    pref = work_space_prefix(work, fallback_mode=fallback_mode)
    q = "?raw=1" if raw else ""
    return f"{pref}/emby/Items/{wid.hex}/Images/{kind}{q}"


def work_provider_playable_info(
    work: Any,
    *,
    provider_sources_by_wid: Optional[Dict[Any, List[str]]] = None,
) -> Tuple[bool, int, List[str]]:
    """C25 全局归属×可播口径单一数据源：判定作品是否具有外部供源可播线路。

    返回 (provider_playable, provider_line_count, provider_sources)。
    """
    if work is None:
        return False, 0, []
    meta = getattr(work, "meta_json", None)
    meta = meta if isinstance(meta, dict) else {}
    avail = str(meta.get("provider_availability") or "").strip().lower()
    cnt = int(meta.get("provider_line_count") or 0)
    srcs: List[str] = []
    for nm in (meta.get("provider_sources") or []):
        s = str(nm or "").strip()
        if s and s not in srcs:
            srcs.append(s)
    if provider_sources_by_wid:
        for nm in (provider_sources_by_wid.get(getattr(work, "work_id", None)) or []):
            s = str(nm or "").strip()
            if s and s not in srcs:
                srcs.append(s)
    playable = (avail == "available") or (cnt > 0) or (len(srcs) > 0)
    eff_cnt = max(cnt, len(srcs), 1 if playable else 0)
    return playable, eff_cnt, srcs[:6]
