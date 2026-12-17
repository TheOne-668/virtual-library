"""分发包内置初始源快照（v2.4.34，老板定）。

新装空库首启自动导入：没配基本盘 Emby 也能先看到影视资源（海报墙/分类/搜索）。
快照只含作品元信息（标题/年份/简介/海报路径/演职员/季集元信息/TMDB·IMDb·豆瓣 ID），
绝不含个人收藏/评分/历史/播放线路/任何账号与密钥——导出侧白名单剥离，导入侧再白名单落库。
文件随镜像分发：app/data/initial_snapshot.json.gz（可用 VL_INITIAL_SNAPSHOT 覆盖路径）。
"""
from __future__ import annotations

import gzip
import json
import os
import uuid
from pathlib import Path

from sqlalchemy.orm import Session

from ..models.schema import Episode, ExternalId, Work

_WORK_FIELDS = (
    "media_type", "canonical_title", "original_title", "sort_title", "year",
    "overview", "poster_path", "backdrop_path", "rating", "genres",
    "origin_country", "meta_json", "tmdb_id", "imdb_id", "douban_id",
    "identity_status", "primary_category", "category_source", "category_locked", "sub_category",
    "best_quality", "season_count", "episode_count",
)
_EP_FIELDS = (
    "season_number", "episode_number", "title", "overview", "meta_json",
    "best_quality", "identity_status",
)


def snapshot_path() -> Path:
    env = os.environ.get("VL_INITIAL_SNAPSHOT", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "data" / "initial_snapshot.json.gz"


def load_bundled_snapshot() -> dict | None:
    """读内置快照；文件缺失/损坏返回 None（调用方退回空初始源，不阻断启动）。"""
    p = snapshot_path()
    try:
        if not p.is_file():
            return None
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("format") != "vl-initial-snapshot":
        return None
    if not isinstance(data.get("works"), list) or not data["works"]:
        return None
    return data


def import_snapshot(session: Session, data: dict) -> list:
    """把快照作品/季集/外部 ID 落库（白名单字段，个人数据一律默认空），返回 work_id 列表。

    work_id 沿用快照内 ID：同一分发包所有新装初始源 ID 一致，后续同步按
    TMDB/IMDb 身份合并到同一作品，不产生重复。调用方保证库内无作品时才导入。
    """
    work_ids: list = []
    seen: set = set()
    for row in data.get("works") or []:
        if not isinstance(row, dict):
            continue
        try:
            wid = uuid.UUID(str(row.get("work_id")))
        except Exception:
            wid = uuid.uuid4()
        if wid in seen:
            continue
        seen.add(wid)
        kwargs = {k: row.get(k) for k in _WORK_FIELDS if row.get(k) is not None}
        kwargs.setdefault("media_type", "movie")
        work = Work(
            work_id=wid,
            asset_status="owned",  # 初始源资源：播放器/海报墙可见，无线路时走虚拟占位
            intake_tags=["初始源"],
            emby_primary_item_id="",
            is_favorite=False,
            is_played=False,
            personal_rating=None,
            rewatch_worthy=False,
            rewatch_count=0,
            personal_tags=[],
            personal_note="",
            is_pinned=False,
            **kwargs,
        )
        session.add(work)
        work_ids.append(wid)
    session.flush()
    valid = set(work_ids)
    for row in data.get("episodes") or []:
        if not isinstance(row, dict):
            continue
        try:
            wid = uuid.UUID(str(row.get("work_id")))
        except Exception:
            continue
        if wid not in valid:
            continue
        kwargs = {k: row.get(k) for k in _EP_FIELDS if row.get(k) is not None}
        if kwargs.get("season_number") is None or kwargs.get("episode_number") is None:
            continue
        session.add(Episode(work_id=wid, is_played=False, playback_position_ticks=0, **kwargs))
    for row in data.get("external_ids") or []:
        if not isinstance(row, dict) or row.get("provider") not in ("tmdb", "imdb", "douban"):
            continue
        try:
            wid = uuid.UUID(str(row.get("work_id")))
        except Exception:
            continue
        if wid not in valid or not str(row.get("external_id") or ""):
            continue
        session.add(ExternalId(
            work_id=wid,
            provider=str(row["provider"]),
            provider_scope=str(row.get("provider_scope") or ""),
            external_id=str(row["external_id"]),
            source_key="initial-snapshot",
            is_primary=bool(row.get("is_primary", True)),
            confidence=float(row.get("confidence") or 1.0),
        ))
    session.flush()
    return work_ids
