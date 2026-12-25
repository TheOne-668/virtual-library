"""作品列表共享小工具（阶段3拆分：自 routes.py 原样迁出，行为不变）。

routes.py 与 persons_routes.py 共用，避免子路由模块反向 import routes 造成循环。
"""
from typing import List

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
