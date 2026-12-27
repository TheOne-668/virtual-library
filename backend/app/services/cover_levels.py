"""封面层级与方向唯一口径（老板 2026-12-15 定，2026-12-16 升主修正）。

一级位置恒横版 1600×900，二级位置恒竖版 900×1350。层级跟当前位置走、
不写死在条目上：二级子片单升主后在主映射按一级横版显示，退回二级后
在合集内按二级竖版显示；同一条目两处位置各有独立封面（独立缓存键 /
独立上传文件），互不影响。未传 level 时才按 smart_key 的固有位置兜底
（根库/大类=一级，子片单=二级）。生成、上传、删除、预览、看板与
播放器取图都以这里为准，不由 Primary / Backdrop 请求类型决定方向。
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

PRIMARY_COVER_SIZE: Tuple[int, int] = (1600, 900)
SECONDARY_COVER_SIZE: Tuple[int, int] = (900, 1350)

_LEVEL1_ROOT_KEYS = {"track_root", "mine_root", "subs_root", "col_root", "tv_ent_root"}
_SECONDARY_EXACT_KEYS = {
    "cat_watchlist", "cat_watching", "cat_history", "cat_rewatch", "cat_ratings",
    "subs_today", "subs_calendar", "fav_root",
}
_SECONDARY_PREFIXES = (
    "topreg_", "mid_region_", "mid_tier_", "subs_cal_", "subs_grp_", "tvent_",
    "cnmov_", "formov_", "dyn_", "uspl_", "col_", "scol_", "av_cat_",
)

_LEVEL_ALIASES = {
    "primary": "primary", "1": "primary", "lvl1": "primary", "level1": "primary",
    "wide": "primary", "landscape": "primary",
    "secondary": "secondary", "2": "secondary", "lvl2": "secondary",
    "level2": "secondary", "poster": "secondary", "portrait": "secondary",
}


def normalize_cover_level(level: str = "") -> Optional[str]:
    """把外部传入的层级写法归一为 primary / secondary；无效返回 None。"""
    return _LEVEL_ALIASES.get(str(level or "").strip().lower())


def _key_is_secondary(smart_key: str = "") -> bool:
    """条目固有位置：True=二级子片单，False=一级媒体库。

    smart_key 即播放器条目 ID（自定义片单 col_<hex>、智能场景 scol_/标签 key）。
    未知 key 默认二级：现有未知来源只有智能场景标签与无 key 的自定义片单。
    """
    sk = (smart_key or "").strip()
    if sk in _LEVEL1_ROOT_KEYS:
        return False
    if sk in _SECONDARY_EXACT_KEYS or sk.startswith(_SECONDARY_PREFIXES):
        return True
    # av_grp_ 是 AV 一级大类（主映射），固有横版；av_cat_ 固有二级（见上）
    if re.fullmatch(r"top_\d+", sk) or re.fullmatch(r"cat_\d+", sk) or re.fullmatch(r"av_grp_\d+", sk) or sk.startswith("fview_"):
        return False
    return True


def cover_level_for_key(smart_key: str = "", level: str = "") -> str:
    """当前位置层级：显式 level 优先（升主=primary、合集内=secondary），
    未传才按条目固有位置兜底。"""
    lv = normalize_cover_level(level)
    if lv:
        return lv
    return "secondary" if _key_is_secondary(smart_key) else "primary"


def is_secondary_cover_key(smart_key: str = "", level: str = "") -> bool:
    """True=当前按二级竖版，False=当前按一级横版。"""
    return cover_level_for_key(smart_key, level) == "secondary"


def cover_variant_for_key(smart_key: str = "", variant: str = "", level: str = "") -> str:
    """按当前层级返回规范画幅；传入的 variant 只作兼容，不决定方向。"""
    return "poster" if is_secondary_cover_key(smart_key, level) else "wide"


def cover_size_for_key(smart_key: str = "", level: str = "") -> Tuple[int, int]:
    return SECONDARY_COVER_SIZE if is_secondary_cover_key(smart_key, level) else PRIMARY_COVER_SIZE


def cover_orientation_for_key(smart_key: str = "", level: str = "") -> str:
    return "portrait" if is_secondary_cover_key(smart_key, level) else "landscape"


def cover_aspect_ratio_for_key(smart_key: str = "", level: str = "") -> float:
    """播放器 PrimaryImageAspectRatio：一级 16:9、二级 2:3，跟当前位置走。"""
    return 0.6666667 if is_secondary_cover_key(smart_key, level) else 1.7777778


def cover_tag_with_level(tag: str, level: str) -> str:
    """给 ImageTag 加层级前缀（vl1-/vl2-）：同一条目升主与合集内两处
    位置标签不同，播放器取图时凭 tag 区分该给横版还是竖版。"""
    t = str(tag or "").strip()
    if not t:
        return t
    lv = normalize_cover_level(level) or "secondary"
    prefix = "vl1-" if lv == "primary" else "vl2-"
    if t.startswith(("vl1-", "vl2-")):
        t = t[4:]
    return prefix + t


def cover_level_from_tag(tag: str = "") -> Optional[str]:
    """从 ImageTag 前缀读回层级；无前缀（旧标签）返回 None。"""
    t = str(tag or "").strip()
    if t.startswith("vl1-"):
        return "primary"
    if t.startswith("vl2-"):
        return "secondary"
    return None
