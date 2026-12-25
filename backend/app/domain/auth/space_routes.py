"""三空间自定义入口路径解析器（纯领域逻辑，零 FastAPI / DB 依赖）。

支持：
- 默认入口：/regular（/常规）、/midnight（/午夜）、/AV（/av）；
- 可选自定义隐蔽路径别名（如 midnight -> m-9x4k，av -> v-7p2q），
  并支持 hide_default=True 关闭默认前缀，防止旁人靠猜路径试探；
- 严格校验别名合法性，禁止与 Emby 协议根路径、/api、/full 等保留字冲突。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping

from app.domain.types import Space

_SLUG_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]{2,32}$")

_RESERVED_SLUGS = frozenset(
    {
        "emby",
        "api",
        "setup",
        "static",
        "favicon.ico",
        "system",
        "users",
        "items",
        "videos",
        "sessions",
        "library",
        "persons",
        "genres",
        "years",
        "streamproxy",
        "full",
        "all",
        "全库",
    }
)

DEFAULT_SPACE_SLUGS: dict[Space, tuple[str, ...]] = {
    Space.REGULAR: ("regular", "常规"),
    Space.MIDNIGHT: ("midnight", "午夜"),
    Space.AV: ("AV", "av"),
}

_SPACE_TO_LEGACY_MODE: dict[Space, str] = {
    Space.REGULAR: "living_room",
    Space.MIDNIGHT: "midnight_only",
    Space.AV: "av_only",
}

_LEGACY_MODE_TO_SPACE: dict[str, Space] = {
    "living_room": Space.REGULAR,
    "regular": Space.REGULAR,
    "midnight_only": Space.MIDNIGHT,
    "midnight": Space.MIDNIGHT,
    "av_only": Space.AV,
    "av": Space.AV,
}


def space_to_legacy_emby_mode(space: Space) -> str:
    return _SPACE_TO_LEGACY_MODE[space]


def legacy_emby_mode_to_space(mode: str | None) -> Space | None:
    key = str(mode or "").strip().lower()
    return _LEGACY_MODE_TO_SPACE.get(key)


def validate_custom_slug(slug: str) -> str:
    """校验自定义空间路径别名（不含斜杠），不合法抛 ValueError。"""
    cleaned = str(slug or "").strip().strip("/")
    if not _SLUG_RE.match(cleaned):
        raise ValueError("空间路径别名长度须为 2–32 位，且仅支持字母、数字、中文、下划线与连字符")
    if cleaned.lower() in _RESERVED_SLUGS:
        raise ValueError(f"空间路径别名不能使用保留字: {cleaned}")
    return cleaned


@dataclass(frozen=True, slots=True)
class SpaceRouteConfig:
    """三空间入口路径配置。

    custom_slugs: {Space.MIDNIGHT: "m-9x4k", Space.AV: "v-7p2q"}
    hide_default_for: 启用自定义路径后，要求同时关闭默认路径的空间集合
    """

    custom_slugs: Mapping[Space, str]
    hide_default_for: frozenset[Space] = frozenset()

    def build_prefix_table(self) -> tuple[tuple[str, Space], ...]:
        """构建按前缀长度降序排列的 (prefix, Space) 匹配表（兼容 /slug 与 /emby/slug）。"""
        entries: dict[str, Space] = {}
        seen_lower: dict[str, Space] = {}

        def _register(slug: str, sp: Space) -> None:
            low = slug.lower()
            if low in seen_lower and seen_lower[low] != sp:
                raise ValueError(f"空间路径别名冲突: {slug}")
            seen_lower[low] = sp
            for prefix in (f"/emby/{slug}", f"/{slug}"):
                entries[prefix] = sp

        # 先注册自定义路径
        for sp, raw_slug in self.custom_slugs.items():
            if not raw_slug:
                continue
            slug = validate_custom_slug(raw_slug)
            _register(slug, sp)

        # 再注册默认路径（未要求隐藏时）
        for sp, defaults in DEFAULT_SPACE_SLUGS.items():
            if sp in self.hide_default_for and sp in self.custom_slugs and self.custom_slugs[sp]:
                continue
            for slug in defaults:
                if slug.lower() not in seen_lower:
                    _register(slug, sp)

        return tuple(sorted(entries.items(), key=lambda kv: -len(kv[0])))

    def match_path(self, path: str) -> tuple[Space, str] | None:
        """若 path 匹配任一已启用空间前缀，返回 (Space, 剥离前缀后的路径)；否则 None。"""
        p = str(path or "/")
        for prefix, sp in self.build_prefix_table():
            if p == prefix or p.startswith(prefix + "/"):
                rest = p[len(prefix) :] or "/"
                return sp, rest
            # 大小写不敏感匹配 /av 与 /AV、以及自定义 ASCII 别名
            if p.lower() == prefix.lower() or p.lower().startswith(prefix.lower() + "/"):
                rest = p[len(prefix) :] or "/"
                return sp, rest
        return None
