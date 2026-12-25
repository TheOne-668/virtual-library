"""/full（/全库）退场过渡门禁与自定义空间路径加载器（gateway/emby/full_deprecation.py）。"""
from __future__ import annotations

import json
import os

from app.domain.auth.authorize import full_mode_deprecation_payload
from app.domain.auth.space_routes import SpaceRouteConfig
from app.domain.types import Space

FULL_PREFIXES = ("/emby/full", "/emby/全库", "/full", "/全库")


def is_full_mode_disabled() -> bool:
    """环境变量 VL_DISABLE_FULL_MODE=1 时停用 /full 与 /全库，返回固定 410 过渡提示。"""
    return str(os.environ.get("VL_DISABLE_FULL_MODE", "0")).strip().lower() in ("1", "true", "yes", "on")


def is_full_mode_path(path: str) -> bool:
    p = str(path or "/")
    p_low = p.lower()
    for pref in FULL_PREFIXES:
        pl = pref.lower()
        if p_low == pl or p_low.startswith(pl + "/"):
            return True
    return False


def full_deprecation_response_bytes() -> bytes:
    return json.dumps(full_mode_deprecation_payload(), ensure_ascii=False).encode("utf-8")


def load_space_route_config() -> SpaceRouteConfig:
    """从环境变量 VL_SPACE_PATHS（JSON）读取自定义空间路径别名与隐藏默认前缀配置。

    示例：
      VL_SPACE_PATHS='{"midnight":"m-9x4k","av":"v-7p2q","hide_default":["midnight","av"]}'
    """
    raw = str(os.environ.get("VL_SPACE_PATHS", "") or "").strip()
    if not raw:
        return SpaceRouteConfig(custom_slugs={})
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return SpaceRouteConfig(custom_slugs={})
    except Exception:
        return SpaceRouteConfig(custom_slugs={})

    custom: dict[Space, str] = {}
    for key, sp in (("regular", Space.REGULAR), ("midnight", Space.MIDNIGHT), ("av", Space.AV)):
        val = str(data.get(key) or "").strip()
        if val:
            custom[sp] = val

    hide_raw = data.get("hide_default") or []
    hide_set: set[Space] = set()
    if isinstance(hide_raw, (list, tuple, set)):
        for item in hide_raw:
            low = str(item or "").strip().lower()
            if low == "regular":
                hide_set.add(Space.REGULAR)
            elif low == "midnight":
                hide_set.add(Space.MIDNIGHT)
            elif low == "av":
                hide_set.add(Space.AV)

    return SpaceRouteConfig(custom_slugs=custom, hide_default_for=frozenset(hide_set))
