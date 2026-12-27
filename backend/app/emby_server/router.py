"""Virtual Library —— 标准 Emby Server 协议伪装层（完整版）。

让 Vidora（及其他 Emby 播放器）获得与标准 Emby 服务器一致的完整体验：
- 自动将常规二级分类暴露为虚拟媒体库 + 将自定义片单暴露为「我的片单 (BoxSet)」
- 完整观看体系：/Items/Resume（继续观看）、/Shows/NextUp（下一集）、/Sessions/Playing 进度回写、UnplayedItemCount 未看集数角标
- 完整收藏体系：FavoriteItems 回调、Filters=IsFavorite、历史 Emby 收藏同步
- 完整浏览体系：/Genres、/Years、/Persons、/Items/Filters、/Items/Counts、多维筛选与排序
- 电影 / 剧集 / 季 / 单集全部下发标准 TMDB / IMDb ProviderIds（支撑 Vidora 跨服聚合播放）
- 海报与背景图走本地磁盘持久化缓存（外服删片/下线也不裂图）
"""
from __future__ import annotations

import asyncio
import contextvars
import base64
import binascii
import concurrent.futures
import hashlib
import ipaddress
import os
import random
import re
import time
import threading
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import asc, case, desc, func, or_, select

from ..core import config
from ..core.security import require_emby_auth
from ..core.ttl_cache import TtlCache
from ..db.session import (
    EMBY_USER_ID,
    Session,
    get_collection_assignments,
    get_collections_hidden,
    get_collections_order,
    get_emby_mode_override,
    get_emby_views_settings,
    mapping_display_name,
    get_favorite_persons,
    person_fav_scope,
    get_provider_settings,
    get_server_id,
    prefix_emby_url,
    get_smart_playlists,
    get_virtual_media_source_enabled,
    save_favorite_persons,
)
from ..models.schema import (
    Collection,
    CollectionItem,
    Episode,
    Favorite,
    IntakeRecord,
    ResourceEpisodeLink,
    ResourceVersion,
    Source,
    Tombstone,
    WatchEvent,
    WatchState,
    Work,
    utcnow,
)
from ..services.classifier import (
    is_av_visible,
    is_midnight_visible,
    is_regular_visible,
    CATEGORY_COLLECTION_TYPE,
    MIDNIGHT_SUBCATEGORIES,
    PRIMARY_TOP_GROUPS,
    STANDARD_CATEGORIES,
    TOP_GROUP_TO_CATEGORIES,
    category_top_group,
    midnight_quality_tier,
    midnight_subcategory,
    work_region_code,
)
from ..services.insights import evaluate_rule
from ..services.mp_sync import get_mp_subscriptions, subscription_calendar, subscription_scope
from ..services.watch_queue import (
    apply_work_favorite,
    bucket_ids,
    clear_want_favorite_on_finished,
    compute_watch_queue,
    maybe_rating_auto_favorite,
    queue_counts,
    refresh_watch_queue_entry,
)
from ..services.trakt_sync import push_trakt_rating_async, push_trakt_rating_remove_async, push_trakt_watched_async
from ..services.progress_sync import trigger_progress_pull_async
from ..services.cover_generator import cover_signature, get_or_render_collection_cover
from ..services.cover_levels import (cover_aspect_ratio_for_key,
                                     cover_level_for_key, cover_level_from_tag,
                                     cover_tag_with_level, normalize_cover_level)
from ..services.custom_covers import (custom_cover_tag, delete_custom_cover,
                                      load_custom_cover, save_custom_cover)
from ..services.poster_cache import get_or_fetch_poster
from ..services.perf_cache import (get_alive_works_snapshot, get_cached_response,
                                   invalidate_light_caches,
                                   patch_work_snapshot, register_cache_invalidator,
                                   register_warm_hook)
from ..services import users as _users
from ..models.schema import VlUser
from ..services.base_sources import line_source_name
from ..services.smart_playlists import eval_smart_playlist_works, summarize_smart_rule
from ..services.stream_resolver import (
    build_emby_media_sources,
    build_local_upstream_url,
    cached_streams_for_work,
    fetch_transcoding_info,
    filter_exposed_resources,
    local_resource_display_name,
    lookup_stream_meta,
    media_source_display_path,
    is_work_missing_source,
    lookup_stream_url,
    ordered_stream_candidates,
    parse_emby_client_identity,
    pick_healthy_stream_url,
    prepare_local_transcode_job,
    prepare_transcode_job,
    provider_credentials_for_stream,
    register_proxy_url,
    resolve_streams_for_work,
    route_mode_for_url,
)
from ..core import http_routing as _route

router = APIRouter()

CAT_PREFIX = "cat_"
WATCHLIST_ID = "cat_watchlist"
WATCHING_ID = "cat_watching"
REWATCH_ID = "cat_rewatch"
PENDING_ID = "cat_pending"  # v2.5.83 待审核主映射平铺，0 隐藏
FAV_ROOT_ID = "fav_root"
HISTORY_ID = "cat_history"
COL_ROOT_ID = "col_root"
# v2.3.53 一级主映射聚合容器：追看 / 我的（二级收在合集内，可升主）
TRACK_ROOT_ID = "track_root"
MINE_ROOT_ID = "mine_root"
RATING_ID = "cat_ratings"
SUB_TODAY_ID = "subs_today"
CAL_ROOT_ID = "subs_calendar"
CAL_DAY_PREFIX = "subs_cal_"
COL_PREFIX = "col_"
SMART_COL_PREFIX = "scol_"
# v1.9.15 媒体库映射：订阅中心 / 电视剧与娱乐合集库 + 动态子片单
SUB_ROOT_ID = "subs_root"
SUB_GROUP_PREFIX = "subs_grp_"
TV_ENT_ROOT_ID = "tv_ent_root"
TV_ENT_PREFIX = "tvent_"
MID_REGION_PREFIX = "mid_region_"
_MID_REGION_SLUGS = {"韩国": "kr", "日本": "jp", "港台": "hktw", "大陆": "cn", "东南亚": "sea", "欧美": "western", "其他": "other"}
_MID_REGION_LEGACY = ("日本", "韩国", "香港", "欧美", "其他")  # v2.3.54 前数字 id 顺序，香港并入港台
MID_TIER_PREFIX = "mid_tier_"
TOP_GROUP_PREFIX = "top_"
TOP_REGION_PREFIX = "topreg_"
FINE_VIEW_PREFIX = "fview_"
CN_MOVIE_SUB_PREFIX = "cnmov_"
FOR_MOVIE_SUB_PREFIX = "formov_"
USER_SMART_PREFIX = "uspl_"
DYN_PREFIX = "dyn_"

FINE_VIEWS = (
    ("cn_movie", "华语电影", "movies", "华语电影（支持平铺大类，或切为大陆/港台片单合集）"),
    ("foreign_movie", "外语电影", "movies", "欧美/日韩及其他未分类电影（支持平铺大类，或切为地区片单合集）"),
    ("anim_movie", "动画电影", "movies", "独立动画电影库（日漫剧场版、皮克斯与国产动画电影）"),
    ("cn_tv", "国产剧", "tvshows", "国产剧集与华语剧集"),
    ("jpkr_tv", "日韩剧", "tvshows", "日剧与韩剧"),
    ("west_tv", "欧美剧", "tvshows", "欧美剧及其他未分类剧集兜底"),
    ("cn_anime", "国漫", "tvshows", "国产动画番剧"),
    ("jp_anime", "日漫", "tvshows", "日本动漫（含欧美动漫及其他未分类动漫兜底）"),
    ("variety", "综艺", "tvshows", "综艺与真人秀"),
    ("doc", "纪录片", "mixed", "纪录片（电影与剧集统一归口）"),
    ("concert", "演唱会", "movies", "演唱会与音乐现场"),
    ("kids", "儿童片", "tvshows", "儿童与亲子动画"),
    ("midnight", "午夜剧场", "boxsets", "隔离库（支持片单合集：艺术情色/感官三级/7地区/情色高分，或切平铺大类）"),
)

FINE_VIEW_NAME_TO_KEY = {name: key for key, name, _, _ in FINE_VIEWS}
FINE_VIEW_KEY_TO_NAME = {key: name for key, name, _, _ in FINE_VIEWS}


def work_fine_view_name(w: Work) -> str:
    """将任意作品稳定归入 v2.3.0 精细主库（未分类分别兜底进外语电影/欧美剧/日漫，0 遗漏）。"""
    cat = str(w.primary_category or "").strip()
    if cat == "午夜剧场":
        return "午夜剧场"
    if cat in ("华语电影", "动画电影", "国产剧", "日韩剧", "国漫", "综艺", "纪录片", "演唱会", "儿童片"):
        return cat
    if cat in ("欧美电影", "日韩电影", "其他电影"):
        return "外语电影"
    if cat in ("欧美剧", "其他剧集"):
        return "欧美剧"
    if cat in ("日漫", "欧美动漫"):
        return "日漫"
    return "外语电影" if w.media_type == "movie" else "欧美剧"


def _fine_view_id(name: str) -> str:
    if name == "午夜剧场":
        return _cat_id("午夜剧场")
    key = FINE_VIEW_NAME_TO_KEY.get(name)
    return f"{FINE_VIEW_PREFIX}{key}" if key else _cat_id(name)


def _fine_view_from_id(pid: str) -> Optional[str]:
    if not pid or not pid.startswith(FINE_VIEW_PREFIX):
        return None
    return FINE_VIEW_KEY_TO_NAME.get(pid[len(FINE_VIEW_PREFIX):])

TOP_GROUP_CTYPE = {
    "电影": "movies",
    "电视剧": "tvshows",
    "动漫": "tvshows",
    "综艺": "tvshows",
    "纪录片": "mixed",
    "演唱会": "movies",
    "儿童片": "tvshows",
    "午夜剧场": "boxsets",
}


def _top_group_id(name: str) -> str:
    if name == "午夜剧场":
        return _cat_id("午夜剧场")
    try:
        idx = PRIMARY_TOP_GROUPS.index(name)
    except ValueError:
        idx = 0
    return f"{TOP_GROUP_PREFIX}{idx:02d}"


def _top_group_from_id(pid: str) -> Optional[str]:
    if not pid or not pid.startswith(TOP_GROUP_PREFIX) or pid.startswith(TOP_REGION_PREFIX):
        return None
    try:
        idx = int(pid[len(TOP_GROUP_PREFIX):])
        if 0 <= idx < len(PRIMARY_TOP_GROUPS):
            return PRIMARY_TOP_GROUPS[idx]
    except ValueError:
        return None
    return None


# v2.3.25 一级大类 -> 二级地区子片单（老板定：华语拆大陆/港台、日韩拆开、
# 纪录/演唱会也分地区；动画电影跨地区单列，动漫只算国漫/日漫、欧美动漫有才显示）
TOP_GROUP_CONTAINER_KEYS = {
    "电影": "top_movie", "电视剧": "top_tv", "动漫": "top_anime",
    "综艺": "top_variety", "纪录片": "top_doc", "演唱会": "top_concert",
    "儿童片": "top_kids",
}
_REGION_BUCKETS = (
    ("cn", "大陆"), ("hktw", "港台"), ("western", "欧美"),
    ("kr", "韩国"), ("jp", "日本"), ("sea", "东南亚"), ("other", "其他"),
)
# v2.4.77 哥哥定：每个大类子片单最前加「最近添加」（与午夜统一），按入库时间倒序
_RECENT_BUCKET = (("recent", "最近添加"),)
TOP_REGION_DEFS = {
    "电影": _RECENT_BUCKET + _REGION_BUCKETS + (("anim", "动画电影"),),
    "电视剧": _RECENT_BUCKET + _REGION_BUCKETS,
    "动漫": _RECENT_BUCKET + (("cn_anime", "国漫"), ("jp_anime", "日漫"), ("west_anime", "欧美动漫")),
    "综艺": _RECENT_BUCKET + _REGION_BUCKETS,
    "纪录片": _RECENT_BUCKET + _REGION_BUCKETS,
    "演唱会": _RECENT_BUCKET + _REGION_BUCKETS,
    "儿童片": _RECENT_BUCKET + _REGION_BUCKETS,
}


def _top_region_bucket(group: str, w: Work) -> str:
    cat = str(w.primary_category or "").strip()
    if group == "电影" and cat == "动画电影":
        return "anim"
    if group == "动漫":
        return {"国漫": "cn_anime", "日漫": "jp_anime"}.get(cat, "west_anime")
    # 地区只认出品地（东南亚/无地区归其他），不再按欧美电影/剧分类兜底欧美
    return work_region_code(w)


def _top_group_works(session, dead: set, group: str, bucket: str = "") -> List[Work]:
    # v2.3.75 老板定：未入库/待观看在大类与地区子片单全部显示
    rows = [
        w for w in _alive_works(session, dead)
        if _mode_allows_work(w, session)
        and category_top_group(w.primary_category or "", w.media_type) == group
        and (not bucket or bucket == "recent" or _top_region_bucket(group, w) == bucket)
    ]
    if bucket == "recent":
        rows.sort(key=lambda w: (w.created_at is not None, w.created_at), reverse=True)
    else:
        rows.sort(key=lambda w: w.last_seen_at or utcnow(), reverse=True)
    return rows


def _top_region_id(group: str, bucket: str) -> str:
    return f"{TOP_REGION_PREFIX}{PRIMARY_TOP_GROUPS.index(group)}_{bucket}"


def _parse_top_region_id(pid: str):
    if not pid or not pid.startswith(TOP_REGION_PREFIX):
        return None
    rest = pid[len(TOP_REGION_PREFIX):]
    idx_s, _, bucket = rest.partition("_")
    try:
        group = PRIMARY_TOP_GROUPS[int(idx_s)]
    except (ValueError, IndexError):
        return None
    if bucket not in {b for b, _ in TOP_REGION_DEFS.get(group, ())}:
        return None
    return group, bucket


def _top_group_boxsets(session, server_id: str, dead: set, group: str) -> List[Dict[str, Any]]:
    out = []
    for bucket, label in TOP_REGION_DEFS.get(group, ()):
        rows = _top_group_works(session, dead, group, bucket)
        if not rows:
            continue
        out.append(_generic_boxset(
            _top_region_id(group, bucket), label, len(rows),
            _top_group_id(group), server_id,
            overview=(f"{group}全部作品按添加时间倒序，新入库的先看这里" if bucket == "recent"
                      else f"{group}地区子片单：{label}（含未入库）"),
            sample_ids=[w.work_id.hex for w in rows[:4]]))
    return out

MAIN_CATEGORIES = ("华语电影", "欧美电影", "日韩电影", "动画电影", "日韩剧", "儿童片")
TV_ENT_CATEGORIES = ("国产剧", "欧美剧", "国漫", "日漫", "综艺", "纪录片", "演唱会")
# 已升一级 / 移入午夜 / 与行动区重复 / 已被动态子片单取代的旧片单，不再进「我的片单」
MOVED_COLLECTION_NAMES = {
    "订阅中心", "收藏待看", "在看待续",
    "高分未看", "可播高分未看", "最近入库未看",
    "90 分钟内", "90分钟内", "两小时内佳片", "4K 未看", "4K未看",
}
EROTIC_COLLECTION_PREFIX = "情色高分"

# 我的片单 · 智能场景子片单（读时现算自动维护，午夜隔离；未入库全部显示，可播/最近入库按定义除外）
SMART_DYN_DEFS = (
    ("high", "高分未看", "评分 8.0 以上且未观看", {"min_rating": 8.0, "played": False}),
    ("playable_high", "可播高分未看", "有实体源、评分 8.0 以上、未观看", {"min_rating": 8.0, "played": False, "playable": True}),
    ("recent", "最近入库未看", "近 30 天入库且未观看", {"recent_days": 30, "played": False}),
    ("90min", "90分钟内", "片长不超过 90 分钟的未看电影", {"media_type": "movie", "max_runtime_minutes": 90, "played": False}),
    ("120min", "两小时内佳片", "两小时内、评分 7.5 以上的未看电影", {"media_type": "movie", "max_runtime_minutes": 120, "min_rating": 7.5, "played": False}),
    ("4k", "4K未看", "2160p 画质且未观看", {"quality_contains": "2160", "played": False}),
)
# 订阅中心子片单（与海报墙胶囊同口径：全部/今日/缺集/电影/剧集/暂停/已完结）
SUB_GROUP_DEFS = (
    ("all", "全部"), ("today", "今日"), ("missing", "缺集"), ("movie", "电影"),
    ("tv", "剧集"), ("paused", "暂停"), ("finished", "已完结"),
)
SEASON_PREFIX = "s_"
EP_PREFIX = "ep_"
# v3.5.72 冻结契约：仅 9 个非番号分类且同 <tag>系列:{名称}</tag> >= 2 部在虚拟服
# /AV/emby/ 合成虚拟电视剧（Series -> Season 1 -> Episode），115 原文件名零改动、
# 保留完整中文文案；正规番号出版物（日系/欧美/国产传媒/里番/VR/院线三级）绝不触发。
AV_SER_PREFIX = "avser_"
AV_SSEA_PREFIX = "avssea_"
AV_EP_PREFIX = "avep_"
_AV_VSER_FOLD_CATS = frozenset({
    "成人短剧", "探花约拍", "网红博主", "国产剧情", "私拍自拍",
    "中文主播", "韩国 BJ", "欧美主播", "其他精选",
})
_AV_VSER_IGNORE = frozenset({
    "", "散片", "未归组", "未知", "默认", "合集", "待归档", "00-散片", "00-待归档",
    "03-国内成人", "04-三级写真", "05-主播精选", "06-探花精选", "07-韩国主播",
    "成人短剧", "网红博主", "国产剧情", "私拍自拍", "其他精选",
})


def _av_vser_hash(series_name: str) -> str:
    return hashlib.md5(f"avser:{series_name}".encode("utf-8")).hexdigest()[:12]


def _av_ep_natural_sort_key(w: Work) -> tuple:
    t = str(w.canonical_title or w.sort_title or "")
    m = re.search(r"(?:第\s*0*(\d+)\s*[集部话期]|[-_\s]0*(\d+)(?:\s|$)|[pP]0*(\d+)(?:\s|$))", t)
    ep_num = 999999
    if m:
        for g in m.groups():
            if g and g.isdigit():
                ep_num = int(g)
                break
    return (ep_num, t)


def _av_virtual_series_index(session) -> Dict[str, Any]:
    """构建非番号 AV 虚拟剧集索引（同 session 内缓存，<3ms）：
    - by_hash: {shash: {"name": str, "category": str, "work_ids": [UUID, ...]}} (仅 >=2 部)
    - by_work: {work_id: (shash, name, category, ep_idx_1based, total_eps)}
    """
    cached = session.info.get("_av_vser_index")
    if cached is not None:
        return cached
    from ..models.schema import AvWorkMeta as _AvVM
    dead = _active_tombstone_work_ids(session)
    stmt = (
        select(_AvVM.work_id, _AvVM.primary_av_category, _AvVM.av_tags, Work)
        .join(Work, Work.work_id == _AvVM.work_id)
        .where(
            Work.classification_state == "av",
            Work.merged_into_work_id.is_(None),
            Work.review_status != "pending",
            _AvVM.primary_av_category.in_(tuple(_AV_VSER_FOLD_CATS)),
        )
    )
    if dead:
        stmt = stmt.where(Work.work_id.not_in(dead))
    buckets: Dict[str, Dict[str, Any]] = {}
    for wid, pcat, atags, w_obj in session.execute(stmt).all():
        sname = ""
        for t in (atags or ()):
            ts = str(t or "").strip()
            if ts.startswith("系列:"):
                cand = ts.split("系列:", 1)[1].strip()
                if cand and cand not in _AV_VSER_IGNORE and len(cand) <= 24:
                    sname = cand
                    break
        if not sname:
            continue
        shash = _av_vser_hash(sname)
        b = buckets.setdefault(shash, {"name": sname, "category": str(pcat or ""), "works": []})
        b["works"].append(w_obj)
    by_hash: Dict[str, Dict[str, Any]] = {}
    by_work: Dict[uuid.UUID, tuple] = {}
    for shash, info in buckets.items():
        ws = info["works"]
        if len(ws) < 2:
            continue
        ws.sort(key=_av_ep_natural_sort_key)
        wids = [x.work_id for x in ws]
        by_hash[shash] = {
            "name": info["name"],
            "category": info["category"],
            "work_ids": wids,
            "works": ws,
        }
        tot = len(ws)
        for idx, x in enumerate(ws, 1):
            by_work[x.work_id] = (shash, info["name"], info["category"], idx, tot)
    res = {"by_hash": by_hash, "by_work": by_work}
    session.info["_av_vser_index"] = res
    return res


def _av_vser_resolve_entry(session, item_id: str):
    if item_id.startswith(AV_SER_PREFIX):
        shash = item_id[len(AV_SER_PREFIX):]
    elif item_id.startswith(AV_SSEA_PREFIX):
        shash = item_id[len(AV_SSEA_PREFIX):]
    else:
        return None, ""
    idx = _av_virtual_series_index(session)
    return idx["by_hash"].get(shash), shash


def _render_av_series_badge(img_bytes: bytes, total_eps: int) -> bytes:
    """v3.5.76：在虚拟剧集主海报右上角绘制大号纯数字紫色圆角角标（仅写数字，字号放大至 1.5 倍），
    同时覆盖 Primary 与 Thumb；补齐 pathlib.Path 导入并输出异常日志，杜绝静默回退。"""
    if total_eps < 2 or not img_bytes:
        return img_bytes
    try:
        from io import BytesIO
        from pathlib import Path
        from PIL import Image, ImageDraw, ImageFont

        im = Image.open(BytesIO(img_bytes)).convert("RGBA")
        w, h = im.size
        label = str(int(total_eps))
        font_sz = max(32, min(72, int(min(w, h) * 0.102)))
        font = None
        for fp in (
            Path(__file__).resolve().parent.parent / "static" / "fonts" / "NotoSansSC.ttf",
            Path("/app/app/static/fonts/NotoSansSC.ttf"),
        ):
            if fp.is_file():
                try:
                    font = ImageFont.truetype(str(fp), size=font_sz)
                    break
                except Exception:
                    pass
        if font is None:
            font = ImageFont.load_default()
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        pad_x = max(18, int(font_sz * 0.42))
        pad_y = max(12, int(font_sz * 0.26))
        ph = th + pad_y * 2
        pw = max(ph, tw + pad_x * 2)
        margin = max(14, int(min(w, h) * 0.032))
        # 左下角纯数字大号紫色胶囊/圆形角标（高对比 + 淡紫描边，避开播放器右上角原生角标）
        x0 = margin
        x1 = min(w - margin, x0 + pw)
        y1 = h - margin
        y0 = max(margin, y1 - ph)
        rad = max(14, ph // 2)
        draw.rounded_rectangle(
            [x0, y0, x1, y1],
            radius=rad,
            fill=(109, 40, 217, 238),
            outline=(216, 180, 254, 225),
            width=max(2, font_sz // 18),
        )
        tx = x0 + (x1 - x0 - tw) // 2 - bbox[0]
        ty = y0 + (y1 - y0 - th) // 2 - bbox[1]
        draw.text((tx, ty), label, font=font, fill=(255, 255, 255, 255))
        out_im = Image.alpha_composite(im, overlay).convert("RGB")
        buf = BytesIO()
        out_im.save(buf, format="JPEG", quality=90, optimize=True)
        return buf.getvalue()
    except Exception as exc:
        try:
            import logging
            logging.getLogger(__name__).warning("_render_av_series_badge failed: %s", exc)
        except Exception:
            pass
        return img_bytes


def _av_virtual_series_dto(session, sid: str, shash: str, info: Dict[str, Any]) -> Dict[str, Any]:
    members = _users.personalize_works(session, list(info["works"]))
    rep = members[0]
    sname = info["name"]
    cat_name = info["category"]
    tot = len(members)
    unplayed = sum(1 for m in members if not m.is_played)
    any_fav = any(m.is_favorite for m in members)
    latest_dt = max((m.last_seen_at or m.created_at or utcnow() for m in members), default=utcnow())
    from ..infra.av_store import get_av_display_settings as _get_av_disp_vs, resolve_av_container_aspect as _res_av_asp_vs
    _vs_cfg = _get_av_disp_vs(session) if session is not None else {}
    _vs_kind, _vs_ratio, _vs_tag = _res_av_asp_vs(_vs_cfg, cat_name)
    dto = {
        "Name": sname,
        "OriginalTitle": sname,
        "SortName": sname,
        "ServerId": sid,
        "Id": f"{AV_SER_PREFIX}{shash}",
        "Etag": f"{AV_SER_PREFIX}{shash}_{tot}",
        "Type": "Series",
        "MediaType": "Video",
        "IsFolder": True,
        "ChildCount": 1,
        "RecursiveItemCount": tot,
        "Genres": [cat_name] if cat_name else [],
        "Overview": f"共 {tot} 集 · {cat_name}",
        "ProductionYear": rep.year,
        "DateCreated": _fmt_emby_dt(latest_dt),
        "DateLastContentAdded": _fmt_emby_dt(latest_dt),
        "OfficialRating": "JP-18+",
        "People": [{"Name": sname, "Id": hashlib.md5(f"person:{sname.lower()}".encode("utf-8")).hexdigest(), "Type": "Actor"}],
        "ProviderIds": {},
        "ImageTags": {
            "Primary": f"{_primary_image_tag(rep)}_sern{tot}",
            "Thumb": f"{_thumb_image_tag(rep)}_sern{tot}",
        },
        "BackdropImageTags": [_backdrop_image_tag(rep)],
        "PrimaryImageAspectRatio": _vs_ratio,
        "UserData": {
            "UnplayedItemCount": unplayed,
            "PlaybackPositionTicks": 0,
            "PlayCount": tot - unplayed,
            "IsFavorite": any_fav,
            "Played": unplayed == 0,
            "PlayedPercentage": round((tot - unplayed) * 100.0 / tot, 1) if tot else 0.0,
            "Key": f"{AV_SER_PREFIX}{shash}",
        },
    }
    _apply_av_aspect_to_dto(dto, _vs_ratio, _vs_tag)
    return dto


def _av_virtual_season_dto(session, sid: str, shash: str, info: Dict[str, Any]) -> Dict[str, Any]:
    members = _users.personalize_works(session, list(info["works"]))
    rep = members[0]
    sname = info["name"]
    cat_name = info.get("category") or ""
    tot = len(members)
    unplayed = sum(1 for m in members if not m.is_played)
    from ..infra.av_store import get_av_display_settings as _get_av_disp_s, resolve_av_container_aspect as _res_av_asp_s
    _s_cfg = _get_av_disp_s(session) if session is not None else {}
    _s_kind, _s_ratio, _s_tag = _res_av_asp_s(_s_cfg, cat_name)
    dto = {
        "Name": "合集",
        "SortName": "001",
        "ServerId": sid,
        "Id": f"{AV_SSEA_PREFIX}{shash}",
        "Etag": f"{AV_SSEA_PREFIX}{shash}_{tot}",
        "Type": "Season",
        "IsFolder": True,
        "IndexNumber": 1,
        "SeriesId": f"{AV_SER_PREFIX}{shash}",
        "SeriesName": sname,
        "ChildCount": tot,
        "ImageTags": {"Primary": _primary_image_tag(rep)},
        "BackdropImageTags": [_backdrop_image_tag(rep)],
        "ParentBackdropItemId": f"{AV_SER_PREFIX}{shash}",
        "ParentBackdropImageTags": [_backdrop_image_tag(rep)],
        "PrimaryImageAspectRatio": _s_ratio,
        "UserData": {
            "UnplayedItemCount": unplayed,
            "PlaybackPositionTicks": 0,
            "PlayCount": tot - unplayed,
            "IsFavorite": any(m.is_favorite for m in members),
            "Played": unplayed == 0,
            "Key": f"{AV_SSEA_PREFIX}{shash}",
        },
    }
    _apply_av_aspect_to_dto(dto, _s_ratio, _s_tag)
    return dto


def _av_virtual_episode_dto(
    session,
    sid: str,
    shash: str,
    sname: str,
    rep: Work,
    w: Work,
    ep_num: int,
    *,
    include_virtual_ms: bool = True,
    media_sources: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    ep_id = f"{AV_EP_PREFIX}{w.work_id.hex}"
    ms = media_sources
    if ms is None and include_virtual_ms:
        ms = _local_media_sources(session, w)
        if ms:
            ms = [dict(m, DirectStreamUrl=str(m.get("DirectStreamUrl") or "").replace(w.work_id.hex, ep_id)) for m in ms]
    dto = _work_dto(w, sid, include_virtual_ms=include_virtual_ms, media_sources=ms, session=session)
    dto["Id"] = ep_id
    dto["Type"] = "Episode"
    dto["MediaType"] = "Video"
    dto["IsFolder"] = False
    dto["Name"] = str(w.canonical_title or w.sort_title or f"第 {ep_num} 集")
    dto["IndexNumber"] = ep_num
    dto["ParentIndexNumber"] = 1
    dto["SeasonName"] = "合集"
    dto["SeriesId"] = f"{AV_SER_PREFIX}{shash}"
    dto["SeriesName"] = sname
    dto["SeasonId"] = f"{AV_SSEA_PREFIX}{shash}"
    dto["ParentBackdropItemId"] = f"{AV_SER_PREFIX}{shash}"
    dto["ParentBackdropImageTags"] = [_backdrop_image_tag(rep)]
    if isinstance(dto.get("UserData"), dict):
        dto["UserData"]["Key"] = ep_id
    # v3.5.74 方案 A：Emby 播放器分集列表容器固定为 16:9 横框，统一走 _avl169 高斯模糊无损适配
    # （竖屏分集封面自动居中无损合成 960x540，一像素不截脸；横屏分集封面温和等比铺满）
    _apply_av_aspect_to_dto(dto, 1.7777778, "avl169")
    _ep_tags = dto.get("ImageTags")
    if isinstance(_ep_tags, dict) and _ep_tags.get("Thumb"):
        _tb = str(_ep_tags["Thumb"]).split("_av", 1)[0]
        _ep_tags["Thumb"] = f"{_tb}_avl169"
    return dto

SMART_SCENE_DEFS = (
    ("ten", "10分殿堂"),
    ("下饭神器", "下饭神器"),
    ("音画试机", "音画试机"),
    ("解压爽片", "解压爽片"),
    ("情绪治愈", "情绪治愈"),
    ("神作细品", "神作细品"),
)


def _adult_mode_for_midnight_mode(midnight_mode: Optional[str]) -> str:
    """三模式 -> 队列/百看不厌 adult_mode 的唯一映射。

    normal（全库）-> all，living_room（常规）-> exclude，
    midnight_only（午夜）-> only，av_only（AV）-> av（v3.5.23 补齐：
    此前 av_only 落 all，动态入口三空间串台）。未知模式 fail-closed
    回 exclude，绝不默认 all 泄漏跨空间。待观看封面、ChildCount、
    成员列表、详情都必须走这里，禁止再用 compute_watch_queue 的
    默认 exclude，否则全库会少算午夜待观看、纯午夜会算成常规数。
    """
    return {"midnight_only": "only", "living_room": "exclude",
            "av_only": "av", "normal": "all"}.get(
        str(midnight_mode or ""), "exclude")


def _rewatch_adult_mode(session=None, adult_mode: Optional[str] = None) -> str:
    """百看不厌三态口径（与 Web 全库/常规/午夜一致，老板 2026-12-15 定）。"""
    mode = str(adult_mode or "").strip().lower()
    if mode in ("all", "exclude", "only", "av"):
        return mode
    if session is not None:
        # v3.5.23：认本次请求生效模式（三地址覆盖优先），此前只读存储
        # 设置，/AV 地址下动态入口按全库算导致常规+午夜泄漏进 AV。
        return _adult_mode_for_midnight_mode(_effective_midnight_mode(session))
    return "exclude"


def _rewatch_base_cond():
    """百看不厌本体条件（不含空间）：9 分及以上或手动标值得重刷。

    管理员看 Work 本体字段，普通用户看自己的 UserWorkState。
    空间隔离由调用方叠加（_rewatch_cond / _mode_filter_stmt），
    首页大海报分档排序（v3.5.44）与百看不厌入口共用此口径，
    禁止各写一套。
    """
    if _users.is_admin():
        return or_(Work.rewatch_worthy.is_(True), Work.personal_rating >= 9)
    from ..models.schema import UserWorkState

    return Work.work_id.in_(select(UserWorkState.work_id).where(
        UserWorkState.user_id == _users.current_user_id(),
        or_(UserWorkState.rewatch_worthy.is_(True),
            UserWorkState.personal_rating >= 9)))


def _rewatch_cond(session=None, adult_mode: Optional[str] = None):
    """百看不厌（精品中的精品）：9 分及以上佳作 或 手动标值得重刷。

    午夜是否纳入跟随三态模式（见 _rewatch_adult_mode），不再恒隔离：
    全库模式含午夜，常规隔离，纯午夜只看午夜子集。
    """
    base = _rewatch_base_cond()
    mode = _rewatch_adult_mode(session, adult_mode)
    # v3.5.23 两轴统一：AV 永不混入常规/午夜/全库，常规不含午夜与待审核
    if mode == "av":
        return (base, _av_work_cond())
    if mode == "only":
        return (base, or_(Work.classification_state == "midnight",
                          Work.primary_category == "午夜剧场"),
                ~_av_work_cond())
    if mode == "all":
        return (base, ~_av_work_cond())
    return (base, Work.primary_category != "午夜剧场",
            Work.classification_state != "midnight",
            ~_av_work_cond(), Work.review_status != "pending")


# ---- 三地址固定模式隔离（v2.3.68）----
def _effective_midnight_mode(session=None) -> str:
    """本次请求生效模式：三地址覆盖优先，旧地址跟随映射设置。

    RULE-04（v2.5.21）：无会话/设置非法时 fail-closed 回常规
    （living_room），不再默认全库泄漏午夜。"""
    mode = get_emby_mode_override()
    if mode:
        return mode
    if session is not None:
        mm = str(get_emby_views_settings(session).get("midnight_mode") or "")
        if mm in ("normal", "living_room", "midnight_only"):
            return mm
    return "living_room"


def _effective_adult_mode(session=None) -> str:
    """本次请求生效模式对应的 adult_mode（待观看/观看中唯一口径来源）。"""
    return _adult_mode_for_midnight_mode(_effective_midnight_mode(session))


def _watch_queue(session, work_ids=None):
    """按生效模式取待观看/观看中队列：封面胶囊、ChildCount、成员、详情同源。"""
    return compute_watch_queue(
        session, work_ids, adult_mode=_effective_adult_mode(session))


def _category_allowed(mm: str, category) -> bool:
    """已算出生效模式时的分类放行判定（批量调用免逐条查设置）。"""
    is_mid = str(category or "") == "午夜剧场"
    if mm == "living_room":
        return not is_mid
    if mm == "midnight_only":
        return is_mid
    return True


def _mode_allows_category(category, session=None) -> bool:
    return _category_allowed(_effective_midnight_mode(session), category)


def _mode_allows_work(work, session=None, allow_pending: bool = False) -> bool:
    from ..services.classifier import is_av_visible
    if work is None:
        return False
    mm = _effective_midnight_mode(session)
    if mm == "living_room":
        return is_regular_visible(work)  # pending 与 AV 均不进常规
    if mm == "midnight_only":
        # P0-6 / C1：午夜待审核 pending 不得漏入午夜正式主库、计数、Latest、Resume 与搜索
        return is_midnight_visible(work) and (
            allow_pending
            or getattr(work, "review_status", "") != "pending")
    if mm == "av_only":
        # v3.5.26 AV pending 不进 AV 主库/计数/搜索/动态入口，
        # 只在待审核入口出现；v3.5.42 待审核入口直达详情/播放/
        # 海报须放行（allow_pending），此前成员能列、点开全 404
        # 播放不了。列表过滤仍走严格口径不放行。
        return is_av_visible(work) and (
            allow_pending
            or getattr(work, "review_status", "") != "pending")
    return (not is_av_visible(work)) and (
        allow_pending
        or getattr(work, "review_status", "") != "pending")  # 存量兼容 normal 亦绝不混入 AV 或 pending

def _adult_mode_allows_work(mode: str, work) -> bool:
    """adult_mode 档位 -> 成员放行（与 _mode_allows_work 同口径，显式档位版）。"""
    from ..services.classifier import is_av_visible
    if work is None:
        return False
    if mode == "av":
        return is_av_visible(work) and getattr(work, "review_status", "") != "pending"
    if mode == "only":
        return is_midnight_visible(work) and getattr(work, "review_status", "") != "pending"
    if mode == "all":
        return (not is_av_visible(work)) and getattr(work, "review_status", "") != "pending"
    return is_regular_visible(work)


def _dyn_member_filter(session, adult_mode=None):
    """动态入口成员过滤器：显式 adult_mode 按档位，否则按生效空间。"""
    if adult_mode:
        mode = _rewatch_adult_mode(session, adult_mode)
        return lambda w: _adult_mode_allows_work(mode, w)
    return lambda w: _mode_allows_work(w, session)


def _player_is_movie(work) -> bool:
    """播放器侧类型口径（v3.5.21，哥哥定）：AV 里番算电影。
    AV 作品无论库内 media_type 是 movie/tv，播放器一律按 Movie 呈现
    （单文件无季集，Series 是空壳）；常规/午夜仍按 media_type。"""
    return getattr(work, "media_type", "") == "movie" or is_av_visible(work)


def _player_is_series(work) -> bool:
    return getattr(work, "media_type", "") == "tv" and not is_av_visible(work)


def _player_type(work) -> str:
    return "Movie" if _player_is_movie(work) else "Series"


def _av_work_cond():
    return or_(Work.classification_state == "av", Work.primary_category == "AV")


def _player_movie_cond():
    return or_(Work.media_type == "movie", _av_work_cond())


def _player_series_cond():
    from sqlalchemy import and_ as _and
    return _and(Work.media_type == "tv", ~_av_work_cond())


def _is_midnight_collection_name(name: str) -> bool:
    nm = str(name or "")
    return nm.startswith(EROTIC_COLLECTION_PREFIX) or ("午夜" in nm) or ("情欲" in nm)


def _is_midnight_collection(collection, assignments) -> bool:
    box_id = f"{COL_PREFIX}{collection.collection_id.hex}"
    return assignments.get(box_id) == "midnight" or _is_midnight_collection_name(collection.name)


def _collection_mode_allows(is_midnight: bool, session=None) -> bool:
    """片单级三档隔离：午夜片单只进全库/午夜，常规片单只进常规/全库。"""
    mm = _effective_midnight_mode(session)
    if mm == "living_room":
        return not is_midnight
    if mm == "midnight_only":
        return is_midnight
    return True


def _mode_filter_stmt(stmt, session=None):
    """作品查询按生效空间严格过滤：常规/午夜/AV 彼此彻底隔离。"""
    from sqlalchemy import or_ as _or
    mm = _effective_midnight_mode(session)
    if mm == "living_room":
        return stmt.where(Work.primary_category != "午夜剧场",
                          Work.primary_category != "AV",
                          Work.classification_state != "midnight",
                          Work.classification_state != "av",
                          Work.review_status != "pending")
    if mm == "midnight_only":
        return stmt.where(Work.primary_category != "AV",
                          Work.classification_state != "av",
                          Work.review_status != "pending",
                          _or(Work.classification_state == "midnight",
                              Work.primary_category == "午夜剧场"))
    if mm == "av_only":
        return stmt.where(_or(Work.classification_state == "av",
                              Work.primary_category == "AV"),
                          Work.review_status != "pending")
    return stmt.where(Work.primary_category != "AV",
                      Work.classification_state != "av",
                      Work.review_status != "pending")


def _person_fav_amode(mm: str) -> str:
    """生效模式 -> 人物收藏过滤档：三空间严格隔离，全库见常规+午夜（不混 AV）；
    未知模式 fail-closed 回常规，绝不默认 all 泄漏跨空间人物（v3.5.12）。"""
    return {"living_room": "exclude", "midnight_only": "only",
            "av_only": "av", "normal": "all"}.get(str(mm or ""), "exclude")


def _person_fav_scope_for_mode(mm: str) -> str:
    """生效模式 -> 人物收藏写入 scope；未知模式 fail-closed 写常规。"""
    return {"midnight_only": "midnight", "av_only": "av"}.get(str(mm or ""), "regular")


def _fav_persons(session):
    """人物收藏按生效模式隔离：常规/午夜/AV 各见各的，全库见常规+午夜。"""
    return get_favorite_persons(session, _person_fav_amode(_effective_midnight_mode(session)))


def _strict_mode() -> Optional[str]:
    """仅三地址请求返回固定模式；旧地址 None（片单清单保持原口径）。"""
    return get_emby_mode_override()


_stored_mode_cache = TtlCache(ttl=5)  # 多用户：旧地址模式按用户缓存


def _cover_mode() -> str:
    """封面生效模式：三地址覆盖优先，旧地址跟随当前模式（5 秒缓存免每 DTO 查库）。"""
    mode = get_emby_mode_override()
    if mode:
        return _users.cover_scope(mode)
    key = _users.user_cache_prefix()
    hit = _stored_mode_cache.get(key)
    if hit is not None:
        return _users.cover_scope(str(hit or "normal"))
    try:
        with Session() as _s:
            mode = _effective_midnight_mode(_s)
    except Exception:
        # 查库异常保留上次模式兜底（无存量回 normal），并刷新 TTL
        # 免每 DTO 重试查库——与旧 bucket 语义一致。
        mode = _stored_mode_cache.peek(key, "normal")
    _stored_mode_cache.set(key, mode)
    return _users.cover_scope(str(mode or "normal"))


def _cover_tag(item_id: str, fallback: str, level: str = "") -> str:
    """上传的自定义封面标签优先，标签变化播放器才会刷新缓存封面。

    level 为当前位置层级（升主 primary / 合集内 secondary）；标签带
    vl1-/vl2- 前缀，同一条目两处位置标签不同，播放器取图凭 tag 区分。
    """
    lv = cover_level_for_key(item_id, level)
    tag = custom_cover_tag(_cover_mode(), item_id, "Primary", level=lv) or fallback
    return cover_tag_with_level(tag, lv)


_promoted_ids_cache = TtlCache(ttl=5)


def _promoted_ids(session) -> set:
    """当前模式升主集合（5 秒缓存，免海报墙每图查库；DTO 标签即时性不受影响，
    取图优先认 tag 前缀）。"""
    key = f"{_users.user_cache_prefix()}{get_emby_mode_override() or ''}"
    hit = _promoted_ids_cache.get(key)
    if hit is not None:
        return hit
    try:
        ids = {str(x) for x in (get_emby_views_settings(session).get("promoted_boxsets") or [])}
    except Exception:
        ids = set()
    _promoted_ids_cache.set(key, ids)
    return ids


def _is_promotable_cover_id(item_id: str) -> bool:
    """可升主的二级条目 ID（作品/人物 hex 与一级根库不查升主状态）。"""
    iid = str(item_id or "")
    if not iid or re.fullmatch(r"[0-9a-f]{32}", iid):
        return False
    return cover_level_for_key(iid) == "secondary"


def _position_level(session, item_id: str, level: str = "", tag: str = "") -> str:
    """当前位置层级判定：显式 level > ImageTag 前缀 > 当前已升主 > 固有位置。

    播放器在主映射与合集内拿到不同 tag，取图时回传 tag 即可分清位置；
    无 tag 时按当前升主状态（升主横版、退回二级竖版）。
    """
    lv = normalize_cover_level(level) or cover_level_from_tag(tag)
    if lv:
        return lv
    if session is not None and _is_promotable_cover_id(item_id) \
            and str(item_id) in _promoted_ids(session):
        return "primary"
    return cover_level_for_key(item_id)


def _retag_dto_level(dto: Dict[str, Any], level: str) -> Dict[str, Any]:
    """把已生成的二级 DTO 改标为当前位置层级（升主详情等）：标签与比例跟位置走。"""
    lv = cover_level_for_key(str(dto.get("Id") or ""), level)
    old = str((dto.get("ImageTags") or {}).get("Primary") or dto.get("Etag") or "")
    if old.startswith(("vl1-", "vl2-")):
        old = old[4:]
    tag = _cover_tag(str(dto.get("Id") or ""), old, level=lv)
    dto["Etag"] = tag
    dto["ImageTags"] = {"Primary": tag}
    dto["BackdropImageTags"] = [
        hashlib.md5(f"backdrop:{tag}".encode()).hexdigest()[:12]]
    dto["PrimaryImageAspectRatio"] = cover_aspect_ratio_for_key(str(dto.get("Id") or ""), level=lv)
    return dto


def _filter_ids_by_mode(session, ids):
    """按生效模式过滤 work_id 列表（UUID 或 hex），保序去重；统一复用 _mode_allows_work。"""
    parsed = []
    seen = set()
    for raw in ids or []:
        wid = raw if isinstance(raw, uuid.UUID) else _parse_uuid_hex(str(raw or ""))
        if wid and wid not in seen:
            seen.add(wid)
            parsed.append(wid)
    if not parsed:
        return parsed
    works_by_id = {
        w.work_id: w
        for w in session.scalars(select(Work).where(Work.work_id.in_(parsed))).all()
    }
    return [wid for wid in parsed if _mode_allows_work(works_by_id.get(wid), session)]


def _assert_mode_allows_item(session, item_id: str, force: bool = False) -> None:
    """三地址下跨档作品详情/播放/写操作一律 404，与不存在同口径。

    force=True 时旧地址也按映射生效模式校验（未登录取图防跨档窥探午夜封面）。
    RULE-08（v2.5.21）：旧地址同样按生效模式校验直达详情/播放，
    不再因无前缀放行跨档作品。
    """
    wid = None
    if str(item_id).startswith((AV_SER_PREFIX, AV_SSEA_PREFIX)):
        if _effective_midnight_mode(session) != "av_only":
            raise HTTPException(status_code=404, detail="item not found")
        _vinfo, _ = _av_vser_resolve_entry(session, str(item_id))
        if not _vinfo or not _vinfo.get("work_ids"):
            raise HTTPException(status_code=404, detail="item not found")
        wid = _vinfo["work_ids"][0]
    elif str(item_id).startswith(AV_EP_PREFIX):
        wid = _parse_uuid_hex(str(item_id)[len(AV_EP_PREFIX):])
    elif str(item_id).startswith(EP_PREFIX):
        eid = _parse_uuid_hex(str(item_id)[len(EP_PREFIX):])
        ep = session.get(Episode, eid) if eid else None
        wid = ep.work_id if ep else None
    elif str(item_id).startswith(SEASON_PREFIX):
        wid = _parse_uuid_hex(str(item_id)[len(SEASON_PREFIX):].rsplit("_", 1)[0])
    else:
        wid = _parse_uuid_hex(str(item_id))
        if wid and not session.get(Work, wid):
            ep = session.get(Episode, wid)
            wid = ep.work_id if ep else None
    if wid:
        w = session.get(Work, wid)
        # v3.5.42 直达详情/播放/写操作：本空间待审核放行，
        # 跨空间仍 404（AV pending 只在 AV、午夜 pending 只在午夜）
        if w and not _mode_allows_work(w, session, allow_pending=True):
            raise HTTPException(status_code=404, detail="item not found")


def _cat_id(cat_name: str) -> str:
    try:
        idx = STANDARD_CATEGORIES.index(cat_name)
    except ValueError:
        idx = len(STANDARD_CATEGORIES) - 1
    return f"{CAT_PREFIX}{idx:02d}"


def _cat_from_id(item_id: str) -> Optional[str]:
    if not item_id.startswith(CAT_PREFIX):
        return None
    try:
        idx = int(item_id[len(CAT_PREFIX) :])
        if 0 <= idx < len(STANDARD_CATEGORIES):
            return STANDARD_CATEGORIES[idx]
    except ValueError:
        return None
    return None


def _parse_uuid_hex(raw: str) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(raw)
    except Exception:
        return None


def _fmt_emby_dt(dt) -> Optional[str]:
    if not dt:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def _det_id(prefix: str, text: str) -> str:
    return hashlib.md5(f"{prefix}:{text}".encode("utf-8")).hexdigest()

# ---------------- 演职人员 / 类型 / 出品方详情与头像（v2.3.32） ----------------
# 此前 People 只下发 Name/Id/Role/Type：播放器点演职员请求
# /Users/{uid}/Items/{person_id} 时详情接口只认作品/集/片单，直接 404，
# 播放器弹「服务器响应错误」；头像也没有 PrimaryImageTag 可取。
# 现在：人物详情按确定性 ID 反查全库演职表返回 Person DTO（简介尽量中文），
# 头像优先 TMDB profile_path 真人照落盘缓存，没有真人照生成姓名首字头像兜底，
# 保证每个演职员都有图、不裂图。类型/出品方点进去同理不再 404。
_PERSON_INDEX: Dict[str, Any] = {"at": 0.0, "map": {}, "refreshing": False}
_PERSON_INDEX_LOCK = threading.Lock()
_PERSON_INDEX_TTL = 300
_SYNTH_EP_INDEX: Dict[str, Any] = {"at": 0.0, "map": {}}
_TMDB_PERSON_CACHE: Dict[str, Any] = {}


def _person_names_of_work(work, av_meta=None) -> set:
    """作品全部演职员姓名（原名集，ID 须按原名算）统一口径（v3.5.17）。

    常规 people（Name 大写键）+ AV av_people（name 小写键）+
    av_work_meta.actresses/creator_group 兜底。人物作品列表、动态
    人物、收藏写入此前只查 people，AV 女优作品整段查不到。"""
    meta = work.meta_json if isinstance(getattr(work, "meta_json", None), dict) else {}
    names = set()
    for raw in list(meta.get("people") or []) + list(meta.get("av_people") or []):
        if isinstance(raw, dict):
            nm = str(raw.get("Name") or raw.get("name") or "").strip()
            if nm:
                names.add(nm)
    if av_meta is not None:
        for a in (getattr(av_meta, "actresses", None) or []):
            nm = str(a or "").strip()
            if nm:
                names.add(nm)
        cg = str(getattr(av_meta, "creator_group", "") or "").strip()
        if cg:
            names.add(cg)
    return names


def _av_meta_map(session, works) -> Dict[Any, Any]:
    """候选作品的 AvWorkMeta 映射；无 AV 作品时不查库。"""
    av_ids = [w.work_id for w in works
              if getattr(w, "classification_state", "") == "av"
              or getattr(w, "primary_category", "") == "AV"]
    if not av_ids:
        return {}
    try:
        from ..models.schema import AvWorkMeta
        return {r.work_id: r for r in session.scalars(
            select(AvWorkMeta).where(AvWorkMeta.work_id.in_(av_ids))).all()}
    except Exception:
        return {}


def _genre_names_of_work(work, av_meta=None) -> List[str]:
    """作品全部类型/分类名统一口径（v3.5.18）。

    常规 works.genres + AV av_work_meta.primary_av_category/
    version_categories/av_tags。详情页 v3.5.15 起展示 AV 分类，
    但成员查询只查 works.genres（AV 恒空），点「有码」进去 0 部。
    详情、成员查询、/Genres 列表、命名实体计数共用此口径。"""
    out: List[str] = []
    raw = list(getattr(work, "genres", None) or [])
    if av_meta is not None:
        raw += [getattr(av_meta, "primary_av_category", "")]
        raw += list(getattr(av_meta, "version_categories", None) or [])
        raw += list(getattr(av_meta, "av_tags", None) or [])
    for c in raw:
        c = str(c or "").strip()
        if c and c not in out:
            out.append(c)
    return out


def _studio_names_of_work(work, av_meta=None) -> List[str]:
    """作品全部出品方/片商名统一口径（v3.5.18）：meta.studios + AV studio。"""
    meta = work.meta_json if isinstance(getattr(work, "meta_json", None), dict) else {}
    out: List[str] = []
    for st in (meta.get("studios") or []):
        nm = _normalize_studio_name(
            st.get("Name") if isinstance(st, dict) else st)
        if nm and nm not in out:
            out.append(nm)
    if av_meta is not None:
        nm = _normalize_studio_name(getattr(av_meta, "studio", ""))
        if nm and nm not in out:
            out.append(nm)
    return out


def _tag_names_of_work(work, av_meta=None) -> List[str]:
    """作品 Tags 统一口径（v3.5.25）：intake/personal + AV av_tags
    + 中字标记。DTO Tags、/Tags 列表、Filters、Tag ParentId 共用。"""
    out: List[str] = []
    raw = list(getattr(work, "intake_tags", None) or []) \
        + list(getattr(work, "personal_tags", None) or [])
    if av_meta is not None:
        raw += list(getattr(av_meta, "av_tags", None) or [])
        if getattr(av_meta, "has_zh_sub", False):
            raw.append("中文字幕")
    for c in raw:
        c = str(c or "").strip()
        if c and c not in out:
            out.append(c)
    return out


def _space_buckets(state, category, review) -> List[str]:
    """作品所属空间桶（与 _mode_filter_stmt 同口径，v3.5.25 / P0-6）：
    返回该作品在哪些生效模式下可见，供命名实体按空间计数；pending 一律不计入任何正式空间。"""
    if review == "pending":
        return []
    is_av = state == "av" or category == "AV"
    if is_av:
        return ["av_only"]
    is_mid = state == "midnight" or category == "午夜剧场"
    buckets = ["normal"]
    if is_mid:
        buckets.append("midnight_only")
    else:
        buckets.append("living_room")
    return buckets


def _build_person_index(session) -> Dict[str, Dict[str, Any]]:
    """只取 work_id + people/av_people 两字段建索引（v3.5.16）。

    旧版 select(Work) 全列全表扫描冷构建约 7 秒；收藏页并发头像请求
    各自重复扫描（无锁）把线程池打满，Vidora 端表现为
    Swift.CancellationError。轻查询冷构建约 1.4 秒。"""
    idx: Dict[str, Dict[str, Any]] = {}
    rows = session.execute(
        select(Work.work_id, Work.meta_json["people"], Work.meta_json["av_people"])
        .where(Work.merged_into_work_id.is_(None))
    ).all()
    for wid, people, av_people in rows:
        for _is_av_p, p in ([(False, x) for x in (people or [])]
                            + [(True, x) for x in (av_people or [])]):
            if not isinstance(p, dict) or not (p.get("Name") or p.get("name")):
                continue
            name = str(p.get("Name") or p.get("name")).strip()
            if not name:
                continue
            pid = _det_id("person", name)
            ent = idx.setdefault(pid, {
                "name": name, "role": "", "type": str(p.get("Type") or p.get("type") or ("Director" if str(p.get("role") or "") == "导演" else "Actor")),
                "profile_path": "", "tmdb_id": "", "source_person_id": "",
                "work_ids": set(), "roles": [], "is_av": False,
            })
            if _is_av_p:
                ent["is_av"] = True
            ent["work_ids"].add(wid)
            role = str(p.get("Role") or p.get("role") or "").strip()
            if role and role not in ent["roles"] and len(ent["roles"]) < 6:
                ent["roles"].append(role)
            if not ent["role"] and role:
                ent["role"] = role
            if p.get("ProfilePath") and not ent["profile_path"]:
                ent["profile_path"] = str(p["ProfilePath"])
            if p.get("TmdbPersonId") and not ent["tmdb_id"]:
                ent["tmdb_id"] = str(p["TmdbPersonId"])
            if p.get("SourcePersonId") and not ent["source_person_id"]:
                ent["source_person_id"] = str(p["SourcePersonId"])
    # av_work_meta 女优/创作者兜底（v3.5.17）：个别作品 actresses 不在
    # av_people 里（实测 2 部）或只有 creator_group（5 部），不补则
    # 人物详情计数与作品列表对不上、点进去查无此人。
    try:
        from ..models.schema import AvWorkMeta
        av_rows = session.execute(
            select(AvWorkMeta.work_id, AvWorkMeta.actresses,
                   AvWorkMeta.creator_group)
            .join(Work, Work.work_id == AvWorkMeta.work_id)
            .where(Work.merged_into_work_id.is_(None))
        ).all()
    except Exception:
        av_rows = []
    for wid, actresses, creator in av_rows:
        cands = [(str(a or "").strip(), "女优") for a in (actresses or [])]
        if str(creator or "").strip():
            cands.append((str(creator).strip(), "主播/创作者"))
        for name, role in cands:
            if not name:
                continue
            pid = _det_id("person", name)
            ent = idx.setdefault(pid, {
                "name": name, "role": role, "type": "Actor",
                "profile_path": "", "tmdb_id": "", "source_person_id": "",
                "work_ids": set(), "roles": [role], "is_av": True,
            })
            ent["work_ids"].add(wid)
            ent["is_av"] = True
    return idx


def _refresh_person_index_bg() -> None:
    try:
        with Session() as _s:
            idx = _build_person_index(_s)
        with _PERSON_INDEX_LOCK:
            _PERSON_INDEX["map"] = idx
            _PERSON_INDEX["at"] = time.time()
    except Exception:
        pass
    finally:
        with _PERSON_INDEX_LOCK:
            _PERSON_INDEX["refreshing"] = False


def _person_index(session) -> Dict[str, Dict[str, Any]]:
    """人物索引 SWR（v3.5.16）：有旧索引时过期只后台单飞刷新、立即返回
    旧值，用户请求永不等待全表扫描；冷启动单飞同步构建，并发请求等
    同一次构建，不再各自重复扫描。"""
    now = time.time()
    cached = _PERSON_INDEX["map"]
    if cached:
        if now - float(_PERSON_INDEX["at"]) >= _PERSON_INDEX_TTL:
            with _PERSON_INDEX_LOCK:
                if not _PERSON_INDEX["refreshing"]:
                    _PERSON_INDEX["refreshing"] = True
                    threading.Thread(target=_refresh_person_index_bg,
                                     daemon=True).start()
        return cached
    with _PERSON_INDEX_LOCK:
        if _PERSON_INDEX["map"]:
            return _PERSON_INDEX["map"]
        idx = _build_person_index(session)
        _PERSON_INDEX["map"] = idx
        _PERSON_INDEX["at"] = time.time()
        return idx


def _tmdb_person_detail(session, tmdb_id: str) -> Dict[str, Any]:
    if not tmdb_id:
        return {}
    if tmdb_id in _TMDB_PERSON_CACHE:
        return _TMDB_PERSON_CACHE[tmdb_id]
    detail: Dict[str, Any] = {}
    try:
        from ..services.tmdb_enricher import get_tmdb_api_key
        api_key = get_tmdb_api_key(session)
        if api_key:
            with httpx.Client(timeout=6.0, trust_env=False) as cli:
                r = cli.get(f"https://api.themoviedb.org/3/person/{tmdb_id}",
                            params={"api_key": api_key, "language": "zh-CN"})
            if r.status_code == 200:
                d = r.json()
                if isinstance(d, dict):
                    detail = d
    except Exception:
        detail = {}
    _TMDB_PERSON_CACHE[tmdb_id] = detail
    return detail


def _has_cjk(text: Any) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in str(text or ""))


def _person_image_tag(pid: str) -> str:
    """人物头像 tag（v3.5.25 照片指纹）：真人照落盘后 tag 带文件
    大小+修改时间指纹，照片回填/更换后播放器按新 tag 重拉，
    不再吃首字兜底或旧照片缓存（v3.5.20 只有 0/1 两档）。"""
    try:
        fp = config.POSTER_DIR / "persons" / f"{pid}.jpg"
        if fp.is_file() and fp.stat().st_size > 1000:
            st = fp.stat()
            digest = hashlib.md5(
                f"{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()[:4]
            return pid[:8] + digest
    except Exception:
        pass
    return pid[:11] + "0"


def _fetch_person_photo_bg(pid: str, profile_path: str) -> None:
    """TMDB 人物照片后台落盘（v3.5.25）：人物详情拿到 profile_path
    后异步下载到 persons/{pid}.jpg，tag 指纹随即翻转，播放器下次
    自动换真图。此前只在头像请求时同步拉、详情回填不落盘。"""
    if not profile_path:
        return
    def _run():
        try:
            pdir = config.POSTER_DIR / "persons"
            pdir.mkdir(parents=True, exist_ok=True)
            fp = pdir / f"{pid}.jpg"
            if fp.is_file() and fp.stat().st_size > 1000:
                return
            with httpx.Client(timeout=6.0, trust_env=False,
                              follow_redirects=True) as cli:
                r = cli.get(f"https://image.tmdb.org/t/p/h632{profile_path}")
            if r.status_code == 200 and len(r.content) > 1000:
                fp.write_bytes(r.content)
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


def _person_dto(session, person_id: str, server_id: str) -> Optional[Dict[str, Any]]:
    ent = _person_index(session).get(person_id.lower())
    if not ent:
        # 收藏人物可能已不在任何作品演职表里，仍返回基本信息不 404
        for p in _fav_persons(session):
            if str(p.get("person_id") or "").lower() == person_id.lower():
                ent = {"name": str(p.get("name") or "演职人员"), "role": str(p.get("role") or ""),
                       "type": "Actor", "profile_path": "", "tmdb_id": "",
                       "source_person_id": "", "work_ids": set(), "roles": []}
                break
    if not ent:
        return None
    pid = _det_id("person", ent["name"])
    detail = _tmdb_person_detail(session, ent.get("tmdb_id") or "")
    if detail.get("profile_path") and not ent.get("profile_path"):
        ent["profile_path"] = str(detail["profile_path"])
    if ent.get("profile_path"):
        # v3.5.25：TMDB 回填落盘（后台下载，tag 指纹翻转后换真图）
        _fetch_person_photo_bg(pid, str(ent["profile_path"]))
    # 计数按当前空间过滤（v3.5.12）：索引是全库的，详情只报本空间作品数
    _wids = list(ent.get("work_ids") or set())
    if _wids:
        _rows = session.scalars(select(Work).where(Work.work_id.in_(_wids))).all()
        _dead = _active_tombstone_work_ids(session)
        cnt = sum(1 for _w in _rows
                  if _w.work_id not in _dead and _mode_allows_work(_w, session))
    else:
        cnt = 0
    type_cn = {"Actor": "演员", "Director": "导演", "Writer": "编剧",
               "Producer": "制片人", "Conductor": "指挥"}.get(ent.get("type") or "", "演职人员")
    parts = []
    if cnt:
        parts.append(f"在本库参与 {cnt} 部作品（{type_cn}）")
    roles = [r for r in (ent.get("roles") or []) if r not in ("Director", "Writer", "Producer")]
    if roles:
        parts.append("饰演：" + "、".join(roles[:4]))
    bio = str(detail.get("biography") or "").strip()
    if bio and _has_cjk(bio):
        parts.append(bio)
    fav = any(str(p.get("person_id") or "").lower() == pid
              for p in _fav_persons(session))
    if cnt == 0 and not fav:
        # v3.5.25：纯其他空间人物详情不跨空间下发（女优不进常规等）
        return None
    dto: Dict[str, Any] = {
        "Name": ent["name"],
        "ServerId": server_id,
        "Id": pid,
        "Etag": pid[:12],
        "Type": "Person",
        "Role": ent.get("role") or type_cn,
        "Overview": "\n\n".join(parts),
        "PrimaryImageAspectRatio": 0.6666667,
        "ImageTags": {"Primary": _person_image_tag(pid)},
        "BackdropImageTags": [],
        "ChildCount": cnt,
        "RecursiveItemCount": cnt,
        "ProviderIds": ({"Tmdb": str(ent["tmdb_id"])} if ent.get("tmdb_id") else {}),
        "UserData": {"PlaybackPositionTicks": 0, "PlayCount": 0,
                     "IsFavorite": fav, "Played": False, "Key": pid},
    }
    bday = str(detail.get("birthday") or "").strip()
    if bday:
        dto["PremiereDate"] = f"{bday}T00:00:00.0000000Z"
        if bday[:4].isdigit():
            dto["ProductionYear"] = int(bday[:4])
    place = str(detail.get("place_of_birth") or "").strip()
    if place:
        dto["ProductionLocations"] = [place]
    return dto



# ---------------- 人物全集普通未入库合成条目（v3.5.31/3.5.34） ----------------
# 哥哥定：播放器点演员也显全集。账本内 owned/intent 走原查询；
# 账本外 outside 复用 Web 人物全集口径（常规/午夜 TMDB
# combined_credits、AV 走 AVDB/JavDB）生成合成条目下发，
# 只显示不入账、不计总数；点收藏才登记意向（AV 自动订阅）。
# 合成 ID 确定性（空间+媒体类型+TMDB/番号），注册表落盘，
# 详情/海报/收藏按空间复核，跨空间一律 404。
_OUTSIDE_PERSON_CACHE: Dict[str, Any] = {}
_OUTSIDE_LOCK = threading.Lock()
_OUTSIDE_TTL = 3600


def _outside_space(session) -> Tuple[str, str]:
    mm = _effective_midnight_mode(session)
    return {"living_room": ("regular", "exclude"),
            "midnight_only": ("midnight", "only"),
            "av_only": ("av", "av"),
            "normal": ("all", "all")}.get(mm, ("regular", "exclude"))


def _outside_item_id(space: str, item: Dict[str, Any]) -> str:
    if space == "av":
        key = str(item.get("number") or item.get("tmdb_id") or "").strip().upper()
        return _det_id("outside-av", key)
    return _det_id("outside", f"{space}:{item.get('media_type')}:{item.get('tmdb_id')}")


def _outside_registry_path():
    return config.POSTER_DIR / "outside_person_items.json"


def _outside_registry() -> Dict[str, Any]:
    try:
        fp = _outside_registry_path()
        if fp.is_file():
            import json as _json
            data = _json.loads(fp.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _outside_register(entries: Dict[str, Any]) -> None:
    if not entries:
        return
    with _OUTSIDE_LOCK:
        reg = _outside_registry()
        reg.update(entries)
        if len(reg) > 8000:  # 上限防无限增长，保留最近写入
            reg = dict(list(reg.items())[-8000:])
        try:
            fp = _outside_registry_path()
            fp.parent.mkdir(parents=True, exist_ok=True)
            import json as _json
            fp.write_text(_json.dumps(reg, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass


def _outside_lookup(item_id: str) -> Optional[Dict[str, Any]]:
    ent = _outside_registry().get(str(item_id or "").strip().lower())
    return ent if isinstance(ent, dict) else None


def _outside_person_items(session, person_id: str) -> List[Dict[str, Any]]:
    """某人物在本空间的普通未入库全集（缓存 1 小时，失败回空不阻塞账本列表）。"""
    space, amode = _outside_space(session)
    cache_key = f"{space}:{person_id.lower()}"
    now = time.time()
    hit = _OUTSIDE_PERSON_CACHE.get(cache_key)
    if hit and now - float(hit[0]) < _OUTSIDE_TTL:
        return list(hit[1])
    ent = _person_index(session).get(person_id.lower())
    if not ent or not ent.get("name"):
        return []
    name = str(ent["name"])
    try:
        from ..api.v1.persons_routes import person_all_works
        data = person_all_works(name=name, adult_mode=amode)
    except Exception:
        if space != "av":
            return []
        try:
            from ..adapters.av_metadata.provider import get_av_person_all_works
            data = get_av_person_all_works(session, name)
        except Exception:
            return []
    _mid_fav = space == "midnight" and any(
        str(fp.get("name") or "").strip().lower() == name.lower()
        and person_fav_scope(fp) == "midnight"
        for fp in get_favorite_persons(session))
    out: List[Dict[str, Any]] = []
    reg: Dict[str, Any] = {}
    for it in (data.get("items") or []):
        if not isinstance(it, dict) or it.get("state") != "outside":
            continue
        if space == "av" and not str(it.get("number") or "").strip():
            continue
        if space != "av" and not str(it.get("tmdb_id") or "").strip():
            continue
        if space == "midnight" and not it.get("adult") and not _mid_fav:
            # 午夜收藏人物全集照显（Web 同口径）；非收藏人物只收
            # 成人未入库，常规作品不漏进午夜。
            continue
        if space == "regular" and it.get("adult"):
            continue
        oid = _outside_item_id(space, it)
        rec = dict(it)
        rec.update({"_outside_id": oid, "_space": space,
                    "_person_name": name, "_person_id": person_id.lower()})
        out.append(rec)
        reg[oid] = rec
    _outside_register(reg)
    # v3.5.50：仅当上游健康（tmdb_ok/avdb_ok）或确有库外条目时才写入 1h 长缓存；
    # 避免 AVDB 503 / 超时等瞬时故障把空列表缓存整整 1 小时。
    _upstream_ok = bool(data.get("avdb_ok") if space == "av" else data.get("tmdb_ok"))
    if _upstream_ok and out:
        _OUTSIDE_PERSON_CACHE[cache_key] = (now, out)
    elif _upstream_ok and not data.get("warning"):
        _OUTSIDE_PERSON_CACHE[cache_key] = (now, out)
    elif out:
        # 供源池兜底有数据时短缓存 120s，便于 AVDB 恢复后尽快切回全网全集
        _OUTSIDE_PERSON_CACHE[cache_key] = (now - max(0, _OUTSIDE_TTL - 120), out)
    return list(out)


def _outside_dto(item: Dict[str, Any], server_id: str) -> Dict[str, Any]:
    oid = str(item.get("_outside_id") or "")
    space = str(item.get("_space") or "")
    is_movie = space == "av" or item.get("media_type") == "movie"
    year = item.get("year")
    rel = str(item.get("release_date") or "")[:10]
    premiere = (f"{rel}T00:00:00.0000000Z" if len(rel) == 10
                else (f"{year}-01-01T00:00:00.0000000Z" if year else None))
    roles = [str(r) for r in (item.get("roles") or []) if str(r).strip()]
    dto: Dict[str, Any] = {
        "Name": str(item.get("title") or "未命名"),
        "OriginalTitle": str(item.get("raw_title") or item.get("title") or ""),
        "ServerId": server_id,
        "Id": oid,
        "Etag": oid[:12],
        "Type": "Movie" if is_movie else "Series",
        "LocationType": "Virtual",
        "MediaType": "Video" if is_movie else None,
        "IsFolder": not is_movie,
        "CanDownload": False,
        "PrimaryImageAspectRatio": 0.6666667,
        "ProductionYear": year,
        "PremiereDate": premiere,
        "Overview": str(item.get("overview") or ""),
        "Taglines": ["普通未入库 · 尚未入库，点收藏登记想看"],
        "CommunityRating": item.get("rating"),
        "Genres": ["未入库"],
        "GenreItems": _genre_items(["未入库"]),
        "Studios": ([{"Name": str(item["studio"]),
                      "Id": _det_id("studio", str(item["studio"]))}]
                    if item.get("studio") else []),
        "People": [{"Name": str(item.get("_person_name") or ""),
                    "Id": str(item.get("_person_id") or ""),
                    "Type": "Actor",
                    "Role": roles[0] if roles else "演员"}],
        "ProviderIds": ({} if space == "av" else
                        {"Tmdb": str(item.get("tmdb_id") or "")}),
        "ImageTags": {"Primary": oid[:12]},
        "BackdropImageTags": [],
        "Tags": ["普通未入库"] + ([str(item["number"])] if item.get("number") else []),
        "ChildCount": 0 if not is_movie else None,
        "RecursiveItemCount": 0 if not is_movie else None,
        "MediaSources": [] if is_movie else None,
        "UserData": {"PlaybackPositionTicks": 0, "PlayCount": 0,
                     "IsFavorite": False, "Played": False,
                     "PlayedPercentage": 0.0, "Key": oid},
    }
    return {k: v for k, v in dto.items() if v is not None}


def _outside_detail_dto(session, item_id: str, server_id: str):
    """合成条目详情：空间必须与当前生效空间一致，否则 None（404）。"""
    ent = _outside_lookup(item_id)
    if not ent:
        return None
    space, _amode = _outside_space(session)
    if str(ent.get("_space") or "") != space:
        return None
    return _outside_dto(ent, server_id)


def _outside_poster_bytes(session, item_id: str, authed: bool):
    """合成条目海报：空间复核 + 落盘缓存；无图返回 None 走首字兜底。"""
    ent = _outside_lookup(item_id)
    if not ent:
        return None
    space, _amode = _outside_space(session)
    if str(ent.get("_space") or "") != space:
        raise HTTPException(status_code=404, detail="image not found")
    if not authed and space != "regular":
        raise HTTPException(status_code=404, detail="image not found")
    try:
        odir = config.POSTER_DIR / "outside"
        odir.mkdir(parents=True, exist_ok=True)
        fp = odir / f"{str(item_id).lower()}.jpg"
        if fp.is_file() and fp.stat().st_size > 1000:
            return fp.read_bytes()
        content = None
        if space == "av":
            poster_url = str(ent.get("poster_url") or "")
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(poster_url).query)
            cover = (qs.get("url") or [""])[0]
            if cover:
                from ..adapters.av_metadata.provider import (
                    fetch_avdb_cover_proxy_bytes)
                got = fetch_avdb_cover_proxy_bytes(
                    session, cover, number=str(ent.get("number") or ""))
                content = got[0] if got else None
            if not content and ent.get("provider_source_id") and ent.get("provider_item_id"):
                from ..adapters.av_metadata.provider import (
                    fetch_av_provider_item_image_bytes)
                got_p = fetch_av_provider_item_image_bytes(
                    session,
                    str(ent.get("provider_source_id")),
                    str(ent.get("provider_item_id")),
                )
                content = got_p[0] if got_p else None
        else:
            poster = str(ent.get("poster_path") or "")
            if poster:
                with httpx.Client(timeout=8.0, trust_env=False,
                                  follow_redirects=True) as cli:
                    r = cli.get(f"https://image.tmdb.org/t/p/w500{poster}")
                if r.status_code == 200 and len(r.content) > 1000:
                    content = r.content
        if content and len(content) > 1000:
            fp.write_bytes(content)
            return content
    except HTTPException:
        raise
    except Exception:
        pass
    return None


_NAMED_ENTITY_CACHE: Dict[str, Any] = {"at": 0.0, "map": {}}
_NAMED_ENTITY_LOCK = threading.Lock()


def _named_entity_map(session) -> Dict[str, Dict[str, Any]]:
    """Genre/Studio/Tag/Year 命名实体映射缓存（v3.5.25 重做）。

    此前计数全库全局（含墓碑、跨空间）：剧情详情常规显示 2558
    vs 成员 1730，AV 未分类含墓碑虚高。现排除墓碑、按生效空间
    分桶计数（与 _mode_filter_stmt 同口径），详情/列表/Filters/
    ParentId 成员四处同源。只取轻字段并缓存 900 秒。"""
    now = time.time()
    if _NAMED_ENTITY_CACHE["map"] and now - float(_NAMED_ENTITY_CACHE["at"]) < 900:
        return _NAMED_ENTITY_CACHE["map"]
    with _NAMED_ENTITY_LOCK:
        if _NAMED_ENTITY_CACHE["map"] and time.time() - float(_NAMED_ENTITY_CACHE["at"]) < 900:
            return _NAMED_ENTITY_CACHE["map"]
        from types import SimpleNamespace as _NS
        dead = _active_tombstone_work_ids(session)
        rows = session.execute(
            select(Work.work_id, Work.genres, Work.meta_json["studios"],
                   Work.classification_state, Work.primary_category,
                   Work.review_status, Work.year, Work.intake_tags,
                   Work.personal_tags)
            .where(Work.merged_into_work_id.is_(None))
        ).all()
        _works = [_NS(work_id=r[0], genres=r[1], meta_json={"studios": r[2]},
                      classification_state=r[3], primary_category=r[4],
                      review_status=r[5], year=r[6], intake_tags=r[7],
                      personal_tags=r[8])
                  for r in rows if r[0] not in dead]
        _amap = _av_meta_map(session, _works)
        out: Dict[str, Dict[str, Any]] = {}

        def _add(prefix, name, typ, buckets):
            name = str(name or "").strip()
            if not name:
                return
            ent = out.setdefault(_det_id(prefix, name), {
                "Name": name, "Type": typ, "cnt": 0, "counts": {}})
            ent["cnt"] += 1
            for b in buckets:
                ent["counts"][b] = ent["counts"].get(b, 0) + 1

        for _w in _works:
            buckets = _space_buckets(_w.classification_state,
                                     _w.primary_category, _w.review_status)
            am = _amap.get(_w.work_id)
            for g in _genre_names_of_work(_w, am):
                _add("genre", g, "Genre", buckets)
            for st in _studio_names_of_work(_w, am):
                _add("studio", st, "Studio", buckets)
            for t in _tag_names_of_work(_w, am):
                _add("tag", t, "Tag", buckets)
            if _w.year:
                _add("year", str(_w.year), "Year", buckets)
        _NAMED_ENTITY_CACHE["map"] = out
        _NAMED_ENTITY_CACHE["at"] = time.time()
        return out


def _named_count(session, ent) -> int:
    """命名实体在当前生效空间的成员数（v3.5.25）。"""
    if not ent:
        return 0
    return int((ent.get("counts") or {}).get(
        _effective_midnight_mode(session), 0))


def _named_entity_dto(session, item_id: str, server_id: str) -> Optional[Dict[str, Any]]:
    """类型/出品方/标签/年份点进去的详情（v3.5.25 计数按空间、
    不含墓碑；本空间无成员恒 404 不跨空间下发）。"""
    ent = _named_entity_map(session).get(str(item_id).lower())
    if not ent:
        return None
    cnt = _named_count(session, ent)
    if cnt <= 0:
        return None
    return {"Name": ent["Name"], "ServerId": server_id, "Id": item_id,
            "Type": ent["Type"], "ChildCount": cnt,
            "RecursiveItemCount": cnt,
            "ImageTags": {"Primary": str(item_id)[:12]},
            "PrimaryImageAspectRatio": 0.6666667,
            "UserData": {"IsFavorite": False, "Played": False, "Key": item_id}}


def _monogram_bytes(name: str, wide: bool = False) -> bytes:
    """无真人照时的姓名首字头像 / 无海报作品的标题兜底图（不裂图、不 404）。"""
    import io as _io
    from PIL import Image, ImageDraw
    from ..services.cover_generator import _load_font
    W, H = (960, 540) if wide else (600, 900)
    palette = [(38, 52, 96), (92, 42, 72), (24, 84, 88), (110, 72, 28),
               (54, 44, 110), (128, 48, 48), (30, 96, 64), (70, 60, 44)]
    seed = int(hashlib.md5((name or "vl").encode("utf-8")).hexdigest()[:6], 16)
    top = palette[seed % len(palette)]
    img = Image.new("RGB", (W, H), top)
    draw = ImageDraw.Draw(img, "RGBA")
    for y in range(H):
        a = int(120 * y / max(H - 1, 1))
        draw.line([(0, y), (W, y)], fill=(8, 10, 18, a))
    label = (name or "?").strip()
    if wide:
        font = _load_font(64, weight=700)
        # 标题居中折行（最多 3 行）
        lines, cur = [], ""
        for ch in label:
            if draw.textlength(cur + ch, font=font) > W - 120 and cur:
                lines.append(cur); cur = ch
            else:
                cur += ch
        if cur:
            lines.append(cur)
        lines = lines[:3]
        y = H // 2 - len(lines) * 42
        for ln in lines:
            tw = draw.textlength(ln, font=font)
            draw.text(((W - tw) / 2, y), ln, font=font, fill=(245, 247, 250, 255))
            y += 84
    else:
        glyph = label[:1].upper() if label else "?"
        if not _has_cjk(glyph) and len(label) > 1:
            glyph = "".join(w[:1] for w in label.split()[:2]).upper() or glyph
        font = _load_font(300 if len(glyph) == 1 else 220, weight=700)
        bbox = draw.textbbox((0, 0), glyph, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.ellipse((W // 2 - 210, H // 2 - 260, W // 2 + 210, H // 2 + 160),
                     outline=(255, 255, 255, 70), width=3)
        draw.text(((W - tw) / 2 - bbox[0], H // 2 - 50 - th / 2 - bbox[1]),
                  glyph, font=font, fill=(245, 247, 250, 255))
        f_name = _load_font(40, weight=600)
        tw2 = draw.textlength(label, font=f_name)
        if tw2 <= W - 80:
            draw.text(((W - tw2) / 2, H - 150), label, font=f_name,
                      fill=(226, 232, 240, 220))
    buf = _io.BytesIO()
    img.save(buf, format="JPEG", quality=90, optimize=True)
    return buf.getvalue()


# AV 女优照片（v3.5.20）：av_people 入账只有 name/role、源 AV Emby
# 人物 ImageTags 为空、TMDB 查无此人，旧链路只能出首字兜底图，
# 播放器详情/收藏页演职员头像没有照片。Web 侧 av-avatar 走 AVDB
# Gfriends 代理，但 AVDB 登录当前 503 走不通。改直连 Gfriends 官方
# 仓库索引（jsdelivr CDN，raw.githubusercontent 在 NAS 上 TLS 超时），
# 简体译名再试日文汉字/繁体变体；索引落盘缓存 7 天，未命中标记
# 负缓存（真未收录 7 天、网络失败 6 小时）防每次请求都打外网。
_GF_JP = dict(zip(
    "纱荣响织优莲实姬泽枫铃宫绪樱爱华岛桥滨冈惠绘绫绿红叶梦纪纯结维绮绚绯绒绢绣续绳绵绸综缎缘缚缝缠缤缩缪龙凤乐时东国",
    "紗栄響織優蓮実姫沢楓鈴宮緒桜愛華島橋浜岡恵絵綾緑紅葉夢紀純結維綺絢緋絨絹繍続縄綿紬総緞縁縛縫纏繽縮繆龍鳳楽時東国"))
_GF_TR = dict(zip(
    "纱荣响织优莲实姬泽枫铃宫绪樱爱华岛桥滨冈惠绘绫绿红叶梦纪纯结维绮绚",
    "紗榮響織優蓮實姬澤楓鈴宮緒櫻愛華島橋濱岡惠繪綾綠紅葉夢紀純結維綺絢"))
_GF_INDEX: Dict[str, Any] = {"at": 0.0, "map": {}}
_GF_LOCK = threading.Lock()


def _gf_name_variants(name: str) -> List[str]:
    out: List[str] = []
    for cand in (name,
                 "".join(_GF_JP.get(ch, ch) for ch in name),
                 "".join(_GF_TR.get(ch, ch) for ch in name),
                 name.replace(" ", "").replace("　", "")):
        cand = cand.strip()
        if cand and cand not in out:
            out.append(cand)
    return out


def _gf_parse_index(raw: bytes) -> Dict[str, list]:
    try:
        import json as _json
        content = (_json.loads(raw) or {}).get("Content") or {}
    except Exception:
        return {}
    idx: Dict[str, list] = {}
    for folder, files in content.items():
        if not isinstance(files, dict):
            continue
        for fn, real in files.items():
            nm = fn[:-4] if str(fn).endswith(".jpg") else str(fn)
            real_s = str(real or fn)
            t = 0
            if "?t=" in real_s:
                try:
                    t = int(real_s.rsplit("?t=", 1)[1])
                except Exception:
                    t = 0
            idx.setdefault(nm, []).append((str(folder), real_s.split("?")[0], t))
    return idx


def _gf_download_index() -> bytes:
    for url in (
        "https://cdn.jsdelivr.net/gh/gfriends/gfriends@master/Filetree.json",
        "https://raw.githubusercontent.com/gfriends/gfriends/master/Filetree.json",
    ):
        try:
            with httpx.Client(timeout=10.0, trust_env=False,
                              follow_redirects=True) as cli:
                r = cli.get(url)
            if r.status_code == 200 and len(r.content) > 100000:
                return r.content
        except Exception:
            continue
    return b""


def _gf_refresh_bg(cache_fp) -> None:
    try:
        raw = _gf_download_index()
        if raw:
            idx = _gf_parse_index(raw)
            if idx:
                try:
                    cache_fp.parent.mkdir(parents=True, exist_ok=True)
                    cache_fp.write_bytes(raw)
                except Exception:
                    pass
                with _GF_LOCK:
                    _GF_INDEX["map"] = idx
                    _GF_INDEX["at"] = time.time()
    finally:
        with _GF_LOCK:
            _GF_INDEX["refreshing"] = False


def _gfriends_index() -> Dict[str, list]:
    """Gfriends Filetree 索引：{姓名: [(folder, real_file, t), ...]}。

    内存 + 落盘双缓存 7 天（v3.5.22 SWR）：有落盘缓存立即用、过期
    后台刷新，用户头像请求永不等 6.5MB 索引下载；无缓存才同步下。"""
    now = time.time()
    if _GF_INDEX["map"] and now - float(_GF_INDEX["at"]) < 7 * 86400:
        return _GF_INDEX["map"]
    cache_fp = config.POSTER_DIR / "av" / "gfriends_filetree.json"
    raw = b""
    stale = True
    try:
        if cache_fp.is_file():
            raw = cache_fp.read_bytes()
            stale = now - cache_fp.stat().st_mtime >= 7 * 86400
    except Exception:
        raw = b""
    if raw:
        idx = _gf_parse_index(raw)
        if idx:
            with _GF_LOCK:
                _GF_INDEX["map"] = idx
                _GF_INDEX["at"] = now if not stale else now - 7 * 86400 + 3600
                need_bg = stale and not _GF_INDEX.get("refreshing")
                if need_bg:
                    _GF_INDEX["refreshing"] = True
            if need_bg:
                threading.Thread(target=_gf_refresh_bg, args=(cache_fp,),
                                 daemon=True).start()
            return idx
    with _GF_LOCK:
        if _GF_INDEX["map"]:
            return _GF_INDEX["map"]
        raw = _gf_download_index()
        if not raw:
            return {}
        idx = _gf_parse_index(raw)
        if idx:
            try:
                cache_fp.parent.mkdir(parents=True, exist_ok=True)
                cache_fp.write_bytes(raw)
            except Exception:
                pass
            _GF_INDEX["map"] = idx
            _GF_INDEX["at"] = time.time()
        return idx


def _gfriends_avatar_bytes(name: str):
    """按姓名（含简体变体）在 Gfriends 索引找照片并下载。

    返回 (bytes|None, 状态)：hit / miss（索引里真没有）/ err（网络）。"""
    idx = _gfriends_index()
    if not idx:
        return None, "err"
    cands: list = []
    for variant in _gf_name_variants(name):
        cands.extend(idx.get(variant) or [])
    if not cands:
        return None, "miss"
    # 非 AI-Fix 优先、同档取最新上传
    cands.sort(key=lambda c: (c[1].startswith("AI-Fix-"), -c[2]))
    import urllib.parse as _up
    for folder, real, _t in cands[:3]:
        url = ("https://cdn.jsdelivr.net/gh/gfriends/gfriends@master/Content/"
               + _up.quote(folder) + "/" + _up.quote(real))
        try:
            with httpx.Client(timeout=15.0, trust_env=False,
                              follow_redirects=True) as cli:
                r = cli.get(url)
            if (r.status_code == 200 and len(r.content) > 1000
                    and r.content[:3] in (b"\xff\xd8\xff", b"\x89PN")):
                return r.content, "hit"
        except Exception:
            continue
    return None, "err"


def _person_avatar_bytes(session, person_id: str) -> Optional[bytes]:
    ent = _person_index(session).get(person_id.lower())
    if not ent:
        # 收藏人物可能不在任何作品演职表里（v3.5.20）：按收藏记录
        # 构造条目，AV 空间收藏仍能走 Gfriends 照片，不再空白兜底
        for fp_ in _fav_persons(session):
            if str(fp_.get("person_id") or "").lower() == person_id.lower():
                ent = {"name": str(fp_.get("name") or ""), "role": str(fp_.get("role") or ""),
                       "profile_path": "", "tmdb_id": "", "source_person_id": "",
                       "is_av": str(fp_.get("scope") or "") == "av"}
                break
    if not ent or not str(ent.get("name") or "").strip():
        return None
    pid = _det_id("person", ent["name"])
    pdir = config.POSTER_DIR / "persons"
    pdir.mkdir(parents=True, exist_ok=True)
    real_fp = pdir / f"{pid}.jpg"
    if real_fp.is_file() and real_fp.stat().st_size > 1000:
        return real_fp.read_bytes()
    is_av = bool(ent.get("is_av")) or str(ent.get("role") or "") in (
        "女优", "男优", "主播/创作者", "创作者")
    gen_fp = pdir / f"{pid}_gen.jpg"
    gen_fresh = (gen_fp.is_file() and gen_fp.stat().st_size > 1000
                 and time.time() - gen_fp.stat().st_mtime < 86400)
    # 负缓存（v3.5.16）：首字兜底图 24 小时内直接返回，不再每次头像请求
    # 都先同步重试远端抓图（TMDB 超时曾 12 秒/次，收藏页并发即被取消）；
    # AV 人物例外：Gfriends 未试过/标记过期时绕过负缓存试一次真图
    # （v3.5.20，否则存量首字图永远挡住照片回填）。
    gf_marker = pdir / f"{pid}_gf.txt"
    gf_due = False
    if is_av:
        try:
            if gf_marker.is_file():
                kind = gf_marker.read_text(encoding="utf-8").strip()
                ttl = 7 * 86400 if kind == "miss" else 6 * 3600
                gf_due = time.time() - gf_marker.stat().st_mtime >= ttl
            else:
                gf_due = True
        except Exception:
            gf_due = True
    if gen_fresh and not gf_due:
        return gen_fp.read_bytes()
    # 1. TMDB 真人照
    profile = str(ent.get("profile_path") or "")
    if profile:
        try:
            with httpx.Client(timeout=5.0, trust_env=False, follow_redirects=True) as cli:
                r = cli.get(f"https://image.tmdb.org/t/p/h632{profile}")
            if r.status_code == 200 and len(r.content) > 1000:
                real_fp.write_bytes(r.content)
                return r.content
        except Exception:
            pass
    # 2. 源 Emby 人物头像（同步存的 SourcePersonId）
    src_pid = str(ent.get("source_person_id") or "")
    if src_pid and config.EMBY_NEW_APIKEY:
        try:
            from ..connectors.emby import EmbyConnector
            conn = EmbyConnector()
            try:
                fetched = conn.fetch_image(src_pid, image_type="Primary", max_width=600)
            finally:
                conn.close()
            if fetched and len(fetched[0]) > 1000:
                real_fp.write_bytes(fetched[0])
                return fetched[0]
        except Exception:
            pass
    # 3. AV 女优照片（v3.5.20）：Web av-avatar 已落盘缓存优先，
    #    再 Gfriends 直连，最后 AVDB Gfriends 代理（登录恢复后兜底别名）
    if is_av and gf_due:
        try:
            web_fp = (config.POSTER_DIR / "av"
                      / f"person_{hashlib.md5(ent['name'].lower().encode('utf-8')).hexdigest()}.jpg")
            if web_fp.is_file() and web_fp.stat().st_size > 1000:
                data = web_fp.read_bytes()
                real_fp.write_bytes(data)
                return data
        except Exception:
            pass
        data, status = _gfriends_avatar_bytes(ent["name"])
        if data:
            real_fp.write_bytes(data)
            try:
                gf_marker.unlink(missing_ok=True)
            except Exception:
                pass
            return data
        if status == "miss":
            # AVDB 别名兜底放后台（v3.5.22）：AVDB 登录失效时同步尝试
            # 实测拖 35-67 秒，Vidora 会取消请求；后台拿到照片落盘后
            # tag 翻转，播放器下次自动换真图，本次先回首字图。
            def _avdb_bg(_name=ent["name"], _real=real_fp, _marker=gf_marker):
                try:
                    from ..adapters.av_metadata import search_av_actor_avatar_bytes
                    with Session() as _s:
                        got = search_av_actor_avatar_bytes(_s, _name)
                    if got and got[0] and len(got[0]) > 1000:
                        _real.write_bytes(got[0])
                        _marker.unlink(missing_ok=True)
                except Exception:
                    pass
            threading.Thread(target=_avdb_bg, daemon=True).start()
        try:
            gf_marker.write_text(status, encoding="utf-8")
        except Exception:
            pass
    # 4. 姓名首字头像兜底（单独缓存，真人照回填后自动换真图）
    if gen_fp.is_file() and gen_fp.stat().st_size > 1000:
        # 刷新负缓存时间，下次 24 小时后再重试远端
        try:
            gen_fp.touch()
        except Exception:
            pass
        return gen_fp.read_bytes()
    data = _monogram_bytes(ent["name"])
    gen_fp.write_bytes(data)
    return data


def _synthetic_episode(session, eid: uuid.UUID):
    """未播/缺集占位集的合成 ID 反查（此前取图与详情都 404 弹响应错误）。"""
    now = time.time()
    if not _SYNTH_EP_INDEX["map"] or now - float(_SYNTH_EP_INDEX["at"]) >= 600:
        idx: Dict[str, Any] = {}
        works = session.scalars(
            select(Work).where(Work.merged_into_work_id.is_(None))
        ).all()
        for w in works:
            for f in ((w.meta_json or {}).get("future_episodes") or []):
                if isinstance(f, dict) and f.get("season_number") is not None and f.get("episode_number"):
                    sn, n = int(f["season_number"]), int(f["episode_number"])
                    sid = uuid.uuid5(uuid.NAMESPACE_URL, f"vl-future:{w.work_id}:{sn}:{n}")
                    idx[sid.hex] = (w.work_id, sn, n, f, "future_placeholder")
                    sid2 = uuid.uuid5(uuid.NAMESPACE_URL, f"vl-missing:{w.work_id}:{sn}:{n}")
                    idx.setdefault(sid2.hex, (w.work_id, sn, n, f, "missing_placeholder"))
        # 季内缺号占位
        rows = session.execute(
            select(Episode.work_id, Episode.season_number, Episode.episode_number)
        ).all()
        by_season: Dict[Any, set] = {}
        for wid, sn, n in rows:
            by_season.setdefault((wid, sn), set()).add(n)
        for (wid, sn), nums in by_season.items():
            if nums and min(nums) == 1:
                for n in range(1, max(nums) + 1):
                    if n not in nums:
                        sid = uuid.uuid5(uuid.NAMESPACE_URL, f"vl-missing:{wid}:{sn}:{n}")
                        idx.setdefault(sid.hex, (wid, sn, n, {}, "missing_placeholder"))
        _SYNTH_EP_INDEX["at"] = now
        _SYNTH_EP_INDEX["map"] = idx
    hit = _SYNTH_EP_INDEX["map"].get(eid.hex)
    if not hit:
        return None, None
    wid, sn, n, fmeta, kind = hit
    w = session.get(Work, wid)
    if not w:
        return None, None
    ep = Episode(
        episode_id=eid, work_id=wid, season_number=sn, episode_number=n,
        title=str((fmeta or {}).get("name") or f"第 {n} 集"),
        overview=str((fmeta or {}).get("overview") or ""),
        meta_json={kind: True,
                   "premiere_date": _norm_premiere((fmeta or {}).get("air_date")),
                   "runtime_ticks": int((fmeta or {}).get("runtime_ticks") or 0),
                   "community_rating": (fmeta or {}).get("rating")},
        best_quality="", is_played=False, playback_position_ticks=0,
    )
    return w, ep



_HOST_RE = re.compile(r"^[A-Za-z0-9.\-\[\]:]+$")


def _request_base_url(request: Optional[Request]) -> str:
    """按播放器实际连接的 Host 动态拼服务器地址（局域网/Tailscale 都对，
    不再写死 127.0.0.1 让播放器把链接拼到自己身上）。"""
    if request is None:
        return "http://192.168.1.100:18097"
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if not host or not _HOST_RE.match(host):
        host = request.url.netloc or "192.168.1.100:18097"
    scheme = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip().lower()
    if scheme not in ("http", "https"):
        scheme = "http"
    return f"{scheme}://{host}"


def _absolutize(request: Optional[Request], url: str) -> str:
    url = str(url or "")
    if url.startswith("/") and request is not None:
        # v2.6.4 播放/转码/字幕地址补模式前缀，否则无前缀请求被 410 拦下。
        mode = request.scope.get("vl_emby_mode") if request.scope else None
        return _request_base_url(request) + prefix_emby_url(url, mode)
    return url


def _ip_network_kind(raw: str) -> str:
    """单个 IP 的网络归属：lan / tailscale / remote / ""（无法判定）。"""
    try:
        ip = ipaddress.ip_address(str(raw or "").strip().strip("[]"))
    except ValueError:
        return ""
    if ip in ipaddress.ip_network("100.64.0.0/10"):
        return "tailscale"
    if ip.is_loopback or ip.is_link_local:
        return "lan"
    # 显式局域网网段（不用 is_private：文档/保留网段会被它误判私网）。
    # 172.16/12 多为 Docker 桥网关（源 IP 被掩盖），单独返回 "" 走 Host 回退。
    if any(ip in ipaddress.ip_network(n) for n in ("10.0.0.0/8", "192.168.0.0/16", "fc00::/7")):
        return "lan"
    if ip in ipaddress.ip_network("172.16.0.0/12"):
        return ""
    return "remote"


# 设备局域网在场记录：DeviceId -> 最近一次以局域网来源 IP 出现的时刻。
# Tailscale 地址在家/外地都能用、来源 IP 同为 100.x 分不出位置（老板 2026-12-15 指出）；
# 同设备近期在局域网出现过，说明人多半在家，经 Tailscale 播放也走流式代理。
_DEVICE_LAN_SEEN: Dict[str, float] = {}
_DEVICE_LAN_WINDOW = 1800.0  # 30 分钟
_DEVICE_ID_RE = re.compile(r'DeviceId="([^"]+)"')


def _request_device_id(headers: Dict[str, str]) -> str:
    for key in ("authorization", "x-emby-authorization"):
        m = _DEVICE_ID_RE.search(str(headers.get(key) or ""))
        if m:
            return m.group(1)
    return str(headers.get("x-emby-device-id") or "").strip()


def note_device_presence(client_host: str, headers: Dict[str, str]) -> None:
    """记录设备局域网在场（中间件对每个请求调用，播放决策时也补记）。"""
    if _ip_network_kind(client_host) != "lan":
        return
    device_id = _request_device_id(headers)
    if device_id:
        _DEVICE_LAN_SEEN[device_id] = time.time()


def _device_recently_on_lan(request: Optional[Request]) -> bool:
    if request is None:
        return False
    device_id = _request_device_id(dict(request.headers))
    seen = _DEVICE_LAN_SEEN.get(device_id) if device_id else None
    return bool(seen and time.time() - seen <= _DEVICE_LAN_WINDOW)


def _stream_network_kind(request: Optional[Request] = None) -> str:
    """判定播放来源网络：lan / tailscale / remote，按客户端实际来源 IP 优先。

    局域网地址肯定在家用：来源是局域网 IP 即在家；来源公网 IP 即外地远程。
    Tailscale 来源（100.64/10）既可能在家也可能在外地，单看地址分不出，
    交给 _stream_transport_decision 按设备局域网在场记录再分。
    来源 IP 被 Docker 桥网关掩盖（172.16/12）或缺失时才回退看 Host。
    不采信 X-Forwarded-For，避免远程伪造局域网来源强制走代理吃家里上行。
    """
    if request is None:
        return "lan"
    client_host = request.client.host if getattr(request, "client", None) else ""
    kind = _ip_network_kind(client_host)
    if kind:
        return kind
    host = (request.headers.get("host") or "").split(",")[0].strip().lower()
    hostname = host.rsplit(":", 1)[0].strip("[]") if host else ""
    for mount, mount_kind in ((config.MOUNT_LAN_HOST, "lan"), (config.MOUNT_TAILSCALE_HOST, "tailscale")):
        mh = str(mount or "").strip().lower().rsplit(":", 1)[0].strip("[]")
        if hostname and mh and hostname == mh:
            return mount_kind
    return _ip_network_kind(hostname) or "lan"


def _stream_transport_decision(ps: Optional[Dict[str, Any]] = None,
                               request: Optional[Request] = None):
    """播放传输决策：返回 (是否流式代理, 来源网络, 生效模式)。

    smart（默认）：局域网来源走流式代理（聚合/隔离/选线/隐藏源），
    公网远程走 302 直连上游省家里上行。Tailscale 来源分不出在家/外地：
    smart_tailscale_mode=auto（默认）按同设备近期局域网在场判定——
    在家走代理、外地走 302；也可手动固定 proxy / redirect_302。
    """
    mode = str((ps or {}).get("stream_mode") or "")
    if mode not in ("proxy", "redirect_302", "smart"):
        mode = "smart" if os.environ.get("VL_PROXY_STREAMS", "true").strip().lower() not in ("0", "false", "no", "off") else "redirect_302"
    if request is not None and getattr(request, "client", None):
        note_device_presence(request.client.host, dict(request.headers))
    network = _stream_network_kind(request)
    if mode == "proxy":
        return True, network, mode
    if mode == "redirect_302":
        return False, network, mode
    if network == "lan":
        return True, network, mode
    if network == "tailscale":
        ts_mode = str((ps or {}).get("smart_tailscale_mode") or "auto")
        if ts_mode == "proxy":
            return True, "tailscale", mode
        if ts_mode == "redirect_302":
            return False, "tailscale", mode
        if _device_recently_on_lan(request):
            return True, "tailscale_home", mode
        return False, "tailscale_away", mode
    return False, network, mode


def _active_tombstone_work_ids(session) -> set:
    rows = session.scalars(
        select(Tombstone.work_id).where(
            Tombstone.active.is_(True), Tombstone.scope == "work", Tombstone.work_id.is_not(None)
        )
    ).all()
    return set(rows)


def _unplayed_counts_map(session, work_ids: List[uuid.UUID]) -> Dict[uuid.UUID, int]:
    if not work_ids:
        return {}
    if _users.is_admin():
        rows = session.execute(
            select(Episode.work_id, func.count(Episode.episode_id))
            .where(Episode.work_id.in_(work_ids), Episode.is_played.is_(False))
            .group_by(Episode.work_id)
        ).all()
        return {wid: int(cnt) for wid, cnt in rows}
    from ..models.schema import UserEpisodeState

    totals = dict(session.execute(
        select(Episode.work_id, func.count(Episode.episode_id))
        .where(Episode.work_id.in_(work_ids)).group_by(Episode.work_id)).all())
    played = dict(session.execute(
        select(Episode.work_id, func.count(Episode.episode_id))
        .join(UserEpisodeState, UserEpisodeState.episode_id == Episode.episode_id)
        .where(Episode.work_id.in_(work_ids),
               UserEpisodeState.user_id == _users.current_user_id(),
               UserEpisodeState.is_played.is_(True))
        .group_by(Episode.work_id)).all())
    return {wid: int(totals.get(wid, 0)) - int(played.get(wid, 0)) for wid in work_ids}


def _emby_id_for(user) -> str:
    if not user or user.get("role") == "super_admin":
        return EMBY_USER_ID
    return str(user.get("user_id") or "").replace("-", "")


def _user_dto(server_id: str, user=None) -> Dict[str, Any]:
    u = user or _users.current_user() or {
        "username": config.EMBY_USERNAME, "role": "super_admin", "has_password": bool(config.EMBY_PASSWORD)}
    return {
        "Name": u.get("username") or config.EMBY_USERNAME,
        "ServerId": server_id,
        "Id": _emby_id_for(u),
        "HasPassword": bool(u.get("has_password")),
        "HasConfiguredPassword": bool(u.get("has_password")),
        "HasConfiguredEasyPassword": False,
        "EnableAutoLogin": not bool(u.get("has_password")),
        "Configuration": {
            "PlayDefaultAudioTrack": True,
            "SubtitleLanguagePreference": "chi",
            "DisplayMissingEpisodes": True,
            "GroupedFolders": [],
            "SubtitleMode": "Default",
            "DisplayCollectionsView": True,
            "EnableLocalPassword": False,
            "OrderedViews": [],
            "LatestItemsExcludes": [],
            "MyMediaExcludes": [],
            "HidePlayedInLatest": False,
            "RememberAudioSelections": True,
            "RememberSubtitleSelections": True,
            "EnableNextEpisodeAutoPlay": True,
        },
        "Policy": {
            "IsAdministrator": (u.get("role") in ("super_admin", "admin")),
            "IsHidden": False,
            "IsDisabled": False,
            "EnableAllFolders": True,
            "EnableAllDevices": True,
            "EnableAllChannels": True,
            "EnableMediaPlayback": True,
            "EnableAudioPlaybackTranscoding": True,
            "EnableVideoPlaybackTranscoding": True,
            "EnablePlaybackRemuxing": True,
            "EnableContentDeletion": False,
            "EnableSyncTranscoding": False,
        },
    }


def _provider_ids(work: Work) -> Dict[str, str]:
    pids: Dict[str, str] = {}
    # v3.5.47 大海报待审核混入根因：Vidora 首页大海报候选硬筛
    # ProviderIds.Tmdb 非空。HasTmdbId 正路已排除 pending，但
    # v3.5.42 待审核主映射上首页后，Latest/首页行把 pending 条目
    # 喂进候选池，其中带 TMDB 的误配合集（《适合分手的季节》
    # 《大浦真奈美》）被选作大海报。AV 身份以番号/JavDB 为准，
    # 存量 AV 的 tmdb_id 全是合集误配（41 部），下发只会污染
    # 大海报与跨服聚合；待审核（任意空间）同理不下发 Tmdb，
    # 入口浏览/详情/播放不受影响，确认归类后常规/午夜恢复。
    if is_av_visible(work) or getattr(work, "review_status", "") == "pending":
        return pids  # IMDb/豆瓣/Tvdb 同为误配影视身份，一并下发不得
    if work.tmdb_id:
        pids["Tmdb"] = str(work.tmdb_id)
    if work.imdb_id:
        pids["Imdb"] = str(work.imdb_id)
    if work.douban_id:
        pids["Douban"] = str(work.douban_id)
    # v3.5.26 Tvdb 有源才补（meta/external 未来入账即下发，无源不编）
    meta = work.meta_json if isinstance(getattr(work, "meta_json", None), dict) else {}
    _tvdb = str(meta.get("tvdb_id") or meta.get("tvdb") or "").strip()
    if _tvdb:
        pids["Tvdb"] = _tvdb
    return pids


def _critic_rating(work) -> Optional[float]:
    """CriticRating 有源才下发（meta.critic_rating，0-100 口径；
    存量 14 部有值）。无效/0 不下发，不拿社区评分冒充。"""
    meta = work.meta_json if isinstance(getattr(work, "meta_json", None), dict) else {}
    for k in ("critic_rating", "rotten_tomatoes", "rt_rating"):
        v = meta.get(k)
        if v in (None, ""):
            continue
        try:
            fv = float(v)
        except Exception:
            continue
        if 0 < fv <= 10:
            fv = fv * 10
        if 0 < fv <= 100:
            return round(fv, 1)
    return None


_STUDIO_LEGAL_SUFFIX = re.compile(
    r"[,\s]+(inc|llc|ltd|co)\.?$", re.I)


def _normalize_studio_name(name: Any) -> str:
    """片商归一化（v3.5.26，谨慎）：只并写法变体——空白/全半角
    标点/尾随法律后缀（Inc./LLC/Ltd.），绝不合并异名
    （Universal Pictures 与 Universal Studios 仍两家）。"""
    s = str(name or "").strip()
    s = s.replace("　", " ").replace("．", ".").replace("，", ",")
    s = re.sub(r"\s+", " ", s).strip(" ,")
    prev = None
    while prev != s:
        prev = s
        s = _STUDIO_LEGAL_SUFFIX.sub("", s).strip(" ,")
    return s


def _chapters_of(meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Chapters 有数据才下发（meta.chapters 上游入账即生效，
    存量无源返回 []，不编章节）。"""
    out = []
    for i, ch in enumerate(meta.get("chapters") or []):
        if not isinstance(ch, dict):
            continue
        ticks = ch.get("StartPositionTicks", ch.get("start_position_ticks",
                        ch.get("ticks", ch.get("start_ticks"))))
        try:
            ticks = int(float(ticks or 0))
        except Exception:
            continue
        out.append({"StartPositionTicks": max(0, ticks),
                    "Name": str(ch.get("Name") or ch.get("name") or f"章节 {i + 1}"),
                    "ImageTag": str(ch.get("ImageTag") or ch.get("image_tag") or "")})
    out.sort(key=lambda c: c["StartPositionTicks"])
    return out


def _extra_image_source(work, kind: str) -> str:
    """Logo/Banner 图源：meta.logo_path/banner_path 或 AV
    av_image_tags.Logo/Banner（URL 或 TMDB 路径）；无源返回 ''。"""
    meta = work.meta_json if isinstance(getattr(work, "meta_json", None), dict) else {}
    k = kind.lower()
    src = str(meta.get(f"{k}_path") or meta.get(k) or "").strip()
    if src:
        return src
    tags = meta.get("av_image_tags") or {}
    if isinstance(tags, dict):
        return str(tags.get(kind) or tags.get(k) or "").strip()
    return ""


def _extra_image_tag(work, kind: str) -> str:
    src = _extra_image_source(work, kind)
    if not src:
        return ""
    return hashlib.md5(f"{kind}:{src}".encode()).hexdigest()[:12]


_EP_FILENAME_MARK = re.compile(
    r"(\.(mkv|mp4|avi|ts|m2ts|strm|mov|wmv|flv)$"
    r"|\bS\d{1,2}E\d{1,4}\b|\b(2160|1440|1080|720|576|480)p\b"
    r"|WEB[- ]?DL|BluRay|BDRip|Remux|HEVC|x26[45]|H\.?26[45]|AV1"
    r"|\bSDR\b|\bHDR\b|\bDV\b|10-?bit|\d+fps|AAC|DTS|TrueHD|Atmos)",
    re.I)
_EP_JUNK_TOKEN = re.compile(
    r"^(19|20)\d{2}$|^S\d{1,2}E\d{1,4}$|^(2160|1440|1080|720|576|480)p$"
    r"|^(WEB-?DL|WEBRip|BluRay|BDRip|Remux|HDTV|HEVC|AVC|x26[45]|H\.?26[45]"
    r"|AV1|SDR|HDR10?\+?|DV|DoVi|10-?bit|8-?bit|\d+fps|AAC|AC3|EAC3|DTS"
    r"|TrueHD|Atmos|FLAC|MP3|\d+\.\d+|HQ|EDR|60fps)$", re.I)


def _clean_episode_title(title: Any, episode_number: int,
                         work_title: str = "") -> str:
    """集名文件名化清理（v3.5.26，存量 847 集）：标题是文件名
    （含 SxxExx/画质/编码标记）时剥掉剧名/年份/季集/画质段，
    留真实集名；剥完只剩第N集或为空回退「第 N 集」。正常集名不动。"""
    raw = str(title or "").strip()
    fallback = f"第 {episode_number} 集"
    if not raw:
        return fallback
    if not _EP_FILENAME_MARK.search(raw):
        return raw
    s = re.sub(r"\.(mkv|mp4|avi|ts|m2ts|strm|mov|wmv|flv)$", "", raw, flags=re.I)
    s = re.sub(r"-([A-Za-z][A-Za-z0-9]{1,15})$", "", s)  # 发布组后缀
    # H.264/AAC 2.0 先合并，避免点号切分残留 H/264/2/0
    s = re.sub(r"\bH\.(26[45])\b", r"H\1", s, flags=re.I)
    s = re.sub(r"\b(AAC|AC3|EAC3|DTS)\s*\d+\.\d+\b", r"\1", s, flags=re.I)
    parts = [x.strip() for x in re.split(r"[._\s]+", s) if x.strip()]
    # 点号切分会拆散英文集名，先按点切段再判 junk，段内空格保留
    segs = [x.strip() for x in s.split(".") if x.strip()]
    # 文件名首段为剧名（后接年份/SxxExx/画质段）时剥掉
    if len(segs) > 2 and (_EP_JUNK_TOKEN.match(segs[1].split()[0])
                          or re.fullmatch(r"(19|20)\d{2}", segs[1])):
        segs = segs[1:]
    kept = []
    for seg in segs:
        toks = seg.split()
        if all(_EP_JUNK_TOKEN.match(tk) for tk in toks):
            continue
        if work_title and seg == work_title.strip():
            continue
        if re.fullmatch(r"第\s*\d+\s*集", seg):
            kept.append(re.sub(r"\s+", "", seg))
            continue
        clean_toks = [tk for tk in toks
                      if not _EP_JUNK_TOKEN.match(tk)
                      and tk.upper() not in ("H", "264", "265")]
        if clean_toks:
            kept.append(" ".join(clean_toks))
    kept = [k for k in kept if k and k != (work_title or "").strip()]
    if not kept:
        return fallback
    # 只剩第N集或含第N集+无意义残段时以第N集为准
    ep_seg = next((k for k in kept if re.fullmatch(r"第\d+集", k)), "")
    others = [k for k in kept if k != ep_seg]
    if ep_seg and not others:
        return re.sub(r"第(\d+)集", r"第 \1 集", ep_seg)
    if others:
        return " ".join(others)
    return fallback


def _infer_resolution(text: Any, width: Any = 0, height: Any = 0):
    """宽高缺失时从文件名/展示名/质量信号推断分辨率（2160p 文件名绝不报 1080p）。"""
    w, h = int(width or 0), int(height or 0)
    if w and h:
        return w, h
    t = urllib.parse.unquote(str(text or "")).lower()
    for pat, ww, hh in ((r"2160p|\b4k\b|\buhd\b", 3840, 2160), (r"1440p", 2560, 1440),
                        (r"1080p|\bfhd\b", 1920, 1080), (r"720p", 1280, 720),
                        (r"576p", 1024, 576), (r"480p", 854, 480)):
        if re.search(pat, t):
            return (w or ww, h or hh)
    return w, h


def _infer_codec(text: Any, codec: Any = "") -> str:
    c = str(codec or "").strip().lower()
    if c:
        return c
    t = urllib.parse.unquote(str(text or "")).lower()
    if re.search(r"hevc|h\.?265|x265", t):
        return "hevc"
    if re.search(r"h\.?264|avc|x264", t):
        return "h264"
    if "av1" in t:
        return "av1"
    if "vp9" in t:
        return "vp9"
    return ""


def _resource_dims(rv: Any, display: str = ""):
    text = f"{getattr(rv, 'file_name', '') or ''} {display} {getattr(rv, 'quality_signals', '') or ''}"
    return _infer_resolution(text, getattr(rv, "width", 0), getattr(rv, "height", 0))


def _norm_premiere(val: Any) -> Optional[str]:
    v = str(val or "").strip()
    if not v:
        return None
    if len(v) == 10:
        return f"{v}T00:00:00.0000000Z"
    return v


def _virtual_media_sources(item_id: str, title: str, quality: str = "", runtime_ticks: int = 0,
                           display: str = "", container: str = "mkv", size: int = 0,
                           bitrate: int = 0, width: int = 0, height: int = 0,
                           playable: bool = True, media_source_id: str = "",
                           direct_item_id: str = "", codec: str = "") -> List[Dict[str, Any]]:
    # v3.5.26 去造假：宽高只认实测/文件名/质量串证据，无证据不编
    # 1080p；编码无证据不编 hevc；MediaStreams 无证据为空。
    width, height = _infer_resolution(f"{quality} {display}", width, height)
    codec = _infer_codec(f"{quality} {display}", codec)
    video_range = ""
    if "DV" in quality or "Dolby" in quality:
        video_range = "DOVI"
    elif "HDR" in quality:
        video_range = "HDR10"
    elif "SDR" in quality:
        video_range = "SDR"
    display = display or (f"[Virtual Library] {title} · {quality}" if quality else f"[Virtual Library] {title}")
    ms_id = media_source_id or item_id
    stream_item_id = direct_item_id or item_id
    streams: List[Dict[str, Any]] = []
    if width or height or codec:
        vstream: Dict[str, Any] = {"Type": "Video", "Index": 0,
                                   "IsDefault": True, "IsExternal": False}
        if codec:
            vstream["Codec"] = codec
        if width:
            vstream["Width"] = int(width)
        if height:
            vstream["Height"] = int(height)
        if video_range:
            vstream["VideoRange"] = video_range
        if bitrate:
            vstream["BitRate"] = int(bitrate)
        _dt = " ".join(x for x in (f"{height}p" if height else "",
                                   codec.upper(),
                                   video_range if video_range not in ("", "SDR") else "") if x)
        if _dt:
            vstream["DisplayTitle"] = _dt
        streams = [vstream]
    ms: Dict[str, Any] = {
            "Protocol": "File",
            "Id": ms_id,
            "Path": media_source_display_path(display, container),
            "Type": "Default",
            "Container": container,
            "Size": int(size or 0),
            "Name": display,
            "IsRemote": False,
            "SupportsTranscoding": bool(playable),
            "SupportsDirectStream": bool(playable),
            "SupportsDirectPlay": bool(playable),
            "IsInfiniteStream": False,
            "RequiresOpening": False,
            "RequiresClosing": False,
            "ReadAtNativeFramerate": False,
            "Bitrate": int(bitrate or 0),
            "Width": int(width or 0),
            "Height": int(height or 0),
            "RunTimeTicks": int(runtime_ticks or 0),
            "DefaultAudioStreamIndex": -1,
            "DefaultSubtitleStreamIndex": -1,
            "MediaStreams": streams,
    }
    if playable:
        ms["DirectStreamUrl"] = prefix_emby_url(
            f"/emby/Videos/{stream_item_id}/stream.{container}?Static=true&MediaSourceId={ms_id}")
        ms["TranscodingSubProtocol"] = "hls"
        ms["TranscodingContainer"] = "ts"
    return [ms]


def _local_media_sources(session, work: Work, ep: Optional[Episode] = None,
                         runtime_ticks: int = 0) -> List[Dict[str, Any]]:
    """本地归档的全部资源版本（不只一条）：每条带服名/画质/体积/资源名。"""
    if ep is not None:
        rows = session.execute(
            select(ResourceVersion, Source)
            .join(ResourceEpisodeLink, ResourceEpisodeLink.resource_id == ResourceVersion.resource_id)
            .join(Source, Source.source_id == ResourceVersion.source_id)
            .where(ResourceEpisodeLink.episode_id == ep.episode_id)
        ).all()
    else:
        rows = session.execute(
            select(ResourceVersion, Source)
            .join(Source, Source.source_id == ResourceVersion.source_id)
            .where(ResourceVersion.work_id == work.work_id)
        ).all()
    rows = sorted(rows, key=lambda r: (0 if r[0].availability == "current" else 1,
                                       -_resource_dims(r[0])[1], -int(r[0].size_bytes or 0)))
    _keep = {id(rv) for rv in filter_exposed_resources([rv for rv, _ in rows])}
    rows = [(rv, src) for rv, src in rows if id(rv) in _keep]
    out: List[Dict[str, Any]] = []
    for rv, src in rows:
        display = local_resource_display_name(line_source_name(src), rv)
        rw, rh = _resource_dims(rv, display)
        quality = f"{rh}p {rv.dynamic_range or ''}".strip() if rh else (rv.dynamic_range or "")
        stream_item_id = f"ep_{ep.episode_id.hex}" if ep is not None else work.work_id.hex
        ms = _virtual_media_sources(
            stream_item_id, work.canonical_title, quality, runtime_ticks,
            display=display, container=(rv.container or "mkv"), size=int(rv.size_bytes or 0),
            bitrate=int(rv.bitrate or 0), width=rw, height=rh,
            media_source_id=f"local_{rv.resource_id.hex}",
            codec=_infer_codec(rv.file_name, rv.video_codec),
        )[0]
        out.append(ms)
    return out


def _local_media_sources_map(session, work: Work, eps: List[Episode]) -> Dict[Any, List[Dict[str, Any]]]:
    """整部剧全部本地资源一次查完按集分组（长剧避免逐集 N+1）。"""
    ids = [ep.episode_id for ep in eps]
    if not ids:
        return {}
    rows = session.execute(
        select(ResourceEpisodeLink.episode_id, ResourceVersion, Source)
        .join(ResourceVersion, ResourceVersion.resource_id == ResourceEpisodeLink.resource_id)
        .join(Source, Source.source_id == ResourceVersion.source_id)
        .where(ResourceEpisodeLink.episode_id.in_(ids))
    ).all()
    grouped: Dict[Any, list] = {}
    for eid, rv, src in rows:
        grouped.setdefault(eid, []).append((rv, src))
    out: Dict[Any, List[Dict[str, Any]]] = {}
    for eid, lst in grouped.items():
        lst = sorted(lst, key=lambda r: (0 if r[0].availability == "current" else 1,
                                         -_resource_dims(r[0])[1], -int(r[0].size_bytes or 0)))
        _keep = {id(rv) for rv in filter_exposed_resources([rv for rv, _ in lst])}
        lst = [(rv, src) for rv, src in lst if id(rv) in _keep]
        ms_list = []
        for rv, src in lst:
            display = local_resource_display_name(line_source_name(src), rv)
            rw, rh = _resource_dims(rv, display)
            quality = f"{rh}p {rv.dynamic_range or ''}".strip() if rh else (rv.dynamic_range or "")
            ms = _virtual_media_sources(
                f"ep_{eid.hex}", work.canonical_title, quality, 0,
                display=display, container=(rv.container or "mkv"), size=int(rv.size_bytes or 0),
                bitrate=int(rv.bitrate or 0), width=rw, height=rh,
                media_source_id=f"local_{rv.resource_id.hex}",
                codec=_infer_codec(rv.file_name, rv.video_codec))[0]
            ms_list.append(ms)
        out[eid] = ms_list
    return out


def _local_media_sources_map_works(session, works) -> Dict[Any, List[Dict[str, Any]]]:
    """列表批量本地归档源（v3.5.26）：一次查整页作品的
    ResourceVersion 按作品分组，避免逐部 N+1。真实
    Size/Bitrate/宽高/编码有则下发，无本地资源不造。"""
    works = [w for w in (works or []) if _player_is_movie(w)]
    if not works or session is None:
        return {}
    by_id = {w.work_id: w for w in works}
    rows = session.execute(
        select(ResourceVersion, Source)
        .join(Source, Source.source_id == ResourceVersion.source_id)
        .where(ResourceVersion.work_id.in_(list(by_id)))
    ).all()
    grouped: Dict[Any, list] = {}
    for rv, src in rows:
        grouped.setdefault(rv.work_id, []).append((rv, src))
    out: Dict[Any, List[Dict[str, Any]]] = {}
    for wid, lst in grouped.items():
        w = by_id[wid]
        lst = sorted(lst, key=lambda r: (0 if r[0].availability == "current" else 1,
                                         -_resource_dims(r[0])[1],
                                         -int(r[0].size_bytes or 0)))
        _keep = {id(rv) for rv in filter_exposed_resources([rv for rv, _ in lst])}
        ms_list = []
        for rv, src in lst:
            if id(rv) not in _keep:
                continue
            display = local_resource_display_name(line_source_name(src), rv)
            rw, rh = _resource_dims(rv, display)
            quality = f"{rh}p {rv.dynamic_range or ''}".strip() if rh else (rv.dynamic_range or "")
            ms_list.append(_virtual_media_sources(
                wid.hex, w.canonical_title, quality,
                int((w.meta_json or {}).get("runtime_ticks") or 0)
                if isinstance(w.meta_json, dict) else 0,
                display=display, container=(rv.container or "mkv"),
                size=int(rv.size_bytes or 0), bitrate=int(rv.bitrate or 0),
                width=rw, height=rh,
                media_source_id=f"local_{rv.resource_id.hex}",
                codec=_infer_codec(rv.file_name, rv.video_codec))[0])
        if ms_list:
            out[wid] = ms_list
    return out


def _air_status(ep: Episode, has_resource: bool) -> str:
    """已播 / 未播：按首播日期（北京时间）判定；无日期有资源视为已播。"""
    prem = str((ep.meta_json or {}).get("premiere_date") or "")[:10]
    today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    if prem and prem > today:
        return "unaired"
    if prem or has_resource:
        return "aired"
    return "unknown"


def _complete_episodes(eps: List[Episode], work: Optional[Work] = None) -> List[Episode]:
    """整部剧完整集表：已知集全留（含未来首播的未播集），季内缺号补占位（已播缺集）。
    仅对从 E1 起编号的季补号，避免绝对集号季（如 S3 只含 E51-E52）误补。
    TMDB 未播集（work.meta_json.future_episodes）合成占位集，播放器才能显示
    下一集播出日（闪电日期）与未播集日期/简介。"""
    fut_map: Dict[Any, Dict[str, Any]] = {}
    if work is not None:
        for f in ((work.meta_json or {}).get("future_episodes") or []):
            if isinstance(f, dict) and f.get("season_number") is not None and f.get("episode_number"):
                fut_map[(int(f["season_number"]), int(f["episode_number"]))] = f
    by_season: Dict[int, Dict[int, Episode]] = {}
    for ep in eps:
        by_season.setdefault(ep.season_number, {})[ep.episode_number] = ep
    out: List[Episode] = []
    for snum in sorted(by_season):
        m = by_season[snum]
        nums = sorted(m)
        if nums and nums[0] == 1:
            for n in range(1, nums[-1] + 1):
                if n in m:
                    out.append(m[n])
                else:
                    fmeta = fut_map.get((snum, n)) or {}
                    synth = Episode(
                        episode_id=uuid.uuid5(uuid.NAMESPACE_URL, f"vl-missing:{eps[0].work_id}:{snum}:{n}"),
                        work_id=eps[0].work_id, season_number=snum, episode_number=n,
                        title=str(fmeta.get("name") or f"第 {n} 集"),
                        overview=str(fmeta.get("overview") or ""),
                        meta_json={"missing_placeholder": True,
                                   "premiere_date": _norm_premiere(fmeta.get("air_date")),
                                   "runtime_ticks": int(fmeta.get("runtime_ticks") or 0),
                                   "community_rating": fmeta.get("rating")},
                        best_quality="", is_played=False, playback_position_ticks=0,
                    )
                    out.append(synth)
        else:
            out.extend(m[n] for n in nums)
    # TMDB 未播集：库里尚无记录的未来集也列出（未播占位，不计入已看/缺集）
    if fut_map and work is not None:
        have = {(e.season_number, e.episode_number) for e in out}
        for (snum, n), fmeta in sorted(fut_map.items()):
            if (snum, n) in have:
                continue
            out.append(Episode(
                episode_id=uuid.uuid5(uuid.NAMESPACE_URL, f"vl-future:{work.work_id}:{snum}:{n}"),
                work_id=work.work_id, season_number=snum, episode_number=n,
                title=str(fmeta.get("name") or f"第 {n} 集"),
                overview=str(fmeta.get("overview") or ""),
                meta_json={"future_placeholder": True,
                           "premiere_date": _norm_premiere(fmeta.get("air_date")),
                           "runtime_ticks": int(fmeta.get("runtime_ticks") or 0),
                           "community_rating": fmeta.get("rating")},
                best_quality="", is_played=False, playback_position_ticks=0,
            ))
        out.sort(key=lambda e: (e.season_number, e.episode_number))
    return out

def _cached_recommended_sources(item_id: str, work: Work, ep: Optional[Episode] = None, session=None) -> Optional[List[Dict[str, Any]]]:
    """列表 MediaSources：优先内存热缓存，重启冷态直通 30 天 DB 缓存给推荐 5 条（0 外服请求秒出）。"""
    streams = cached_streams_for_work(
        work.work_id.hex,
        ep.season_number if ep else -1,
        ep.episode_number if ep else -1,
        session=session,
        work=work,
    )
    if not streams:
        return None
    return build_emby_media_sources(item_id, streams, limit=5)



def _image_content_tag(work, kind: str) -> str:
    """ImageTag 随图片内容走（v2.4.42，哥哥定）：tag = work_id 前缀 + 海报/背景路径哈希。
    换图（poster_path/backdrop_path 变）tag 即变，播放器自动重拉；没换图 tag 不变，
    缓存照常命中、不反复拉图。旧版 tag 写死 work_id，换图后播放器吃旧缓存（白鹿原教训）。"""
    path = str((getattr(work, "backdrop_path", "") if kind == "backdrop" else getattr(work, "poster_path", "")) or "")
    # v3.5.26 tag 按图种区分：Primary/Backdrop/Thumb 同路径也不撞 tag
    digest = hashlib.md5(f"{kind}:{path}".encode("utf-8")).hexdigest()[:6]
    return f"{work.work_id.hex[:6]}{digest}"


def _primary_image_tag(work) -> str:
    """海报 tag 只随图片内容走（v2.5.45 哥哥定删缺源橙点，不再叠点/加后缀）。"""
    return _image_content_tag(work, "primary")


def _backdrop_image_tag(work) -> str:
    return _image_content_tag(work, "backdrop")


def _people_dto(work: Work) -> List[Dict[str, Any]]:
    """演职员 DTO：常规 meta.people + AV meta.av_people 合并去重（v3.5.15）。
    AV 入账只写 av_people（name/role 小写键，role=女优/导演），此前详情
    只读 people，AV 详情演员整段空白。"""
    meta = work.meta_json if isinstance(work.meta_json, dict) else {}
    out: List[Dict[str, Any]] = []
    seen = set()
    role_type = {"女优": "Actor", "男优": "Actor", "演员": "Actor",
                 "主播/创作者": "Actor", "创作者": "Actor",
                 "导演": "Director", "编剧": "Writer", "制片人": "Producer"}
    for raw in list(meta.get("people") or []) + list(meta.get("av_people") or []):
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("Name") or raw.get("name") or "").strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        role = str(raw.get("Role") or raw.get("role") or "")
        typ = str(raw.get("Type") or raw.get("type") or role_type.get(role) or "Actor")
        out.append({
            "Name": name,
            "Id": _det_id("person", name),
            "Role": role,
            "Type": typ,
            "PrimaryImageTag": _person_image_tag(_det_id("person", name)),
        })
    # v3.5.26 演职排序：演员在前、导演不排第一（上游 people
    # 首位常是导演，播放器演职表第一格被导演占）；上限放宽到
    # 50（存量入账上限 16 是数据源上限，DTO 不再二次截断）。
    _rank = {"Actor": 0, "Director": 1, "Writer": 2, "Producer": 3}
    out.sort(key=lambda x: _rank.get(str(x.get("Type") or ""), 4))
    return out[:50]


def _genre_items(genres: List[str]) -> List[Dict[str, Any]]:
    return [{"Name": g, "Id": _det_id("genre", g)} for g in genres if g]


def _thumb_image_tag(work) -> str:
    """剧照 Thumb 标签：AV 用入账 av_image_tags.Thumb 指纹，其余随背景图走。"""
    meta = work.meta_json if isinstance(work.meta_json, dict) else {}
    av_tag = str(((meta.get("av_image_tags") or {}).get("Thumb")) or "")
    if av_tag:
        return hashlib.md5(f"thumb:{av_tag}".encode("utf-8")).hexdigest()[:12]
    return _image_content_tag(work, "thumb")


def _av_enrich_dto(dto: Dict[str, Any], work: Work, am,
                   identifiers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """AV 条目字段补齐统一出口（v3.5.25）：详情/列表/推荐/Resume
    共用，进详情前后不再跳变。此前 enrich 只在详情做且只补
    Genres/Studios/People，RunTimeTicks/番号/Tags/真实日期整段
    缺失（duration 覆盖 1299/1306、番号 1300、真实日期 1282
    却从未下发，PremiereDate 是年份拼 1/1）。"""
    if am is None:
        return dto
    cats = _genre_names_of_work(work, am)
    if cats:
        dto["Genres"] = cats
        dto["GenreItems"] = _genre_items(cats)
    _studio_nm = _normalize_studio_name(getattr(am, "studio", ""))
    if _studio_nm:
        dto["Studios"] = [{"Name": _studio_nm,
                           "Id": _det_id("studio", _studio_nm)}]
    _have = {str(x.get("Name") or "").strip().lower()
             for x in (dto.get("People") or []) if isinstance(x, dict)}
    _extra = [(str(a).strip(), "女优") for a in (am.actresses or [])]
    if str(am.creator_group or "").strip():
        _extra.append((str(am.creator_group).strip(), "主播/创作者"))
    for _nm, _role in _extra:
        if _nm and _nm.lower() not in _have:
            _have.add(_nm.lower())
            dto.setdefault("People", []).append({
                "Name": _nm, "Id": _det_id("person", _nm),
                "Role": _role, "Type": "Actor",
                "PrimaryImageTag": _person_image_tag(_det_id("person", _nm)),
            })
    # 片长：duration_seconds -> RunTimeTicks（100ns）
    dur = int(getattr(am, "duration_seconds", 0) or 0)
    if dur > 0 and not dto.get("RunTimeTicks"):
        dto["RunTimeTicks"] = dur * 10_000_000
        for ms in (dto.get("MediaSources") or []):
            if isinstance(ms, dict) and not ms.get("RunTimeTicks"):
                ms["RunTimeTicks"] = dto["RunTimeTicks"]
    # 番号 ProviderIds + 跨服标识（javdb/dmm/fc2 有则带）
    pids = dict(dto.get("ProviderIds") or {})
    code = str(getattr(am, "canonical_code", "") or "").strip()
    if code:
        pids.setdefault("AvCode", code)
    for k, v in (identifiers or {}).items():
        if v:
            pids.setdefault(k, v)
    if pids:
        dto["ProviderIds"] = pids
    # Tags：av_tags + 中字标记（与 _tag_names_of_work 同口径并入）
    tags = list(dto.get("Tags") or [])
    for t in _tag_names_of_work(work, am):
        if t not in tags:
            tags.append(t)
    if tags:
        dto["Tags"] = tags
    # v3.5.36 分级：AV 作品官方分级缺失时按 JP-18+ 下发
    # （与实体 AV 服大海报/详情显示口径一致），已有值不覆盖
    if not dto.get("OfficialRating"):
        dto["OfficialRating"] = "JP-18+"
    # v3.5.38 CriticRating 与实体 AV 服同口径：mdc-ng 把
    # JavDB 评分同时写 CommunityRating 与 CriticRating(×10)，
    # Vidora 大海报/详情徽标读 CriticRating；VL 此前恒缺失。
    if not dto.get("CriticRating") and work.rating:
        try:
            dto["CriticRating"] = round(float(work.rating) * 10, 1)
        except Exception:
            pass
    # 真实首播日期（release_date），不再年份拼 1/1
    rel = str(getattr(am, "release_date", "") or "").strip()
    if len(rel) >= 10 and rel[:4].isdigit() and rel[4] == "-":
        dto["PremiereDate"] = f"{rel[:10]}T00:00:00.0000000Z"
        dto["ProductionYear"] = int(rel[:4])
    if str(getattr(am, "series_name", "") or "").strip():
        dto.setdefault("Taglines", [])
        _sn = f"系列：{str(am.series_name).strip()}"
        if _sn not in dto["Taglines"]:
            dto["Taglines"] = dto["Taglines"] + [_sn]
    return dto


def _resolve_av_container_category(parent_id: str) -> str:
    pid = str(parent_id or "").strip()
    if not pid:
        return ""
    cname = _av_cat_name(pid)
    if cname:
        return cname
    grp = _av_grp(pid)
    if grp:
        return str(grp[0] or "")
    return ""


def _apply_av_aspect_to_dto(dto: Dict[str, Any], ratio_float: float, tag_suffix: str) -> None:
    """C26 容器定画幅：统一覆写 AV DTO 的 PrimaryImageAspectRatio 与带画幅版本的 ImageTags.Primary。"""
    if not isinstance(dto, dict):
        return
    dto["PrimaryImageAspectRatio"] = float(ratio_float)
    tags = dto.get("ImageTags")
    if isinstance(tags, dict) and tags.get("Primary"):
        base_tag = str(tags["Primary"])
        for suf in ("_avl169", "_avl32", "_avp23"):
            if base_tag.endswith(suf):
                base_tag = base_tag[: -len(suf)]
                break
        tags["Primary"] = f"{base_tag}_{tag_suffix}"


def _enrich_works_dtos(session, works, dtos, *, container_parent_id: str = "") -> list:
    """批量 enrich（v3.5.25）：列表/推荐/Resume/Latest 的 AV 条目
    一次查 AvWorkMeta+标识表补齐，不逐部查库。非 AV 原样返回。"""
    works = list(works or [])
    dtos = list(dtos or [])
    if len(works) != len(dtos):
        return dtos
    # v3.5.26 列表真实轨批量补齐：DTO 无源时先 DB 缓存
    # （session 直通，无缓存标记早退），再批量本地归档源；
    # 仍无则保持空 MediaSources 宁缺勿造。
    _need_ms = [(w, d) for w, d in zip(works, dtos)
                if isinstance(d, dict) and d.get("Type") == "Movie"
                and "MediaSources" in d and not d.get("MediaSources")]
    if _need_ms and session is not None:
        _local_map = {}
        try:
            _local_map = _local_media_sources_map_works(
                session, [w for w, _d in _need_ms])
        except Exception:
            _local_map = {}
        for w, d in _need_ms:
            _ms = None
            try:
                _ms = _cached_recommended_sources(w.work_id.hex, w, session=session)
            except Exception:
                _ms = None
            _ms = _ms or _local_map.get(w.work_id)
            if _ms:
                d["MediaSources"] = _ms
                d["Path"] = _ms[0]["Path"]
                d["Container"] = _ms[0].get("Container") or "mkv"
                _bw, _bh, _bsz, _bbr = _best_ms_dims(_ms)
                if _bw:
                    d["Width"], d["Height"] = _bw, _bh
                if _bsz:
                    d["Size"] = _bsz
                if _bbr:
                    d["Bitrate"] = _bbr
                _rt = int(d.get("RunTimeTicks") or 0)
                if _rt:
                    for _m in _ms:
                        if not _m.get("RunTimeTicks"):
                            _m["RunTimeTicks"] = _rt
    av_works = [w for w in works
                if getattr(w, "classification_state", "") == "av"
                or getattr(w, "primary_category", "") == "AV"]
    if not av_works:
        return dtos
    amap = _av_meta_map(session, av_works)
    idmap: Dict[Any, Dict[str, str]] = {}
    try:
        from ..models.schema import AvWorkIdentifier
        _key = {"javdb_id": "Javdb", "dmm_cid": "Dmm", "fc2_id": "Fc2"}
        for r in session.scalars(select(AvWorkIdentifier).where(
                AvWorkIdentifier.work_id.in_([w.work_id for w in av_works]),
                AvWorkIdentifier.id_type.in_(list(_key)))).all():
            idmap.setdefault(r.work_id, {})[_key[r.id_type]] = str(r.id_value)
    except Exception:
        idmap = {}
    from ..infra.av_store import get_av_display_settings as _get_av_disp_e, resolve_av_container_aspect as _res_av_asp
    _av_disp_cfg = _get_av_disp_e(session) if session is not None else {}
    _cont_cat = _resolve_av_container_category(container_parent_id)
    _asp_kind, _asp_ratio, _asp_tag = _res_av_asp(_av_disp_cfg, _cont_cat)
    for w, dto in zip(works, dtos):
        am = amap.get(w.work_id)
        if am is not None and isinstance(dto, dict):
            _av_enrich_dto(dto, w, am, idmap.get(w.work_id))
            _apply_av_aspect_to_dto(dto, _asp_ratio, _asp_tag)
    return dtos


def _enrich_detail_dto(session, work: Work, dto: Dict[str, Any]) -> Dict[str, Any]:
    """详情补齐（v3.5.25 与列表共用 _av_enrich_dto 全字段）。"""
    if getattr(work, "classification_state", "") == "av" \
            or getattr(work, "primary_category", "") == "AV":
        try:
            from ..models.schema import AvWorkMeta
            am = session.get(AvWorkMeta, work.work_id)
        except Exception:
            am = None
        if am is not None:
            _ids: Dict[str, str] = {}
            try:
                from ..models.schema import AvWorkIdentifier
                _key = {"javdb_id": "Javdb", "dmm_cid": "Dmm", "fc2_id": "Fc2"}
                for r in session.scalars(select(AvWorkIdentifier).where(
                        AvWorkIdentifier.work_id == work.work_id,
                        AvWorkIdentifier.id_type.in_(list(_key)))).all():
                    _ids[_key[r.id_type]] = str(r.id_value)
            except Exception:
                pass
            _av_enrich_dto(dto, work, am, _ids)
            from ..infra.av_store import get_av_display_settings as _get_av_disp_d, resolve_av_container_aspect as _res_av_asp_d
            _d_cfg = _get_av_disp_d(session) if session is not None else {}
            _dk, _dr, _dt = _res_av_asp_d(_d_cfg, str(am.primary_av_category or ""))
            _apply_av_aspect_to_dto(dto, _dr, _dt)
    # v3.5.24 剧照多图（哥哥定）：详情 Backdrop 多张下发三空间，
    # [0] 恒原背景图，[1:] 额外剧照（TMDB/AVDB/上游 Emby 清单缓存）。
    if dto.get("Type") in ("Movie", "Series"):
        try:
            from ..services.backdrop_gallery import backdrop_tags
            dto["BackdropImageTags"] = backdrop_tags(
                session, work, _backdrop_image_tag(work))
        except Exception:
            pass
    return dto


def _work_dto(
    work: Work,
    server_id: str,
    include_virtual_ms: bool = True,
    unplayed_count: Optional[int] = None,
    media_sources: Optional[List[Dict[str, Any]]] = None,
    watch_bucket: Optional[str] = None,
    session=None,
) -> Dict[str, Any]:
    item_id = work.work_id.hex
    emby_type = _player_type(work)  # AV 里番算电影（v3.5.21）
    meta = work.meta_json if isinstance(work.meta_json, dict) else {}
    rt = int(meta.get("runtime_ticks") or 0)
    pos = int(work.playback_position_ticks or 0)
    pct = round(min(99.0, pos * 100.0 / rt), 1) if (rt > 0 and pos > 0) else (100.0 if work.is_played else 0.0)  # v3.5.28 已看+断点按断点

    raw_studios = meta.get("studios") or []
    # v3.5.25 片商 ID 统一：此前 meta.studios 带上游数字 Id 时直接
    # 下发，命名实体详情只认 det_id，约 18% 片商点进去 404。
    # 统一 det_id("studio", name)，列表/详情/成员/搜索同源。
    studios = []
    _seen_studio = set()
    for st in raw_studios:
        _nm = _normalize_studio_name(
            st.get("Name") if isinstance(st, dict) else st)
        if _nm and _nm.lower() not in _seen_studio:
            _seen_studio.add(_nm.lower())
            studios.append({"Name": _nm, "Id": _det_id("studio", _nm)})
    people = _people_dto(work)
    play_cnt = max(1 if work.is_played else 0, int(work.rewatch_count or 0))
    user_data: Dict[str, Any] = {
        "PlaybackPositionTicks": pos,
        "PlayCount": play_cnt,
        "IsFavorite": bool(work.is_favorite),
        "Played": bool(work.is_played),
        "PlayedPercentage": pct,
        "Key": item_id,
    }
    if work.last_played_at:
        user_data["LastPlayedDate"] = _fmt_emby_dt(work.last_played_at)
    if getattr(work, "personal_rating", None):
        user_data["Rating"] = float(work.personal_rating)
    if emby_type == "Series":
        ep_total = int(work.episode_count or 0)
        unp = unplayed_count if unplayed_count is not None else (0 if work.is_played else ep_total)
        user_data["UnplayedItemCount"] = unp
        if ep_total > 0:
            user_data["PlayedPercentage"] = round((ep_total - unp) * 100.0 / ep_total, 1)

    # 将个人评分 / 已刷次数 / 场景短签 / 一句话短评原生映射到 Vidora 详情页（Taglines & 简介首行）
    personal_parts: List[str] = []
    if work.is_pinned:
        personal_parts.append("分区置顶")
    if work.personal_rating:
        personal_parts.append(f"我的评分 {work.personal_rating}")
    if (work.rewatch_count or 0) >= 2:
        personal_parts.append(f"已刷 {work.rewatch_count} 次")
    elif work.rewatch_worthy:
        personal_parts.append("值得重刷")
    if work.personal_tags:
        personal_parts.append(" · ".join(str(t) for t in work.personal_tags[:3]))
    taglines = list(meta.get("taglines") or [])
    if personal_parts:
        taglines = ["★ " + " · ".join(personal_parts)] + taglines
    overview_text = work.overview or ""
    if (work.personal_note or "").strip():
        note_line = f"【我的短评】{work.personal_note.strip()}"
        overview_text = f"{note_line}\n\n{overview_text}" if overview_text else note_line

    dto: Dict[str, Any] = {
        "Name": work.canonical_title or "未命名",
        "OriginalTitle": work.original_title or work.canonical_title or "",
        "ServerId": server_id,
        "Id": item_id,
        "Etag": item_id[:12],
        "DateCreated": _norm_premiere(meta.get("date_created")) or _fmt_emby_dt(work.first_seen_at or work.created_at),
        "DateLastContentAdded": _norm_premiere(meta.get("date_created")) or _fmt_emby_dt(work.first_seen_at or work.created_at),
        "PremiereDate": _norm_premiere(meta.get("premiere_date")) or (f"{work.year}-01-01T00:00:00.0000000Z" if work.year else None),
        "EndDate": meta.get("end_date"),
        "Status": meta.get("status"),
        "Type": emby_type,
        "LocationType": "FileSystem",
        "MediaType": "Video" if emby_type == "Movie" else None,
        "IsFolder": emby_type == "Series",
        "CanDownload": False,
        "Chapters": _chapters_of(meta),
        "PrimaryImageAspectRatio": 0.6666667,
        "ProductionYear": work.year or (int(str(meta.get("premiere_date"))[:4]) if str(meta.get("premiere_date") or "")[:4].isdigit() else None),
        "Overview": overview_text,
        "Taglines": taglines,
        "CommunityRating": work.rating,
        "CriticRating": _critic_rating(work),
        "OfficialRating": meta.get("official_rating"),
        "RunTimeTicks": rt,
        "Genres": list(work.genres or []),
        "GenreItems": _genre_items(list(work.genres or [])),
        "ProductionLocations": list(work.origin_country or []),
        "Studios": studios,
        "People": people,
        "ProviderIds": _provider_ids(work),
        "ImageTags": {k: v for k, v in {
            "Primary": _primary_image_tag(work),
            "Thumb": _thumb_image_tag(work),
            "Logo": _extra_image_tag(work, "Logo"),
            "Banner": _extra_image_tag(work, "Banner"),
        }.items() if v},
        "BackdropImageTags": [_backdrop_image_tag(work)],
        "ParentId": WATCHLIST_ID if watch_bucket == "queued" else (WATCHING_ID if watch_bucket in ("watching", "caught_up") else _cat_id(work.primary_category or "其他剧集")),
        "UserData": user_data,
        "ChildCount": int(work.season_count or 0) if emby_type == "Series" else None,
        "RecursiveItemCount": (int(work.episode_count or 0) + len(meta.get("future_episodes") or [])) if emby_type == "Series" else None,
        "AirDays": (list(meta.get("air_days") or []) if emby_type == "Series" else None),
        "AirTime": (str(meta.get("air_time") or "") if emby_type == "Series" else None),
        "Tags": list(dict.fromkeys(list(work.intake_tags or []) + list(work.personal_tags or []) + ([f"{work.personal_rating}分"] if work.personal_rating else []))),
    }
    if emby_type == "Movie" and include_virtual_ms:
        # v3.5.26 列表 MediaStreams 用 DB 缓存真实轨：传 session
        # 直通 30 天 DB 缓存，其次本地归档真实资源；都无则空
        # MediaSources 宁缺勿造（不再写死 hevc/1080p 假源，
        # 详情/PlaybackInfo 仍实时选线）。
        _ms = media_sources or _cached_recommended_sources(
            item_id, work, session=session)
        if not _ms and session is not None:
            try:
                _ms = _local_media_sources(session, work, runtime_ticks=rt)
            except Exception:
                _ms = None
        dto["MediaSources"] = _ms or []
        if dto["MediaSources"]:
            dto["Path"] = dto["MediaSources"][0]["Path"]
            dto["Container"] = dto["MediaSources"][0].get("Container") or "mkv"
        _bw, _bh, _bsz, _bbr = _best_ms_dims(dto["MediaSources"])
        if _bw:
            dto["Width"], dto["Height"] = _bw, _bh
        if _bsz:
            dto["Size"] = _bsz
        if _bbr:
            dto["Bitrate"] = _bbr
    return {k: v for k, v in dto.items() if v is not None}


_FIELDS_CORE = {
    "Name", "OriginalTitle", "ServerId", "Id", "Etag", "Type",
    "LocationType", "MediaType", "IsFolder", "CanDownload",
    "PrimaryImageAspectRatio", "ProductionYear", "PremiereDate",
    "DateCreated", "DateLastContentAdded", "CommunityRating",
    "CriticRating", "OfficialRating", "RunTimeTicks", "ImageTags",
    "BackdropImageTags", "ParentId", "UserData", "ChildCount",
    "RecursiveItemCount", "IndexNumber", "ParentIndexNumber",
    "SeriesName", "SeriesId", "SeasonId", "SeasonName",
    "SeriesPrimaryImageTag", "SortName", "Width", "Height",
    "Size", "Bitrate", "Container", "Path", "Role",
}
_FIELDS_OPTIONAL = {
    "Overview", "Taglines", "Genres", "GenreItems", "Studios",
    "People", "ProviderIds", "MediaSources", "Chapters", "Tags",
    "ProductionLocations", "AirDays", "AirTime", "Status",
    "EndDate", "ParentBackdropItemId", "ParentBackdropImageTags",
    "ParentThumbItemId", "ParentThumbImageTag", "ParentLogoItemId",
    "ParentLogoImageTag",
}


def _mark_av_hero_dtos(dtos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """V3.5.60 / V3.5.73 AV 首页推荐大海报兼容门禁（仅限 /AV 首页 HasTmdbId=true 大海报候选请求）。

    经逐字段对照 /regular/ 与 /AV/ 响应实证：Vidora 客户端对 HasTmdbId=true 返回的
    ProviderIds.Tmdb 做纯数字解析（Int(tmdbId) > 0），非数字占位 vl-av-xxxx 会被直接丢弃。
    此处仅在 AV 首页大海报候选响应上写入 9 位超界纯数字本地 ID（900000000~998999999，远高于
    TMDB 真实最大 ID ~150 万，永不与任何真实影视撞号），普通浏览/详情/搜索仍保持 ProviderIds 无 Tmdb。
    """
    for d in dtos:
        if not isinstance(d, dict):
            continue
        if str(d.get("Type") or "") not in ("Movie", "Series"):
            continue
        pids = dict(d.get("ProviderIds") or {})
        if not pids.get("Tmdb"):
            raw_id = str(d.get("Id") or "")[:8] or "1"
            try:
                num_seed = int(raw_id, 16)
            except ValueError:
                num_seed = int(hashlib.md5(raw_id.encode("utf-8")).hexdigest()[:8], 16)
            pids["Tmdb"] = str(900_000_000 + (num_seed % 99_000_000))
            d["ProviderIds"] = pids
    return dtos


def _apply_fields(items, fields: str):
    """Fields 裁剪（v3.5.26）：此前参数被忽略，List50 约
    180KB 全字段下发。带 Fields 时只留核心字段 + 点名字段
    （MediaStreams 视为点名 MediaSources）；不带 Fields
    保持全字段兼容旧播放器。"""
    if not str(fields or "").strip():
        return items
    want = {x.strip().lower() for x in str(fields).split(",") if x.strip()}
    keep = set(_FIELDS_CORE)
    for k in _FIELDS_OPTIONAL:
        if k.lower() in want:
            keep.add(k)
    if "mediastreams" in want:
        keep.add("MediaSources")
    if "primaryimageaspectratio" in want:
        keep.add("PrimaryImageAspectRatio")
    out = []
    for it in items or []:
        if isinstance(it, dict):
            out.append({k: v for k, v in it.items() if k in keep})
        else:
            out.append(it)
    return out


def _best_ms_dims(media_sources: Any):
    """从 MediaSources 取最高分辨率/体积/码率（播放器 4K 角标与集信息用）。"""
    bw = bh = bsz = bbr = 0
    for ms in (media_sources or []):
        if not isinstance(ms, dict):
            continue
        w = int(ms.get("Width") or 0)
        h = int(ms.get("Height") or 0)
        for st in (ms.get("MediaStreams") or []):
            if isinstance(st, dict) and st.get("Type") == "Video":
                w = max(w, int(st.get("Width") or 0))
                h = max(h, int(st.get("Height") or 0))
        if not (w and h):
            w, h = _infer_resolution(f"{ms.get('Name') or ''} {ms.get('Path') or ''}", w, h)
        if h > bh or (h == bh and w > bw):
            bw, bh = w, h
        bsz = max(bsz, int(ms.get("Size") or 0))
        bbr = max(bbr, int(ms.get("Bitrate") or 0))
    return bw, bh, bsz, bbr


def _still_image_tag(ep: Episode) -> str:
    em = ep.meta_json if isinstance(getattr(ep, "meta_json", None), dict) else {}
    return hashlib.md5(str(em.get("still_path") or "").encode()).hexdigest()[:12]


def _episode_still_bytes(ep: Episode) -> Optional[bytes]:
    """集剧照取图（v3.5.25）：TMDB still_path 拉 w780 落盘缓存，
    无剧照/拉取失败返回 None 由调用方回退剧海报。"""
    em = ep.meta_json if isinstance(getattr(ep, "meta_json", None), dict) else {}
    still = str(em.get("still_path") or "").strip()
    if not still:
        return None
    try:
        sdir = config.POSTER_DIR / "stills"
        sdir.mkdir(parents=True, exist_ok=True)
        fp = sdir / f"{ep.episode_id.hex}.jpg"
        if fp.is_file() and fp.stat().st_size > 1000:
            return fp.read_bytes()
        url = still if still.startswith("http") else \
            f"https://image.tmdb.org/t/p/w780{still}"
        with httpx.Client(timeout=6.0, trust_env=False,
                          follow_redirects=True) as cli:
            r = cli.get(url)
        if r.status_code == 200 and len(r.content) > 1000:
            fp.write_bytes(r.content)
            return r.content
    except Exception:
        pass
    return None


_SEASON_META_LOCK = threading.Lock()


def _season_meta(work: Work, season_num: int, fetch: bool = True) -> Dict[str, Any]:
    """季元数据（v3.5.25）：TMDB /tv/{id}/season/{n} 的季 id 与
    季海报，磁盘缓存（json+jpg）。此前季 ProviderIds 恒空、
    各季同图（全是剧海报）。无 TMDB/无季海报如实返回空，
    调用方回退剧海报；负缓存 7 天不反复打 TMDB。"""
    out: Dict[str, Any] = {"provider_ids": {}, "poster_file": None}
    tmdb_id = str(getattr(work, "tmdb_id", "") or "").strip()
    if not tmdb_id or season_num < 0:
        return out
    try:
        sdir = config.POSTER_DIR / "seasons"
        sdir.mkdir(parents=True, exist_ok=True)
        stem = f"{work.work_id.hex}_{season_num}"
        jfp, ifp = sdir / f"{stem}.json", sdir / f"{stem}.jpg"
        meta: Dict[str, Any] = {}
        if jfp.is_file():
            try:
                import json as _json
                meta = _json.loads(jfp.read_text(encoding="utf-8")) or {}
            except Exception:
                meta = {}
        fresh = bool(meta) and (
            time.time() - float(meta.get("at") or 0)
            < (7 * 86400 if meta.get("miss") else 30 * 86400))
        if not fresh and fetch:
            with _SEASON_META_LOCK:
                # 锁内复查，防并发重复拉同一季
                if jfp.is_file():
                    try:
                        import json as _json
                        meta = _json.loads(jfp.read_text(encoding="utf-8")) or meta
                    except Exception:
                        pass
                fresh = bool(meta) and (
                    time.time() - float(meta.get("at") or 0)
                    < (7 * 86400 if meta.get("miss") else 30 * 86400))
                if not fresh:
                    meta = {"at": time.time(), "miss": True}
                    try:
                        from ..services.tmdb_enricher import get_tmdb_api_key
                        with Session() as _s:
                            api_key = get_tmdb_api_key(_s)
                        if api_key:
                            with httpx.Client(timeout=6.0, trust_env=False) as cli:
                                r = cli.get(
                                    f"https://api.themoviedb.org/3/tv/{tmdb_id}/season/{season_num}",
                                    params={"api_key": api_key, "language": "zh-CN"})
                            if r.status_code == 200:
                                d = r.json() or {}
                                meta = {"at": time.time(),
                                        "tmdb_season_id": str(d.get("id") or ""),
                                        "poster_path": str(d.get("poster_path") or "")}
                                if meta["poster_path"] and not (
                                        ifp.is_file() and ifp.stat().st_size > 1000):
                                    with httpx.Client(timeout=6.0, trust_env=False,
                                                      follow_redirects=True) as cli:
                                        ir = cli.get(
                                            f"https://image.tmdb.org/t/p/w500{meta['poster_path']}")
                                    if ir.status_code == 200 and len(ir.content) > 1000:
                                        ifp.write_bytes(ir.content)
                    except Exception:
                        pass
                    try:
                        import json as _json
                        jfp.write_text(_json.dumps(meta), encoding="utf-8")
                    except Exception:
                        pass
        if meta.get("tmdb_season_id"):
            out["provider_ids"] = {"Tmdb": str(meta["tmdb_season_id"])}
        if ifp.is_file() and ifp.stat().st_size > 1000:
            out["poster_file"] = ifp
            st = ifp.stat()
            out["image_tag"] = hashlib.md5(
                f"season:{stem}:{st.st_size}:{st.st_mtime_ns}".encode()
            ).hexdigest()[:12]
    except Exception:
        pass
    return out


def _season_dto(work: Work, season_num: int, ep_count: int, unplayed: int, server_id: str,
                premiere_date: Any = None, date_created: Any = None,
                season_meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    sid = f"{SEASON_PREFIX}{work.work_id.hex}_{season_num}"
    prem = _norm_premiere(premiere_date)
    dto = {
        "Name": f"第 {season_num} 季" if season_num > 0 else "特别篇",
        "ServerId": server_id,
        "Id": sid,
        "Type": "Season",
        "LocationType": "FileSystem",
        "IsFolder": True,
        "IndexNumber": season_num,
        "PremiereDate": prem,
        "ProductionYear": int(prem[:4]) if prem and prem[:4].isdigit() else work.year,
        "DateCreated": _norm_premiere(date_created),
        "SeriesName": work.canonical_title,
        "SeriesId": work.work_id.hex,
        "SeriesPrimaryImageTag": _primary_image_tag(work),
        "People": _people_dto(work),
        "Genres": list(work.genres or []),
        "GenreItems": _genre_items(list(work.genres or [])),
        "Overview": work.overview or "",
        "ParentId": work.work_id.hex,
        "ChildCount": ep_count,
        # v3.5.25 各季图：有 TMDB 季海报用季图指纹 tag，无则季别
        # 区分 tag（不再各季同 tag 同图缓存）；ProviderIds 带季 id
        "ImageTags": {"Primary": (season_meta or {}).get("image_tag")
                      or hashlib.md5(f"season:{work.work_id.hex}:{season_num}:{_primary_image_tag(work)}".encode()).hexdigest()[:12],
                      "Thumb": _thumb_image_tag(work)},
        "BackdropImageTags": [_backdrop_image_tag(work)],
        "ProviderIds": dict((season_meta or {}).get("provider_ids") or {}),
        "UserData": {
            "PlaybackPositionTicks": 0,
            "PlayCount": 1 if (ep_count > 0 and unplayed == 0) else 0,
            "IsFavorite": bool(getattr(work, "is_favorite", False)),
            "Played": ep_count > 0 and unplayed == 0,
            "UnplayedItemCount": unplayed,
            "Key": sid,
        },
    }
    return {k: v for k, v in dto.items() if v is not None}


def _episode_dto(work: Work, ep: Episode, server_id: str, include_virtual_ms: bool = True,
                 media_sources: Optional[List[Dict[str, Any]]] = None,
                 session=None) -> Dict[str, Any]:
    eid = f"{EP_PREFIX}{ep.episode_id.hex}"
    sid = f"{SEASON_PREFIX}{work.work_id.hex}_{ep.season_number}"
    em = ep.meta_json if isinstance(ep.meta_json, dict) else {}
    rt = int(em.get("runtime_ticks") or 0)
    pos = int(ep.playback_position_ticks or 0)
    pct = round(min(99.0, pos * 100.0 / rt), 1) if (rt > 0 and pos > 0) else (100.0 if ep.is_played else 0.0)  # v3.5.28 已看+断点按断点
    ud: Dict[str, Any] = {
        "PlaybackPositionTicks": pos,
        "PlayCount": 1 if ep.is_played else 0,
        # v3.5.26 单集红心跟随整剧收藏（此前恒 False，收藏剧
        # 集列表红心不亮；work 须已 personalize 才不串超管）
        "IsFavorite": bool(getattr(work, "is_favorite", False)),
        "Played": bool(ep.is_played),
        "PlayedPercentage": pct,
        "Key": eid,
    }
    if ep.last_played_at:
        ud["LastPlayedDate"] = _fmt_emby_dt(ep.last_played_at)
    dto: Dict[str, Any] = {
        "Name": _clean_episode_title(ep.title, ep.episode_number, work.canonical_title),
        "ServerId": server_id,
        "Id": eid,
        "Type": "Episode",
        "LocationType": "FileSystem",
        "MediaType": "Video",
        "IsFolder": False,
        "CanDownload": False,
        "Chapters": _chapters_of(em),
        "PrimaryImageAspectRatio": 1.7777778 if str(em.get("still_path") or "").strip() else 0.6666667,
        "IndexNumber": ep.episode_number,
        "ParentIndexNumber": ep.season_number,
        "SeriesName": work.canonical_title,
        "SeriesId": work.work_id.hex,
        "SeasonId": sid,
        "SeasonName": f"第 {ep.season_number} 季" if ep.season_number > 0 else "特别篇",
        "SeriesPrimaryImageTag": _primary_image_tag(work),
        "People": _people_dto(work),
        "Genres": list(work.genres or []),
        "GenreItems": _genre_items(list(work.genres or [])),
        "Overview": ep.overview or str(em.get("overview") or ""),
        "PremiereDate": _norm_premiere(em.get("premiere_date")),
        "CommunityRating": em.get("community_rating"),
        "RunTimeTicks": rt,
        # 集 ProductionYear 必须是本集播出年（真实 Emby 口径）；写剧首播年
        # 会让播放器不显示集播出日期（老板 2026-12-15 截图）。
        "ProductionYear": (int(str(em.get("premiere_date"))[:4])
                           if str(em.get("premiere_date") or "")[:4].isdigit() else work.year),
        # 入库时间用资源真实入库时间（同步存的 date_created），不是虚拟服首见时间
        "DateCreated": _norm_premiere(em.get("date_created")) or _fmt_emby_dt(ep.first_seen_at),
        # v3.5.25 集剧照：still_path 覆盖 11428/22441 此前从未引用，
        # 集图全是剧海报。Primary/Thumb 用剧照指纹 tag，取图端点
        # 按 still_path 拉 TMDB 剧照落盘；无剧照回退剧海报。
        "ImageTags": ({"Primary": _still_image_tag(ep), "Thumb": _still_image_tag(ep)}
                      if str(em.get("still_path") or "").strip()
                      else {"Primary": _primary_image_tag(work), "Thumb": _thumb_image_tag(work)}),
        "BackdropImageTags": [_backdrop_image_tag(work)],
        "ParentBackdropItemId": work.work_id.hex,
        "ParentBackdropImageTags": [_backdrop_image_tag(work)],
        "ParentThumbItemId": work.work_id.hex,
        "ParentThumbImageTag": _thumb_image_tag(work),
        "ParentLogoItemId": work.work_id.hex if _extra_image_tag(work, "Logo") else None,
        "ParentLogoImageTag": _extra_image_tag(work, "Logo") or None,
        "ProviderIds": ({"Tmdb": str(em["tmdb_id"])}
                        if em.get("tmdb_id") and not is_av_visible(work)
                        and getattr(work, "review_status", "") != "pending"
                        else {}),
        "SortName": f"S{ep.season_number:02d}E{ep.episode_number:02d}",
        "ParentId": sid,
        "UserData": ud,
    }
    cached_ms = _cached_recommended_sources(eid, work, ep, session=session) if (include_virtual_ms and not media_sources) else None
    if not cached_ms and not media_sources and session is not None and include_virtual_ms:
        try:
            cached_ms = _local_media_sources(session, work, ep, runtime_ticks=rt) or None
        except Exception:
            cached_ms = None
    has_res = bool(media_sources) or bool(cached_ms)
    status = _air_status(ep, has_res)
    if status == "unaired":
        dto["Tags"] = ["未播"]
        if not has_res:
            dto["LocationType"] = "Virtual"
    elif not has_res and include_virtual_ms:
        dto["LocationType"] = "Virtual"
        dto["Tags"] = ["已播缺集"] if status == "aired" else ["暂无资源"]
    if include_virtual_ms:
        if media_sources:
            dto["MediaSources"] = media_sources
        elif cached_ms:
            dto["MediaSources"] = cached_ms
        else:
            # v3.5.26 无真实线路宁缺勿造：空 MediaSources，
            # LocationType=Virtual + Tags 已标缺集/未播状态
            dto["MediaSources"] = []
        if dto["MediaSources"]:
            dto["Path"] = dto["MediaSources"][0]["Path"]
            dto["Container"] = dto["MediaSources"][0].get("Container") or "mkv"
        _bw, _bh, _bsz, _bbr = _best_ms_dims(dto["MediaSources"])
        if _bw and status != "unaired":
            dto["Width"], dto["Height"] = _bw, _bh
        if _bsz:
            dto["Size"] = _bsz
        if _bbr:
            dto["Bitrate"] = _bbr
    return {k: v for k, v in dto.items() if v is not None}


def _view_dto(cat_name: str, count: int, server_id: str, custom_id: Optional[str] = None, ctype: Optional[str] = None, level: str = "") -> Dict[str, Any]:
    cid = custom_id or _cat_id(cat_name)
    # v2.3.26 影视库封面美化：一级库必须带 ImageTags，播放器才会取我们生成的
    # 编辑排版风封面；此前为空，播放器只能自己拼随机海报（老板嫌丑的根源）。
    # 层级跟当前位置走：主映射/升主 primary 横版，合集内 secondary 竖版。
    lv = cover_level_for_key(cid, level)
    ctag = _cover_tag(cid, cover_signature(cat_name, int(count), [], smart_key=cid, level=lv), level=lv)
    return {
        "Name": cat_name,
        "ServerId": server_id,
        "Id": cid,
        "Etag": ctag,
        "Type": "CollectionFolder",
        "CollectionType": ctype or CATEGORY_COLLECTION_TYPE.get(cat_name, "mixed"),
        "IsFolder": True,
        "ChildCount": count,
        "PrimaryImageAspectRatio": cover_aspect_ratio_for_key(cid, level=lv),
        "ImageTags": {"Primary": ctag},
        "BackdropImageTags": [ctag],
        "UserData": {
            "PlaybackPositionTicks": 0,
            "PlayCount": 0,
            "IsFavorite": False,
            "Played": False,
            "Key": cid,
        },
    }


def _boxset_dto(col: Collection, count: int, server_id: str, cover_tag: str = "", parent_id: str = COL_ROOT_ID, level: str = "secondary") -> Dict[str, Any]:
    cid = f"{COL_PREFIX}{col.collection_id.hex}"
    lv = cover_level_for_key(cid, level)
    tag = _cover_tag(cid, cover_tag or cid[:12], level=lv)
    return {
        "Name": col.name,
        "ServerId": server_id,
        "Id": cid,
        "Etag": tag,
        "Type": "BoxSet",
        "LocationType": "FileSystem",
        "IsFolder": True,
        "Overview": col.description or "",
        "ChildCount": count,
        "DateCreated": _fmt_emby_dt(col.created_at),
        "ParentId": parent_id,
        "PrimaryImageAspectRatio": cover_aspect_ratio_for_key(cid, level=lv),
        "ImageTags": {"Primary": tag},
        "BackdropImageTags": [tag],
        "UserData": {
            "PlaybackPositionTicks": 0,
            "PlayCount": 0,
            "IsFavorite": False,
            "Played": False,
            "Key": cid,
        },
    }


def _collection_parent_id(name: str) -> str:
    if _is_midnight_collection_name(name):
        return _cat_id("午夜剧场")
    if name == "订阅中心":
        return SUB_ROOT_ID
    return COL_ROOT_ID


def _assigned_parent_id(session, boxset_id: str, fallback: str = COL_ROOT_ID) -> str:
    ckey = get_collection_assignments(session).get(boxset_id) or ""
    return _parent_id_for_container_key(ckey) or fallback


# ---------------- 1. 系统与认证 ----------------

@router.get("/System/Info/Public")
@router.get("/emby/System/Info/Public")
def system_info_public(request: Request):
    with Session() as s:
        sid = get_server_id(s)
    # 地址按请求 Host 动态返回：局域网连就报局域网、Tailscale 连就报 Tailscale；
    # 18097 不转发公网，WanAddress 与本次可达地址一致（播放器拼链不会指错）。
    addr = _request_base_url(request)
    mode = get_emby_mode_override()
    server_name = config.EMBY_SERVER_NAME
    if mode:
        slug = {"living_room": "regular", "normal": "full", "midnight_only": "midnight", "av_only": "AV"}[mode]
        label = {"living_room": "常规", "normal": "全库", "midnight_only": "午夜", "av_only": "AV"}[mode]
        addr = f"{addr}/{slug}"
        server_name = f"{server_name} · {label}"
    return {
        "LocalAddress": addr,
        "WanAddress": addr,
        "ServerName": server_name,
        "Version": "4.9.1.0",
        "ProductName": "Emby Server",
        "OperatingSystem": "Linux",
        "Id": sid,
        "StartupWizardCompleted": True,
    }


@router.get("/System/Info", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/System/Info", dependencies=[Depends(require_emby_auth)])
def system_info(request: Request):
    base = system_info_public(request)
    base.update({"CanSelfRestart": False, "HasUpdateAvailable": False, "SupportsLibraryMonitor": True})
    return base


@router.get("/System/Ext/ServerDomains")
@router.get("/emby/System/Ext/ServerDomains")
def system_ext_server_domains():
    # 播放器探活的扩展接口：虚拟服无多域名配置，返回空列表避免 404 弹响应错误
    return []


@router.api_route("/System/Ping", methods=["GET", "POST"])
@router.api_route("/emby/System/Ping", methods=["GET", "POST"])
def system_ping():
    return Response(content="Emby Server", media_type="text/plain")


@router.get("/Users/Public")
@router.get("/emby/Users/Public")
def users_public():
    with Session() as s:
        sid = get_server_id(s)
        _users.ensure_admin(s)
        s.commit()
        # 公开用户列表只露超级管理员，不枚举全部用户名（v2.5.12 审计中5）；
        # 其他用户在登录框手动输用户名照常登录。
        rows = s.scalars(select(VlUser).where(VlUser.enabled.is_(True),
                                              VlUser.role == "super_admin")
                         .order_by(VlUser.created_at)).all()
        return [_user_dto(sid, _users.user_public(u)) for u in rows]


@router.get("/Users", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Users", dependencies=[Depends(require_emby_auth)])
def users_list():
    # MoviePilot 等 Emby 客户端用 /Users 查查询用户（api_key 鉴权），缺失会判服务器无数据
    with Session() as s:
        sid = get_server_id(s)
    return [_user_dto(sid)]


@router.get("/Users/Query", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Users/Query", dependencies=[Depends(require_emby_auth)])
def users_query():
    with Session() as s:
        sid = get_server_id(s)
    return {"Items": [_user_dto(sid)], "TotalRecordCount": 1, "StartIndex": 0}


@router.post("/Users/AuthenticateByName")
@router.post("/emby/Users/AuthenticateByName")
async def authenticate_by_name(request: Request):
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    username = str(body.get("Username") or body.get("username") or "").strip()
    pw = str(body.get("Pw") or body.get("Password") or body.get("pw") or "")
    client_name = (re.search(r'Client="([^"]+)"', request.headers.get("x-emby-authorization", ""))
                   or re.search(r'Client="([^"]+)"', request.headers.get("authorization", ""))
                   or [None, "Vidora"])[1]
    device = request.headers.get("user-agent", "")
    def _auth_sync():
        from ..domain.auth.space_routes import legacy_emby_mode_to_space
        from ..infra.auth_store import (
            authenticate_for_space,
            ensure_super_grants,
            get_space_login_rate_limiter,
            issue_scoped_session,
        )

        _ip = request.client.host if request.client else ''
        key = f"{_ip}:{username.lower()}"
        req_space = legacy_emby_mode_to_space(get_emby_mode_override())
        _limiter = get_space_login_rate_limiter()
        if req_space is not None:
            _rl_ok, _rl_retry, _ = _limiter.check(client_ip=_ip, space=req_space, login_id=username)
            if not _rl_ok:
                raise HTTPException(
                    status_code=429,
                    detail="Too many attempts for this space",
                    headers={"Retry-After": str(_rl_retry)},
                )
        if _users.login_rate_limited(key) or _users.login_rate_limited(f"ip:{_ip}"):
            raise HTTPException(status_code=429, detail="Too many attempts")
        with Session() as s:
            admin = _users.ensure_admin(s)
            ensure_super_grants(s, admin)
            from ..core.security import is_trusted_request as _is_trusted
            if req_space is not None:
                matched = authenticate_for_space(
                    s,
                    req_space,
                    username,
                    pw,
                    allow_empty_password=_is_trusted(request),
                )
                if matched is None:
                    s.commit()
                    _limiter.record_failure(client_ip=_ip, space=req_space, login_id=username)
                    _users.note_login_failure(key)
                    _users.note_login_failure(f"ip:{_ip}")
                    raise HTTPException(status_code=401, detail="Invalid username or password")
                u, _grant = matched
                _limiter.clear_success(client_ip=_ip, space=req_space, login_id=username)
                _users.clear_login_failures(key)
                token = issue_scoped_session(s, u, req_space, kind="emby", device=device)
            else:
                u = _users.authenticate(s, username, pw,
                                        allow_empty_password=_is_trusted(request))
                if u is None:
                    s.commit()
                    _users.note_login_failure(key)
                    _users.note_login_failure(f"ip:{_ip}")
                    raise HTTPException(status_code=401, detail="Invalid username or password")
                _users.clear_login_failures(key)
                token = _users.create_session(s, u, kind="emby", device=device)
            pub = _users.user_public(u)
            sid = get_server_id(s)
            s.commit()
        return sid, pub, token
    sid, pub, token = await run_in_threadpool(_auth_sync)
    user = _user_dto(sid, pub)
    return {
        "User": user,
        "SessionInfo": {
            "PlayState": {"CanSeek": False, "IsPaused": False, "IsMuted": False},
            "Id": uuid.uuid4().hex,
            "UserId": user["Id"],
            "UserName": user["Name"],
            "Client": client_name,
            "ServerId": sid,
        },
        "AccessToken": token,
        "ServerId": sid,
    }


@router.get("/Users/Me", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Users/Me", dependencies=[Depends(require_emby_auth)])
@router.get("/Users/{user_id}", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Users/{user_id}", dependencies=[Depends(require_emby_auth)])
def get_user(user_id: str = EMBY_USER_ID):
    with Session() as s:
        sid = get_server_id(s)
    return _user_dto(sid)


# ---------------- 2. 自动分类虚拟媒体库 + 自定义片单合集库 ----------------

AV_CAT_PREFIX = "av_cat_"
AV_GRP_PREFIX = "av_grp_"


def _av_cat_name(item_id: str):
    if not str(item_id).startswith(AV_CAT_PREFIX):
        return None
    try:
        from ..domain.av.classifier import AV_VIRTUAL_LIBRARIES
        idx = int(str(item_id)[len(AV_CAT_PREFIX):])
        return AV_VIRTUAL_LIBRARIES[idx] if 0 <= idx < len(AV_VIRTUAL_LIBRARIES) else None
    except Exception:
        return None


def _av_grp(item_id: str):
    if not str(item_id).startswith(AV_GRP_PREFIX):
        return None
    try:
        from ..domain.av.classifier import AV_CATEGORY_TREE
        idx = int(str(item_id)[len(AV_GRP_PREFIX):])
        return AV_CATEGORY_TREE[idx] if 0 <= idx < len(AV_CATEGORY_TREE) else None
    except Exception:
        return None


def _av_sub_work_ids(session, dead: set) -> List[uuid.UUID]:
    """v3.5.76：AV 订阅中心成员（读取 AVDB 缓存订阅，按番号匹配本地已入库可播 AV 作品，
    排除墓碑与待审核，按入库时间倒序），供 /AV/emby/ 订阅中心主映射与映射设置页共用。"""
    try:
        from ..services.avdb_sync import get_cached_avdb_subscriptions
        from ..models.schema import AvWorkMeta as _AvSubM

        sub_view = get_cached_avdb_subscriptions(session)
        items = sub_view.get("items") or []
        codes = {
            str(it.get("number") or "").strip().upper()
            for it in items
            if str(it.get("number") or "").strip()
        }
        if not codes:
            return []
        rows = session.scalars(
            select(Work.work_id)
            .join(_AvSubM, _AvSubM.work_id == Work.work_id)
            .where(
                Work.merged_into_work_id.is_(None),
                Work.review_status != "pending",
                _av_work_cond(),
                _AvSubM.is_playable.is_(True),
                _AvSubM.canonical_code.in_(codes),
            )
            .order_by(desc(Work.created_at), desc(Work.work_id))
        ).all()
        seen: set = set()
        out: List[uuid.UUID] = []
        for wid in rows:
            if wid not in dead and wid not in seen:
                seen.add(wid)
                out.append(wid)
        return out
    except Exception:
        return []


def _av_views_response(session, sid: str) -> Dict[str, Any]:
    """v3.5.76 AV 首页主映射与常规完全对齐：
    追看 → 我的 → 订阅中心（AVDB 已入库可播平铺）→ 自定义片单（0 自动隐藏）→ 6 大业务分类 → 二级升主 → 待审核。
    顺序/显隐/改名/平铺-合集全部跟 av_only 映射设置联动；删掉临时「精选番号」。"""
    from ..domain.av.classifier import AV_CATEGORY_TREE, AV_VIRTUAL_LIBRARIES
    from ..infra.av_store import count_av_categories
    from ..db.session import get_emby_views_settings as _gevs, mapping_display_name as _mdn
    vcfg = _gevs(session, mode="av_only")
    hidden = set(vcfg.get("hidden") or [])
    order = {n: i for i, n in enumerate(vcfg.get("order") or [])}
    dmodes = dict(vcfg.get("display_modes") or {})
    _dead_av = _active_tombstone_work_ids(session)
    _want_cats = [g for g, _ in AV_CATEGORY_TREE]
    for pid in vcfg.get("promoted_boxsets") or []:
        _cn = _av_cat_name(str(pid))
        if _cn:
            _want_cats.append(_cn)
    _cnt_map = count_av_categories(session, _want_cats, zh_sub_group="日系 AV", fold_series=True)
    items = []

    # 1. 追看 / 我的 / 订阅中心 / 自定义片单（对齐常规一级功能入口）
    if "追看" not in hidden and TRACK_ROOT_ID not in hidden:
        _tm = dmodes.get("追看", "boxsets")
        _tc = len(_root_boxsets(session, sid, _dead_av, TRACK_ROOT_ID) or []) if _tm == "boxsets" else len(_parent_work_ids(session, _dead_av, TRACK_ROOT_ID) or [])
        _tdto = _view_dto(_mdn(vcfg, "追看", "追看"), int(_tc), sid, custom_id=TRACK_ROOT_ID, ctype="boxsets" if _tm == "boxsets" else "mixed", level="primary")
        _tdto["_rank"] = order.get("追看", 1)
        items.append(_tdto)
    if "我的" not in hidden and MINE_ROOT_ID not in hidden:
        _mm = dmodes.get("我的", "boxsets")
        _mc = len(_root_boxsets(session, sid, _dead_av, MINE_ROOT_ID) or []) if _mm == "boxsets" else len(_parent_work_ids(session, _dead_av, MINE_ROOT_ID) or [])
        _mdto = _view_dto(_mdn(vcfg, "我的", "我的"), int(_mc), sid, custom_id=MINE_ROOT_ID, ctype="boxsets" if _mm == "boxsets" else "mixed", level="primary")
        _mdto["_rank"] = order.get("我的", 2)
        items.append(_mdto)
    if "订阅中心" not in hidden and SUB_ROOT_ID not in hidden:
        _sc = len(_av_sub_work_ids(session, _dead_av))
        if _sc > 0:
            _sdto = _view_dto(_mdn(vcfg, "订阅中心", "订阅中心"), int(_sc), sid, custom_id=SUB_ROOT_ID, ctype="mixed", level="primary")
            _sdto["_rank"] = order.get("订阅中心", 3)
            items.append(_sdto)
    if "自定义片单" not in hidden and "我的片单" not in hidden and COL_ROOT_ID not in hidden:
        _cm = dmodes.get("自定义片单", "boxsets")
        _cc = len(_root_boxsets(session, sid, _dead_av, COL_ROOT_ID) or []) if _cm == "boxsets" else len(_parent_work_ids(session, _dead_av, COL_ROOT_ID) or [])
        if _cc > 0:
            _cdto = _view_dto(_mdn(vcfg, "自定义片单", "自定义片单"), int(_cc), sid, custom_id=COL_ROOT_ID, ctype="boxsets" if _cm == "boxsets" else "mixed", level="primary")
            _cdto["_rank"] = order.get("自定义片单", 4)
            items.append(_cdto)

    # 2. AV 6 大业务分类
    for idx, (gname, kids) in enumerate(AV_CATEGORY_TREE):
        cnt = int(_cnt_map.get(gname) or 0)
        if cnt <= 0 or gname in hidden or f"{AV_GRP_PREFIX}{idx:02d}" in hidden:
            continue
        dm = dmodes.get(gname, "boxsets")
        _av_ctype = ("mixed" if gname in ("日系 AV", "欧美成人") else "boxsets") if dm == "boxsets" else "movies"
        dto = _view_dto(_mdn(vcfg, gname, gname), cnt, sid,
                        custom_id=f"{AV_GRP_PREFIX}{idx:02d}",
                        ctype=_av_ctype,
                        level="primary")
        dto["_rank"] = order.get(gname, 20 + idx)
        items.append(dto)

    # 3. 二级升主（支持 av_cat_* 以及追看/我的/自定义片单下的子片单升主）
    _seen_av_names = {it["Name"] for it in items}
    _prom_ids = list(vcfg.get("promoted_boxsets") or [])
    _non_cat_prom = [str(p) for p in _prom_ids if str(p) and not str(p).startswith("av_cat_")]
    _non_cat_map = {}
    if _non_cat_prom:
        for _ckey, _pname in (("track", "追看"), ("mine", "我的"), ("my", "自定义片单")):
            for _bs in _root_boxsets_all_for_container(session, sid, _dead_av, _ckey) or []:
                _bid = str(_bs.get("Id") or "")
                if _bid in _non_cat_prom and _bid not in _non_cat_map:
                    _bcopy = dict(_bs)
                    _bcopy["_promoted_parent"] = _pname
                    _non_cat_map[_bid] = _bcopy
    for pid in _prom_ids:
        pid_s = str(pid)
        if pid_s in hidden:
            continue
        cname = _av_cat_name(pid_s)
        if cname:
            cidx = AV_VIRTUAL_LIBRARIES.index(cname)
            cnt = int(_cnt_map.get("日系 AV|zh") or 0) if cname == "中文字幕" else int(_cnt_map.get(cname) or 0)
            if cnt <= 0:
                continue
            dto = _view_dto(_mdn(vcfg, f"av_cat_{cidx:02d}", cname), cnt, sid,
                            custom_id=f"av_cat_{cidx:02d}", ctype="movies",
                            level="primary")
            parent = next((g for g, kids in AV_CATEGORY_TREE if cname in kids), "")
            dto["_rank"] = order.get(f"av_cat_{cidx:02d}", order.get(parent, 20) + 0.5)
            items.append(dto)
        elif pid_s in _non_cat_map:
            _bs = _non_cat_map[pid_s]
            _par = str(_bs.get("_promoted_parent") or "")
            _bname = str(_bs.get("Name") or "")
            if not _bname or _bname in hidden:
                continue
            _disp, _ = _promoted_disp_name(_par, _bname, _seen_av_names)
            _seen_av_names.add(_disp)
            _bcnt = int(_bs.get("ChildCount") or 0)
            if _bcnt <= 0:
                continue
            dto = _view_dto(_mdn(vcfg, pid_s, _disp), _bcnt, sid, custom_id=pid_s, ctype="mixed", level="primary")
            dto["_rank"] = order.get(pid_s, order.get(_bname, order.get(_par, 10) + 0.5))
            items.append(dto)

    # 4. AV 待审核入口（0 隐藏）
    if "待审核" not in hidden and PENDING_ID not in hidden:
        _pend_cnt = len(_parent_work_ids(session, _dead_av, PENDING_ID) or [])
        if _pend_cnt > 0:
            dto = _view_dto(_mdn(vcfg, PENDING_ID, "待审核"), _pend_cnt, sid,
                            custom_id=PENDING_ID, ctype="mixed",
                            level="primary")
            dto["_rank"] = order.get(PENDING_ID, order.get("待审核", 90))
            items.append(dto)
    items.sort(key=lambda x: x.pop("_rank"))
    return {"Items": items, "TotalRecordCount": len(items)}


def _av_group_boxsets(session, sid: str, grp_id: str):
    grp = _av_grp(grp_id)
    if not grp:
        return []
    from ..domain.av.classifier import AV_VIRTUAL_LIBRARIES
    from ..infra.av_store import count_av_categories
    from ..db.session import get_emby_views_settings as _gevs
    vcfg = _gevs(session, mode="av_only")
    cfg = (vcfg.get("sublist_settings") or {}).get(grp_id) or {}
    hset = set(cfg.get("hidden") or [])
    rank = {x: i for i, x in enumerate(cfg.get("order") or [])}
    promoted = set(vcfg.get("promoted_boxsets") or [])
    # v3.5.71 性能优化：单次轻量扫描算出组内全部二级计数（替代 7 次全表 ORM 扫描，提速 5-10 倍）
    _cnt_map = count_av_categories(session, list(grp[1]), zh_sub_group=grp[0], fold_series=True)
    out = []
    for kname in grp[1]:
        cnt = int(_cnt_map.get(f"{grp[0]}|zh") or 0) if (kname == "中文字幕" and grp[0] == "日系 AV") else int(_cnt_map.get(kname) or 0)
        cid = f"av_cat_{AV_VIRTUAL_LIBRARIES.index(kname):02d}"
        if cnt <= 0 or cid in hset or cid in promoted:
            continue
        dto = _view_dto(kname, cnt, sid, custom_id=cid, ctype="movies", level="secondary")
        dto["Type"] = "BoxSet"; dto["ParentId"] = grp_id; dto["IsFolder"] = True
        dto["_rank"] = rank.get(cid, 99)
        out.append(dto)
    out.sort(key=lambda x: x.pop("_rank"))
    return out


@router.get("/Users/{user_id}/Views", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Users/{user_id}/Views", dependencies=[Depends(require_emby_auth)])
def user_views(user_id: str):
    # v3.5.26 Views 响应缓存：30s TTL + SWR 单飞（此前每请求
    # 现算 0.45-1.43s）；结构性写经 invalidate_response_cache
    # 全清，轻操作 30s 内计数至多滞后一档。键含空间覆盖与
    # 用户（get_cached_response 自动加用户前缀），不串空间/用户。
    import copy as _copy
    _key = f"emby-views:{get_emby_mode_override() or 'stored'}:{user_id}"
    return _copy.deepcopy(get_cached_response(
        _key, lambda: _user_views_uncached(user_id), ttl=30.0))


def _user_views_uncached(user_id: str):
    if get_emby_mode_override() == "av_only":
        with Session() as s:
            return _av_views_response(s, get_server_id(s))
    alive_all, _by_id, dead = get_alive_works_snapshot()
    with Session() as s:
        sid = get_server_id(s)
        vcfg = get_emby_views_settings(s)
        mm = str(vcfg.get("midnight_mode") or "normal")
        _wq = _watch_queue(s)
        _wqc = queue_counts(_wq)

        # v2.3.75：分类计数含待观看/未入库，与 Web 侧边栏同口径
        counts: Dict[str, int] = {}
        fine_counts: Dict[str, int] = {}
        for w in alive_all:
            # v3.5.23 计数成员同口径：此前全库计数，常规大类 ChildCount
            # 含午夜/AV/待审核虚高，与点进去成员数对不上
            if not _mode_allows_work(w, s):
                continue
            cname = str(w.primary_category or "其他剧集")
            counts[cname] = counts.get(cname, 0) + 1
            fname = work_fine_view_name(w)
            fine_counts[fname] = fine_counts.get(fname, 0) + 1

        gran = str(vcfg.get("granularity") or "fine")
        dmodes = dict(vcfg.get("display_modes") or {})
        promoted_ids = list(vcfg.get("promoted_boxsets") or [])

        my_cnt = len(_root_boxsets(s, sid, dead, COL_ROOT_ID) or [])
        track_sub_cnt = len(_root_boxsets(s, sid, dead, TRACK_ROOT_ID) or [])
        mine_sub_cnt = len(_root_boxsets(s, sid, dead, MINE_ROOT_ID) or [])
        track_mode = dmodes.get("追看", "boxsets")
        mine_mode = dmodes.get("我的", "boxsets")
        custom_mode = dmodes.get("自定义片单", "boxsets")
        track_cnt = track_sub_cnt if track_mode == "boxsets" else len(_parent_work_ids(s, dead, TRACK_ROOT_ID) or [])
        mine_cnt = mine_sub_cnt if mine_mode == "boxsets" else len(_parent_work_ids(s, dead, MINE_ROOT_ID) or [])
        custom_cnt = my_cnt if custom_mode == "boxsets" else len(_parent_work_ids(s, dead, COL_ROOT_ID) or [])
        sub_mode = dmodes.get("订阅中心", "boxsets")
        if mm == "midnight_only":
            sub_mode = "flat"  # v2.5.83 午夜订阅平铺，不进分组/日历合集
        sub_cnt = len(_sub_groups(s).get("all") or []) if sub_mode == "flat" else len(_root_boxsets(s, sid, dead, SUB_ROOT_ID) or [])
        mid_mode = dmodes.get("午夜剧场", "boxsets")
        mid_cnt = fine_counts.get("午夜剧场", 0) if mid_mode == "flat" else len(_root_boxsets(s, sid, dead, _cat_id("午夜剧场")) or [])
        cn_mov_mode = dmodes.get("华语电影", "flat")
        cn_mov_box_cnt = len(_root_boxsets(s, sid, dead, _fine_view_id("华语电影")) or []) if cn_mov_mode == "boxsets" else 0
        for_mov_mode = dmodes.get("外语电影", "flat")
        for_mov_box_cnt = len(_root_boxsets(s, sid, dead, _fine_view_id("外语电影")) or []) if for_mov_mode == "boxsets" else 0
        promoted_map = _promoted_boxset_map(s, sid, dead, promoted_ids)

    try:
        _cal = subscription_calendar()
    except Exception:
        _cal = {"today": [], "days": [[] for _ in range(7)]}

    # v2.3.53 默认主映射只有左侧一级菜单：追看 → 我的 → 订阅中心 → 自定义片单
    # → 智能媒体库八大类（共 12 项）；二级收在各自一级合集内，老板可升主
    default_items = [
        _view_dto("追看", int(track_cnt), sid, custom_id=TRACK_ROOT_ID, ctype="boxsets" if track_mode == "boxsets" else "mixed"),
        _view_dto("我的", int(mine_cnt), sid, custom_id=MINE_ROOT_ID, ctype="boxsets" if mine_mode == "boxsets" else "mixed"),
        _view_dto("订阅中心", int(sub_cnt), sid, custom_id=SUB_ROOT_ID, ctype="mixed" if sub_mode == "flat" else "boxsets"),
        _view_dto("自定义片单", int(custom_cnt), sid, custom_id=COL_ROOT_ID, ctype="boxsets" if custom_mode == "boxsets" else "mixed"),
    ]

    if gran == "coarse":
        top_counts: Dict[str, int] = {}
        for cat_name, cnt_val in counts.items():
            tg = category_top_group(cat_name)
            top_counts[tg] = top_counts.get(tg, 0) + cnt_val
        for grp in PRIMARY_TOP_GROUPS:
            gcnt = int(top_counts.get(grp, 0))
            if grp == "午夜剧场":
                if gcnt > 0:
                    default_items.append(_view_dto(
                        "午夜剧场", int(mid_cnt), sid,
                        custom_id=_cat_id("午夜剧场"),
                        ctype="movies" if mid_mode == "flat" else "boxsets",
                    ))
            elif gcnt > 0:
                # v2.3.25 大类双形态：boxsets 进库按地区分子片单，flat 直接平铺全部作品
                _grp_mode = dmodes.get(grp, "boxsets")
                if _grp_mode == "boxsets":
                    with Session() as _s_top:
                        _sub_cnt = len(_root_boxsets(_s_top, sid, dead, _top_group_id(grp)) or [])
                    default_items.append(_view_dto(grp, int(_sub_cnt), sid, custom_id=_top_group_id(grp), ctype="boxsets"))
                else:
                    default_items.append(_view_dto(grp, gcnt, sid, custom_id=_top_group_id(grp), ctype=TOP_GROUP_CTYPE.get(grp, "mixed")))
    else:
        for _key, fname, base_ctype, _desc in FINE_VIEWS:
            fcnt = int(fine_counts.get(fname, 0))
            if fcnt <= 0:
                continue
            if fname == "午夜剧场":
                default_items.append(_view_dto(
                    fname, int(mid_cnt), sid,
                    custom_id=_cat_id("午夜剧场"),
                    ctype="movies" if mid_mode == "flat" else "boxsets",
                ))
            elif fname == "华语电影" and cn_mov_mode == "boxsets":
                default_items.append(_view_dto(fname, int(cn_mov_box_cnt), sid, custom_id=_fine_view_id(fname), ctype="boxsets"))
            elif fname == "外语电影" and for_mov_mode == "boxsets":
                default_items.append(_view_dto(fname, int(for_mov_box_cnt), sid, custom_id=_fine_view_id(fname), ctype="boxsets"))
            else:
                default_items.append(_view_dto(fname, fcnt, sid, custom_id=_fine_view_id(fname), ctype=base_ctype))

    # 二级升主：任意合集子片单提升到主映射首页，只显二级本名不带一级前缀（v2.3.78 老板定）
    seen_names = {it["Name"] for it in default_items}
    for pid in promoted_ids:
        bs = promoted_map.get(pid)
        if not bs:
            continue
        parent = str(bs.get("_promoted_parent") or "")
        disp_name, old_name = _promoted_disp_name(parent, bs["Name"], seen_names)
        if disp_name in seen_names:
            continue
        seen_names.add(disp_name)
        _it = _view_dto(disp_name, int(bs.get("ChildCount") or 0), sid, custom_id=bs["Id"], ctype="mixed", level="primary")
        _it["_promoted_parent"] = parent
        _it["_promoted_old_name"] = old_name
        default_items.append(_it)

    # v2.5.83 待审核主映射平铺：pending>0 才出现，0 隐藏；客厅模式不露
    # v3.5.23 待审核按空间：午夜只数午夜待审核、全库数非 AV 待审核，
    # 常规/AV 不露（AV 待审核不进常规/午夜入口）
    if mm == "midnight_only":
        _pending_cnt = sum(1 for w in alive_all
                           if getattr(w, "review_status", "") == "pending"
                           and is_midnight_visible(w))
    elif mm == "normal":
        from ..services.classifier import is_av_visible as _is_av_p
        _pending_cnt = sum(1 for w in alive_all
                           if getattr(w, "review_status", "") == "pending"
                           and not _is_av_p(w))
    else:
        _pending_cnt = 0
    if _pending_cnt > 0 and mm != "living_room":
        default_items.append(_view_dto(
            "待审核", int(_pending_cnt), sid, custom_id=PENDING_ID,
            ctype="mixed", level="primary"))
    # v2.5.83 主映射无资源隐藏：ChildCount<=0 的主映射不下发播放器
    default_items = [it for it in default_items
                     if int(it.get("ChildCount") or 0) > 0]
    # 应用播放器午夜模式（客厅隐藏 / 共存 / 纯午夜）与自定义显隐排序
    mm = str(vcfg.get("midnight_mode") or "normal")
    hidden_set = set(vcfg.get("hidden") or [])
    order_list = list(vcfg.get("order") or [])
    order_rank = {name: idx for idx, name in enumerate(order_list)}
    def _is_midnight_item(it):
        return it["Name"] == "午夜剧场" or it.get("_promoted_parent") == "午夜剧场" or it["Name"].startswith("午夜剧场 · ")

    def _is_hidden(it):
        return bool({it["Name"], it.get("_promoted_old_name"), it.get("Id")} & hidden_set)

    if mm == "midnight_only":
        visible = [
            it for it in default_items
            if not _is_hidden(it) and (
                _is_midnight_item(it)
                or it["Name"] == "待审核"
                or _promoted_in_midnight(it.get("_promoted_parent"))
                or (it["Name"] in ("追看", "我的", "订阅中心") and int(it.get("ChildCount") or 0) > 0)
            )
        ]
    else:
        visible = [it for it in default_items
                   if not _is_hidden(it)
                   and not (mm == "living_room" and _is_midnight_item(it))]
    if order_rank:
        visible.sort(key=lambda it: (_mapping_order_rank(
            (it.get("Id"), it["Name"], it.get("_promoted_old_name")),
            it.get("_promoted_parent"), order_rank), default_items.index(it)))
    for it in visible:
        _rk = it["Id"] if "_promoted_parent" in it else it["Name"]
        it["Name"] = mapping_display_name(vcfg, _rk, it["Name"])
        it.pop("_promoted_parent", None)
        it.pop("_promoted_old_name", None)
    return {"Items": visible, "TotalRecordCount": len(visible)}


def _smart_boxsets(session, server_id: str, dead: set) -> List[Dict[str, Any]]:
    """根据「百看不厌」中的 10 分殿堂 + 预设/自定义场景标签，自动生成零维护 Emby 智能 BoxSet 合集（空集不显示）。"""
    stmt = (
        select(Work)
        .where(Work.merged_into_work_id.is_(None), *_rewatch_cond(session))
        .order_by(desc(Work.personal_rating).nullslast(), desc(Work.rewatch_count), desc(Work.rating).nullslast())
    )
    if dead:
        stmt = stmt.where(Work.work_id.not_in(dead))
    rw_works = _users.personalize_works(session, list(session.scalars(stmt).all()))
    if not rw_works:
        return []
    # 动态汇总预设 + 用户自定义场景标签，保持顺序且不遗漏
    ordered_defs: List[Tuple[str, str]] = list(SMART_SCENE_DEFS)
    known_keys = {k for k, _ in ordered_defs}
    for w in rw_works:
        for tg in (w.personal_tags or []):
            tgs = str(tg).strip()
            if tgs and tgs not in known_keys:
                known_keys.add(tgs)
                ordered_defs.append((tgs, tgs))

    out: List[Dict[str, Any]] = []
    for key, label in ordered_defs:
        if key == "ten":
            matched = [w for w in rw_works if w.personal_rating == 10]
        else:
            matched = [w for w in rw_works if key in (w.personal_tags or [])]
        if not matched:
            continue
        cid = f"{SMART_COL_PREFIX}{key}"
        ctag = _cover_tag(cid, cover_signature(label, len(matched), [w.work_id.hex[:8] for w in matched[:4]], smart_key=key, level="secondary"), level="secondary")
        out.append(
            {
                "Name": label,
                "ServerId": server_id,
                "Id": cid,
                "Etag": ctag,
                "Type": "BoxSet",
                "LocationType": "FileSystem",
                "IsFolder": True,
                "Overview": f"智能动态合集：{label}（随评分与重刷标签自动维护）",
                "ChildCount": len(matched),
                "DateCreated": _fmt_emby_dt(matched[0].updated_at or utcnow()),
                "ParentId": COL_ROOT_ID,
                "PrimaryImageAspectRatio": 0.6666667,
                "ImageTags": {"Primary": ctag},
                "BackdropImageTags": [ctag],
                "UserData": {"PlaybackPositionTicks": 0, "PlayCount": 0, "IsFavorite": False, "Played": False, "Key": cid},
            }
        )
    return out


def _calendar_data() -> Dict[str, Any]:
    if not _users.is_privileged():
        return {"today": [], "days": [[] for _ in range(7)],
                "weekday_labels": ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]}
    try:
        return subscription_calendar()
    except Exception:
        return {"today": [], "days": [[] for _ in range(7)], "weekday_labels": ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]}


def _filter_sub_ids_by_mode(session, ids, adult_mode: Optional[str] = None):
    """订阅类 ID 按来源标记分档过滤（v2.5.9），无订阅记录按大类回退。

    v3.5.23：AV 空间订阅/日历恒空；AV 作品永不进常规/午夜订阅与
    播出日历（此前 FC2 等 AV 大类被 subscription_scope 判 regular
    泄漏进常规日历）；作品不存在/已合并的 ID 一并剔除，计数与成员同口径。
    """
    _mode = _rewatch_adult_mode(session, adult_mode)
    parsed = []
    seen = set()
    for raw in ids or []:
        wid = raw if isinstance(raw, uuid.UUID) else _parse_uuid_hex(str(raw or ""))
        if wid and wid not in seen:
            seen.add(wid)
            parsed.append(wid)
    if not parsed or session is None:
        return parsed if _mode != "av" else []
    if _mode == "av":
        return []
    from ..models.schema import SubscriptionIntent
    from ..services.classifier import is_av_visible as _is_av_sub
    _intents = {wid: detail for wid, detail in session.execute(
        select(SubscriptionIntent.work_id, SubscriptionIntent.detail)
        .where(SubscriptionIntent.work_id.in_(parsed),
               SubscriptionIntent.status != "ended")).all()}
    _works = {w.work_id: w for w in session.scalars(
        select(Work).where(Work.work_id.in_(parsed),
                           Work.merged_into_work_id.is_(None))).all()}
    out = []
    for wid in parsed:
        w = _works.get(wid)
        if w is None or _is_av_sub(w):
            continue
        if _mode == "all":
            out.append(wid)
        elif (subscription_scope(_intents.get(wid) or {},
                                 w.primary_category or "") == "midnight") == (_mode == "only"):
            out.append(wid)
    return out


def _calendar_work_ids(parent_id: str, session=None) -> List[uuid.UUID]:
    """今日更新 / 播出日历某天子片单的作品 ID（保持日历顺序）。"""
    cal = _calendar_data()
    if parent_id == SUB_TODAY_ID:
        rows = cal.get("today") or []
    elif parent_id.startswith(CAL_DAY_PREFIX):
        try:
            idx = int(parent_id[len(CAL_DAY_PREFIX):])
        except ValueError:
            return []
        rows = (cal.get("days") or [[] for _ in range(7)])[idx] if 0 <= idx < 7 else []
    else:
        return []
    out = []
    for r in rows:
        wid = _parse_uuid_hex(str(r.get("work_id") or ""))
        if wid:
            out.append(wid)
    return _filter_sub_ids_by_mode(session, out) if session is not None else out


def _calendar_boxsets(server_id: str, session=None) -> List[Dict[str, Any]]:
    """播出日历媒体库内的 7 个子片单：周一到周日，自动整理、空天也显示。"""
    cal = _calendar_data()
    labels = cal.get("weekday_labels") or ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    days = cal.get("days") or [[] for _ in range(7)]
    out = []
    base_dt = utcnow()
    for idx in range(7):
        rows = days[idx] if idx < len(days) else []
        if session is not None:
            allowed = {wid.hex for wid in _filter_sub_ids_by_mode(
                session, [r.get("work_id") for r in rows])}
            rows = [r for r in rows
                    if str(r.get("work_id") or "").replace("-", "") in allowed]
        label = labels[idx]
        cid = f"{CAL_DAY_PREFIX}{idx}"
        ctag = _cover_tag(cid, cover_signature(label, len(rows), [str(r.get("work_id") or "")[:8] for r in rows[:4]], smart_key=cid, level="secondary"), level="secondary")
        out.append({
            "Name": label,
            "SortName": f"{idx + 1:03d}_{label}",
            "IndexNumber": idx + 1,
            "ServerId": server_id,
            "Id": cid,
            "Etag": ctag,
            "Type": "BoxSet",
            "LocationType": "FileSystem",
            "IsFolder": True,
            "Overview": f"播出日历子片单：{labels[idx]}播出的追更剧（订阅中心自动整理）",
            "ChildCount": len(rows),
            "DateCreated": _fmt_emby_dt(base_dt - timedelta(minutes=idx)),
            "ParentId": CAL_ROOT_ID,
            "PrimaryImageAspectRatio": 0.6666667,
            "ImageTags": {"Primary": ctag},
            "BackdropImageTags": [ctag],
            "UserData": {"PlaybackPositionTicks": 0, "PlayCount": 0, "IsFavorite": False, "Played": False, "Key": cid},
        })
    return out




# ---------------- v1.9.15 媒体库映射：合集库子片单（读时现算自动维护） ----------------

def _generic_boxset(cid: str, name: str, count: int, parent_id: str, server_id: str,
                    overview: str = "", sample_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    ctag = _cover_tag(cid, cover_signature(name, int(count), [str(x)[:8] for x in (sample_ids or [])[:4]],
                           smart_key=cid, level="secondary"), level="secondary")
    return {
        "Name": name,
        "ServerId": server_id,
        "Id": cid,
        "Etag": ctag,
        "Type": "BoxSet",
        "LocationType": "FileSystem",
        "IsFolder": True,
        "Overview": overview,
        "ChildCount": int(count),
        "DateCreated": _fmt_emby_dt(utcnow()),
        "ParentId": parent_id,
        "PrimaryImageAspectRatio": 0.6666667,
        "ImageTags": {"Primary": ctag},
        "BackdropImageTags": [ctag],
        "UserData": {"PlaybackPositionTicks": 0, "PlayCount": 0, "IsFavorite": False,
                     "Played": False, "Key": cid},
    }


def _alive_works(session, dead: set) -> List[Work]:
    # 复用进程级 60s SWR 只读快照（写操作即时失效），避免每次请求全表扫描 works（~360ms）
    alive, _by_id, snap_dead = get_alive_works_snapshot()
    if dead == snap_dead or not dead:
        return alive if not dead or dead == snap_dead else [w for w in alive if w.work_id not in dead]
    return [w for w in alive if w.work_id not in dead]


def _playable_ids(session) -> set:
    ids = set(session.scalars(
        select(ResourceVersion.work_id).where(
            ResourceVersion.availability == "current", ResourceVersion.work_id.is_not(None)
        ).distinct()
    ).all())
    ids.update(session.scalars(
        select(IntakeRecord.work_id).where(IntakeRecord.intake_kind == "emby_favorite")
    ).all())
    return ids


def _dyn_works(session, dead: set, key: str,
               adult_mode: Optional[str] = None) -> List[Work]:
    """动态项成员：百看不厌 / 影视收藏 / 人物收藏（不进我的片单，直达解析用）；智能场景定义保留不恢复。
    百看不厌/影视收藏跟随三态模式（全库含午夜 / 常规隔离 / 纯午夜只看
    午夜子集，v2.5.9 与 Web 同口径）；人物收藏在播放器隐藏，人物作品
    按三地址严格隔离（Web 人物全部作品三档一致，不受此限）。
    与 Web 计数全对齐（含未入库 intent，老板 2026-12-14 定 B 方案）；
    v2.3.75 未入库全部显示，智能场景仅「可播高分」「最近入库」按定义排除未入库。"""
    alive = _alive_works(session, dead)
    # v3.5.23 成员统一过空间判定：常规不含 AV/午夜/待审核，AV 只含 AV，
    # 午夜只含午夜（此前只二分午夜/非午夜，AV 串进常规、常规+午夜串进 AV）
    _allow = _dyn_member_filter(session, adult_mode)
    if key == "rewatch":
        works = [w for w in alive if _allow(w)]
        matched = [w for w in works if w.rewatch_worthy or int(w.personal_rating or 0) >= 9]
        matched.sort(key=lambda w: (-(w.personal_rating or 0), -(w.rewatch_count or 0),
                                    -(w.rating or 0)))
        return matched
    # 人物作品/收藏/智能场景一律按生效空间过滤（v3.5.12 + v3.5.23）
    works = [w for w in alive if _allow(w)]
    if key == "favorites":
        # 影视收藏：真收藏（want 只进待观看，v2.5.23），与 Web 同口径
        from ..services.watch_queue import is_loved_favorite as _is_loved
        matched = [w for w in works if _is_loved(w)]
        matched.sort(key=lambda w: w.last_seen_at or utcnow(), reverse=True)
        return matched
    if key.startswith("person_"):
        phash = key[len("person_"):]
        name = ""
        for p in _fav_persons(session):
            nm = str(p.get("name") or "").strip()
            if nm and _det_id("person", nm)[:16] == phash:
                name = nm
                break
        if not name:
            return []
        _amap = _av_meta_map(session, works)
        matched = [w for w in works
                   if name.lower() in {n.lower() for n in
                                       _person_names_of_work(w, _amap.get(w.work_id))}]
        matched.sort(key=lambda w: (-(w.rating or 0), -(w.year or 0)))
        return matched
    if key in ("playable_high", "recent"):
        works = [w for w in works if w.asset_status != "intent"]
    rule = next((r for k, _label, _desc, r in SMART_DYN_DEFS if k == key), None)
    if rule is None:
        return []
    playable = _playable_ids(session) if rule.get("playable") else set()
    matched = [w for w in works
               if evaluate_rule(w, rule, playable=(w.work_id in playable) if rule.get("playable") else None)]
    if key == "recent":
        matched.sort(key=lambda w: w.last_seen_at or utcnow(), reverse=True)
    elif key in ("90min", "120min"):
        from ..services.insights import runtime_minutes
        matched.sort(key=lambda w: (runtime_minutes(w) or 9999, -(w.rating or 0)))
    else:
        matched.sort(key=lambda w: (-(w.rating or 0), -(w.year or 0)))
    return matched


def _custom_collections(session):
    rows = session.execute(
        select(Collection, func.count(CollectionItem.id))
        .outerjoin(CollectionItem, Collection.collection_id == CollectionItem.collection_id)
        .group_by(Collection.collection_id)
        .order_by(desc(Collection.updated_at))
    ).all()
    _u = _users.current_user()
    def _visible(c):
        # P1-6 fail-closed：匿名一律不可见存量片单（与 routes 同口径）
        if _u is None:
            return False
        if _u.get("role") == "super_admin":
            return c.owner_user_id is None or str(c.owner_user_id) == str(_u.get("user_id"))
        return str(c.owner_user_id) == str(_u.get("user_id"))
    # v2.5.19：情色高分不再写死排除，归属可手动改（默认午夜，手动 my 移回我的片单）
    return [(c, int(cnt)) for c, cnt in rows
            if _visible(c)
            and c.name not in MOVED_COLLECTION_NAMES]


def _eval_user_smart_playlist(session, dead: set, rule: Dict[str, Any]) -> List[Work]:
    """实时计算用户保存的动态智能规则片单（与 Web 端共用 smart_playlists 引擎）。"""
    return eval_smart_playlist_works(session, _alive_works(session, dead), rule)


def _custom_boxsets(session, server_id: str, dead: set, parent_id: str,
                    container_key: str = "") -> List[Dict[str, Any]]:
    """自定义片单 BoxSet：用户智能规则片单 + 手动自定义片单。

    container_key 为空 = 「我的片单」；非空 = 只取归属该合集的自定义片单。
    午夜内容片单默认只进午夜剧场、不重复进我的片单；手动归属 my
    可移回我的片单。其他归属仍为额外显示并保留在我的片单。
    """
    assignments = get_collection_assignments(session)
    out: List[Dict[str, Any]] = []
    for sp in get_smart_playlists(session):
        sp_id = str(sp.get("id") or "").strip()
        sp_name = str(sp.get("name") or "").strip()
        if not sp_id or not sp_name:
            continue
        if sp.get("map_to_emby", True) is False:
            continue
        box_id = f"{USER_SMART_PREFIX}{sp_id}"
        if container_key and assignments.get(box_id) != container_key:
            continue
        if not container_key and assignments.get(box_id) not in (None, "", "my"):
            continue  # v2.5.23 双入口默认不重复：归属即移入该合集
        rule = sp.get("rule") or {}
        is_midnight = str(rule.get("top_group") or "") == "午夜剧场" or bool(rule.get("midnight_tier"))
        if is_midnight and container_key != "midnight" and assignments.get(box_id) != "my":
            continue
        if is_midnight and container_key == "midnight" and assignments.get(box_id) == "my":
            continue
        matched = _eval_user_smart_playlist(session, dead, rule)
        matched = [w for w in matched if _mode_allows_work(w, session)]
        if matched:
            out.append(_generic_boxset(
                box_id, sp_name, len(matched), parent_id, server_id,
                overview=str(sp.get("desc") or summarize_smart_rule(rule)),
                sample_ids=[w.work_id.hex for w in matched[:4]]))
    for c, cnt in _custom_collections(session):
        box_id = f"{COL_PREFIX}{c.collection_id.hex}"
        if container_key and assignments.get(box_id) != container_key:
            continue
        if not container_key and assignments.get(box_id) not in (None, "", "my"):
            continue  # v2.5.23 双入口默认不重复
        # v2.5.16 片单级隔离；v2.5.17 午夜片单默认只进午夜剧场，
        # 不在我的片单重复，手动归属 my 才移回（仍受三档隔离）。
        is_midnight_col = _is_midnight_collection(c, assignments)
        if not container_key and is_midnight_col and assignments.get(box_id) != "my":
            continue
        if container_key == "midnight" and assignments.get(box_id) == "my":
            continue
        if not _collection_mode_allows(is_midnight_col, session):
            continue
        if True:  # RULE-05：旧地址也按生效模式过滤混合片单成员/计数/样例
            member_wids = list(session.scalars(
                select(CollectionItem.work_id)
                .join(Work, Work.work_id == CollectionItem.work_id)
                .where(CollectionItem.collection_id == c.collection_id,
                       Work.merged_into_work_id.is_(None))
                .order_by(asc(CollectionItem.sort_order), asc(CollectionItem.created_at))
            ).all())
            member_wids = [wid for wid in member_wids if wid not in dead]
            member_wids = _filter_ids_by_mode(session, member_wids)
            if not member_wids:
                continue
            cnt = len(member_wids)
            sample_wids = member_wids[:4]
        else:
            sample_wids = session.scalars(
                select(CollectionItem.work_id)
                .where(CollectionItem.collection_id == c.collection_id)
                .order_by(asc(CollectionItem.sort_order), asc(CollectionItem.created_at))
                .limit(4)
            ).all()
        ctag = cover_signature(c.name, cnt, [wid.hex[:8] for wid in sample_wids], smart_key=box_id, level="secondary")
        out.append(_boxset_dto(c, cnt, server_id, cover_tag=ctag, parent_id=parent_id))
    return out


def _my_boxsets(session, server_id: str, dead: set, include_hidden: bool = False) -> List[Dict[str, Any]]:
    """我的片单子片单：只放自定义片单（智能规则 + 手动自定义）。

    老板 2026-12-14 定：百看不厌 / 影视收藏 / 人物收藏等动态项不再进
    我的片单（各有侧边栏入口）；智能场景 6 个不恢复。动态项的直达 ID
    仍可解析（_dyn_boxset / _parent_work_ids），不丢入口数据。
    """
    out = _custom_boxsets(session, server_id, dead, COL_ROOT_ID)
    hidden_set = set(get_collections_hidden(session))
    if not include_hidden and hidden_set:
        out = [it for it in out if it["Id"] not in hidden_set]
    custom_order = get_collections_order(session)
    if custom_order:
        order_idx = {raw: i for i, raw in enumerate(custom_order)}
        if any(it["Id"] in order_idx for it in out):
            out.sort(key=lambda it: order_idx.get(it["Id"], 999999))
    return out


def _dyn_boxset(session, server_id: str, dead: set, item_id: str) -> Optional[Dict[str, Any]]:
    """百看不厌 / 影视收藏 / 人物收藏动态项直达解析（不再列进我的片单，
    但旧链接 / 提升主映射 / 封面请求仍能拿到 DTO 与成员）。"""
    if not item_id.startswith(DYN_PREFIX):
        return None
    key = item_id[len(DYN_PREFIX):]
    if key == "rewatch":
        _rw_mode = _rewatch_adult_mode(session)
        _rw_scope = {"all": "含午夜剧场", "only": "午夜子集",
                     "av": "AV 子集"}.get(_rw_mode, "自动隔离午夜")
        label, overview = "百看不厌", f"9 分及以上佳作或标重刷（{_rw_scope}）"
    elif key == "favorites":
        label, overview = "影视收藏", "已收藏作品（跟随常规/全库/午夜三档）"
    elif key.startswith("person_"):
        label, overview = "", "人物收藏作品（自动维护）"
        for person in _fav_persons(session):
            nm = str(person.get("name") or "").strip()
            if nm and f"person_{_det_id('person', nm)[:16]}" == key:
                label = nm
                overview = f"人物收藏 {nm} 的作品（自动维护）"
                break
        if not label:
            return None
    else:
        return None
    matched = _dyn_works(session, dead, key)
    parent_id = FAV_ROOT_ID if key == "favorites" or key.startswith("person_") else COL_ROOT_ID
    return _generic_boxset(item_id, label, len(matched), parent_id, server_id,
                           overview=overview,
                           sample_ids=[w.work_id.hex for w in matched[:4]])


def _favorite_boxsets(session, server_id: str, dead: set) -> List[Dict[str, Any]]:
    """v2.3.33 老板定：我的收藏映射改为影视收藏平铺，人物收藏在播放器隐藏不显示。

    不再下发任何子片单（影视收藏作品由 _parent_work_ids(FAV_ROOT_ID) 平铺）；
    Web 侧边栏影视/人物收藏不变，dyn_person_* 直达解析保留不丢数据。
    """
    return []


def _rated_work_ids(session, dead: set, adult_mode: Optional[str] = None) -> List[uuid.UUID]:
    """评分中心成员：有个人评分的作品按评分倒序，三空间严格隔离（v3.5.23）。"""
    _allow = _dyn_member_filter(session, adult_mode)
    rows = [w for w in _alive_works(session, dead)
            if int(w.personal_rating or 0) > 0 and _allow(w)]
    rows.sort(key=lambda w: (-(w.personal_rating or 0), -(w.rewatch_count or 0),
                             -(w.rating or 0), w.canonical_title or ""))
    return [w.work_id for w in rows]


def _track_boxsets(session, server_id: str, dead: set) -> List[Dict[str, Any]]:
    """追看一级合集二级：观看中 / 待观看 / 观看历史（2026-12-18 哥哥定序）。"""
    wq = _watch_queue(session)
    queued = bucket_ids(wq, "queued")
    watching = bucket_ids(wq, "watching")
    history = _history_work_ids(session, dead)
    return [
        _generic_boxset(WATCHING_ID, "观看中", len(watching), TRACK_ROOT_ID, server_id,
                        overview="已开看未看完",
                        sample_ids=[w.hex for w in watching[:4]]),
        _generic_boxset(WATCHLIST_ID, "待观看", len(queued), TRACK_ROOT_ID, server_id,
                        overview="订阅/收藏/想看/手动追踪且未开看",
                        sample_ids=[w.hex for w in queued[:4]]),
        _generic_boxset(HISTORY_ID, "观看历史", len(history), TRACK_ROOT_ID, server_id,
                        overview="有观看证据的作品按最近观看倒序",
                        sample_ids=[w.hex for w in history[:4]]),
    ]


def _mine_boxsets(session, server_id: str, dead: set) -> List[Dict[str, Any]]:
    """我的一级合集二级：我的收藏 / 百看不厌 / 评分中心（人物收藏播放器隐藏不变）。"""
    vcfg = get_emby_views_settings(session)
    mm = str(vcfg.get("midnight_mode") or "normal")
    fav = _dyn_works(session, dead, "favorites")
    rewatch = _dyn_works(session, dead, "rewatch")
    rated = _rated_work_ids(session, dead)
    items = [
        _generic_boxset(FAV_ROOT_ID, "我的收藏", len(fav), MINE_ROOT_ID, server_id,
                        overview="影视收藏直接平铺（跟随三档）；人物收藏在播放器隐藏",
                        sample_ids=[w.work_id.hex for w in fav[:4]]),
        _generic_boxset(REWATCH_ID, "百看不厌", len(rewatch), MINE_ROOT_ID, server_id,
                        overview="个人 10 分或标值得重刷",
                        sample_ids=[w.work_id.hex for w in rewatch[:4]]),
        _generic_boxset(RATING_ID, "评分中心", len(rated), MINE_ROOT_ID, server_id,
                        overview="有个人评分的作品按评分倒序",
                        sample_ids=[w.hex for w in rated[:4]]),
    ]
    # v2.5.9：纯午夜显示收藏/百看不厌/评分的午夜子集，不再整项隐藏
    return items


def _history_work_ids(session, dead: set, adult_mode: Optional[str] = None) -> List[uuid.UUID]:
    """观看历史成员：有观看证据的作品按最近观看倒序平铺，三档与 Web 同口径（v2.5.9 全库含午夜）。

    证据融合与 Web 观看历史同源：WatchEvent（Trakt/本地已看事件）+
    作品 last_played_at/is_played + 单集已看 last_played_at；同部只出现一次。
    """
    _allow = _dyn_member_filter(session, adult_mode)
    works = {w.work_id: w for w in _alive_works(session, dead) if _allow(w)}
    latest: Dict[uuid.UUID, float] = {}

    def _mark(wid, dt) -> None:
        if wid not in works:
            return
        if dt is None:
            ts = 0.0
        elif dt.tzinfo is None:
            ts = dt.replace(tzinfo=timezone.utc).timestamp()
        else:
            ts = dt.timestamp()
        if ts > latest.get(wid, -1.0):
            latest[wid] = ts

    for w in works.values():
        if w.last_played_at is not None or w.is_played:
            _mark(w.work_id, w.last_played_at)
    _ev = select(WatchEvent.work_id, func.max(WatchEvent.created_at)).where(
        WatchEvent.kind.in_(("trakt_watched", "played")))
    _ev = _ev.where(WatchEvent.user_id.is_(None) if _users.is_admin()
                    else WatchEvent.user_id == _users.current_user_id())
    for wid, dt in session.execute(_ev.group_by(WatchEvent.work_id)).all():
        _mark(wid, dt)
    if _users.is_admin():
        _ep_stmt = (select(Episode.work_id, func.max(Episode.last_played_at))
                    .where(Episode.is_played.is_(True), Episode.last_played_at.is_not(None))
                    .group_by(Episode.work_id))
    else:
        from ..models.schema import UserEpisodeState

        _ep_stmt = (select(Episode.work_id, func.max(UserEpisodeState.last_played_at))
                    .join(UserEpisodeState, UserEpisodeState.episode_id == Episode.episode_id)
                    .where(UserEpisodeState.user_id == _users.current_user_id(),
                           UserEpisodeState.is_played.is_(True),
                           UserEpisodeState.last_played_at.is_not(None))
                    .group_by(Episode.work_id))
    for wid, dt in session.execute(_ep_stmt).all():
        _mark(wid, dt)
    return sorted(latest, key=lambda wid: (-latest[wid], works[wid].canonical_title or ""))


_sub_groups_cache = TtlCache(ttl=60)


def _sub_groups(session=None, adult_mode: Optional[str] = None) -> Dict[str, List[str]]:
    """订阅中心 7 子片单成员（work_id hex 列表），与海报墙胶囊同口径，60 秒缓存。

    v2.5.9：按订阅来源标记分档（常规标记只进常规/全库，午夜标记只进
    午夜/全库），不再按作品大类误伤；缓存按档分桶。
    """
    _mode = _rewatch_adult_mode(session, adult_mode)
    if _mode == "av":
        groups = {k: [] for k, _ in SUB_GROUP_DEFS}
        if session is not None and _users.is_privileged():
            groups["all"] = [wid.hex for wid in _av_sub_work_ids(session, _active_tombstone_work_ids(session))]
        return groups
    # v2.5.23 缓存跨用户：无权限用户不得命中管理员缓存的订阅分组
    if not _users.is_privileged():
        return {k: [] for k, _ in SUB_GROUP_DEFS}
    _hit = _sub_groups_cache.get(_mode)
    if _hit is not None:
        return _hit
    from datetime import date as _date
    today = datetime.now(timezone(timedelta(hours=8))).date()
    groups: Dict[str, List[str]] = {k: [] for k, _ in SUB_GROUP_DEFS}
    if not _users.is_privileged():
        return groups
    try:
        items = [i for i in (get_mp_subscriptions().get("items") or [])
                 if i.get("status") != "ended" and i.get("work_id")
                 and (_mode == "all"
                      or (subscription_scope(i, i.get("category") or "") == "midnight")
                      == (_mode == "only"))]
    except Exception:
        items = []
    if items and session is not None:
        # v3.5.23 计数成员同口径：按作品实际空间复核，AV/不存在/已合并
        # 订阅不进任何分组（计数不再虚高、常规日历不含 FC2 类 AV）
        _allowed_hex = {wid.hex for wid in _filter_sub_ids_by_mode(
            session, [i.get("work_id") for i in items], adult_mode=_mode)}
        items = [i for i in items
                 if str(i.get("work_id") or "").replace("-", "") in _allowed_hex]
    for b in items:
        wid = str(b["work_id"]).replace("-", "")
        is_movie = b.get("media_type") == "movie"
        miss = b.get("missing_eps") if b.get("missing_eps") is not None else (b.get("lack_episodes") or 0)
        next_ep, next_d, lat_ep, lat_d = 0, None, 0, None
        for k, v in (b.get("air_dates") or {}).items():
            try:
                ep = int(k)
                d = _date.fromisoformat(str(v or "")[:10])
            except Exception:
                continue
            if d <= today and ep > lat_ep:
                lat_ep, lat_d = ep, d
            if d > today and (not next_ep or ep < next_ep):
                next_ep, next_d = ep, d
        is_today = (not is_movie and b.get("state") == "R"
                    and (lat_d == today or next_d == today))
        finished = (not is_movie and b.get("state") not in ("S", "P", "N")
                    and not (miss and miss > 0) and not (b.get("unaired_eps") or 0)
                    and (b.get("max_aired") or 0) > 0 and not next_ep)
        groups["all"].append(wid)
        if is_today:
            groups["today"].append(wid)
        if miss and miss > 0:
            groups["missing"].append(wid)
        groups["movie" if is_movie else "tv"].append(wid)
        if b.get("state") == "S":
            groups["paused"].append(wid)
        if finished:
            groups["finished"].append(wid)
    _sub_groups_cache.set(_mode, groups)
    return groups


def _sub_boxsets(server_id: str, session=None) -> List[Dict[str, Any]]:
    groups = _sub_groups(session)
    # v2.3.53 今日更新 / 播出日历收进订阅中心一级合集（不再单独占主映射）
    _cal = _calendar_data()
    _cal_ids = []
    for _lst in _cal.get("days") or []:
        for _r in _lst:
            _wid = str(_r.get("work_id") or "")
            if _wid and _wid not in _cal_ids:
                _cal_ids.append(_wid)
    if session is not None:
        _allowed = {wid.hex for wid in _filter_sub_ids_by_mode(
            session, _cal_ids + [r.get("work_id") for r in (_cal.get("today") or [])])}
        _cal_ids = [x for x in _cal_ids if x.replace("-", "") in _allowed]
        _cal = dict(_cal)
        _cal["today"] = [r for r in (_cal.get("today") or [])
                         if str(r.get("work_id") or "").replace("-", "") in _allowed]
    out = [
        _generic_boxset(SUB_TODAY_ID, "今日更新", len(_cal.get("today") or []),
                        SUB_ROOT_ID, server_id,
                        overview="订阅中心今天播出的追更剧",
                        sample_ids=[str(r.get("work_id") or "") for r in (_cal.get("today") or [])[:4]]),
        _generic_boxset(CAL_ROOT_ID, "播出日历", len(_cal_ids),
                        SUB_ROOT_ID, server_id,
                        overview="周一到周日 7 个子片单自动整理",
                        sample_ids=_cal_ids[:4]),
    ]
    for key, label in SUB_GROUP_DEFS:
        ids = groups.get(key) or []
        if not ids:
            continue  # 空片单隐藏（星期子片单除外）
        out.append(_generic_boxset(
            f"{SUB_GROUP_PREFIX}{key}", label, len(ids),
            SUB_ROOT_ID, server_id,
            overview=f"订阅中心子片单：{label}（与海报墙胶囊同口径，自动维护）",
            sample_ids=ids[:4]))
    return out



def _tv_ent_categories(session, dead: set) -> List[str]:
    """电视剧与娱乐子片单分类：固定 7 类 + 其余非空小分类（防作品无入口）。"""
    cats = list(TV_ENT_CATEGORIES)
    stmt = select(Work.primary_category).where(Work.merged_into_work_id.is_(None))
    if dead:
        stmt = stmt.where(Work.work_id.not_in(dead))
    present = {str(c or "") for c in session.scalars(stmt.distinct()).all()}
    for cat in STANDARD_CATEGORIES:
        if cat not in cats and cat not in MAIN_CATEGORIES and cat != "午夜剧场" and cat in present:
            cats.append(cat)
    return cats


def _category_works(session, dead: set, cat: str) -> List[Work]:
    rows = [w for w in _alive_works(session, dead)
            if w.primary_category == cat and _mode_allows_work(w, session)]
    rows.sort(key=lambda w: w.last_seen_at or utcnow(), reverse=True)
    return rows


def _tv_ent_boxsets(session, server_id: str, dead: set) -> List[Dict[str, Any]]:
    out = []
    for cat in _tv_ent_categories(session, dead):
        rows = _category_works(session, dead, cat)
        if not rows:
            continue
        out.append(_generic_boxset(
            f"{TV_ENT_PREFIX}{STANDARD_CATEGORIES.index(cat):02d}", cat, len(rows),
            TV_ENT_ROOT_ID, server_id,
            overview=f"电视剧与娱乐子片单：{cat}（自动分类，含未入库）",
            sample_ids=[w.work_id.hex for w in rows[:4]]))
    return out


def _midnight_region_works(session, dead: set, region: str) -> List[Work]:
    # v2.3.75：与 Web 同口径，午夜待观看/未入库全部显示
    rows = []
    for w in _alive_works(session, dead):
        if w.primary_category != "午夜剧场" or not _mode_allows_work(w, session):
            continue
        if midnight_subcategory(w.origin_country or [], w.original_title or "",
                                str((w.meta_json or {}).get("official_rating") or ""), work=w) == region:
            rows.append(w)
    rows.sort(key=lambda w: (-(w.personal_rating or 0), -(w.rewatch_count or 0),
                             -(w.rating or 0)))
    return rows


def _curated_erotic_wids(session) -> set:
    from ..services.collection_identity import resolve_collection
    col = resolve_collection(session, name_prefix=EROTIC_COLLECTION_PREFIX)
    if not col:
        return set()
    return set(session.scalars(select(CollectionItem.work_id).where(CollectionItem.collection_id == col.collection_id)).all())


def _midnight_tier_works(session, dead: set, tier: str) -> List[Work]:
    curated = _curated_erotic_wids(session)
    rows = [
        w for w in _alive_works(session, dead)
        if w.primary_category == "午夜剧场" and _mode_allows_work(w, session)
        and midnight_quality_tier(w, curated) == tier
    ]
    rows.sort(key=lambda w: (0 if w.is_pinned else 1, -(w.personal_rating or 0), -(w.rewatch_count or 0), -(w.rating or 0)))
    return rows


def _midnight_recent_works(session, dead: set) -> List[Work]:
    """午夜「最近添加」：全部午夜作品按入库时间倒序（v2.4.42，哥哥定）。
    片单合集模式下没有「全部」入口，新补录的片埋在地区/质感子片单后面找不到，
    此子片单置于午夜合集最前，新片直接在里面挑。"""
    rows = [w for w in _alive_works(session, dead)
            if w.primary_category == "午夜剧场" and _mode_allows_work(w, session)]
    rows.sort(key=lambda w: (w.created_at is not None, w.created_at), reverse=True)
    return rows


def _midnight_boxsets(session, server_id: str, dead: set) -> List[Dict[str, Any]]:
    """午夜剧场子片单：最近添加 + 7 地区 + 艺术情色/感官三级/情色高分等主题片单（隔离不进我的片单）。
    v2.5.18 哥哥定：地区分类在前，主题片单在地区后、地区精选前。"""
    out = []
    recent = _midnight_recent_works(session, dead)
    if recent:
        out.append(_generic_boxset(
            f"{MID_TIER_PREFIX}recent", "最近添加", len(recent),
            _cat_id("午夜剧场"), server_id,
            overview="午夜剧场全部作品按添加时间倒序，新补录的先看这里",
            sample_ids=[w.work_id.hex for w in recent[:4]]))
    for region in MIDNIGHT_SUBCATEGORIES:
        rows = _midnight_region_works(session, dead, region)
        if not rows:
            continue
        out.append(_generic_boxset(
            f"{MID_REGION_PREFIX}{_MID_REGION_SLUGS[region]}", region, len(rows),
            _cat_id("午夜剧场"), server_id,
            overview=f"午夜剧场地区子片单：{region}（隔离）",
            sample_ids=[w.work_id.hex for w in rows[:4]]))
    for tier_key, tier_label, tier_desc in (
        ("art", "艺术情色", "高分大师/高质感艺术情色佳作（过滤 1 票 10 分噪声）"),
        ("adult", "感官三级", "感官三级 / 伦理 / 深夜解压专区"),
    ):
        trows = _midnight_tier_works(session, dead, tier_key)
        if trows:
            out.append(_generic_boxset(
                f"{MID_TIER_PREFIX}{tier_key}", tier_label, len(trows),
                _cat_id("午夜剧场"), server_id,
                overview=tier_desc,
                sample_ids=[w.work_id.hex for w in trows[:4]]))
    from ..services.collection_identity import resolve_collection
    col = resolve_collection(session, name_prefix=EROTIC_COLLECTION_PREFIX)
    _erotic_assign = get_collection_assignments(session).get(
        f"{COL_PREFIX}{col.collection_id.hex}", "") if col else ""
    if col and _erotic_assign in ("", "midnight"):
        # v3.5.23 计数成员同口径：按生效空间过滤（此前写死全量，
        # 常规/AV 直达计数虚高、成员为 0）
        _erotic_ids = [wid for wid in session.scalars(
            select(CollectionItem.work_id)
            .where(CollectionItem.collection_id == col.collection_id)
            .order_by(asc(CollectionItem.sort_order), asc(CollectionItem.created_at))
        ).all() if wid not in dead]
        _erotic_ids = _filter_ids_by_mode(session, _erotic_ids)
        cnt = len(_erotic_ids)
        sample_wids = _erotic_ids[:4]
        if cnt > 0:
            ctag = cover_signature(col.name, int(cnt), [wid.hex[:8] for wid in sample_wids],
                                   smart_key=f"{COL_PREFIX}{col.collection_id.hex}", level="secondary")
            out.append(_boxset_dto(col, int(cnt), server_id, cover_tag=ctag,
                                   parent_id=_cat_id("午夜剧场")))
    return out


_root_boxsets_cache = TtlCache(ttl=60.0, stale_ttl=600.0)  # v2.5.48 SWR 迁 TtlCache
_root_boxsets_lock = threading.Lock()
_root_boxsets_compute_lock = threading.Lock()
_root_boxsets_refreshing: Dict[str, Any] = {}
_root_boxsets_generation = 0
# v2.5.13 中8：60 秒新鲜期 + 最长 600 秒 SWR。Views 一次要读 7+ 个父级
# 子片单计数、升主解析再读 include_hidden 变体；旧实现每父级/每变体各
# 全量算一遍且 60 秒到期后首个 Views 同步重算全部。现 canonical 只算
# 全量一份、可见版同轮派生共存一键；过期先回旧值、后台单飞刷新，
# 播放器进首页不再吃到期重算。键含用户前缀+父级+生效模式+ServerId，
# 三模式/多用户不串；clear 递增代际，后台旧刷新结果不得写回。
_ROOT_BOXSETS_TTL = 60.0
_ROOT_BOXSETS_STALE = 600.0


def clear_root_boxsets_cache() -> None:
    """片单排序/合集变更后失效，避免保存后仍读到旧顺序（SWR 旧值一并清）。"""
    global _root_boxsets_generation
    with _root_boxsets_lock:
        _root_boxsets_generation += 1
        _root_boxsets_cache.clear()
        _root_boxsets_refreshing.clear()
    _promoted_ids_cache.clear()


def _apply_sublist_prefs(
    items: List[Dict[str, Any]],
    order_list: List[str],
    hidden_set: set,
    include_hidden: bool = False,
) -> List[Dict[str, Any]]:
    out = list(items)
    if not include_hidden and hidden_set:
        out = [it for it in out if str(it["Id"]) not in hidden_set]
    if order_list:
        order_idx = {raw: i for i, raw in enumerate(order_list)}
        if any(str(it["Id"]) in order_idx for it in out):
            out.sort(key=lambda it: (order_idx.get(str(it["Id"]), 999999), 0))
    return out


_MIDNIGHT_SELECTION_RANK = {
    "大陆": 0, "港台": 1, "香港": 1, "台湾": 2, "韩国": 3,
    "日本": 4, "欧美": 5, "东南亚": 6, "其他": 7,
}
_MIDNIGHT_SELECTION_RE = re.compile(
    r"^(大陆|港台|香港|台湾|韩国|日本|欧美|东南亚|其他)(?:午夜)?精选")


def _midnight_default_sort(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """v2.5.18 默认序：最近添加 → 地区分类 → 主题片单 → 地区精选。
    主题含艺术情色/感官三级/情色高分及其余午夜自定义片单；
    地区精选按大陆/港台(香港/台湾)/韩国/日本/欧美/东南亚/其他。"""
    def key(pair):
        idx, it = pair
        iid = str(it.get("Id") or "")
        name = str(it.get("Name") or "")
        if iid == f"{MID_TIER_PREFIX}recent":
            return (0, 0, idx)
        if iid.startswith(MID_REGION_PREFIX):
            return (1, 0, idx)
        m = _MIDNIGHT_SELECTION_RE.match(name)
        if m:
            return (3, _MIDNIGHT_SELECTION_RANK.get(m.group(1), 99), idx)
        return (2, 0, idx)
    return [it for _idx, it in sorted(enumerate(items), key=key)]


def _is_legacy_midnight_default_order(order: List[str], items: List[Dict[str, Any]]) -> bool:
    """识别 v2.5.17 前落库的旧默认完整序：艺术/感官 → 7 地区 → 地区精选 → 情色高分。
    只有完整命中才迁移；其余已存顺序视为手动编排，不覆盖。"""
    by_id = {str(it.get("Id") or ""): it for it in items}
    seq = [str(x) for x in (order or []) if str(x) in by_id]
    if seq and seq[0] == f"{MID_TIER_PREFIX}recent":
        seq = seq[1:]
    region_ids = [f"{MID_REGION_PREFIX}{_MID_REGION_SLUGS[r]}" for r in MIDNIGHT_SUBCATEGORIES]
    if seq[:2] != [f"{MID_TIER_PREFIX}art", f"{MID_TIER_PREFIX}adult"]:
        return False
    # 常规编排旧快照：艺术/感官 → 情色高分 → 地区（精选被常规隔离不在列表）
    if len(seq) == 10 and seq[3:] == region_ids:
        return str(by_id[seq[2]].get("Name") or "").startswith(EROTIC_COLLECTION_PREFIX)
    if seq[2:9] != region_ids:
        return False
    rest = seq[9:]
    if len(rest) < 2:
        return False
    names = [str(by_id[x].get("Name") or "") for x in rest]
    return (all(_MIDNIGHT_SELECTION_RE.match(n) for n in names[:-1])
            and names[-1].startswith(EROTIC_COLLECTION_PREFIX))


def _chinese_movie_sub_works(session, dead: set, sub_key: str) -> List[Work]:
    rows = [
        w for w in _alive_works(session, dead)
        if work_fine_view_name(w) == "华语电影" and _mode_allows_work(w, session)
    ]
    if sub_key == "cn":
        rows = [w for w in rows if work_region_code(w) == "cn"]
    elif sub_key == "hktw":
        rows = [w for w in rows if work_region_code(w) == "hktw"]
    else:
        rows = [w for w in rows if work_region_code(w) not in ("cn", "hktw")]
    rows.sort(key=lambda w: (-(w.rating or 0), -(w.year or 0)))
    return rows


def _chinese_movie_boxsets(session, server_id: str, dead: set) -> List[Dict[str, Any]]:
    pid = _fine_view_id("华语电影")
    defs = (
        ("hktw", "港台经典", "中国香港与中国台湾地区华语电影"),
        ("cn", "大陆佳作", "中国大陆华语电影"),
        ("other", "其他华语", "新加坡/合拍及其他华语电影"),
    )
    out = []
    for sk, label, desc in defs:
        rows = _chinese_movie_sub_works(session, dead, sk)
        if not rows:
            continue
        out.append(_generic_boxset(
            f"{CN_MOVIE_SUB_PREFIX}{sk}", label, len(rows), pid, server_id,
            overview=desc, sample_ids=[w.work_id.hex for w in rows[:4]],
        ))
    return out


def _foreign_movie_sub_works(session, dead: set, sub_key: str) -> List[Work]:
    rows = [
        w for w in _alive_works(session, dead)
        if work_fine_view_name(w) == "外语电影" and _mode_allows_work(w, session)
    ]
    if sub_key == "west":
        rows = [w for w in rows if w.primary_category == "欧美电影"]
    elif sub_key == "jpkr":
        rows = [w for w in rows if w.primary_category == "日韩电影"]
    else:
        rows = [w for w in rows if w.primary_category not in ("欧美电影", "日韩电影")]
    rows.sort(key=lambda w: (-(w.rating or 0), -(w.year or 0)))
    return rows


def _foreign_movie_boxsets(session, server_id: str, dead: set) -> List[Dict[str, Any]]:
    pid = _fine_view_id("外语电影")
    defs = (
        ("west", "欧美电影", "欧美地区电影"),
        ("jpkr", "日韩电影", "日本与韩国电影"),
        ("other", "其他外语", "其他国家及未分类外语电影"),
    )
    out = []
    for sk, label, desc in defs:
        rows = _foreign_movie_sub_works(session, dead, sk)
        if not rows:
            continue
        out.append(_generic_boxset(
            f"{FOR_MOVIE_SUB_PREFIX}{sk}", label, len(rows), pid, server_id,
            overview=desc, sample_ids=[w.work_id.hex for w in rows[:4]],
        ))
    return out


def _container_key_for_parent(parent_id: str) -> str:
    if parent_id == TRACK_ROOT_ID:
        return "track"
    if parent_id == MINE_ROOT_ID:
        return "mine"
    if parent_id == COL_ROOT_ID:
        return "my"
    if parent_id == FAV_ROOT_ID:
        return "favorites"
    if parent_id == _cat_id("午夜剧场"):
        return "midnight"
    if parent_id == SUB_ROOT_ID:
        return "subs"
    if parent_id == CAL_ROOT_ID:
        return "calendar"
    if parent_id == _fine_view_id("外语电影"):
        return "foreign_movies"
    if parent_id == _fine_view_id("华语电影"):
        return "chinese_movies"
    _tg = _top_group_from_id(parent_id)
    if _tg:
        return TOP_GROUP_CONTAINER_KEYS.get(_tg, "")
    return ""


def _parent_id_for_container_key(container_key: str) -> str:
    return {
        "track": TRACK_ROOT_ID,
        "mine": MINE_ROOT_ID,
        "my": COL_ROOT_ID,
        "favorites": FAV_ROOT_ID,
        "midnight": _cat_id("午夜剧场"),
        "subs": SUB_ROOT_ID,
        "calendar": CAL_ROOT_ID,
        "foreign_movies": _fine_view_id("外语电影"),
        "chinese_movies": _fine_view_id("华语电影"),
        **{v: _top_group_id(k) for k, v in TOP_GROUP_CONTAINER_KEYS.items()},
    }.get(container_key, "")



def _parent_main_name(parent_id: str) -> str:
    """合集容器对应的一级菜单名（判断母一级是否仍显示用）。"""
    fixed = {
        TRACK_ROOT_ID: "追看",
        MINE_ROOT_ID: "我的",
        COL_ROOT_ID: "自定义片单",
        FAV_ROOT_ID: "我的收藏",
        SUB_ROOT_ID: "订阅中心",
        CAL_ROOT_ID: "播出日历",
        TV_ENT_ROOT_ID: "电视剧与娱乐",
        _cat_id("午夜剧场"): "午夜剧场",
        _fine_view_id("华语电影"): "华语电影",
        _fine_view_id("外语电影"): "外语电影",
    }
    if parent_id in fixed:
        return fixed[parent_id]
    return _top_group_from_id(parent_id) or ""


def _promoted_parent_displayed(parent_id: str, vcfg) -> bool:
    """v2.3.80 老板定：二级升一级后，原一级若仍显示，升主项在原合集内自动隐藏。

    母一级被手动隐藏或被当前模式隔离时返回 False（升主项不受影响）；
    播出日历本身是订阅中心二级，升主或订阅中心显示时视为显示；
    我的收藏收在「我的」内，跟随「我的」显隐。
    """
    name = _parent_main_name(parent_id)
    if not name:
        return False
    hidden = set((vcfg or {}).get("hidden") or [])
    if name in hidden:
        return False
    mm = str((vcfg or {}).get("midnight_mode") or "normal")
    if mm == "living_room" and name == "午夜剧场":
        return False
    if mm == "midnight_only" and name not in ("追看", "我的", "订阅中心", "午夜剧场"):
        return False
    if parent_id == CAL_ROOT_ID:
        promoted = {str(x) for x in ((vcfg or {}).get("promoted_boxsets") or [])}
        return CAL_ROOT_ID in promoted or _promoted_parent_displayed(SUB_ROOT_ID, vcfg)
    if parent_id == FAV_ROOT_ID:
        return _promoted_parent_displayed(MINE_ROOT_ID, vcfg)
    return True


def _hide_promoted_in_parent(items, promoted_ids, parent_displayed: bool,
                             manual_visible_ids=None):
    """升主项默认不在母合集子菜单重复；手动编排显示可覆盖默认。
    撤回升主后自动恢复，母一级隐藏时子项仍保留入口。"""
    if not parent_displayed:
        return list(items)
    promoted = {str(x) for x in (promoted_ids or []) if str(x)}
    manual_visible = {str(x) for x in (manual_visible_ids or []) if str(x)}
    promoted -= manual_visible
    if not promoted:
        return list(items)
    return [it for it in items if str(it.get("Id")) not in promoted]


def _compute_root_boxsets_all(
    session,
    server_id: str,
    dead: set,
    parent_id: str,
) -> Optional[List[Dict[str, Any]]]:
    """全量（含隐藏项）子片单 canonical 计算；可见版由 _derive_visible 派生。"""
    # v3.5.23 ParentId 空间白名单：跨空间直达根合集恒空，不返回计数/成员
    _mm_root = _effective_midnight_mode(session)
    if parent_id == _cat_id("午夜剧场") and _mm_root in ("living_room", "av_only"):
        return []
    if _mm_root == "av_only" and parent_id in (SUB_ROOT_ID, CAL_ROOT_ID, TV_ENT_ROOT_ID):
        return []
    if _mm_root in ("midnight_only", "av_only") and (
            parent_id in (TV_ENT_ROOT_ID, _fine_view_id("华语电影"),
                          _fine_view_id("外语电影"))
            or (_top_group_from_id(parent_id)
                and _top_group_from_id(parent_id) != "午夜剧场")):
        return []
    if parent_id == COL_ROOT_ID:
        return _my_boxsets(session, server_id, dead, include_hidden=True)
    if parent_id == TRACK_ROOT_ID:
        raw_items = _track_boxsets(session, server_id, dead)
    elif parent_id == MINE_ROOT_ID:
        raw_items = _mine_boxsets(session, server_id, dead)
    elif parent_id == FAV_ROOT_ID:
        raw_items = _favorite_boxsets(session, server_id, dead)
    elif parent_id == CAL_ROOT_ID:
        raw_items = _calendar_boxsets(server_id, session)
    elif parent_id == SUB_ROOT_ID:
        raw_items = _sub_boxsets(server_id, session)
    elif parent_id == TV_ENT_ROOT_ID:
        raw_items = _tv_ent_boxsets(session, server_id, dead)
    elif parent_id == _cat_id("午夜剧场"):
        raw_items = _midnight_boxsets(session, server_id, dead)
    elif parent_id == _fine_view_id("外语电影"):
        raw_items = _foreign_movie_boxsets(session, server_id, dead)
    elif parent_id == _fine_view_id("华语电影"):
        raw_items = _chinese_movie_boxsets(session, server_id, dead)
    elif _top_group_from_id(parent_id):
        raw_items = _top_group_boxsets(session, server_id, dead, _top_group_from_id(parent_id))
    else:
        return None
    ckey = _container_key_for_parent(parent_id)
    if ckey:
        # 自定义片单设了归属后，同时在这个合集里显示（仍保留在我的片单）
        seen_ids = {str(it["Id"]) for it in raw_items}
        for it in _custom_boxsets(session, server_id, dead, parent_id, container_key=ckey):
            if str(it["Id"]) not in seen_ids:
                raw_items.append(it)
        vcfg = get_emby_views_settings(session)
        ss = (vcfg.get("sublist_settings") or {}).get(ckey) or {}
        _order = list(ss.get("order") or [])
        if ckey == "midnight":
            raw_items = _midnight_default_sort(raw_items)
            if not ss.get("order_manual") and _is_legacy_midnight_default_order(_order, raw_items):
                _order = [str(it["Id"]) for it in raw_items]
        items = _apply_sublist_prefs(
            raw_items,
            _order,
            set(ss.get("hidden") or []),
            include_hidden=True,
        )
        # v2.4.42：午夜「最近添加」未被手动编排过时固定放合集首位，
        # 手动排过后尊重编排（可见版过滤全量后顺序不变）。
        _recent_ids = {f"{MID_TIER_PREFIX}recent"} | {
            _top_region_id(g, "recent") for g in TOP_REGION_DEFS}
        _pin = [i for i in _recent_ids if i not in list(ss.get("order") or [])]
        if _pin:
            items = sorted(items, key=lambda it: 0 if str(it["Id"]) in _pin else 1)
        return items
    return raw_items


def _derive_visible_boxsets(session, parent_id: str,
                            items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """由全量派生可见版：子片单显隐 + 升主项在母合集内隐藏（v2.3.80）。
    与旧 include_hidden=False 路径同口径，过滤不改顺序。"""
    out = list(items)
    if parent_id == COL_ROOT_ID:
        hidden_set = set(get_collections_hidden(session))
        if hidden_set:
            out = [it for it in out if str(it["Id"]) not in hidden_set]
    else:
        ckey = _container_key_for_parent(parent_id)
        if ckey:
            vcfg = get_emby_views_settings(session)
            ss = (vcfg.get("sublist_settings") or {}).get(ckey) or {}
            hidden_set = set(ss.get("hidden") or [])
            if hidden_set:
                out = [it for it in out if str(it["Id"]) not in hidden_set]
    vcfg = get_emby_views_settings(session)
    ckey = _container_key_for_parent(parent_id)
    ss = ((vcfg.get("sublist_settings") or {}).get(ckey) or {}) if ckey else {}
    return _hide_promoted_in_parent(
        out,
        vcfg.get("promoted_boxsets") or [],
        _promoted_parent_displayed(parent_id, vcfg),
        ss.get("promoted_visible") or [],
    )


def _store_root_boxsets(cache_key: str, generation: int, session,
                        parent_id: str, items: List[Dict[str, Any]]) -> bool:
    visible = _derive_visible_boxsets(session, parent_id, items)
    with _root_boxsets_lock:
        if generation != _root_boxsets_generation:
            return False
        _root_boxsets_cache.set(cache_key, (
            [dict(it) for it in items],
            [dict(it) for it in visible],
        ))
    return True


def _refresh_root_boxsets_bg(cache_key: str, parent_id: str, server_id: str,
                             generation: int, token: Any) -> None:
    """SWR 后台刷新：在调用方 context 内跑，用户/三模式覆盖不串。"""
    try:
        _alive, _by_id, dead = get_alive_works_snapshot()
        with Session() as s:
            items = _compute_root_boxsets_all(s, server_id, dead, parent_id)
            if items is not None:
                _store_root_boxsets(cache_key, generation, s, parent_id, items)
    except Exception:
        pass
    finally:
        with _root_boxsets_lock:
            if _root_boxsets_refreshing.get(cache_key) is token:
                del _root_boxsets_refreshing[cache_key]


def _root_boxsets(
    session,
    server_id: str,
    dead: set,
    parent_id: str,
    include_hidden: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    cache_key = f"{_users.user_cache_prefix()}{parent_id}:{_effective_midnight_mode(session)}:{server_id}"
    hit, state = _root_boxsets_cache.get_entry(cache_key)
    if state != "miss" and hit is not None:
        if state == "stale":
            token = object()
            with _root_boxsets_lock:
                generation = _root_boxsets_generation
                spawn = cache_key not in _root_boxsets_refreshing
                if spawn:
                    _root_boxsets_refreshing[cache_key] = token
            if spawn:
                ctx = contextvars.copy_context()
                threading.Thread(
                    target=lambda: ctx.run(
                        _refresh_root_boxsets_bg,
                        cache_key, parent_id, server_id, generation, token),
                    daemon=True, name="vl-root-boxsets-refresh").start()
        return [dict(it) for it in hit[0 if include_hidden else 1]]
    # 冷态/超 SWR 窗：同步算（单飞锁防并发冷算重复），算完全量+可见同存
    with _root_boxsets_compute_lock:
        hit, state = _root_boxsets_cache.get_entry(cache_key)
        if state != "miss" and hit is not None:
            return [dict(it) for it in hit[0 if include_hidden else 1]]
        with _root_boxsets_lock:
            generation = _root_boxsets_generation
        items = _compute_root_boxsets_all(session, server_id, dead, parent_id)
        if items is None:
            return None
        visible = _derive_visible_boxsets(session, parent_id, items)
        with _root_boxsets_lock:
            if generation == _root_boxsets_generation:
                _root_boxsets_cache.set(cache_key, (
                    [dict(it) for it in items],
                    [dict(it) for it in visible],
                ))
        return [dict(it) for it in (items if include_hidden else visible)]


def _root_boxsets_all_my(session, server_id: str, dead: set) -> List[Dict[str, Any]]:
    """带 60 秒缓存的「我的片单」全量子片单列表（含已隐藏项），加速映射管理页渲染。"""
    return _root_boxsets(session, server_id, dead, COL_ROOT_ID, include_hidden=True) or []


def _root_boxsets_all_for_container(session, server_id: str, dead: set, container_key: str) -> List[Dict[str, Any]]:
    """获取任意合集容器的全量子片单（含隐藏项），供映射设置页多标签编排使用。"""
    pid = _parent_id_for_container_key(container_key)
    if not pid:
        return []
    return _root_boxsets(session, server_id, dead, pid, include_hidden=True) or []



# v2.4.1 老板截图：午夜模式「我的」已隐藏、百看不厌已升主却不显示。
# 根因午夜过滤只认母级=午夜剧场的升主项；追看/我的在午夜本就显示
# （待观看/观看中/观看历史/百看不厌均为午夜子集口径），其升主项同理须显示，
# 且母一级隐藏不连带升主项（升主正是为了独立显示）。订阅中心/大类等
# 非午夜母级的升主项仍隔离。设置页（routes）与播放器 Views 共用此口径。
PROMOTED_MIDNIGHT_PARENTS = ("追看", "我的", "订阅中心", "午夜剧场")


def _promoted_in_midnight(parent: str) -> bool:
    return str(parent or "") in PROMOTED_MIDNIGHT_PARENTS


def _mapping_order_rank(candidates, parent, order_rank) -> float:
    """主映射排序键：已存顺序优先；新升主未进顺序时紧跟母一级之后，
    不再掉到最后找不到（v2.4.1）。"""
    ranks = [order_rank[c] for c in candidates if c and c in order_rank]
    if ranks:
        return float(min(ranks))
    if parent and parent in order_rank:
        return order_rank[parent] + 0.5
    return 9999.0


def _promoted_disp_name(parent: str, name: str, seen_names) -> tuple:
    """v2.3.78 老板定：二级升主只显二级本名，不带一级前缀（如今日更新，不带订阅中心 ·）；
    仅当本名与已有主映射重名时才带母合集前缀防重名。返回 (显示名, 旧前缀名)。"""
    old_name = name if parent in ("", "自定义片单", "我的片单") else f"{parent} · {name}"
    if name not in seen_names:
        return name, old_name
    return old_name, old_name


def _promoted_boxset_map(session, server_id: str, dead: set, promoted_ids) -> Dict[str, Dict[str, Any]]:
    """二级升主解析：任意合集子片单（地区/订阅分组/日历星期/午夜地区/自定义等）
    都可升为主映射；返回 {boxset_id: DTO+_promoted_parent}。自定义片单优先按「我的片单」解析。"""
    want = {str(x) for x in (promoted_ids or []) if str(x)}
    if not want:
        return {}
    containers = [("track", "追看"), ("mine", "我的"),
                  ("my", "自定义片单"), ("subs", "订阅中心"), ("calendar", "播出日历"),
                  ("midnight", "午夜剧场"), ("chinese_movies", "华语电影"),
                  ("foreign_movies", "外语电影")]
    containers += [(v, k) for k, v in TOP_GROUP_CONTAINER_KEYS.items()]
    out: Dict[str, Dict[str, Any]] = {}
    _assignments = get_collection_assignments(session)
    _assign_labels = {"midnight": "午夜剧场", "subs": "订阅中心", "calendar": "播出日历",
                      "chinese_movies": "华语电影", "foreign_movies": "外语电影"}
    for ckey, parent in containers:
        for it in _root_boxsets_all_for_container(session, server_id, dead, ckey) or []:
            iid = str(it["Id"])
            if iid in want and iid not in out:
                item = dict(it)
                # 归属合集优先于先命中的容器：如午夜·大陆风月合集同时在我的片单，
                # 父级须认午夜剧场，否则午夜模式过滤会把升主项剔掉不见。
                _assigned = _assign_labels.get(_assignments.get(iid) or "")
                if _assigned:
                    parent = _assigned
                elif str(it.get("Name") or "").startswith("午夜 · ") or _is_midnight_collection_name(str(it.get("Name") or "")):
                    parent = "午夜剧场"
                item["_promoted_parent"] = parent
                out[iid] = item
        if len(out) >= len(want):
            break
    return out


def _root_for_sublist(item_id: str) -> str:
    if item_id in (WATCHLIST_ID, WATCHING_ID, HISTORY_ID):
        return TRACK_ROOT_ID
    if item_id in (FAV_ROOT_ID, REWATCH_ID, RATING_ID):
        return MINE_ROOT_ID
    if item_id in (SUB_TODAY_ID, CAL_ROOT_ID):
        return SUB_ROOT_ID
    if item_id == f"{DYN_PREFIX}favorites" or item_id.startswith(f"{DYN_PREFIX}person_"):
        return FAV_ROOT_ID
    if item_id.startswith((DYN_PREFIX, SMART_COL_PREFIX, USER_SMART_PREFIX)):
        return COL_ROOT_ID
    if item_id.startswith(SUB_GROUP_PREFIX):
        return SUB_ROOT_ID
    if item_id.startswith(TV_ENT_PREFIX):
        return TV_ENT_ROOT_ID
    if item_id.startswith(CN_MOVIE_SUB_PREFIX):
        return _fine_view_id("华语电影")
    if item_id.startswith(FOR_MOVIE_SUB_PREFIX):
        return _fine_view_id("外语电影")
    _tr = _parse_top_region_id(item_id)
    if _tr:
        return _top_group_id(_tr[0])
    return _cat_id("午夜剧场")


def _parent_work_ids(session, dead: set, parent_id: str) -> Optional[List[uuid.UUID]]:
    """动态子片单与精细主库的有序成员 ID；非动态子片单返回 None。"""
    if parent_id in (WATCHLIST_ID, WATCHING_ID):
        return bucket_ids(_watch_queue(session),
                          "queued" if parent_id == WATCHLIST_ID else "watching")
    if parent_id == PENDING_ID:
        # 待审核平铺按空间（v3.5.23）：常规恒空，午夜只见午夜待审核，
        # AV 只见 AV 待审核，全库见非 AV 待审核
        _mm_p = _effective_midnight_mode(session)
        if _mm_p == "living_room":
            return []
        from ..services.classifier import is_av_visible as _is_av_pend
        return [w.work_id for w in _alive_works(session, dead)
                if getattr(w, "review_status", "") == "pending"
                and ((_mm_p == "midnight_only" and is_midnight_visible(w))
                     or (_mm_p == "av_only" and _is_av_pend(w))
                     or (_mm_p == "normal" and not _is_av_pend(w)))]
    if parent_id == REWATCH_ID:
        return [w.work_id for w in _dyn_works(session, dead, "rewatch")]
    if parent_id == RATING_ID:
        return _rated_work_ids(session, dead)
    if parent_id == SUB_TODAY_ID:
        return _calendar_work_ids(SUB_TODAY_ID, session)
    if parent_id == CAL_ROOT_ID:
        # 播出日历平铺按下一集播出日期先后排（哥哥 2026-12-16 定）；今日播出按今天算，无日期垫底
        cal = _calendar_data()
        rows = [r for lst in (cal.get("days") or []) for r in lst]
        _cal_allowed = {wid.hex for wid in _filter_sub_ids_by_mode(
            session, [r.get("work_id") for r in rows])}
        rows = [r for r in rows
                if str(r.get("work_id") or "").replace("-", "") in _cal_allowed]
        rows.sort(key=lambda r: (r.get("next_date") or ((cal.get("date") or "9999-99-99") if r.get("is_today") else "9999-99-99"),
                                 r.get("title") or ""))
        out = []
        for r in rows:
            wid = _parse_uuid_hex(str(r.get("work_id") or ""))
            if wid and wid not in out:
                out.append(wid)
        return out
    if parent_id == TRACK_ROOT_ID:
        # 追看平铺：观看中 → 待观看 → 观看历史去重
        out = []
        for pid in (WATCHING_ID, WATCHLIST_ID, HISTORY_ID):
            for wid in _parent_work_ids(session, dead, pid) or []:
                if wid not in out:
                    out.append(wid)
        return out
    if parent_id == MINE_ROOT_ID:
        out = []
        for pid in (FAV_ROOT_ID, REWATCH_ID, RATING_ID):
            for wid in _parent_work_ids(session, dead, pid) or []:
                if wid not in out:
                    out.append(wid)
        return out
    if parent_id == COL_ROOT_ID:
        # 自定义片单平铺：全部自定义/智能规则片单成员去重
        out = []
        for bs in _my_boxsets(session, get_server_id(session), dead):
            for wid in _parent_work_ids(session, dead, bs["Id"]) or []:
                if wid not in out:
                    out.append(wid)
        return out
    if parent_id == SUB_ROOT_ID:
        if _effective_midnight_mode(session) == "av_only":
            return _av_sub_work_ids(session, dead)
        # 订阅中心切为「平铺大类」模式时直接返回全部订阅作品（空间复核）
        return _filter_sub_ids_by_mode(
            session, _sub_groups(session).get("all") or [])
    if parent_id.startswith(FINE_VIEW_PREFIX):
        fname = _fine_view_from_id(parent_id)
        if not fname:
            return []
        return [
            w.work_id for w in _alive_works(session, dead)
            if work_fine_view_name(w) == fname and _mode_allows_work(w, session)
        ]
    _tr = _parse_top_region_id(parent_id)
    if _tr:
        return [w.work_id for w in _top_group_works(session, dead, _tr[0], _tr[1])]
    _tg = _top_group_from_id(parent_id)
    if _tg:
        return [w.work_id for w in _top_group_works(session, dead, _tg)]
    if parent_id.startswith(CN_MOVIE_SUB_PREFIX):
        return [w.work_id for w in _chinese_movie_sub_works(session, dead, parent_id[len(CN_MOVIE_SUB_PREFIX):])]
    if parent_id.startswith(FOR_MOVIE_SUB_PREFIX):
        return [w.work_id for w in _foreign_movie_sub_works(session, dead, parent_id[len(FOR_MOVIE_SUB_PREFIX):])]
    if parent_id.startswith(COL_PREFIX):
        cid = _parse_uuid_hex(parent_id[len(COL_PREFIX):])
        if not cid:
            return []
        _ids = list(session.scalars(
            select(CollectionItem.work_id)
            .where(CollectionItem.collection_id == cid)
            .order_by(asc(CollectionItem.sort_order), asc(CollectionItem.created_at))
        ).all())
        return _filter_ids_by_mode(session, _ids)
    if parent_id.startswith(USER_SMART_PREFIX):
        sp_id = parent_id[len(USER_SMART_PREFIX):]
        sp = next((x for x in get_smart_playlists(session) if str(x.get("id") or "") == sp_id), None)
        if not sp:
            return []
        return [w.work_id for w in _eval_user_smart_playlist(session, dead, sp.get("rule") or {})
                if _mode_allows_work(w, session)]
    if parent_id.startswith(MID_TIER_PREFIX):
        tier = parent_id[len(MID_TIER_PREFIX):]
        if tier == "recent":
            return [w.work_id for w in _midnight_recent_works(session, dead)]
        if tier in ("art", "adult"):
            return [w.work_id for w in _midnight_tier_works(session, dead, tier)]
        return []
    if parent_id == FAV_ROOT_ID:
        # v2.3.33 我的收藏 = 影视收藏平铺（午夜隔离口径同 _dyn_works favorites）
        return [w.work_id for w in _dyn_works(session, dead, "favorites")]
    if parent_id == HISTORY_ID:
        return _history_work_ids(session, dead)
    if parent_id.startswith(DYN_PREFIX):
        return [w.work_id for w in _dyn_works(session, dead, parent_id[len(DYN_PREFIX):])]
    if parent_id.startswith(SUB_GROUP_PREFIX):
        key = parent_id[len(SUB_GROUP_PREFIX):]
        return _filter_sub_ids_by_mode(
            session, _sub_groups(session).get(key) or [])
    if parent_id.startswith(MID_REGION_PREFIX):
        key = parent_id[len(MID_REGION_PREFIX):]
        region = {v: k for k, v in _MID_REGION_SLUGS.items()}.get(key)
        if region is None:
            try:
                region = _MID_REGION_LEGACY[int(key)]
                if region == "香港":
                    region = "港台"
            except (ValueError, IndexError):
                return []
        return [w.work_id for w in _midnight_region_works(session, dead, region)]
    if parent_id.startswith(TV_ENT_PREFIX):
        try:
            cat = STANDARD_CATEGORIES[int(parent_id[len(TV_ENT_PREFIX):])]
        except (ValueError, IndexError):
            return []
        return [w.work_id for w in _category_works(session, dead, cat)]
    if _av_grp(parent_id) or _av_cat_name(parent_id):
        # v3.5.23 空间白名单：常规/午夜/全库直达 av_grp/av_cat 恒空，
        # 不返回 AV 成员与计数（详情端 v3.5.9 已拦，成员端补齐）
        if _effective_midnight_mode(session) != "av_only":
            return []
        # v3.5.9 修复：AV 一级/二级文件夹成员此前无分支返回 None，
        # Vidora 进一级主映射后二级文件夹全空。成员与计数同口径
        # query_av_by_category，墓碑排除。
        from ..infra.av_store import query_av_by_category
        _name = _av_grp(parent_id)[0] if _av_grp(parent_id) else _av_cat_name(parent_id)
        return [w.work_id for w, _m in query_av_by_category(session, _name)
                if w.work_id not in dead
                and getattr(w, "review_status", "") != "pending"]
    return None


@router.get("/Library/VirtualFolders", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Library/VirtualFolders", dependencies=[Depends(require_emby_auth)])
@router.get("/Library/SelectableMediaFolders", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Library/SelectableMediaFolders", dependencies=[Depends(require_emby_auth)])
def library_virtual_folders():
    views = user_views(EMBY_USER_ID)["Items"]
    return [
        {
            "Name": v["Name"],
            "Id": v["Id"],
            "ItemId": v["Id"],
            "PrimaryImageTag": (v.get("ImageTags") or {}).get("Primary", ""),
            "CollectionType": v["CollectionType"],
            "Locations": [f"/virtual/{v['Name']}"],
        }
        for v in views
    ]


@router.get("/Library/VirtualFolders/Query", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Library/VirtualFolders/Query", dependencies=[Depends(require_emby_auth)])
def library_virtual_folders_query():
    folders = library_virtual_folders()
    return {"Items": [
        {**f, "LibraryOptions": {"PathInfos": [{"Path": loc} for loc in f["Locations"]]}}
        for f in folders
    ], "TotalRecordCount": len(folders), "StartIndex": 0}


@router.get("/Items/Counts", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Items/Counts", dependencies=[Depends(require_emby_auth)])
def items_counts():
    with Session() as s:
        dead = _active_tombstone_work_ids(s)
        # v2.5.47 性能：电影/剧集/集数一次聚合查询（旧实现 3 次标量查询
        # 各扫一遍子查询）；BoxSet 数走 _root_boxsets 60s SWR 缓存，
        # 不再每次现算 _my_boxsets（智能片单评估占 Counts 大头）。
        # 过滤口径不变：merged_into 为空 + 生效模式 + 墓碑排除。
        # v3.5.13 统计空间隔离：统一套 _mode_filter_stmt（与 /Genres、/Years 同口径）。
        # 旧手写条件漏 av_only 分支（AV 显示全库总和）、living_room 未排除 AV
        # （常规混入 AV）；normal 亦不混 AV。两条语句分别构造、各自套过滤。
        def _counts_stmt(stmt):
            stmt = _mode_filter_stmt(
                stmt.where(Work.merged_into_work_id.is_(None)), s)
            if dead:
                stmt = stmt.where(Work.work_id.not_in(dead))
            return stmt
        ep_count = _counts_stmt(
            select(func.count(Episode.episode_id))
            .join(Work, Work.work_id == Episode.work_id)
            .where(~_av_work_cond())  # AV 按电影计，集数不计 AV（v3.5.21）
        ).scalar_subquery()
        movies, series, episodes = s.execute(_counts_stmt(
            select(
                func.coalesce(func.sum(case((_player_movie_cond(), 1), else_=0)), 0),
                func.coalesce(func.sum(case((_player_series_cond(), 1), else_=0)), 0),
                ep_count,
            )
        )).one()
        # v3.5.26 BoxSetCount 与库数一致：= 当前空间 Views
        # 媒体库数（此前严格模式数自定义片单、旧地址数全库
        # Collection，三空间 1/0/0 与首页库数对不上）
        boxsets = len(user_views(EMBY_USER_ID).get("Items") or [])
    return {
        "MovieCount": int(movies),
        "SeriesCount": int(series),
        "EpisodeCount": int(episodes),
        "GameCount": 0,
        "ArtistCount": 0,
        "ProgramCount": 0,
        "GameSystemCount": 0,
        "TrailerCount": 0,
        "SongCount": 0,
        "AlbumCount": 0,
        "MusicVideoCount": 0,
        "BoxSetCount": int(boxsets),
        "BookCount": 0,
        "ItemCount": int(movies + series + episodes),
    }


# ---------------- 3. 筛选元数据（体裁 / 年份 / 演员） ----------------

def _scoped_works_for_parent(session, parent_id: str) -> List[Work]:
    """C21：为 /Genres /Years /Studios /Tags /Items/Filters 提供全容器类型 ParentId 过滤
    （覆盖 fine_* / top_* / top_reg_* / av_grp_* / av_cat_* / col_* / smart_* / mid_* / cat_* / tv_ent_*）。"""
    pid = str(parent_id or "").strip()
    if not pid:
        return []
    rows, _tot = _query_works(session, parent_id=pid, start_index=0, limit=1000)
    return list(rows)


@router.get("/Genres", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Genres", dependencies=[Depends(require_emby_auth)])
def list_genres(ParentId: str = Query(default="")):
    with Session() as s:
        sid = get_server_id(s)
        pid = (ParentId or "").strip()
        if pid:
            _works = _scoped_works_for_parent(s, pid)
        else:
            stmt = _mode_filter_stmt(
                select(Work.work_id, Work.genres, Work.classification_state,
                       Work.primary_category)
                .where(Work.merged_into_work_id.is_(None)), s)
            _dead_g = _active_tombstone_work_ids(s)
            if _dead_g:
                stmt = stmt.where(Work.work_id.not_in(_dead_g))
            from types import SimpleNamespace as _NS
            _works = [_NS(work_id=r[0], genres=r[1], classification_state=r[2],
                          primary_category=r[3]) for r in s.execute(stmt).all()]
        _amap = _av_meta_map(s, _works)
        g_counts: Dict[str, int] = {}
        for _w in _works:
            for gs in _genre_names_of_work(_w, _amap.get(_w.work_id)):
                g_counts[gs] = g_counts.get(gs, 0) + 1
    # v3.5.25：/Genres 带图（ImageTags，取图端点按成员样本渲染
    # 封面）、计数不含墓碑、与成员查询同口径
    items = [
        {"Name": g, "ServerId": sid, "Id": _det_id("genre", g), "Type": "Genre",
         "ChildCount": cnt, "RecursiveItemCount": cnt,
         "ImageTags": {"Primary": _det_id("genre", g)[:12]},
         "PrimaryImageAspectRatio": 0.6666667}
        for g, cnt in sorted(g_counts.items(), key=lambda x: (-x[1], x[0]))
    ]
    return {"Items": items, "TotalRecordCount": len(items)}


@router.get("/Years", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Years", dependencies=[Depends(require_emby_auth)])
def list_years(ParentId: str = Query(default="")):
    with Session() as s:
        sid = get_server_id(s)
        pid = (ParentId or "").strip()
        if pid:
            y_counts: Dict[int, int] = {}
            for _w in _scoped_works_for_parent(s, pid):
                if _w.year is not None:
                    y_counts[int(_w.year)] = y_counts.get(int(_w.year), 0) + 1
            rows = sorted(y_counts.items(), key=lambda x: -x[0])
        else:
            stmt = _mode_filter_stmt(select(Work.year, func.count(Work.work_id)).where(
                Work.merged_into_work_id.is_(None), Work.year.is_not(None)
            ), s)
            _dead_y = _active_tombstone_work_ids(s)
            if _dead_y:
                stmt = stmt.where(Work.work_id.not_in(_dead_y))
            rows = s.execute(stmt.group_by(Work.year).order_by(desc(Work.year))).all()
    items = [
        {"Name": str(y), "ServerId": sid, "Id": _det_id("year", str(y)), "Type": "Year",
         "ChildCount": int(cnt), "RecursiveItemCount": int(cnt),
         "ImageTags": {"Primary": _det_id("year", str(y))[:12]}}
        for y, cnt in rows
    ]
    return {"Items": items, "TotalRecordCount": len(items)}


@router.get("/Persons", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Persons", dependencies=[Depends(require_emby_auth)])
def list_persons(
    SearchTerm: str = Query(default=""),
    IsFavorite: Optional[bool] = Query(default=None),
    Filters: str = Query(default=""),
    PersonTypes: str = Query(default=""),
    StartIndex: int = Query(default=0),
    Limit: int = Query(default=0),
):
    """人物全量分页（v3.5.25）：此前只回收藏人物（常规 3 vs 实际
    约 3 万）。现按当前空间返回全部演职员（成员计数同口径、
    不含墓碑），IsFavorite/Filters=IsFavorite 才只回收藏；
    Limit=0 返回全部（上限 5000），TotalRecordCount 为全量。"""
    with Session() as s:
        sid = get_server_id(s)
        favs = _fav_persons(s)
        fav_ids = {str(p.get("person_id") or _det_id("person", str(p.get("name") or ""))).lower()
                   for p in favs if str(p.get("name") or "").strip()}
        want_fav = IsFavorite is True or "isfavorite" in {
            f.strip().lower() for f in (Filters or "").split(",") if f.strip()}
        index = _person_index(s)
        # 空间分类轻查询：人物在本空间的作品数（墓碑排除）
        dead = _active_tombstone_work_ids(s)
        mm = _effective_midnight_mode(s)
        bucket_of: Dict[Any, List[str]] = {}
        for wid, state, cat, review in s.execute(select(
                Work.work_id, Work.classification_state,
                Work.primary_category, Work.review_status).where(
                Work.merged_into_work_id.is_(None))).all():
            if wid not in dead:
                bucket_of[wid] = _space_buckets(state, cat, review)
        q = SearchTerm.strip().lower()
        types = {t.strip().lower() for t in (PersonTypes or "").split(",") if t.strip()}
        rows = []
        for pid, ent in index.items():
            cnt = sum(1 for wid in (ent.get("work_ids") or set())
                      if mm in bucket_of.get(wid, ()))
            is_fav = pid.lower() in fav_ids
            if cnt <= 0 and not is_fav:
                continue
            if want_fav and not is_fav:
                continue
            if IsFavorite is False and is_fav:
                continue
            name = str(ent.get("name") or "").strip()
            if not name or (q and q not in name.lower()):
                continue
            if types and str(ent.get("type") or "Actor").lower() not in types:
                continue
            rows.append((pid, ent, cnt, is_fav))
        # 收藏人物不在索引时补入（与详情兜底同口径）
        if want_fav:
            have = {r[0].lower() for r in rows}
            for p_ in favs:
                name = str(p_.get("name") or "").strip()
                pid = str(p_.get("person_id") or _det_id("person", name))
                if name and pid.lower() not in have and (not q or q in name.lower()):
                    rows.append((pid, {"name": name, "role": str(p_.get("role") or "演员"),
                                       "type": "Actor"}, 0, True))
        rows.sort(key=lambda r: (-r[2], str(r[1].get("name") or "")))
        total = len(rows)
        start = max(0, int(StartIndex or 0))
        lim = int(Limit or 0)
        page = rows[start:start + lim] if lim > 0 else rows[start:start + 5000]
        items = [{
            "Name": str(ent.get("name") or ""),
            "ServerId": sid,
            "Id": pid,
            "Type": "Person",
            "Role": str(ent.get("role") or "演员"),
            "ChildCount": cnt,
            "RecursiveItemCount": cnt,
            "PrimaryImageAspectRatio": 0.6666667,
            "ImageTags": {"Primary": _person_image_tag(pid)},
            "UserData": {"IsFavorite": is_fav, "PlaybackPositionTicks": 0,
                         "PlayCount": 0, "Played": False, "Key": pid},
        } for pid, ent, cnt, is_fav in page]
    return {"Items": items, "TotalRecordCount": total, "StartIndex": start}


@router.get("/Persons/{person_name}", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Persons/{person_name}", dependencies=[Depends(require_emby_auth)])
def get_person_by_name(person_name: str):
    with Session() as s:
        sid = get_server_id(s)
        dto = _person_dto(s, _det_id("person", person_name.strip()), sid)
        if dto:
            return dto
    raise HTTPException(status_code=404, detail="person not found")


def _named_list(session, sid: str, typ: str, search_term: str = "",
                start_index: int = 0, limit: int = 0, parent_id: str = ""):
    """Studios/Tags 列表统一出口（v3.5.25 / C21）：计数按空间、不含墓碑、带图，
    传 ParentId 时严格限定于该容器内作品（兼容 fine_*/top_*/av_grp_*/av_cat_*/col_*）。"""
    q = (search_term or "").strip().lower()
    pid = (parent_id or "").strip()
    rows = []
    if pid:
        _works = _scoped_works_for_parent(session, pid)
        _amap = _av_meta_map(session, _works)
        counts: Dict[str, int] = {}
        for _w in _works:
            names = (
                _studio_names_of_work(_w, _amap.get(_w.work_id))
                if typ == "Studio"
                else _tag_names_of_work(_w, _amap.get(_w.work_id))
            )
            for nm in names:
                if q and q not in nm.lower():
                    continue
                counts[nm] = counts.get(nm, 0) + 1
        prefix = "studio" if typ == "Studio" else "tag"
        for nm, cnt in counts.items():
            eid = _det_id(prefix, nm)
            rows.append((eid, {"Name": nm, "Type": typ}, cnt))
    else:
        for eid, ent in _named_entity_map(session).items():
            if ent.get("Type") != typ:
                continue
            cnt = _named_count(session, ent)
            if cnt <= 0 or (q and q not in str(ent["Name"]).lower()):
                continue
            rows.append((eid, ent, cnt))
    rows.sort(key=lambda r: (-r[2], str(r[1]["Name"])))
    total = len(rows)
    start = max(0, int(start_index or 0))
    page = rows[start:start + limit] if limit and limit > 0 else rows[start:]
    items = [{
        "Name": ent["Name"], "ServerId": sid, "Id": eid, "Type": typ,
        "ChildCount": cnt, "RecursiveItemCount": cnt,
        "ImageTags": {"Primary": eid[:12]},
        "PrimaryImageAspectRatio": 0.6666667,
        "UserData": {"IsFavorite": False, "Played": False, "Key": eid},
    } for eid, ent, cnt in page]
    return {"Items": items, "TotalRecordCount": total, "StartIndex": start}


@router.get("/Studios", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Studios", dependencies=[Depends(require_emby_auth)])
def list_studios(ParentId: str = Query(default=""),
                 SearchTerm: str = Query(default=""),
                 StartIndex: int = Query(default=0),
                 Limit: int = Query(default=0)):
    with Session() as s:
        return _named_list(s, get_server_id(s), "Studio",
                           SearchTerm, StartIndex, Limit, parent_id=ParentId)


@router.get("/Tags", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Tags", dependencies=[Depends(require_emby_auth)])
def list_tags(ParentId: str = Query(default=""),
              SearchTerm: str = Query(default=""),
              StartIndex: int = Query(default=0),
              Limit: int = Query(default=0)):
    with Session() as s:
        return _named_list(s, get_server_id(s), "Tag",
                           SearchTerm, StartIndex, Limit, parent_id=ParentId)


@router.get("/Items/Filters", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Items/Filters", dependencies=[Depends(require_emby_auth)])
@router.get("/Items/Filters2", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Items/Filters2", dependencies=[Depends(require_emby_auth)])
def items_filters(ParentId: str = Query(default="")):
    gs = [x["Name"] for x in list_genres(ParentId=ParentId)["Items"]]
    ys = [int(x["Name"]) for x in list_years(ParentId=ParentId)["Items"] if x["Name"].isdigit()]
    # v3.5.25 / C21：Tags/OfficialRatings 遵循 ParentId 与空间+墓碑
    with Session() as s:
        pid = (ParentId or "").strip()
        tags = [x["Name"] for x in _named_list(s, get_server_id(s), "Tag", parent_id=pid)["Items"]]
        from collections import Counter as _Counter
        if pid:
            _works = _scoped_works_for_parent(s, pid)
            ratings = [name for name, _c in _Counter(
                str((w.meta_json or {}).get("official_rating") or "").strip()
                for w in _works
                if isinstance(w.meta_json, dict) and str(w.meta_json.get("official_rating") or "").strip()
            ).most_common()]
        else:
            dead = _active_tombstone_work_ids(s)
            stmt = _mode_filter_stmt(select(
                Work.meta_json["official_rating"]).where(
                Work.merged_into_work_id.is_(None)), s)
            if dead:
                stmt = stmt.where(Work.work_id.not_in(dead))
            ratings = [name for name, _c in _Counter(
                str(r[0]).strip() for r in s.execute(stmt).all()
                if r[0] and str(r[0]).strip()).most_common()]
    return {"Genres": gs, "Tags": tags, "OfficialRatings": ratings, "Years": ys}


# ---------------- 4. 海报墙 / 分页列表 / 片单合集 / 筛选 ----------------

def _query_works(
    session,
    parent_id: str = "",
    include_types: str = "",
    search_term: str = "",
    is_favorite: Optional[bool] = None,
    is_played: Optional[bool] = None,
    has_tmdb: Optional[bool] = None,
    genres_filter: str = "",
    genre_ids: str = "",
    studios_filter: str = "",
    studio_ids: str = "",
    years_filter: str = "",
    person_ids: str = "",
    tags_filter: str = "",
    no_pin: bool = False,
    any_provider_id_equals: str = "",
    sort_by: str = "DateCreated",
    sort_order: str = "Descending",
    start_index: int = 0,
    limit: int = 50,
):
    dead = _active_tombstone_work_ids(session)
    # v3.5.23 ParentId 白名单：未知非 UUID 父级恒空，不再返回全库
    if parent_id and not _parse_uuid_hex(parent_id) and parent_id not in (
            SUB_ROOT_ID, SUB_TODAY_ID, CAL_ROOT_ID, HISTORY_ID, FAV_ROOT_ID,
            TRACK_ROOT_ID, MINE_ROOT_ID, RATING_ID, REWATCH_ID, PENDING_ID,
            WATCHLIST_ID, WATCHING_ID, COL_ROOT_ID, TV_ENT_ROOT_ID) \
            and not parent_id.startswith((
                DYN_PREFIX, SUB_GROUP_PREFIX, CAL_DAY_PREFIX, MID_REGION_PREFIX,
                MID_TIER_PREFIX, USER_SMART_PREFIX, TV_ENT_PREFIX,
                FINE_VIEW_PREFIX, CN_MOVIE_SUB_PREFIX, FOR_MOVIE_SUB_PREFIX,
                TOP_GROUP_PREFIX, TOP_REGION_PREFIX, AV_GRP_PREFIX,
                AV_CAT_PREFIX, COL_PREFIX, SMART_COL_PREFIX, CAT_PREFIX)) \
            and not _top_group_from_id(parent_id):
        return [], 0
    # v2.5.9：成员已按来源标记/三档算好的父级不再叠加大类过滤，
    # 否则常规标记的午夜大类订阅、午夜收藏/评分/历史等会被二次误伤。
    # v3.5.23：仅订阅（来源标记口径）/追看队列（手动加入例外）/待审核
    # 保留成员自带口径；收藏/历史/评分/百看不厌/我的/动态项成员已按
    # 生效空间算，查询再叠 _mode_filter_stmt 双保险，防成员源漏过滤串台
    # v3.5.25 ParentId 语义：人物/Genre/Studio/Year/Tag 的 Id 作
    # ParentId 可用（此前三空间 404 或返回全库）。det_id 是 32 位
    # hex 会被当 UUID 解析，先与作品/实体对账再分流。
    if parent_id and len(parent_id) == 32 and all(
            c in "0123456789abcdef" for c in parent_id.lower()):
        _wid_p = _parse_uuid_hex(parent_id)
        if _wid_p and session.get(Work, _wid_p) is not None:
            return [], 0  # 作品 ParentId 的季/集由上层端点处理
        _ent_p = _named_entity_map(session).get(parent_id.lower())
        if _ent_p:
            if _named_count(session, _ent_p) <= 0:
                return [], 0
            if _ent_p["Type"] == "Genre":
                genre_ids = (genre_ids + "," + parent_id).strip(",")
            elif _ent_p["Type"] == "Studio":
                studio_ids = (studio_ids + "," + parent_id).strip(",")
            elif _ent_p["Type"] == "Tag":
                tags_filter = (tags_filter + "," + _ent_p["Name"]).strip(",")
            elif _ent_p["Type"] == "Year":
                years_filter = (years_filter + "," + _ent_p["Name"]).strip(",")
            parent_id = ""
        elif parent_id.lower() in _person_index(session):
            person_ids = (person_ids + "," + parent_id).strip(",")
            parent_id = ""
        else:
            return [], 0  # 未知 UUID 父级恒空，不再返回全库
    _scoped_parent = parent_id in (
        SUB_ROOT_ID, SUB_TODAY_ID, CAL_ROOT_ID,
        TRACK_ROOT_ID, PENDING_ID, WATCHLIST_ID, WATCHING_ID,
    ) or parent_id.startswith((SUB_GROUP_PREFIX, CAL_DAY_PREFIX))
    _base_stmt = select(Work).where(Work.merged_into_work_id.is_(None))
    stmt = _base_stmt if _scoped_parent else _mode_filter_stmt(_base_stmt, session)
    if dead:
        stmt = stmt.where(Work.work_id.not_in(dead))

    smart_scene_tag = ""
    col_rank_map: Dict[uuid.UUID, int] = {}
    if parent_id and (
        parent_id in (SUB_ROOT_ID, HISTORY_ID, FAV_ROOT_ID, TRACK_ROOT_ID, MINE_ROOT_ID, COL_ROOT_ID, RATING_ID, PENDING_ID)
        or parent_id.startswith((
            DYN_PREFIX, SUB_GROUP_PREFIX, MID_REGION_PREFIX, MID_TIER_PREFIX,
            USER_SMART_PREFIX, TV_ENT_PREFIX, FINE_VIEW_PREFIX,
            CN_MOVIE_SUB_PREFIX, FOR_MOVIE_SUB_PREFIX, TOP_REGION_PREFIX,
            AV_GRP_PREFIX, AV_CAT_PREFIX,
        ))
    ):
        _ids = _parent_work_ids(session, dead, parent_id) or []
        if not _ids:
            return [], 0
        if not parent_id.startswith(FINE_VIEW_PREFIX):
            col_rank_map = {wid: i for i, wid in enumerate(_ids)}
        stmt = stmt.where(Work.work_id.in_(_ids))
    elif parent_id:
        top_grp = _top_group_from_id(parent_id)
        if top_grp:
            cats = TOP_GROUP_TO_CATEGORIES.get(top_grp) or ()
            stmt = stmt.where(Work.primary_category.in_(cats))
        elif parent_id in (WATCHLIST_ID, WATCHING_ID):
            _ids = bucket_ids(_watch_queue(session), "queued" if parent_id == WATCHLIST_ID else "watching")
            stmt = stmt.where(Work.work_id.in_(_ids)) if _ids else stmt.where(Work.work_id.is_(None))
        elif parent_id == REWATCH_ID:
            stmt = stmt.where(*_rewatch_cond(session))
        elif parent_id == SUB_TODAY_ID or parent_id.startswith(CAL_DAY_PREFIX):
            cal_ids = _calendar_work_ids(parent_id, session)
            if not cal_ids:
                return [], 0
            col_rank_map = {wid: i for i, wid in enumerate(cal_ids)}
            stmt = stmt.where(Work.work_id.in_(cal_ids))
        elif parent_id.startswith(SMART_COL_PREFIX):
            skey = parent_id[len(SMART_COL_PREFIX) :]
            stmt = stmt.where(*_rewatch_cond(session))
            if skey == "ten":
                if _users.is_admin():
                    stmt = stmt.where(Work.personal_rating == 10)
                else:
                    from ..models.schema import UserWorkState

                    stmt = stmt.where(Work.work_id.in_(select(UserWorkState.work_id).where(
                        UserWorkState.user_id == _users.current_user_id(),
                        UserWorkState.personal_rating == 10)))
            else:
                smart_scene_tag = skey
        else:
            cat = _cat_from_id(parent_id)
            if cat:
                stmt = stmt.where(Work.primary_category == cat)
            elif parent_id.startswith(COL_PREFIX):
                cid = _parse_uuid_hex(parent_id[len(COL_PREFIX) :])
                if cid:
                    col_rows = session.execute(
                        select(CollectionItem.work_id, CollectionItem.sort_order)
                        .where(CollectionItem.collection_id == cid)
                        .order_by(asc(CollectionItem.sort_order), asc(CollectionItem.created_at))
                    ).all()
                    if not col_rows:
                        return [], 0
                    col_wids = [r[0] for r in col_rows]
                    col_rank_map = {r[0]: idx for idx, r in enumerate(col_rows)}
                    stmt = stmt.where(Work.work_id.in_(col_wids))

    if include_types:
        types = {t.strip().lower() for t in include_types.split(",") if t.strip()}
        wanted_mt = set()
        if "movie" in types:
            wanted_mt.add("movie")
        if "series" in types:
            wanted_mt.add("tv")
        if wanted_mt == {"movie"}:
            stmt = stmt.where(_player_movie_cond())  # AV 里番算电影
        elif wanted_mt == {"tv"}:
            stmt = stmt.where(_player_series_cond())
        elif not wanted_mt and "episode" in types:
            return [], 0

    _search_q = search_term.strip()
    if _search_q:
        # v3.5.25 搜索扩围：标题/原名/别名(sort_title)/TMDB/IMDb/
        # 豆瓣 + 演员/类型/片商（JSONB 文本）+ AV 番号/片商/系列/
        # 女优/标签。通配符转义（%/_ 不再返回全库），精确优先排序
        # 在下方 order_by。别名无独立数据源，以原名+sort_title 覆盖。
        from sqlalchemy import String as _Str, cast as _cast
        _esc = (_search_q.replace("\\", "\\\\")
                .replace("%", "\\%").replace("_", "\\_"))
        q = f"%{_esc}%"
        try:
            from ..models.schema import AvWorkMeta as _AvM
            stmt = stmt.outerjoin(_AvM, _AvM.work_id == Work.work_id)
            _av_conds = [
                _AvM.canonical_code.ilike(q, escape="\\"),
                _AvM.studio.ilike(q, escape="\\"),
                _AvM.series_name.ilike(q, escape="\\"),
                _cast(_AvM.actresses, _Str).ilike(q, escape="\\"),
                _cast(_AvM.av_tags, _Str).ilike(q, escape="\\"),
                _AvM.primary_av_category.ilike(q, escape="\\"),
            ]
        except Exception:
            _av_conds = []
        stmt = stmt.where(or_(
            Work.canonical_title.ilike(q, escape="\\"),
            Work.original_title.ilike(q, escape="\\"),
            Work.sort_title.ilike(q, escape="\\"),
            Work.tmdb_id == _search_q,
            Work.imdb_id == _search_q,
            Work.douban_id == _search_q,
            _cast(Work.genres, _Str).ilike(q, escape="\\"),
            _cast(Work.meta_json["people"], _Str).ilike(q, escape="\\"),
            _cast(Work.meta_json["av_people"], _Str).ilike(q, escape="\\"),
            _cast(Work.meta_json["studios"], _Str).ilike(q, escape="\\"),
            *_av_conds,
        ))

    if _users.is_admin():
        if is_favorite is True:
            # v3.5.26 收藏口径统一：Filters=IsFavorite 与影视
            # 收藏库同为真收藏 loved（want 只进待观看，DTO 红心
            # 仍 want+loved 都亮，点收藏不灭灯）
            stmt = stmt.where(Work.is_favorite.is_(True), or_(
                Work.meta_json["favorite_intent"].astext.is_(None),
                Work.meta_json["favorite_intent"].astext != "want"))
        elif is_favorite is False:
            stmt = stmt.where(or_(Work.is_favorite.is_(False),
                                  Work.meta_json["favorite_intent"].astext == "want"))
        if is_played is True:
            stmt = stmt.where(Work.is_played.is_(True))
        elif is_played is False:
            stmt = stmt.where(Work.is_played.is_(False))
    else:
        from ..models.schema import UserWorkState

        _uid = _users.current_user_id()
        if is_favorite is True:
            stmt = stmt.where(Work.work_id.in_(select(UserWorkState.work_id).where(
                UserWorkState.user_id == _uid, UserWorkState.is_favorite.is_(True),
                UserWorkState.favorite_intent != "want")))
        elif is_favorite is False:
            stmt = stmt.where(Work.work_id.not_in(select(UserWorkState.work_id).where(
                UserWorkState.user_id == _uid, UserWorkState.is_favorite.is_(True),
                UserWorkState.favorite_intent != "want")))
        if is_played is True:
            stmt = stmt.where(Work.work_id.in_(select(UserWorkState.work_id).where(
                UserWorkState.user_id == _uid, UserWorkState.is_played.is_(True))))
        elif is_played is False:
            stmt = stmt.where(Work.work_id.not_in(select(UserWorkState.work_id).where(
                UserWorkState.user_id == _uid, UserWorkState.is_played.is_(True))))
    # v3.5.44 首页大海报（哥哥定）：HasTmdbId=true 即 Vidora 首页
    # 推荐候选请求，三空间统一口径——排除待审核（此前午夜
    # pending 会混进午夜大海报，常规/AV 已排除、午夜漏了），
    # 排序优先百看不厌、其次最新入库（见下方 order_by 分档）。
    _hero = has_tmdb is True
    if _hero:
        stmt = stmt.where(Work.review_status != "pending")
    if has_tmdb is True and _effective_midnight_mode(session) != "av_only":
        # v3.5.27 首页大海报：Vidora 首页推荐带 HasTmdbId=true 拉
        # Primary/Backdrop/Logo。AV 作品无 TMDB（元数据以番号/
        # Javdb/Dmm/Fc2 为准），AV 空间若按 TMDB 过滤恒为 0 条、
        # 大海报整块不显示；AV 空间不套此过滤，常规/午夜保持原口径。
        stmt = stmt.where(Work.tmdb_id != "")
    elif has_tmdb is True:
        # v3.5.49 / v3.5.71 AV 首页大海报严格纯净口径：
        # 1) 排除 0 字节空壳与误刮 TMDB 的假电影（只认 tmdb_id == "" 且有实体的 AV）；
        # 2) 仅从有正规番号的真人商业 AV 筛选，严格排除 9 个非番号分类 + 里番 + 院线三级 + 待复核。
        from ..models.schema import AvWorkMeta as _AvHeroM

        _hero_excluded_cats = (
            "2D 里番", "3D 动漫", "私拍合集", "AV院线三级", "院线三级", "AV未分类（待复核）",
            "成人短剧", "探花约拍", "网红博主", "国产剧情", "私拍自拍",
            "中文主播", "韩国 BJ", "欧美主播", "其他精选",
        )
        _hero_av_wids = (
            select(_AvHeroM.work_id)
            .where(
                _AvHeroM.is_playable.is_(True),
                _AvHeroM.canonical_code != "",
                ~_AvHeroM.canonical_code.like("EPISODIC:%"),
                ~_AvHeroM.primary_av_category.in_(_hero_excluded_cats),
            )
        )
        _real_rv_wids = select(ResourceVersion.work_id).where(
            ResourceVersion.size_bytes > 0,
            ResourceVersion.availability == "current",
        )
        stmt = stmt.where(
            Work.tmdb_id == "",
            Work.rating.is_not(None),
            Work.overview != "",
            Work.year.is_not(None),
            Work.work_id.in_(_hero_av_wids),
            Work.work_id.in_(_real_rv_wids),
        )  # 背景图由海报文件生成 BackdropImageTags，不靠 backdrop_path（AV 存量恒空）
    elif _effective_midnight_mode(session) == "av_only" and (
        (no_pin and (not parent_id or bool(_av_grp(parent_id))))
        or (
            not parent_id
            and not _search_q
            and is_favorite is None
            and is_played is None
            and not any((genres_filter, genre_ids, studios_filter, studio_ids, tags_filter, years_filter, person_ids))
            and (sort_by or "").split(",")[0].strip().lower() in ("datecreated", "datelastcontentadded", "premieredate")
        )
    ):
        # v3.5.49 / v3.5.71 / v3.5.77 AV 首页 Latest & 最近入库纯净门禁：
        # 根目录 Latest 及 SenPlayer/Vidora「最近入库」（无 ParentId、无搜索筛选、按入库时间倒序）
        # 只返回有正规番号的真人 AV（杜绝中文主播/私拍抢占大海报与最近入库）；
        # 带具体 av_grp parent_id 时排除待审核、误挂 TMDB 与 0 字节目录空壳。
        from ..models.schema import AvWorkMeta as _AvLatestM

        _latest_conds = [
            _AvLatestM.is_playable.is_(True),
            ~_AvLatestM.primary_av_category.in_(
                ("2D 里番", "3D 动漫", "私拍合集", "AV未分类（待复核）")
            ),
        ]
        if not parent_id:
            _latest_conds.extend([
                _AvLatestM.canonical_code != "",
                ~_AvLatestM.canonical_code.like("EPISODIC:%"),
                ~_AvLatestM.primary_av_category.in_((
                    "成人短剧", "探花约拍", "网红博主", "国产剧情", "私拍自拍",
                    "中文主播", "韩国 BJ", "欧美主播", "其他精选", "院线三级", "AV院线三级",
                )),
            ])
        stmt = stmt.where(
            Work.review_status != "pending",
            Work.tmdb_id == "",
            Work.work_id.in_(select(ResourceVersion.work_id).where(
                ResourceVersion.size_bytes > 0,
                ResourceVersion.availability == "current",
            )),
            Work.work_id.in_(
                select(_AvLatestM.work_id).where(*_latest_conds)
            ),
        )
    if years_filter:
        ys = [int(y.strip()) for y in years_filter.split(",") if y.strip().isdigit()]
        if ys:
            stmt = stmt.where(Work.year.in_(ys))
    if any_provider_id_equals.strip():
        conds = []
        for token in any_provider_id_equals.split(","):
            token = token.strip()
            if "." in token:
                prov, val = token.split(".", 1)
                prov_l, val = prov.strip().lower(), val.strip()
                if prov_l == "tmdb" and val:
                    conds.append(Work.tmdb_id == val)
                elif prov_l == "imdb" and val:
                    conds.append(Work.imdb_id == val)
        if conds:
            stmt = stmt.where(or_(*conds))
        else:
            return [], 0

    # v3.5.26 Genre/Studio/Tag/Person 筛选下推 SQL（此前内存
    # 全表过滤 0.5-2.1s）：PG 用 JSONB contains/正则，人物用
    # 索引 work_ids；非 PG（sqlite 测试）回退下方内存过滤。
    _sql_filtered = False
    _is_pg = False
    try:
        _is_pg = session.bind is not None and session.bind.dialect.name == "postgresql"
    except Exception:
        _is_pg = False
    if person_ids.strip():
        _want_pids = {x.strip().lower() for x in person_ids.split(",") if x.strip()}
        _pidx = _person_index(session)
        _pwids = set()
        for _pid in _want_pids:
            _pwids |= set((_pidx.get(_pid) or {}).get("work_ids") or set())
        stmt = stmt.where(Work.work_id.in_(_pwids)) if _pwids else stmt.where(Work.work_id.is_(None))
        person_ids = ""
    if _is_pg and (genres_filter.strip() or genre_ids.strip()
                   or studios_filter.strip() or studio_ids.strip()
                   or tags_filter.strip()):
        from sqlalchemy import String as _Str2, cast as _cast3
        from sqlalchemy.orm import aliased as _aliased
        from ..models.schema import AvWorkMeta as _AvF
        _avf = _aliased(_AvF)
        stmt = stmt.outerjoin(_avf, _avf.work_id == Work.work_id)
        _named_all = _named_entity_map(session)
        _canon = {}
        for _ent in _named_all.values():
            _canon.setdefault(str(_ent.get("Name") or "").lower(),
                              str(_ent.get("Name") or ""))
        def _want_names(raw_filter: str, raw_ids: str, typ: str):
            names = []
            for x in raw_filter.replace("|", ",").split(","):
                x = x.strip()
                if x:
                    names.append(_canon.get(x.lower(), x))
            for i in raw_ids.split(","):
                ent = _named_all.get(i.strip().lower())
                if ent and ent.get("Type") == typ:
                    names.append(str(ent["Name"]))
            return list(dict.fromkeys(names))
        if genres_filter.strip() or genre_ids.strip():
            _conds = []
            for _nm in _want_names(genres_filter, genre_ids, "Genre"):
                _conds += [Work.genres.contains([_nm]),
                           func.lower(_avf.primary_av_category) == _nm.lower(),
                           _avf.version_categories.contains([_nm]),
                           _avf.av_tags.contains([_nm])]
            stmt = stmt.where(or_(*_conds)) if _conds else stmt.where(Work.work_id.is_(None))
            genres_filter = genre_ids = ""
        if studios_filter.strip() or studio_ids.strip():
            _conds = []
            for _nm in _want_names(studios_filter, studio_ids, "Studio"):
                _esc_nm = re.escape(_nm)
                _conds += [
                    _cast3(Work.meta_json["studios"], _Str2).op("~*")(
                        r'"Name"\s*:\s*"' + _esc_nm
                        + r'([,\s]+(Inc|LLC|Ltd|Co)\.?)?"'),
                    func.lower(_avf.studio) == _nm.lower(),
                ]
            stmt = stmt.where(or_(*_conds)) if _conds else stmt.where(Work.work_id.is_(None))
            studios_filter = studio_ids = ""
        if tags_filter.strip():
            _conds = []
            for _nm in _want_names(tags_filter, "", "Tag"):
                _conds += [Work.intake_tags.contains([_nm]),
                           Work.personal_tags.contains([_nm]),
                           _avf.av_tags.contains([_nm])]
                if _nm == "中文字幕":
                    _conds.append(_avf.has_zh_sub.is_(True))
            stmt = stmt.where(or_(*_conds)) if _conds else stmt.where(Work.work_id.is_(None))
            tags_filter = ""
        _sql_filtered = True

    first_sort = (sort_by or "DateCreated").split(",")[0].strip().lower()
    is_asc = (sort_order or "").lower().startswith("asc")
    order_fn = asc if is_asc else desc
    # v3.5.25：Latest(no_pin) 与搜索不套置顶（教父不再劫持最新/
    # 搜索首位），置顶只在库内浏览生效（哥哥定特殊要求保留）。
    # v3.5.44 大海报候选不套置顶：百看不厌第一档，置顶只在
    # 库内浏览生效（av_grp 首页行附电影同走 has_tmdb 口径）。
    pin_cols = (desc(Work.is_pinned), desc(Work.pinned_at).nullslast()) \
        if parent_id and not no_pin and not _search_q and not _hero else ()
    # v3.5.44 大海报分档：0=百看不厌（与百看不厌入口同口径，
    # 空间已由 _mode_filter_stmt 隔离），1=其余；档内按最新
    # 入库排。只在首页候选的入库类排序下生效，播放器明确选
    # 名称/评分等排序时仍严格按所选排（v2.4.42），搜索相关性
    # 也不被大海报分档劫持。
    _hero_tier = (case((_rewatch_base_cond(), 0), else_=1),) \
        if _hero and not _search_q and first_sort in (
            "datelastcontentadded", "datecreated", "default", "") else ()
    # v2.4.42 哥哥定：除置顶等特殊要求外，严格按播放器所选筛选排序。
    # 旧版午夜「创建时间」被劫持成评分/频次序、新补录的片埋后面，已去掉；
    # 评分中心/百看不厌殿堂榜只在没明确选排序（空/default）时作默认序。
    if _search_q:
        # 精确优先：完全匹配标题/原名/TMDB > 标题前缀 > 标题包含 >
        # 演员/类型/片商/番号等其他字段命中；同档评分/最近入库
        _ql = _search_q.lower()
        _esc2 = (_ql.replace("\\", "\\\\")
                 .replace("%", "\\%").replace("_", "\\_"))
        _relevance = case(
            (or_(func.lower(Work.canonical_title) == _ql,
                 func.lower(Work.original_title) == _ql,
                 Work.tmdb_id == _search_q), 0),
            (func.lower(Work.canonical_title).like(
                f"{_esc2}%", escape="\\"), 1),
            (func.lower(Work.canonical_title).like(
                f"%{_esc2}%", escape="\\"), 2),
            else_=3)
        stmt = stmt.order_by(_relevance, desc(Work.rating).nullslast(),
                             desc(Work.last_seen_at).nullslast(), asc(Work.work_id))
    elif parent_id == RATING_ID and first_sort in ("", "default"):
        stmt = stmt.order_by(*pin_cols, desc(Work.personal_rating).nullslast(),
                             desc(Work.rewatch_count), desc(Work.rating).nullslast(),
                             asc(Work.work_id))
    elif (parent_id == REWATCH_ID or parent_id.startswith(SMART_COL_PREFIX)) and first_sort in ("", "default"):
        # 百看不厌默认按置顶 -> 殿堂榜排序（我的评分 -> 观看频次 -> TMDB 评分）
        stmt = stmt.order_by(
            *pin_cols,
            desc(Work.personal_rating).nullslast(),
            desc(Work.rewatch_count),
            desc(Work.rating).nullslast(),
            desc(Work.last_seen_at).nullslast(),
            asc(Work.work_id),
        )
    elif first_sort in ("sortname", "name"):
        stmt = stmt.order_by(*pin_cols, order_fn(Work.sort_title).nullslast(),
                             order_fn(Work.canonical_title).nullslast(), asc(Work.work_id))
    elif first_sort in ("productionyear", "premieredate"):
        # v3.5.26 null 年份/评分不排最前（降序 PG 默认 NULLS
        # FIRST，此前无年份片霸占年份降序首页）；work_id 做
        # 分页 tiebreaker 防跨页重复/漏项
        stmt = stmt.order_by(*pin_cols, order_fn(Work.year).nullslast(),
                             desc(Work.last_seen_at).nullslast(), asc(Work.work_id))
    elif first_sort in ("communityrating", "criticrating"):
        stmt = stmt.order_by(*pin_cols, order_fn(Work.rating).nullslast(),
                             desc(Work.last_seen_at).nullslast(), asc(Work.work_id))
    elif first_sort == "playcount":
        stmt = stmt.order_by(*pin_cols, order_fn(Work.rewatch_count), desc(Work.is_played),
                             desc(Work.last_played_at).nullslast(),
                             desc(Work.last_seen_at).nullslast(), asc(Work.work_id))
    elif first_sort == "datelastcontentadded":
        # v3.5.25 DateLastContentAdded 真口径：作品入库与最新一集
        # 入库取大者，新集浮顶（此前按 last_seen 同步扫描时间排，
        # 剧按建档日、午夜乱序）。meta.date_created 与显示
        # DateCreated 同源参与取大。
        _ep_max = (select(Episode.work_id.label("wid"),
                          func.max(Episode.first_seen_at).label("mx"))
                   .group_by(Episode.work_id).subquery())
        stmt = stmt.outerjoin(_ep_max, _ep_max.c.wid == Work.work_id)
        _content_at = case(
            (_ep_max.c.mx > Work.first_seen_at, _ep_max.c.mx),
            else_=Work.first_seen_at)
        try:
            if session.bind is not None and \
                    session.bind.dialect.name == "postgresql":
                from sqlalchemy import DateTime as _DT, cast as _cast2
                _meta_dc = case(
                    (Work.meta_json["date_created"].astext.op("~")(
                        r"^\d{4}-\d{2}-\d{2}T"),
                     _cast2(func.substring(
                         Work.meta_json["date_created"].astext, 1, 19), _DT)),
                    else_=None)
                _content_at = func.greatest(
                    _content_at, func.coalesce(_meta_dc, _content_at))
        except Exception:
            pass
        stmt = stmt.order_by(*pin_cols, *_hero_tier,
                             order_fn(_content_at).nullslast(),
                             order_fn(Work.created_at).nullslast(), asc(Work.work_id))
    elif first_sort == "random" and _is_pg:
        # v3.5.26 Random 稳定种子：同日同父级同用户种子固定，
        # 分页不重洗不重复；次日换种子。置顶仍在前。
        _seed = hashlib.md5(
            f"{parent_id}|{_users.user_cache_prefix()}|"
            f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}".encode()
        ).hexdigest()
        from sqlalchemy import String as _Str3, cast as _cast4
        stmt = stmt.order_by(
            *pin_cols,
            func.md5(_cast4(Work.work_id, _Str3) + _seed),
            asc(Work.work_id))
    else:
        # 创建时间（及未知键）：纯按入库时间排，不再混 last_seen
        stmt = stmt.order_by(*pin_cols, *_hero_tier,
                             order_fn(Work.created_at).nullslast(),
                             asc(Work.work_id))

    # 内存后置过滤（JSONB 中的 Genres / People / SmartScene，或按片单内序排序）
    # 内序只保留结构型特殊序：播出日历（下一集播出日，哥哥定）、自定义片单手动序、
    # 观看历史、追看/我的/片单/订阅平铺拼接、订阅分组、用户智能片单规则序。
    # 艺术情色/感官三级/午夜地区/华语外语子片单等动态子片单不再内序覆盖，
    # 选创建时间就真按入库时间排（v2.4.42）。
    _structural_col = parent_id in (
        SUB_TODAY_ID, CAL_ROOT_ID, HISTORY_ID,
        TRACK_ROOT_ID, MINE_ROOT_ID, COL_ROOT_ID, SUB_ROOT_ID,
    ) or parent_id.startswith((
        CAL_DAY_PREFIX, COL_PREFIX, SUB_GROUP_PREFIX, USER_SMART_PREFIX,
    ))
    use_col_order = bool(col_rank_map and _structural_col
                         and first_sort in ("datecreated", "datelastcontentadded", "default", ""))
    need_mem_filter = bool(genres_filter.strip() or genre_ids.strip()
                           or studios_filter.strip() or studio_ids.strip()
                           or person_ids.strip() or tags_filter.strip()
                           or (first_sort == "random" and not _is_pg)
                           or smart_scene_tag or use_col_order)
    if need_mem_filter:
        all_rows = _users.personalize_works(session, list(session.scalars(stmt).all()))
        if smart_scene_tag:
            all_rows = [w for w in all_rows if smart_scene_tag in (w.personal_tags or [])]
        if genres_filter.strip() or genre_ids.strip() or studios_filter.strip() or studio_ids.strip():
            # 分类/片商成员统一口径（v3.5.18）：此前只查 works.genres，
            # AV 分类在 av_work_meta，详情点「有码」进去 0 部；
            # GenreIds/StudioIds 参数此前未接，同类一并补。
            _amap_g = _av_meta_map(session, all_rows)
            _named = _named_entity_map(session) if (genre_ids.strip() or studio_ids.strip()) else {}
            def _resolve(ids: str, typ: str) -> set:
                names = set()
                for i in ids.split(","):
                    ent = _named.get(i.strip().lower())
                    if ent and ent.get("Type") == typ:
                        names.add(str(ent["Name"]).lower())
                return names
            if genres_filter.strip() or genre_ids.strip():
                want_g = {g.strip().lower() for g in genres_filter.replace("|", ",").split(",") if g.strip()}
                want_g |= _resolve(genre_ids, "Genre")
                all_rows = [w for w in all_rows
                            if want_g & {x.lower() for x in _genre_names_of_work(w, _amap_g.get(w.work_id))}]
            if studios_filter.strip() or studio_ids.strip():
                want_s = {g.strip().lower() for g in studios_filter.replace("|", ",").split(",") if g.strip()}
                want_s |= _resolve(studio_ids, "Studio")
                all_rows = [w for w in all_rows
                            if want_s & {x.lower() for x in _studio_names_of_work(w, _amap_g.get(w.work_id))}]
        if tags_filter.strip():
            want_t = {t.strip().lower() for t in
                      tags_filter.replace("|", ",").split(",") if t.strip()}
            _amap_t = _av_meta_map(session, all_rows)
            all_rows = [w for w in all_rows
                        if want_t & {x.lower() for x in
                                     _tag_names_of_work(w, _amap_t.get(w.work_id))}]
        if person_ids.strip():
            # 人物作品统一口径（v3.5.17）：people+av_people+actresses/
            # creator。此前只查 people，AV 女优 PersonIds 返回 0 部
            # （实测收藏 7 位应有 11-57 部、people 命中全 0）。
            want_p = {p.strip().lower() for p in person_ids.split(",") if p.strip()}
            _amap = _av_meta_map(session, all_rows)
            matched = []
            for w in all_rows:
                pids_set = {_det_id("person", nm).lower()
                            for nm in _person_names_of_work(w, _amap.get(w.work_id))}
                if want_p & pids_set:
                    matched.append(w)
            all_rows = matched
        if use_col_order:
            all_rows.sort(key=lambda w: (col_rank_map.get(w.work_id, 999999), str(w.work_id)))
        if first_sort == "random":
            # sqlite 回退同样稳定种子（同日同父级不重洗）
            _rng = random.Random(hashlib.md5(
                f"{parent_id}|{datetime.now(timezone.utc).strftime('%Y-%m-%d')}".encode()
            ).hexdigest())
            if parent_id:
                _pinned = [w for w in all_rows if w.is_pinned]
                _rest = [w for w in all_rows if not w.is_pinned]
                _rng.shuffle(_rest)
                all_rows = _pinned + _rest
            else:
                _rng.shuffle(all_rows)
        total = len(all_rows)
        safe_limit = max(0, min(limit, 1000))  # v3.5.26 不再硬截 200，合理上限 1000
        page = all_rows[max(0, start_index) : max(0, start_index) + safe_limit]
        return _users.personalize_works(session, page), total

    total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    safe_limit = max(0, min(limit, 1000))  # v3.5.26 不再硬截 200，合理上限 1000
    rows = session.scalars(stmt.offset(max(0, start_index)).limit(safe_limit)).all() if safe_limit > 0 else []
    return _users.personalize_works(session, list(rows)), int(total)


@router.get("/Users/{user_id}/Items", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Users/{user_id}/Items", dependencies=[Depends(require_emby_auth)])
@router.get("/Items", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Items", dependencies=[Depends(require_emby_auth)])
def list_items(
    user_id: str = EMBY_USER_ID,
    Ids: str = Query(default=""),
    AnyProviderIdEquals: str = Query(default=""),
    ParentId: str = Query(default=""),
    IncludeItemTypes: str = Query(default=""),
    SearchTerm: str = Query(default=""),
    Filters: str = Query(default=""),
    Genres: str = Query(default=""),
    GenreIds: str = Query(default=""),
    Studios: str = Query(default=""),
    StudioIds: str = Query(default=""),
    Years: str = Query(default=""),
    PersonIds: str = Query(default=""),
    ArtistIds: str = Query(default=""),
    Person: str = Query(default=""),
    IsFavorite: Optional[bool] = Query(default=None),
    IsPlayed: Optional[bool] = Query(default=None),
    HasTmdbId: Optional[bool] = Query(default=None),
    SortBy: str = Query(default="DateCreated"),
    SortOrder: str = Query(default="Descending"),
    StartIndex: int = Query(default=0),
    Limit: int = Query(default=50),
    Fields: str = Query(default=""),
    Tags: str = Query(default=""),
):
    # 0. 精确按 Ids 批量查询（Vidora 详情页/点收藏已看后立即拉取最新 UserData & MediaSources）
    if Ids.strip():
        id_list = [x.strip() for x in Ids.split(",") if x.strip()]
        out_items: List[Dict[str, Any]] = []
        with Session() as s:
            sid = get_server_id(s)
            vms = get_virtual_media_source_enabled(s)
            # Ids 精确查询是详情式请求（SenPlayer/Infuse 点开影片常用）：
            # 少量 Id 时直接解析推荐 5 条与详情同口径；批量时走缓存/直链不打供源。
            resolve_ids = vms and len(id_list) <= 3
            for raw_id in id_list:
                if raw_id.startswith(EP_PREFIX):
                    eid = _parse_uuid_hex(raw_id[len(EP_PREFIX) :])
                    ep = s.get(Episode, eid) if eid else None
                    if ep:
                        w = s.get(Work, ep.work_id)
                        if w and _mode_allows_work(w, s):
                            ms = None
                            if resolve_ids:
                                try:
                                    resolved = resolve_streams_for_work(s, w, episode=ep, on_demand=True).get("streams") or []
                                    ms = build_emby_media_sources(raw_id, resolved, limit=5) if resolved else None
                                except Exception:
                                    ms = None
                                ms = ms or _local_media_sources(s, w, ep)
                            _pw = _users.personalize_works(s, [w])[0]
                            _pep = _users.personalize_episodes(s, [ep])[0]
                            out_items.append(_episode_dto(_pw, _pep, sid, include_virtual_ms=vms, media_sources=ms, session=s))
                else:
                    wid = _parse_uuid_hex(raw_id)
                    w = s.get(Work, wid) if wid else None
                    if not w:
                        _od = _outside_detail_dto(s, raw_id, sid)
                        if _od:
                            out_items.append(_od)
                    if w and _mode_allows_work(w, s):
                        unp = _unplayed_counts_map(s, [w.work_id]).get(w.work_id) if _player_is_series(w) else None
                        ms = None
                        if resolve_ids and _player_is_movie(w):
                            try:
                                resolved = resolve_streams_for_work(s, w, episode=None, on_demand=True).get("streams") or []
                                _lim_ms = 8 if is_av_visible(w) else 5
                                ms = build_emby_media_sources(raw_id, resolved, limit=_lim_ms) if resolved else None
                            except Exception:
                                ms = None
                            ms = ms or _local_media_sources(s, w)
                        _pw = _users.personalize_works(s, [w])[0]
                        out_items.append(_enrich_detail_dto(s, _pw, _work_dto(_pw, sid, include_virtual_ms=vms, unplayed_count=unp, media_sources=ms, session=s)))
        return {"Items": _apply_fields(out_items, Fields), "TotalRecordCount": len(out_items), "StartIndex": 0}

    # 0.5 合集库子片单：播出日历 / 我的片单 / 电视剧与娱乐 固定合集；
    # 午夜剧场 / 订阅中心 / 外语电影 / 华语电影 按用户 display_modes 动态决定「片单合集」或「平铺大类」
    inc_low = IncludeItemTypes.strip().lower()
    _dual_pid_to_name = {
        TRACK_ROOT_ID: "追看",
        MINE_ROOT_ID: "我的",
        COL_ROOT_ID: "自定义片单",
        SUB_ROOT_ID: "订阅中心",
        _cat_id("午夜剧场"): "午夜剧场",
        _fine_view_id("外语电影"): "外语电影",
        _fine_view_id("华语电影"): "华语电影",
    }
    _root_id = ""
    if ParentId in (CAL_ROOT_ID, TV_ENT_ROOT_ID):  # v2.3.33 fav_root 平铺走作品查询；自定义片单双形态走下方
        _root_id = ParentId
    elif _top_group_from_id(ParentId):
        # v2.3.25 大类双形态：合集形态进库先给地区子片单，平铺形态走下方作品查询
        with Session() as _s_dm:
            _dm = (get_emby_views_settings(_s_dm).get("display_modes") or {})
        if _dm.get(_top_group_from_id(ParentId), "boxsets") == "boxsets":
            _root_id = ParentId
    elif ParentId in _dual_pid_to_name:
        with Session() as _s_dm:
            _dm = (get_emby_views_settings(_s_dm).get("display_modes") or {})
        _want_mode = _dm.get(_dual_pid_to_name[ParentId], "boxsets" if ParentId in (SUB_ROOT_ID, _cat_id("午夜剧场")) else "flat")
        if ParentId == SUB_ROOT_ID and _strict_mode() in ("midnight_only", "av_only"):
            _want_mode = "flat"  # v2.5.83 / v3.5.76 午夜与 AV 订阅中心均平铺直出已入库作品
        if _want_mode == "boxsets":
            _root_id = ParentId
    elif inc_low in ("boxset", "playlist") and not ParentId:
        _root_id = COL_ROOT_ID
    if _root_id and _strict_mode() == "av_only" and _root_id not in (
            TRACK_ROOT_ID, MINE_ROOT_ID, COL_ROOT_ID):
        return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}
    if _root_id and _strict_mode() == "midnight_only" and _root_id not in (
            TRACK_ROOT_ID, MINE_ROOT_ID, SUB_ROOT_ID, _cat_id("午夜剧场")):
        return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}
    if _root_id and _strict_mode() == "living_room" and _root_id == _cat_id("午夜剧场"):
        return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}
    if _av_grp(ParentId):
        # v3.5.23：常规/午夜直达 av_grp 不返回 AV 子片单计数
        with Session() as _s_av_gate:
            if _effective_midnight_mode(_s_av_gate) != "av_only":
                return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}
        _inc_set = {x.strip().lower() for x in IncludeItemTypes.split(",") if x.strip()}
        # v3.5.70：播放器在 mixed 视图下显式只请求 Movie/Series（不含 BoxSet/Folder）时，
        # 直落下方 _query_works 返回真 AV 电影（对齐实体 AV 服首页电影行与大海报候选）。
        _wants_only_media = bool(_inc_set) and bool(_inc_set & {"movie", "series", "video"}) and not bool(_inc_set & {"boxset", "folder"})
        if not _wants_only_media:
            with Session() as s:
                _dm_av = (get_emby_views_settings(s, mode="av_only").get("display_modes") or {})
                if _dm_av.get(_av_grp(ParentId)[0], "boxsets") == "boxsets":
                    # v3.5.71：删除 v3.5.40 遗留的“二级 BoxSet 后硬拼 Movie”补丁，
                    # 确保点进任何一级主菜单 100% 只返回纯净二级分类文件夹，绝不与视频文件并列混排。
                    items = _av_group_boxsets(s, get_server_id(s), ParentId)
                    return {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}
    if _root_id:
        with Session() as s:
            sid = get_server_id(s)
            dead = _active_tombstone_work_ids(s)
            items = _root_boxsets(s, sid, dead, _root_id) or []
        base_dt = utcnow()
        for idx, it in enumerate(items):
            it["SortName"] = f"{idx + 1:03d}_{it['Name']}"
            it["IndexNumber"] = idx + 1
            it["DateCreated"] = _fmt_emby_dt(base_dt - timedelta(minutes=idx))
        if inc_low == "playlist":
            for it in items:
                it["Type"] = "Playlist"
        return {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}

    # 2. 通过 ParentId=series_id 查季、ParentId=season_id 查集（含 v3.5.72 非番号 AV 虚拟剧集）
    if ParentId:
        if ParentId.startswith(AV_SER_PREFIX):
            return show_seasons(ParentId)
        if ParentId.startswith(AV_SSEA_PREFIX):
            _sh = ParentId[len(AV_SSEA_PREFIX):]
            return show_episodes(f"{AV_SER_PREFIX}{_sh}", SeasonId=ParentId)
        if ParentId.startswith(SEASON_PREFIX):
            parts = ParentId[len(SEASON_PREFIX) :].rsplit("_", 1)
            if len(parts) == 2:
                return show_episodes(parts[0], SeasonId=ParentId)
        elif not ParentId.startswith((
            CAT_PREFIX, COL_PREFIX, SMART_COL_PREFIX, DYN_PREFIX, SUB_GROUP_PREFIX,
            MID_REGION_PREFIX, MID_TIER_PREFIX, USER_SMART_PREFIX, TV_ENT_PREFIX,
            FINE_VIEW_PREFIX, CN_MOVIE_SUB_PREFIX, FOR_MOVIE_SUB_PREFIX, TOP_GROUP_PREFIX,
            TOP_REGION_PREFIX, AV_GRP_PREFIX, AV_CAT_PREFIX, AV_SER_PREFIX, AV_SSEA_PREFIX, AV_EP_PREFIX,
            FAV_ROOT_ID, HISTORY_ID, REWATCH_ID,
            TRACK_ROOT_ID, MINE_ROOT_ID, RATING_ID, COL_ROOT_ID, SUB_ROOT_ID, CAL_ROOT_ID, SUB_TODAY_ID,
        )) and _parse_uuid_hex(ParentId):
            return show_seasons(ParentId)

    # v3.5.26 IncludeItemTypes=Episode 有结果（此前恒 0）：
    # 纯 Episode 请求走单集查询（空间/墓碑/搜索/已看过滤、
    # 分页 Total 真实）；与 Movie/Series 混合时仍以作品为主
    # （播放器混合请求极少，单集可经 ParentId 季集端点取）。
    _inc_types = {x.strip().lower() for x in IncludeItemTypes.split(",") if x.strip()}
    if "episode" in _inc_types and not (_inc_types & {"movie", "series"}):
        with Session() as s:
            sid = get_server_id(s)
            vms = get_virtual_media_source_enabled(s)
            dead = _active_tombstone_work_ids(s)
            stmt = (select(Episode, Work)
                    .join(Work, Work.work_id == Episode.work_id)
                    .where(Work.merged_into_work_id.is_(None),
                           ~_av_work_cond()))
            stmt = _mode_filter_stmt(stmt, s)
            if dead:
                stmt = stmt.where(Work.work_id.not_in(dead))
            if ParentId:
                _pwids = _parent_work_ids(s, dead, ParentId)
                if _pwids is not None:
                    if not _pwids:
                        return {"Items": [], "TotalRecordCount": 0,
                                "StartIndex": StartIndex}
                    stmt = stmt.where(Work.work_id.in_(_pwids))
                elif _parse_uuid_hex(ParentId):
                    stmt = stmt.where(Work.work_id == _parse_uuid_hex(ParentId))
            if SearchTerm.strip():
                _esc_e = (SearchTerm.strip().replace("\\", "\\\\")
                          .replace("%", "\\%").replace("_", "\\_"))
                stmt = stmt.where(or_(
                    Episode.title.ilike(f"%{_esc_e}%", escape="\\"),
                    Work.canonical_title.ilike(f"%{_esc_e}%", escape="\\")))
            _flt_e = {f.strip().lower() for f in (Filters or "").split(",") if f.strip()}
            _played_e = True if "isplayed" in _flt_e else (
                False if "isunplayed" in _flt_e else IsPlayed)
            if _users.is_admin():
                if _played_e is True:
                    stmt = stmt.where(Episode.is_played.is_(True))
                elif _played_e is False:
                    stmt = stmt.where(Episode.is_played.is_(False))
            _sort_e = (SortBy or "").split(",")[0].strip().lower()
            _asc_e = (SortOrder or "").lower().startswith("asc")
            _ofn = asc if _asc_e else desc
            if _sort_e in ("sortname", "name"):
                stmt = stmt.order_by(_ofn(Work.canonical_title),
                                     asc(Episode.season_number),
                                     asc(Episode.episode_number),
                                     asc(Episode.episode_id))
            elif _sort_e in ("productionyear", "premieredate"):
                stmt = stmt.order_by(_ofn(Work.year).nullslast(),
                                     asc(Episode.season_number),
                                     asc(Episode.episode_number),
                                     asc(Episode.episode_id))
            else:
                stmt = stmt.order_by(_ofn(Episode.first_seen_at).nullslast(),
                                     asc(Episode.episode_id))
            total_e = s.scalar(select(func.count()).select_from(stmt.subquery())) or 0
            _lim_e = max(0, min(Limit, 1000))
            rows_e = s.execute(stmt.offset(max(0, StartIndex)).limit(_lim_e)).all() if _lim_e else []
            _works_e = _users.personalize_works(s, [w for _e, w in rows_e])
            _eps_e = _users.personalize_episodes(s, [e for e, _w in rows_e])
            if not _users.is_admin() and _played_e is not None:
                _pairs = [(w, e) for w, e in zip(_works_e, _eps_e)
                          if bool(e.is_played) == bool(_played_e)]
                _works_e = [w for w, _e in _pairs]
                _eps_e = [e for _w, e in _pairs]
            _res_map_e = {}
            items_e = []
            for w, e in zip(_works_e, _eps_e):
                items_e.append(_episode_dto(w, e, sid, include_virtual_ms=vms, session=s))
            return {"Items": _apply_fields(items_e, Fields),
                    "TotalRecordCount": int(total_e),
                    "StartIndex": StartIndex}

    flt = {f.strip().lower() for f in (Filters or "").split(",") if f.strip()}
    eff_fav = True if "isfavorite" in flt else IsFavorite
    eff_played = True if "isplayed" in flt else (False if "isunplayed" in flt else IsPlayed)

    with Session() as s:
        sid = get_server_id(s)
        vms = get_virtual_media_source_enabled(s)
        # C20：兼容 ArtistIds 与按姓名传 Person，统一归一化进 eff_person_ids
        _pids_merged = [x.strip() for x in (PersonIds or "").split(",") if x.strip()]
        for _aid in [x.strip() for x in (ArtistIds or "").split(",") if x.strip()]:
            if _aid not in _pids_merged:
                _pids_merged.append(_aid)
        if Person.strip():
            _p_low = Person.strip().lower()
            for _pk, _pent in _person_index(s).items():
                if str(_pent.get("name") or "").strip().lower() == _p_low:
                    if _pk not in _pids_merged:
                        _pids_merged.append(_pk)
                    break
        eff_person_ids = ",".join(_pids_merged)
        # v3.5.31 / C20 人物全集：PersonIds/ArtistIds/Person 查询合并库外合成条目；
        # 允许无 ParentId 或顶层大类/AV 组 ParentId（不阻断客户端带库 ID 查演员）
        _pid_allows_outside = (
            not ParentId.strip()
            or bool(_av_grp(ParentId))
            or bool(_top_group_from_id(ParentId))
            or ParentId in (_cat_id("电影"), _cat_id("电视剧"), _cat_id("午夜剧场"), _fine_view_id("华语电影"), _fine_view_id("外语电影"))
        )
        _person_full = bool(eff_person_ids) and _pid_allows_outside \
            and not SearchTerm.strip() and eff_fav is None and eff_played is None
        # v3.5.72 冻结契约：仅 9 个非番号分类目录（ParentId=av_cat_xx）在虚拟服列表页
        # 将同 <tag>系列:{名称}</tag> >= 2 部合集动态合成为 Emby 原生 Series（电视剧），
        # 单部作品保持 Movie；正规番号分类（日系/欧美/国产传媒/里番/VR/院线三级）零影响。
        _av_cat_for_vser = _av_cat_name(ParentId) if ParentId else None
        _use_av_vser_fold = (
            _effective_midnight_mode(s) == "av_only"
            and _av_cat_for_vser in _AV_VSER_FOLD_CATS
            and not SearchTerm.strip()
            and eff_fav is None
            and eff_played is None
            and not eff_person_ids
        )
        rows, total = _query_works(
            s,
            parent_id=ParentId,
            include_types=IncludeItemTypes,
            search_term=SearchTerm,
            is_favorite=eff_fav,
            is_played=eff_played,
            has_tmdb=HasTmdbId,
            genres_filter=Genres,
            genre_ids=GenreIds,
            studios_filter=Studios,
            studio_ids=StudioIds,
            years_filter=Years,
            person_ids=eff_person_ids,
            tags_filter=Tags,
            any_provider_id_equals=AnyProviderIdEquals,
            sort_by=SortBy,
            sort_order=SortOrder,
            start_index=0 if (_person_full or _use_av_vser_fold) else StartIndex,
            limit=1000 if (_person_full or _use_av_vser_fold) else Limit,
        )
        if _use_av_vser_fold and rows:
            _vidx = _av_virtual_series_index(s)
            _by_w = _vidx["by_work"]
            _by_h = _vidx["by_hash"]
            _seen_sh: set = set()
            _folded_entries: List[tuple] = []
            for _rw in rows:
                _wm = _by_w.get(_rw.work_id)
                if _wm and _wm[0] in _by_h:
                    _sh = _wm[0]
                    if _sh in _seen_sh:
                        continue
                    _seen_sh.add(_sh)
                    _folded_entries.append(("vser", _sh))
                else:
                    _folded_entries.append(("work", _rw))
            total = len(_folded_entries)
            _page_entries = _folded_entries[StartIndex : StartIndex + Limit]
            _solo_works = [ent[1] for ent in _page_entries if ent[0] == "work"]
            _wq_solo = _watch_queue(s, [w.work_id for w in _solo_works]) if _solo_works else {}
            _solo_dtos = _enrich_works_dtos(
                s,
                _solo_works,
                [_work_dto(w, sid, include_virtual_ms=vms, watch_bucket=(_wq_solo.get(w.work_id) or {}).get("bucket")) for w in _solo_works],
                container_parent_id=ParentId,
            )
            _solo_map = {w.work_id: d for w, d in zip(_solo_works, _solo_dtos)}
            items = [
                _av_virtual_series_dto(s, sid, ent[1], _by_h[ent[1]])
                if ent[0] == "vser" else _solo_map[ent[1].work_id]
                for ent in _page_entries
            ]
        else:
            tv_ids = [w.work_id for w in rows if _player_is_series(w)]
            unp_map = _unplayed_counts_map(s, tv_ids)
            _wq = _watch_queue(s, [w.work_id for w in rows]) if rows else {}
            items = _enrich_works_dtos(
                s,
                rows,
                [_work_dto(w, sid, include_virtual_ms=vms, unplayed_count=unp_map.get(w.work_id), watch_bucket=(_wq.get(w.work_id) or {}).get("bucket")) for w in rows],
                container_parent_id=ParentId,
            )
        # v3.5.75 方案 1：不再往 /AV/ HasTmdbId=true 响应注入 9 位假 TMDB ID
        # （实测假 TMDB ID 会导致 Vidora 查 TMDB 404 丢弃候选）；改为配合一级标准 movies
        # 视图「精选番号」(av_featured) 直出真 Movie + 高清 Backdrop，与飞牛 emby-av 同构。
        if _person_full:
            _inc_types_pf = {x.strip().lower() for x in (IncludeItemTypes or "").split(",") if x.strip()}
            _outside_items: List[Dict[str, Any]] = []
            _seen_out: set = set()
            for _pid in _pids_merged:
                for _oit in _outside_person_items(s, _pid):
                    if _oit["_outside_id"] in _seen_out:
                        continue
                    _odto = _outside_dto(_oit, sid)
                    # C20：库外条目严格按 IncludeItemTypes 分栏（电影归电影、剧集归剧集不串行）
                    if _inc_types_pf and str(_odto.get("Type") or "").lower() not in _inc_types_pf:
                        continue
                    _seen_out.add(_oit["_outside_id"])
                    _outside_items.append(_odto)
            if _outside_items:
                _all_items = items + _outside_items
                _sb = (SortBy or "").split(",")[0].strip().lower()
                _asc = (SortOrder or "").lower().startswith("asc")
                if _sb in ("sortname", "name"):
                    _all_items.sort(key=lambda d: str(d.get("Name") or ""),
                                    reverse=not _asc)
                elif _sb == "communityrating":
                    if _asc:
                        _all_items.sort(key=lambda d: (
                            d.get("CommunityRating") is None,
                            float(d.get("CommunityRating") or 0)))
                    else:
                        _all_items.sort(key=lambda d: (
                            d.get("CommunityRating") is not None,
                            float(d.get("CommunityRating") or 0)), reverse=True)
                else:  # 年份/首映/默认：升序时无年份置尾，倒序时新片在前
                    if _asc:
                        _all_items.sort(key=lambda d: (
                            d.get("ProductionYear") is None,
                            int(d.get("ProductionYear") or 9999),
                            -float(d.get("CommunityRating") or 0)))
                    else:
                        _all_items.sort(key=lambda d: (
                            d.get("ProductionYear") is not None,
                            int(d.get("ProductionYear") or 0),
                            float(d.get("CommunityRating") or 0)), reverse=True)
                total = len(_all_items)
                _lim_pf = max(0, min(Limit, 1000))
                items = _all_items[max(0, StartIndex):
                                   max(0, StartIndex) + _lim_pf]
            else:
                total = len(items)
                _lim_pf = max(0, min(Limit, 1000))
                items = items[max(0, StartIndex):
                              max(0, StartIndex) + _lim_pf]
    return {"Items": _apply_fields(items, Fields), "TotalRecordCount": total, "StartIndex": StartIndex}


@router.get("/Playlists/{playlist_id}/Items", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Playlists/{playlist_id}/Items", dependencies=[Depends(require_emby_auth)])
def playlist_items(playlist_id: str, StartIndex: int = Query(default=0), Limit: int = Query(default=100), Fields: str = Query(default="")):
    """兼容 Emby 原生播放列表（Playlist）协议，直接复用 BoxSet / 智能场景合集查询。"""
    with Session() as s:
        sid = get_server_id(s)
        vms = get_virtual_media_source_enabled(s)
        rows, total = _query_works(s, parent_id=playlist_id, start_index=StartIndex, limit=Limit)
        unp_map = _unplayed_counts_map(s, [w.work_id for w in rows if _player_is_series(w)])
        items = _enrich_works_dtos(s, rows, [_work_dto(w, sid, include_virtual_ms=vms, unplayed_count=unp_map.get(w.work_id)) for w in rows])
    return {"Items": _apply_fields(items, Fields), "TotalRecordCount": total, "StartIndex": StartIndex}


@router.get("/Users/{user_id}/Items/Latest", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Users/{user_id}/Items/Latest", dependencies=[Depends(require_emby_auth)])
def latest_items(
    user_id: str,
    ParentId: str = Query(default=""),
    IncludeItemTypes: str = Query(default=""),
    Limit: int = Query(default=20),
    Fields: str = Query(default=""),
):
    with Session() as s:
        if _effective_midnight_mode(s) == "av_only" and ParentId == PENDING_ID:
            return []
        sid = get_server_id(s)
        vms = get_virtual_media_source_enabled(s)
        # v3.5.25 Latest：不套置顶、按 DateLastContentAdded
        # （作品/最新集入库取大，新集浮顶），显示与排序同源
        rows, _ = _query_works(
            s,
            parent_id=ParentId,
            include_types=IncludeItemTypes,
            sort_by="DateLastContentAdded",
            sort_order="Descending",
            start_index=0,
            limit=max(1, min(Limit, 1000)),
            no_pin=True,
        )
        tv_ids = [w.work_id for w in rows if _player_is_series(w)]
        unp_map = _unplayed_counts_map(s, tv_ids)
        items = _enrich_works_dtos(s, rows, [
            _work_dto(w, sid, include_virtual_ms=vms,
                      unplayed_count=unp_map.get(w.work_id)) for w in rows])
        if tv_ids:
            ep_max = dict(s.execute(
                select(Episode.work_id, func.max(Episode.first_seen_at))
                .where(Episode.work_id.in_(tv_ids))
                .group_by(Episode.work_id)).all())
            for w, dto in zip(rows, items):
                mx = ep_max.get(w.work_id)
                if mx:
                    cand = _fmt_emby_dt(mx)
                    if cand and cand > str(dto.get("DateLastContentAdded") or ""):
                        dto["DateLastContentAdded"] = cand
        return _apply_fields(items, Fields)


@router.get("/Users/{user_id}/Items/Resume", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Users/{user_id}/Items/Resume", dependencies=[Depends(require_emby_auth)])
def resume_items(user_id: str, Limit: int = Query(default=20),
                 StartIndex: int = Query(default=0),
                 Fields: str = Query(default="")):
    """继续观看：有断点未看完的电影与单集（一剧一条）。
    v3.5.26 TotalRecordCount 为聚合后真实总数（此前=len(本页)），
    支持 StartIndex 分页，Limit 上限 1000。"""
    lim = max(1, min(Limit, 1000))
    start = max(0, StartIndex)
    pool = 5000  # 候选安全上限，存量远低于此（电影215/集14）
    with Session() as s:
        sid = get_server_id(s)
        vms = get_virtual_media_source_enabled(s)
        dead = _active_tombstone_work_ids(s)
        if _users.is_admin():
            movies = s.scalars(
                select(Work)
                .where(_player_movie_cond(),
                       Work.playback_position_ticks > 0,
                       Work.merged_into_work_id.is_(None))
                .order_by(desc(Work.last_played_at)).limit(pool)).all()
            eps = s.scalars(
                select(Episode)
                .where(Episode.playback_position_ticks > 0)
                .order_by(desc(Episode.last_played_at)).limit(pool)).all()
        else:
            from ..models.schema import UserEpisodeState, UserWorkState

            _uid = _users.current_user_id()
            movies = _users.personalize_works(s, s.scalars(
                select(Work).join(UserWorkState, UserWorkState.work_id == Work.work_id)
                .where(_player_movie_cond(), UserWorkState.user_id == _uid,
                       UserWorkState.playback_position_ticks > 0,
                       Work.merged_into_work_id.is_(None))
                .order_by(desc(UserWorkState.last_played_at)).limit(pool)).all())
            eps = _users.personalize_episodes(s, s.scalars(
                select(Episode).join(
                    UserEpisodeState, UserEpisodeState.episode_id == Episode.episode_id)
                .where(UserEpisodeState.user_id == _uid,
                       UserEpisodeState.playback_position_ticks > 0)
                .order_by(desc(UserEpisodeState.last_played_at)).limit(pool)).all())
        # v2.5.47 性能：单集所属作品批量查（旧实现逐集 s.get + 逐部
        # personalize + 逐部查模式设置，Resume 一次十余次往返）。
        _mm = _effective_midnight_mode(s)
        _ep_wids = list({ep.work_id for ep in eps if ep.work_id not in dead})
        _ep_works: Dict[Any, Any] = {}
        if _ep_wids:
            _rows = list(s.scalars(
                select(Work).where(Work.work_id.in_(_ep_wids))).all())
            if not _users.is_admin():
                _rows = _users.personalize_works(s, _rows)
            _ep_works = {w.work_id: w for w in _rows}
        _MIN_RESUME_DT = datetime(1970, 1, 1, tzinfo=timezone.utc)

        def _aware_dt(dt):
            if dt is None:
                return None
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

        def _resume_sort_time(o):
            # M2 诚实排序时间：仅认真实进度观测时间或非 sync/migration 的真实观看时间；
            # 无真实时间的存量项返回 None（严格 NULLS LAST 沉底，绝不冒充最近观看）。
            # v3.5.28 真实最近观看优先；progress_observed_at 只是 VL
            # 同步观测时刻，批量同步会把存量旧进度刷到前排挤掉真最近
            # （《周杰伦：超时代》12-24 真观看被挤到第 46 位），仅作
            # 无真实时间时的兜底。
            src = str(getattr(o, "last_played_source", "") or "").strip().lower()
            if src not in ("sync", "migration") and getattr(o, "last_played_at", None):
                return _aware_dt(o.last_played_at)
            meta = o.meta_json if isinstance(getattr(o, "meta_json", None), dict) else {}
            raw = meta.get("progress_observed_at")
            if raw:
                try:
                    return _aware_dt(datetime.fromisoformat(str(raw).replace("Z", "+00:00")))
                except Exception:
                    pass
            return None

        combined = []
        _resume_movies = [m for m in movies
                          if m.work_id not in dead and _mode_allows_work(m, s)]
        for m in _resume_movies:
            combined.append((_resume_sort_time(m), "movie", m, None))

        # M2 一剧一条硬聚合：同一部剧（如《雪中悍刀行》E01/E02/E04）仅选 1 个代表集进入 Resume
        best_ep_by_work: Dict[Any, Any] = {}
        for ep in eps:
            if ep.work_id in dead:
                continue
            w = _ep_works.get(ep.work_id)
            if not w or not _mode_allows_work(w, s):  # v3.5.28 父剧已看不挡在看单集
                continue
            st = _resume_sort_time(ep)
            rank = (st is not None, st or _MIN_RESUME_DT, int(ep.season_number or 0), int(ep.episode_number or 0))
            prev = best_ep_by_work.get(ep.work_id)
            if prev is None or rank > prev[0]:
                best_ep_by_work[ep.work_id] = (rank, st, w, ep)
        for _rank, st, w, ep in best_ep_by_work.values():
            combined.append((st, "episode", w, ep))

        # 严格 NULLS LAST 降序 + id tiebreaker 分页稳定
        combined.sort(key=lambda x: (x[0] is not None, x[0] or _MIN_RESUME_DT),
                      reverse=True)
        total_resume = len(combined)
        page = combined[start:start + lim]
        _page_movies = [w for _st, kind, w, _ep in page if kind == "movie"]
        _movie_dtos = {}
        if _page_movies:
            for w, d in zip(_page_movies, _enrich_works_dtos(s, _page_movies, [
                    _work_dto(w, sid, include_virtual_ms=vms, session=s)
                    for w in _page_movies])):
                _movie_dtos[w.work_id] = d
        items = []
        for _st, kind, w, ep in page:
            if kind == "movie":
                items.append(_movie_dtos[w.work_id])
            else:
                items.append(_episode_dto(w, ep, sid, include_virtual_ms=vms, session=s))
    return {"Items": _apply_fields(items, Fields),
            "TotalRecordCount": total_resume, "StartIndex": start}


@router.get("/Shows/NextUp", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Shows/NextUp", dependencies=[Depends(require_emby_auth)])
def shows_next_up(Limit: int = Query(default=20)):
    """继续追更：对已有观看记录的剧集，返回下一未看集。"""
    lim = max(1, min(Limit, 50))
    with Session() as s:
        sid = get_server_id(s)
        vms = get_virtual_media_source_enabled(s)
        dead = _active_tombstone_work_ids(s)
        # v3.5.23 NextUp 修复：空间过滤下推 SQL + NULLS LAST + 先过滤
        # 后截断。此前 desc(lp) 在 PG 为 NULLS FIRST，无观看时间的存量
        # 已看剧占满 lim*2 候选池，常规 Limit<=40 返回 0；且只按大类
        # 二分，AV 地址泄漏常规剧。候选池放大，逐部验下一集再截 lim。
        _pool = max(lim * 4, 200)
        if _users.is_admin():
            _cand_stmt = (
                select(Episode.work_id,
                       func.max(Episode.last_played_at).label("lp"))
                .join(Work, Work.work_id == Episode.work_id)
                .where(Episode.is_played.is_(True),
                       Work.merged_into_work_id.is_(None),
                       _player_series_cond())
                .group_by(Episode.work_id)
                .order_by(desc("lp").nullslast()))
            _cand_stmt = _mode_filter_stmt(_cand_stmt, s)
            if dead:
                _cand_stmt = _cand_stmt.where(Episode.work_id.not_in(dead))
            played_eps = s.execute(_cand_stmt.limit(_pool)).all()
            _played_ep_ids = None
        else:
            from ..models.schema import UserEpisodeState

            _cand_stmt = (
                select(Episode.work_id,
                       func.max(UserEpisodeState.last_played_at).label("lp"))
                .join(UserEpisodeState,
                      UserEpisodeState.episode_id == Episode.episode_id)
                .join(Work, Work.work_id == Episode.work_id)
                .where(UserEpisodeState.user_id == _users.current_user_id(),
                       UserEpisodeState.is_played.is_(True),
                       Work.merged_into_work_id.is_(None),
                       _player_series_cond())
                .group_by(Episode.work_id)
                .order_by(desc("lp").nullslast()))
            _cand_stmt = _mode_filter_stmt(_cand_stmt, s)
            if dead:
                _cand_stmt = _cand_stmt.where(Episode.work_id.not_in(dead))
            played_eps = s.execute(_cand_stmt.limit(_pool)).all()
            _played_ep_ids = set(s.scalars(select(UserEpisodeState.episode_id).where(
                UserEpisodeState.user_id == _users.current_user_id(),
                UserEpisodeState.is_played.is_(True))).all())
        # v2.5.47 性能：候选作品批量查 + 模式只算一次（同 Resume）。
        _mm = _effective_midnight_mode(s)
        _cand_wids = list({wid for wid, _ in played_eps if wid not in dead})
        _cand_works: Dict[Any, Any] = {}
        if _cand_wids:
            _rows = list(s.scalars(
                select(Work).where(Work.work_id.in_(_cand_wids))).all())
            if not _users.is_admin():
                _rows = _users.personalize_works(s, _rows)
            _cand_works = {w.work_id: w for w in _rows}
        items: List[Dict[str, Any]] = []
        for wid, _ in played_eps:
            if wid in dead:
                continue
            w = _cand_works.get(wid)
            # v3.5.23：空间统一过 _mode_allows_work；整剧 is_played 不再
            # 硬排除（有新未看集仍进 NextUp，下一集存在与否决定）
            if not w or not _mode_allows_work(w, s):
                continue
            if _played_ep_ids is None:
                next_ep = s.scalar(
                    select(Episode)
                    .where(Episode.work_id == wid, Episode.is_played.is_(False), Episode.season_number > 0)
                    .order_by(asc(Episode.season_number), asc(Episode.episode_number)).limit(1))
            else:
                next_ep = next((e for e in s.scalars(
                    select(Episode).where(Episode.work_id == wid, Episode.season_number > 0)
                    .order_by(asc(Episode.season_number), asc(Episode.episode_number))).all()
                    if e.episode_id not in _played_ep_ids), None)
                if next_ep:
                    next_ep = _users.personalize_episodes(s, [next_ep])[0]
            if next_ep:
                items.append(_episode_dto(w, next_ep, sid, include_virtual_ms=vms))
                if len(items) >= lim:
                    break
    return {"Items": items, "TotalRecordCount": len(items)}


@router.get("/Search/Hints", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Search/Hints", dependencies=[Depends(require_emby_auth)])
def search_hints(SearchTerm: str = Query(default=""), Limit: int = Query(default=25),
                 ParentId: str = Query(default="")):
    """搜索提示（v3.5.25）：认 ParentId、空词不返全库、精确优先
    （_query_works 搜索口径），并入人物/类型/片商提示。"""
    q = SearchTerm.strip()
    if not q:
        return {"SearchHints": [], "TotalRecordCount": 0}
    lim = max(1, min(int(Limit or 25), 50))
    with Session() as s:
        rows, total = _query_works(s, parent_id=ParentId, search_term=q,
                                   limit=lim)
        hints = [
            {
                "ItemId": w.work_id.hex,
                "Id": w.work_id.hex,
                "Name": w.canonical_title,
                "ProductionYear": w.year or (int(str((w.meta_json or {}).get("premiere_date"))[:4]) if str((w.meta_json or {}).get("premiere_date") or "")[:4].isdigit() else None),
                "PrimaryImageTag": _primary_image_tag(w),
                "Type": _player_type(w),
                "MediaType": "Video" if _player_is_movie(w) else None,
            }
            for w in rows
        ]
        if not ParentId:
            ql = q.lower()
            # 人物提示（本空间有作品才下发）
            try:
                mm = _effective_midnight_mode(s)
                dead = _active_tombstone_work_ids(s)
                bucket_of = {}
                for wid, state, cat, review in s.execute(select(
                        Work.work_id, Work.classification_state,
                        Work.primary_category, Work.review_status).where(
                        Work.merged_into_work_id.is_(None))).all():
                    if wid not in dead:
                        bucket_of[wid] = _space_buckets(state, cat, review)
                person_hits = []
                for pid, ent in _person_index(s).items():
                    name = str(ent.get("name") or "")
                    if ql not in name.lower():
                        continue
                    cnt = sum(1 for wid in (ent.get("work_ids") or set())
                              if mm in bucket_of.get(wid, ()))
                    if cnt > 0:
                        person_hits.append((name.lower() != ql, -cnt, name, pid))
                for _exact, _neg, name, pid in sorted(person_hits)[:5]:
                    hints.append({"ItemId": pid, "Id": pid, "Name": name,
                                  "Type": "Person",
                                  "PrimaryImageTag": _person_image_tag(pid)})
            except Exception:
                pass
            # 类型/片商提示
            try:
                for typ in ("Genre", "Studio"):
                    hits = [(str(ent["Name"]).lower() != ql,
                             -_named_count(s, ent), ent["Name"], eid)
                            for eid, ent in _named_entity_map(s).items()
                            if ent.get("Type") == typ
                            and ql in str(ent["Name"]).lower()
                            and _named_count(s, ent) > 0]
                    for _exact, _neg, name, eid in sorted(hits)[:3]:
                        hints.append({"ItemId": eid, "Id": eid, "Name": name,
                                      "Type": typ,
                                      "PrimaryImageTag": eid[:12]})
            except Exception:
                pass
    return {"SearchHints": hints[:lim + 11], "TotalRecordCount": total}


# ---------------- 5. 作品详情 / 季 / 集 ----------------

@router.get("/Users/{user_id}/Items/{item_id}", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Users/{user_id}/Items/{item_id}", dependencies=[Depends(require_emby_auth)])
@router.get("/Items/{item_id}", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Items/{item_id}", dependencies=[Depends(require_emby_auth)])
def get_item_detail(item_id: str, user_id: str = EMBY_USER_ID):
    with Session() as s:
        sid = get_server_id(s)
        _vcfg_rn = get_emby_views_settings(s)
        def _rn(dto, key):
            dto["Name"] = mapping_display_name(_vcfg_rn, key, dto["Name"])
            return dto
        _promoted_set = {str(x) for x in (_vcfg_rn.get("promoted_boxsets") or [])}
        def _lvl(iid):
            # 详情封面跟当前位置走：已升主按一级横版，退回二级按竖版
            return "primary" if str(iid) in _promoted_set else ""
        vms = get_virtual_media_source_enabled(s)
        # 旧地址跟随当前模式，片单详情同样隔离，不能只认三地址覆盖。
        _sm = _effective_midnight_mode(s)
        if _sm == "living_room" and (
                item_id == _cat_id("午夜剧场")
                or item_id.startswith((MID_REGION_PREFIX, MID_TIER_PREFIX))):
            raise HTTPException(status_code=404, detail="item not found")
        # 观看历史在午夜是午夜子集（追看内本就显示），升主后详情须可达，不拦截
        if _sm == "midnight_only" and item_id in (
                COL_ROOT_ID, TV_ENT_ROOT_ID) or (
                _sm == "midnight_only" and item_id.startswith((
                    TV_ENT_PREFIX, FINE_VIEW_PREFIX,
                    CN_MOVIE_SUB_PREFIX, FOR_MOVIE_SUB_PREFIX, TOP_REGION_PREFIX))):
            raise HTTPException(status_code=404, detail="item not found")
        if _av_grp(item_id) or _av_cat_name(item_id):
            # v3.5.9：AV 一级/二级文件夹详情此前 404，Vidora 点文件夹报错/空。
            if _sm != "av_only":
                raise HTTPException(status_code=404, detail="item not found")
            from ..infra.av_store import query_av_by_category as _qav
            _av_name = _av_grp(item_id)[0] if _av_grp(item_id) else _av_cat_name(item_id)
            _dead_d = _active_tombstone_work_ids(s)
            _av_cnt = len([1 for w, _m in _qav(s, _av_name)
                           if w.work_id not in _dead_d
                           and getattr(w, "review_status", "") != "pending"])
            if _av_grp(item_id):
                from ..db.session import get_emby_views_settings as _gevs_d
                _dm_d = (_gevs_d(s, mode="av_only").get("display_modes") or {})
                _ctype = "boxsets" if _dm_d.get(_av_name, "boxsets") == "boxsets" else "movies"
                _child = len(_av_group_boxsets(s, sid, item_id)) if _ctype == "boxsets" else _av_cnt
                return _view_dto(_av_name, _child, sid, custom_id=item_id, ctype=_ctype,
                                 level="primary")
            return _view_dto(_av_name, _av_cnt, sid, custom_id=item_id, ctype="movies",
                             level="primary" if item_id in _promoted_set else "secondary")
        if _sm != "normal" and item_id.startswith((COL_PREFIX, USER_SMART_PREFIX)):
            _allowed_bs = {it["Id"] for it in _my_boxsets(
                s, sid, _active_tombstone_work_ids(s), include_hidden=True)}
            if item_id not in _allowed_bs:
                # v3.5.9：午夜精选等归属合集的片单不在「我的片单」内，
                # 详情此前 404；按片单午夜属性与当前模式隔离放行。
                _col_ok = False
                if item_id.startswith(COL_PREFIX):
                    _cid_d = _parse_uuid_hex(item_id[len(COL_PREFIX):])
                    _col_d = s.get(Collection, _cid_d) if _cid_d else None
                    if _col_d is not None:
                        _is_mid_col = _is_midnight_collection(
                            _col_d, get_collection_assignments(s))
                        _col_ok = _collection_mode_allows(_is_mid_col, s)
                if not _col_ok:
                    raise HTTPException(status_code=404, detail="item not found")
        if _sm == "av_only" and (item_id in (SUB_TODAY_ID, CAL_ROOT_ID)
                                 or item_id.startswith((CAL_DAY_PREFIX, SUB_GROUP_PREFIX))):
            # v3.5.76：AV 开放订阅中心（AVDB 已入库可播平铺），仅拦影视播出日历与 MP 状态分组
            raise HTTPException(status_code=404, detail="item not found")
        if item_id == SUB_TODAY_ID:
            return _view_dto("今日更新", len(_calendar_work_ids(SUB_TODAY_ID, s)), sid, custom_id=SUB_TODAY_ID, ctype="mixed", level=_lvl(SUB_TODAY_ID))
        if item_id == CAL_ROOT_ID:
            return _view_dto("播出日历", len(_root_boxsets(s, sid, _active_tombstone_work_ids(s), CAL_ROOT_ID) or []),
                             sid, custom_id=CAL_ROOT_ID, ctype="boxsets", level=_lvl(CAL_ROOT_ID))
        if item_id.startswith(CAL_DAY_PREFIX):
            for bs in _calendar_boxsets(sid, s):
                if bs["Id"] == item_id:
                    return _retag_dto_level(bs, "primary") if _lvl(item_id) else bs
            raise HTTPException(status_code=404, detail="calendar day not found")
        if item_id == TRACK_ROOT_ID:
            return _rn(_view_dto("追看", len(_root_boxsets(s, sid, _active_tombstone_work_ids(s), TRACK_ROOT_ID) or []),
                             sid, custom_id=TRACK_ROOT_ID, ctype="boxsets"), "追看")
        if item_id == MINE_ROOT_ID:
            return _rn(_view_dto("我的", len(_root_boxsets(s, sid, _active_tombstone_work_ids(s), MINE_ROOT_ID) or []),
                             sid, custom_id=MINE_ROOT_ID, ctype="boxsets"), "我的")
        if item_id == PENDING_ID:
            return _view_dto("待审核", len(_parent_work_ids(
                s, _active_tombstone_work_ids(s), PENDING_ID) or []),
                sid, custom_id=PENDING_ID, ctype="mixed", level="primary")
        if item_id == RATING_ID:
            return _view_dto("评分中心", len(_rated_work_ids(s, _active_tombstone_work_ids(s))),
                             sid, custom_id=RATING_ID, ctype="mixed", level=_lvl(RATING_ID))
        if item_id == COL_ROOT_ID:
            return _rn(_view_dto("自定义片单", len(_root_boxsets(s, sid, _active_tombstone_work_ids(s), COL_ROOT_ID) or []),
                             sid, custom_id=COL_ROOT_ID, ctype="boxsets"), "自定义片单")
        if item_id == FAV_ROOT_ID:
            return _view_dto("我的收藏", len(_dyn_works(s, _active_tombstone_work_ids(s), "favorites")),
                             sid, custom_id=FAV_ROOT_ID, ctype="mixed", level=_lvl(FAV_ROOT_ID))
        if item_id == HISTORY_ID:
            return _view_dto("观看历史", len(_history_work_ids(s, _active_tombstone_work_ids(s))),
                             sid, custom_id=HISTORY_ID, ctype="mixed", level=_lvl(HISTORY_ID))
        if item_id == SUB_ROOT_ID:
            if _sm == "av_only":
                return _rn(_view_dto("订阅中心", len(_av_sub_work_ids(s, _active_tombstone_work_ids(s))), sid,
                                 custom_id=SUB_ROOT_ID, ctype="mixed"), "订阅中心")
            return _rn(_view_dto("订阅中心", len(_root_boxsets(s, sid, _active_tombstone_work_ids(s), SUB_ROOT_ID) or []), sid,
                             custom_id=SUB_ROOT_ID, ctype="boxsets"), "订阅中心")
        if item_id == TV_ENT_ROOT_ID:
            return _view_dto("电视剧与娱乐",
                             len(_root_boxsets(s, sid, _active_tombstone_work_ids(s), TV_ENT_ROOT_ID) or []),
                             sid, custom_id=TV_ENT_ROOT_ID, ctype="boxsets")
        if item_id.startswith((DYN_PREFIX, SUB_GROUP_PREFIX, MID_REGION_PREFIX, MID_TIER_PREFIX, USER_SMART_PREFIX, TV_ENT_PREFIX, TOP_REGION_PREFIX, CN_MOVIE_SUB_PREFIX, FOR_MOVIE_SUB_PREFIX)):
            _dead = _active_tombstone_work_ids(s)
            for bs in _root_boxsets(s, sid, _dead, _root_for_sublist(item_id)) or []:
                if bs["Id"] == item_id:
                    return _rn(_retag_dto_level(bs, "primary"), item_id) if _lvl(item_id) else bs
            # v2.3.80：升主项已在母合集内隐藏，直达详情仍须可达（首页入口点进来）
            if _lvl(item_id):
                for bs in _root_boxsets(s, sid, _dead, _root_for_sublist(item_id), include_hidden=True) or []:
                    if bs["Id"] == item_id:
                        return _rn(_retag_dto_level(bs, "primary"), item_id)
            dyn_bs = _dyn_boxset(s, sid, _dead, item_id)
            if dyn_bs:
                return _retag_dto_level(dyn_bs, "primary") if _lvl(item_id) else dyn_bs
            raise HTTPException(status_code=404, detail="sublist not found")
        top_grp = _top_group_from_id(item_id)
        if top_grp and _sm == "midnight_only" and top_grp != "午夜剧场":
            raise HTTPException(status_code=404, detail="item not found")
        if top_grp:
            _dead = _active_tombstone_work_ids(s)
            _dm = (get_emby_views_settings(s).get("display_modes") or {})
            if _dm.get(top_grp, "boxsets") == "boxsets":
                return _rn(_view_dto(top_grp, len(_root_boxsets(s, sid, _dead, item_id) or []),
                                 sid, custom_id=item_id, ctype="boxsets"), top_grp)
            return _rn(_view_dto(top_grp, len(_top_group_works(s, _dead, top_grp)),
                             sid, custom_id=item_id, ctype=TOP_GROUP_CTYPE.get(top_grp, "mixed")), top_grp)
        if item_id.startswith(COL_PREFIX):
            cid = _parse_uuid_hex(item_id[len(COL_PREFIX) :])
            col = s.get(Collection, cid) if cid else None
            if not col:
                raise HTTPException(status_code=404, detail="collection not found")
            cnt = s.scalar(select(func.count(CollectionItem.id)).where(CollectionItem.collection_id == cid)) or 0
            return _boxset_dto(col, int(cnt), sid,
                               parent_id=_assigned_parent_id(s, item_id, _collection_parent_id(col.name)),
                               level=_lvl(item_id) or "secondary")
        if item_id in (WATCHLIST_ID, WATCHING_ID):
            _wqc = queue_counts(_watch_queue(s))
            if item_id == WATCHLIST_ID:
                return _view_dto("待观看", int(_wqc["queued"]), sid, custom_id=WATCHLIST_ID, ctype="mixed", level=_lvl(WATCHLIST_ID))
            return _view_dto("观看中", int(_wqc["watching_total"]), sid, custom_id=WATCHING_ID, ctype="mixed", level=_lvl(WATCHING_ID))
        if item_id == REWATCH_ID:
            cnt = len(_dyn_works(s, _active_tombstone_work_ids(s), "rewatch"))
            return _view_dto("百看不厌", int(cnt), sid, custom_id=REWATCH_ID, ctype="mixed", level=_lvl(REWATCH_ID))
        if item_id.startswith(SMART_COL_PREFIX):
            dead = _active_tombstone_work_ids(s)
            for sb in _smart_boxsets(s, sid, dead):
                if sb["Id"] == item_id:
                    return _retag_dto_level(sb, "primary") if _lvl(item_id) else sb
            raise HTTPException(status_code=404, detail="smart collection not found")
        cat = _cat_from_id(item_id)
        if cat and not _mode_allows_category(cat, s):
            raise HTTPException(status_code=404, detail="item not found")
        if cat:
            if cat == "午夜剧场":
                return _view_dto(cat, len(_root_boxsets(s, sid, _active_tombstone_work_ids(s), _cat_id("午夜剧场")) or []),
                                 sid, custom_id=item_id, ctype="boxsets")
            return _view_dto(cat, 0, sid)
        if item_id.startswith(AV_SER_PREFIX):
            if _effective_midnight_mode(s) != "av_only":
                raise HTTPException(status_code=404, detail="item not found")
            _vinfo, _sh = _av_vser_resolve_entry(s, item_id)
            if not _vinfo:
                raise HTTPException(status_code=404, detail="series not found")
            return _av_virtual_series_dto(s, sid, _sh, _vinfo)
        if item_id.startswith(AV_SSEA_PREFIX):
            if _effective_midnight_mode(s) != "av_only":
                raise HTTPException(status_code=404, detail="item not found")
            _vinfo, _sh = _av_vser_resolve_entry(s, item_id)
            if not _vinfo:
                raise HTTPException(status_code=404, detail="season not found")
            return _av_virtual_season_dto(s, sid, _sh, _vinfo)
        if item_id.startswith(AV_EP_PREFIX):
            if _effective_midnight_mode(s) != "av_only":
                raise HTTPException(status_code=404, detail="item not found")
            _wid_ae = _parse_uuid_hex(item_id[len(AV_EP_PREFIX):])
            _w_ae = s.get(Work, _wid_ae) if _wid_ae else None
            if not _w_ae or not _mode_allows_work(_w_ae, s, allow_pending=True):
                raise HTTPException(status_code=404, detail="episode not found")
            _vidx = _av_virtual_series_index(s)
            _wm = _vidx["by_work"].get(_w_ae.work_id)
            _sh = _wm[0] if _wm else _av_vser_hash(_w_ae.canonical_title or "合集")
            _sname = _wm[1] if _wm else "合集"
            _ep_num = _wm[3] if _wm else 1
            _rep_w = (_vidx["by_hash"].get(_sh) or {}).get("works", [_w_ae])[0]
            _ms_ae = None
            if vms:
                try:
                    _res_ae = resolve_streams_for_work(s, _w_ae, episode=None, on_demand=True).get("streams") or []
                    _ms_ae = build_emby_media_sources(item_id, _res_ae, limit=8) if _res_ae else None
                except Exception:
                    _ms_ae = None
            _pw_ae = _users.personalize_works(s, [_w_ae])[0]
            return _av_virtual_episode_dto(
                s, sid, _sh, _sname, _rep_w, _pw_ae, _ep_num,
                include_virtual_ms=vms, media_sources=_ms_ae,
            )
        if item_id.startswith(SEASON_PREFIX):
            parts = item_id[len(SEASON_PREFIX) :].rsplit("_", 1)
            wid = _parse_uuid_hex(parts[0]) if len(parts) == 2 else None
            if not wid:
                raise HTTPException(status_code=404, detail="season not found")
            w = s.get(Work, wid)
            if not w or not _mode_allows_work(w, s, allow_pending=True):
                raise HTTPException(status_code=404, detail="work not found")
            snum = int(parts[1])
            cnt = s.scalar(select(func.count()).where(Episode.work_id == wid, Episode.season_number == snum)) or 0
            if _users.is_admin():
                unp = s.scalar(
                    select(func.count()).where(Episode.work_id == wid, Episode.season_number == snum, Episode.is_played.is_(False))
                ) or 0
            else:
                from ..models.schema import UserEpisodeState
                _played_s = s.scalar(
                    select(func.count()).join(
                        UserEpisodeState,
                        UserEpisodeState.episode_id == Episode.episode_id)
                    .where(Episode.work_id == wid,
                           Episode.season_number == snum,
                           UserEpisodeState.user_id == _users.current_user_id(),
                           UserEpisodeState.is_played.is_(True))) or 0
                unp = max(0, int(cnt) - int(_played_s))
            # v3.5.26 详情 personalize：普通用户不看超管收藏/已看/评分
            _pw = _users.personalize_works(s, [w])[0]
            return _season_dto(_pw, snum, int(cnt), int(unp), sid,
                               season_meta=_season_meta(w, snum))
        if item_id.startswith(EP_PREFIX):
            eid = _parse_uuid_hex(item_id[len(EP_PREFIX) :])
            ep = s.get(Episode, eid) if eid else None
            if not ep and eid:
                w_synth, ep_synth = _synthetic_episode(s, eid)
                if ep_synth is not None:
                    return _episode_dto(_users.personalize_works(s, [w_synth])[0],
                                        ep_synth, sid, include_virtual_ms=False)
            if not ep:
                raise HTTPException(status_code=404, detail="episode not found")
            w = s.get(Work, ep.work_id)
            if not w or not _mode_allows_work(w, s, allow_pending=True):
                raise HTTPException(status_code=404, detail="work not found")
            ms = None
            if vms:
                try:
                    resolved = resolve_streams_for_work(s, w, episode=ep, on_demand=True).get("streams") or []
                    ms = build_emby_media_sources(f"ep_{ep.episode_id.hex}", resolved, limit=5) if resolved else None
                except Exception:
                    ms = None
                ms = ms or _local_media_sources(s, w, ep)
            if _users.is_admin():  # v2.5.31 详情触发拉该作品进度（异步节流不阻塞）
                trigger_progress_pull_async(w.work_id)
            _pw = _users.personalize_works(s, [w])[0]
            _pep = _users.personalize_episodes(s, [ep])[0]
            return _enrich_detail_dto(s, _pw, _episode_dto(_pw, _pep, sid, include_virtual_ms=vms, media_sources=ms, session=s))
        wid = _parse_uuid_hex(item_id)
        w = s.get(Work, wid) if wid else None
        if w and not _mode_allows_work(w, s, allow_pending=True):
            raise HTTPException(status_code=404, detail="item not found")
        if not w:
            _od = _outside_detail_dto(s, item_id, sid)
            if _od:
                return _od
            # 演职员 / 类型 / 出品方点进来：返回对应 DTO，不再 404 弹响应错误
            person_dto = _person_dto(s, item_id, sid)
            if person_dto:
                return person_dto
            named_dto = _named_entity_dto(s, item_id, sid)
            if named_dto:
                return named_dto
            raise HTTPException(status_code=404, detail="item not found")
        unp = _unplayed_counts_map(s, [w.work_id]).get(w.work_id) if _player_is_series(w) else None
        ms = None
        if vms and _player_is_movie(w):
            try:
                resolved = resolve_streams_for_work(s, w, episode=None, on_demand=True).get("streams") or []
                _lim_ms = 8 if is_av_visible(w) else 5
                ms = build_emby_media_sources(w.work_id.hex, resolved, limit=_lim_ms) if resolved else None
            except Exception:
                ms = None
            ms = ms or _local_media_sources(s, w)
        if _users.is_admin():  # v2.5.31 详情触发拉该作品进度（异步节流不阻塞）
            trigger_progress_pull_async(w.work_id)
        _pw = _users.personalize_works(s, [w])[0]
        return _enrich_detail_dto(s, _pw, _work_dto(_pw, sid, include_virtual_ms=vms, unplayed_count=unp, media_sources=ms or None, session=s, watch_bucket=(_watch_queue(s, [w.work_id]).get(w.work_id) or {}).get('bucket')))


@router.get("/Shows/{series_id}/Seasons", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Shows/{series_id}/Seasons", dependencies=[Depends(require_emby_auth)])
def show_seasons(series_id: str):
    if series_id.startswith(AV_SER_PREFIX):
        with Session() as s:
            if _effective_midnight_mode(s) != "av_only":
                raise HTTPException(status_code=404, detail="series not found")
            _vinfo, _sh = _av_vser_resolve_entry(s, series_id)
            if not _vinfo:
                raise HTTPException(status_code=404, detail="series not found")
            sea = _av_virtual_season_dto(s, get_server_id(s), _sh, _vinfo)
            return {"Items": [sea], "TotalRecordCount": 1, "StartIndex": 0}
    wid = _parse_uuid_hex(series_id)
    if not wid:
        return {"Items": [], "TotalRecordCount": 0}
    with Session() as s:
        sid = get_server_id(s)
        w = s.get(Work, wid)
        if not w or not _mode_allows_work(w, s, allow_pending=True):
            raise HTTPException(status_code=404, detail="series not found")
        rows = s.execute(
            select(Episode.season_number, func.count(Episode.episode_id))
            .where(Episode.work_id == wid)
            .group_by(Episode.season_number)
            .order_by(asc(Episode.season_number))
        ).all()
        if _users.is_admin():
            unp_rows = s.execute(
                select(Episode.season_number, func.count(Episode.episode_id))
                .where(Episode.work_id == wid, Episode.is_played.is_(False))
                .group_by(Episode.season_number)).all()
            unp_map = {int(sn): int(c) for sn, c in unp_rows}
        else:
            from ..models.schema import UserEpisodeState

            _tot = {int(sn): int(c) for sn, c in rows}
            _played = {int(sn): int(c) for sn, c in s.execute(
                select(Episode.season_number, func.count(Episode.episode_id))
                .join(UserEpisodeState, UserEpisodeState.episode_id == Episode.episode_id)
                .where(Episode.work_id == wid,
                       UserEpisodeState.user_id == _users.current_user_id(),
                       UserEpisodeState.is_played.is_(True))
                .group_by(Episode.season_number)).all()}
            unp_map = {sn: _tot.get(sn, 0) - _played.get(sn, 0) for sn in _tot}
        eps_all = s.scalars(select(Episode).where(Episode.work_id == wid)).all()
        complete = _complete_episodes(list(eps_all), w)
        comp_cnt: Dict[int, int] = {}
        season_prem: Dict[int, str] = {}
        season_created: Dict[int, str] = {}
        for e in complete:
            comp_cnt[e.season_number] = comp_cnt.get(e.season_number, 0) + 1
            prem = str((e.meta_json or {}).get("premiere_date") or "")
            if prem and (e.season_number not in season_prem or prem < season_prem[e.season_number]):
                season_prem[e.season_number] = prem
            created = str((e.meta_json or {}).get("date_created") or "")
            if created and (e.season_number not in season_created or created < season_created[e.season_number]):
                season_created[e.season_number] = created
        season_nums = sorted(set([int(r[0]) for r in rows]) | set(comp_cnt.keys()))
        # v3.5.25 季 ProviderIds/各季图：TMDB 季元数据并行拉取落盘
        _smeta: Dict[int, Dict[str, Any]] = {}
        if season_nums and str(w.tmdb_id or "").strip():
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as _ex:
                _futs = {_ex.submit(_season_meta, w, sn): sn for sn in season_nums}
                for _fut in concurrent.futures.as_completed(_futs):
                    try:
                        _smeta[_futs[_fut]] = _fut.result() or {}
                    except Exception:
                        _smeta[_futs[_fut]] = {}
        _pw_seasons = _users.personalize_works(s, [w])[0]
        items = [_season_dto(_pw_seasons, snum, comp_cnt.get(snum, 0), unp_map.get(snum, 0), sid,
                             premiere_date=season_prem.get(snum),
                             date_created=season_created.get(snum),
                             season_meta=_smeta.get(snum)) for snum in season_nums]
    return {"Items": items, "TotalRecordCount": len(items)}


@router.get("/Shows/{series_id}/Episodes", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Shows/{series_id}/Episodes", dependencies=[Depends(require_emby_auth)])
def show_episodes(series_id: str, SeasonId: str = Query(default=""), Season: Optional[int] = Query(default=None)):
    if series_id.startswith(AV_SER_PREFIX) or SeasonId.startswith(AV_SSEA_PREFIX):
        _key = series_id if series_id.startswith(AV_SER_PREFIX) else SeasonId
        with Session() as s:
            if _effective_midnight_mode(s) != "av_only":
                raise HTTPException(status_code=404, detail="series not found")
            _vinfo, _sh = _av_vser_resolve_entry(s, _key)
            if not _vinfo:
                raise HTTPException(status_code=404, detail="series not found")
            sid = get_server_id(s)
            vms = get_virtual_media_source_enabled(s)
            members = _users.personalize_works(s, list(_vinfo["works"]))
            rep = members[0]
            sname = _vinfo["name"]
            items = [
                _av_virtual_episode_dto(s, sid, _sh, sname, rep, mw, idx, include_virtual_ms=vms)
                for idx, mw in enumerate(members, 1)
            ]
            return {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}
    wid = _parse_uuid_hex(series_id)
    if not wid:
        return {"Items": [], "TotalRecordCount": 0}
    target_season = Season
    if target_season is None and SeasonId.startswith(SEASON_PREFIX):
        parts = SeasonId[len(SEASON_PREFIX) :].rsplit("_", 1)
        if len(parts) == 2 and parts[1].lstrip("-").isdigit():
            target_season = int(parts[1])
    with Session() as s:
        sid = get_server_id(s)
        vms = get_virtual_media_source_enabled(s)
        w = s.get(Work, wid)
        if not w or not _mode_allows_work(w, s, allow_pending=True):
            raise HTTPException(status_code=404, detail="series not found")
        stmt = select(Episode).where(Episode.work_id == wid)
        if target_season is not None:
            stmt = stmt.where(Episode.season_number == target_season)
        eps = _users.personalize_episodes(s, s.scalars(
            stmt.order_by(asc(Episode.season_number), asc(Episode.episode_number))).all())
        w = _users.personalize_works(s, [w])[0]
        complete = _complete_episodes(list(eps), w)
        if target_season is not None:
            complete = [e for e in complete if e.season_number == target_season]
        # 全部本地资源按集分组（整部剧所有资源都显示，不只一条占位）
        res_map = _local_media_sources_map(s, w, list(eps)) if vms else {}
        items = [_episode_dto(w, ep, sid, include_virtual_ms=vms, media_sources=res_map.get(ep.episode_id), session=s) for ep in complete]
    return {"Items": items, "TotalRecordCount": len(items)}


# ---------------- 详情页底部推荐（Similar）相关性 ----------------
# 旧实现只按 primary_category 过滤 + last_seen_at 倒序取前 N：同大类
# 每部片的推荐都是同一批「最近入库」，与当前片无关（哥哥 2026-12-26
# 反馈每部详情推荐都一样）。改为按当前片打分：同演职员（人物索引
# 反查）> 同类型/AV 分类标签 > 同片商 > 同大类/地区/年代/评分，
# 候选池 = 同大类 + 同演职员（可跨大类）+ 同类型（PG），三空间仍
# 严格隔离（_mode_filter_stmt），墓碑/已合并排除。

def _similar_title_prefix(a: str, b: str) -> int:
    """标题共同前缀长度（续集/同系列番号加分用），忽略空白标点。"""
    na = re.sub(r"[\s\-_·:：/]+", "", str(a or ""))
    nb = re.sub(r"[\s\-_·:：/]+", "", str(b or ""))
    n = 0
    for ca, cb in zip(na, nb):
        if ca != cb:
            break
        n += 1
    return n


def _similar_score(src, cand, cand_genres, cand_studios,
                   shared_people: int, src_genres, src_studios) -> float:
    score = 0.0
    if getattr(cand, "media_type", "") == getattr(src, "media_type", ""):
        score += 30.0
    else:
        score -= 20.0
    if getattr(cand, "primary_category", "") == getattr(src, "primary_category", ""):
        score += 15.0
    sub = str(getattr(src, "sub_category", "") or "").strip()
    if sub and str(getattr(cand, "sub_category", "") or "").strip() == sub:
        score += 10.0
    # 同演职员是最强相关信号（同演员/导演/女优）
    score += min(int(shared_people or 0), 3) * 25.0
    shared_g = set(src_genres or []) & set(cand_genres or [])
    if shared_g:
        union = set(src_genres or []) | set(cand_genres or [])
        score += min(len(shared_g), 4) * 10.0
        score += 20.0 * len(shared_g) / max(1, len(union))
    shared_st = set(src_studios or []) & set(cand_studios or [])
    score += min(len(shared_st), 2) * 12.0
    src_country = {str(c or "").strip() for c in (getattr(src, "origin_country", None) or [])}
    cand_country = {str(c or "").strip() for c in (getattr(cand, "origin_country", None) or [])}
    if src_country & cand_country:
        score += 6.0
    sy, cy = getattr(src, "year", None), getattr(cand, "year", None)
    if sy and cy:
        score += max(0.0, 10.0 - abs(int(sy) - int(cy)) / 2.0)
    prefix = _similar_title_prefix(getattr(src, "canonical_title", ""),
                                   getattr(cand, "canonical_title", ""))
    if prefix >= 2:
        score += min(prefix, 6) * 4.0
    # 评分只作质量微调，不让高分片霸占所有推荐
    try:
        score += float(getattr(cand, "rating", None) or 0) * 0.8
    except Exception:
        pass
    return score


def _similar_works(session, w, limit: int):
    """按当前片相关性返回推荐作品（已排序、截断）。"""
    dead = _active_tombstone_work_ids(session)
    src_av = _av_meta_map(session, [w]).get(w.work_id)
    src_genres = _genre_names_of_work(w, src_av)
    src_studios = _studio_names_of_work(w, src_av)

    # 同演职员计数：人物索引（SWR 缓存）反查，不逐名扫库
    shared_people: Dict[Any, int] = {}
    try:
        index = _person_index(session)
    except Exception:
        index = {}
    for name in _person_names_of_work(w, src_av):
        ent = index.get(_det_id("person", name)) or {}
        for wid in (ent.get("work_ids") or set()):
            if wid != w.work_id:
                shared_people[wid] = shared_people.get(wid, 0) + 1

    cols = (Work.work_id, Work.media_type, Work.primary_category,
            Work.sub_category, Work.genres, Work.origin_country, Work.year,
            Work.rating, Work.last_seen_at, Work.canonical_title,
            Work.is_played,
            Work.meta_json["studios"].label("studios"))
    base = select(*cols).where(Work.merged_into_work_id.is_(None),
                               Work.work_id != w.work_id)
    base = _mode_filter_stmt(base, session)  # 三空间严格隔离
    if dead:
        base = base.where(Work.work_id.not_in(dead))

    cand: Dict[Any, Any] = {}
    for row in session.execute(
            base.where(Work.primary_category == w.primary_category)).all():
        cand[row.work_id] = row
    extra_ids = [wid for wid in shared_people if wid not in cand]
    if extra_ids:
        for row in session.execute(base.where(Work.work_id.in_(extra_ids))).all():
            cand[row.work_id] = row
    # 跨大类同类型候选（仅 PG 的 JSONB ?|；sqlite 测试靠同大类池）
    try:
        dialect = session.bind.dialect.name if session.bind is not None else ""
    except Exception:
        dialect = ""
    if dialect == "postgresql" and (w.genres or []):
        try:
            from sqlalchemy import String as _String, cast as _cast
            from sqlalchemy.dialects.postgresql import ARRAY as _ARRAY
            stmt = (base.where(Work.genres.op("?|")(
                        _cast(list(w.genres), _ARRAY(_String))))
                    .order_by(desc(Work.rating)).limit(300))
            for row in session.execute(stmt).all():
                cand.setdefault(row.work_id, row)
        except Exception:
            pass
    if not cand:
        return []

    # AV 候选的类型/片商在 av_work_meta，轻查询补齐
    av_meta: Dict[Any, Any] = {}
    av_ids = [wid for wid, row in cand.items()
              if row.primary_category == "AV" or getattr(row, "classification_state", "") == "av"]
    if av_ids:
        try:
            from ..models.schema import AvWorkMeta
            av_meta = {r.work_id: r for r in session.scalars(
                select(AvWorkMeta).where(
                    AvWorkMeta.work_id.in_(av_ids))).all()}
        except Exception:
            av_meta = {}

    # v3.5.26 Similar 排除已看（当前用户口径：超管 works、
    # 普通用户 overlay；续集同系列已看也不推）
    if _users.is_admin():
        _played_ids = {wid for wid, row in cand.items() if row.is_played}
    else:
        from ..models.schema import UserWorkState
        _played_ids = set(session.scalars(
            select(UserWorkState.work_id).where(
                UserWorkState.user_id == _users.current_user_id(),
                UserWorkState.is_played.is_(True),
                UserWorkState.work_id.in_(list(cand)))).all())
    scored = []
    for wid, row in cand.items():
        if wid in _played_ids:
            continue
        meta = av_meta.get(wid)
        cand_genres = _genre_names_of_work(row, meta)
        cand_studios = []
        for st in (getattr(row, "studios", None) or []):
            nm = _normalize_studio_name(
                st.get("Name") if isinstance(st, dict) else st)
            if nm and nm not in cand_studios:
                cand_studios.append(nm)
        if meta is not None:
            nm = _normalize_studio_name(getattr(meta, "studio", ""))
            if nm and nm not in cand_studios:
                cand_studios.append(nm)
        score = _similar_score(w, row, cand_genres, cand_studios,
                               shared_people.get(wid, 0),
                               src_genres, src_studios)
        seen = row.last_seen_at.timestamp() if row.last_seen_at else 0.0
        # v3.5.26 打散：确定性小抖动（同源同候选同日稳定、
        # 不同源顺序不同）+ 下方贪心多样性惩罚，避免同片商/
        # 同类型整排霸榜、每部详情推荐雷同
        _jitter = (int(hashlib.md5(
            f"{w.work_id.hex}:{wid.hex}:"
            f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}".encode()
        ).hexdigest()[:6], 16) % 1000) / 1000.0 * 6.0
        scored.append((-(score + _jitter), -(row.rating or 0), -seen,
                       str(row.canonical_title or ""), str(wid), wid,
                       set(cand_studios), set(cand_genres)))
    scored.sort(key=lambda x: x[:6])
    # 贪心 MMR：已选同片商/同类型越多惩罚越大（每部 +8/+3）
    _picked, _pool = [], list(scored[:max(limit * 6, limit)])
    _picked_studios: Dict[str, int] = {}
    _picked_genres: Dict[str, int] = {}
    while _pool and len(_picked) < limit:
        def _adj(entry):
            pen = sum(_picked_studios.get(s, 0) for s in entry[6]) * 8.0
            pen += sum(_picked_genres.get(g, 0) for g in entry[7]) * 3.0
            return entry[0] + pen
        _best = min(_pool, key=lambda e: (_adj(e), e[1], e[4]))
        _pool.remove(_best)
        _picked.append(_best)
        for sname in _best[6]:
            _picked_studios[sname] = _picked_studios.get(sname, 0) + 1
        for gname in _best[7]:
            _picked_genres[gname] = _picked_genres.get(gname, 0) + 1
    top_ids = [entry[5] for entry in _picked]
    by_id = {x.work_id: x for x in session.scalars(
        select(Work).where(Work.work_id.in_(top_ids))).all()}
    return [by_id[wid] for wid in top_ids if wid in by_id]


@router.get("/Items/{item_id}/Similar", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Items/{item_id}/Similar", dependencies=[Depends(require_emby_auth)])
def similar_items(item_id: str, Limit: int = Query(default=12),
                  Fields: str = Query(default="")):
    wid = _parse_uuid_hex(item_id)
    if not wid:
        return {"Items": [], "TotalRecordCount": 0}
    limit = max(1, min(int(Limit or 12), 100))
    with Session() as s:
        sid = get_server_id(s)
        w = s.get(Work, wid)
        if not w or not _mode_allows_work(w, s, allow_pending=True):
            return {"Items": [], "TotalRecordCount": 0}
        rows = _users.personalize_works(s, list(_similar_works(s, w, limit)))
        items = _enrich_works_dtos(s, rows, [
            _work_dto(x, sid, include_virtual_ms=False) for x in rows])
    return {"Items": _apply_fields(items, Fields),
            "TotalRecordCount": len(items)}


# ---------------- 6. 海报与背景图（本地磁盘持久化缓存，支持片单封面） ----------------

@router.get("/Items/{item_id}/Images", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Items/{item_id}/Images", dependencies=[Depends(require_emby_auth)])
def list_item_images(item_id: str, level: str = Query(default="")):
    """图片清单（动态封面工坊等工具探活）：Primary/Backdrop 始终可取。

    标签按当前位置层级下发（升主 vl1- 横版 / 合集内 vl2- 竖版）。
    """
    with Session() as _s:
        lv = _position_level(_s, item_id, level=level)
        # v3.5.24 剧照多图：作品图片清单带全部 Backdrop 索引
        _wid_im = _parse_uuid_hex(item_id)
        _w_im = _s.get(Work, _wid_im) if _wid_im else None
        if _w_im is not None and _mode_allows_work(_w_im, _s, allow_pending=True):
            from ..services.backdrop_gallery import backdrop_tags
            _tags = backdrop_tags(_s, _w_im, _backdrop_image_tag(_w_im))
            _out_im = (
                [{"ImageType": "Primary", "ImageIndex": 0,
                  "ImageTag": _primary_image_tag(_w_im)}]
                + [{"ImageType": "Backdrop", "ImageIndex": i, "ImageTag": tg}
                   for i, tg in enumerate(_tags)]
                + [{"ImageType": "Thumb", "ImageIndex": 0,
                    "ImageTag": _thumb_image_tag(_w_im)}]
            )
            # Logo/Banner 有源才进清单，无源不编
            for _kind in ("Logo", "Banner"):
                _etag_im = _extra_image_tag(_w_im, _kind)
                if _etag_im:
                    _out_im.append({"ImageType": _kind, "ImageIndex": 0,
                                    "ImageTag": _etag_im})
            return _out_im
    tag = _cover_tag(item_id, item_id[:12], level=lv)
    # v3.5.26 图片清单 tag 按图种区分（此前三图同 tag，
    # 播放器缓存串图）
    return [
        {"ImageType": "Primary", "ImageIndex": 0, "ImageTag": tag},
        {"ImageType": "Backdrop", "ImageIndex": 0,
         "ImageTag": hashlib.md5(f"backdrop:{tag}".encode()).hexdigest()[:12]},
        {"ImageType": "Thumb", "ImageIndex": 0,
         "ImageTag": hashlib.md5(f"thumb:{tag}".encode()).hexdigest()[:12]},
    ]


_FULL_VARY_HEADER = "Authorization, X-Emby-Token, X-Emby-Authorization, Cookie"
_PRIVATE_IMAGE_HEADERS = {
    "Cache-Control": "private, max-age=3600",
    "Vary": _FULL_VARY_HEADER,
}


def _image_cache_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    """V3.1 (P1-4)：午夜/AV 敏感空间一律 private, no-store；全空间带完整 Vary 头防代理污染。"""
    ov = str(get_emby_mode_override() or "").strip().lower()
    cm = str(_cover_mode() or "").strip().lower()
    sens = ("midnight_only", "av_only", "midnight", "only", "av")
    cc = "private, no-store" if (ov in sens or cm in sens) else "private, max-age=3600"
    hdrs = {"Cache-Control": cc, "Vary": _FULL_VARY_HEADER}
    if extra:
        hdrs.update(extra)
    return hdrs



# v3.5.7 图片提速：Web 卡片/看板请求带 w=宽度 时出缩略图（原图约 90-160KB，
# 缩略图约 10-25KB）；午夜/AV 仍 no-store 不进浏览器缓存，靠体积降速。
_THUMB_WIDTHS = (240, 360, 480, 720)
_cover_resp_cache: dict = {}
_cover_resp_lock = threading.Lock()


def _thumb_width(w: int) -> int:
    return w if w in _THUMB_WIDTHS else 0


def _max_width_bucket(max_width: int) -> int:
    """MaxWidth 缩放档（v3.5.26）：播放器标准参数此前被忽略，
    海报墙全量重下原图。向下取最近缩略档，>=720 出原图。"""
    mw = int(max_width or 0)
    if mw <= 0 or mw >= 720:
        return 0
    for cand in _THUMB_WIDTHS:
        if mw <= cand:
            return cand
    return 0


def _resize_image_bytes(data: bytes, width: int) -> bytes:
    if not width:
        return data
    try:
        import io as _io
        from PIL import Image as _Image
        im = _Image.open(_io.BytesIO(data))
        if im.width <= width:
            return data
        im = im.convert("RGB")
        im = im.resize((width, max(1, round(im.height * width / im.width))), _Image.LANCZOS)
        buf = _io.BytesIO()
        im.save(buf, "JPEG", quality=72, optimize=True)
        return buf.getvalue()
    except Exception:
        return data


def _thumb_file_response(fp, width: int):
    """原图同目录缓存缩略图文件（空间目录不变，隔离口径不变）；生成失败回原图。"""
    if not width:
        return FileResponse(path=str(fp), media_type="image/jpeg", headers=_image_cache_headers())
    thumb = fp.with_name(f"{fp.stem}_w{width}.jpg")
    try:
        if not (thumb.is_file() and thumb.stat().st_size > 0
                and thumb.stat().st_mtime >= fp.stat().st_mtime):
            data = _resize_image_bytes(fp.read_bytes(), width)
            if len(data) >= fp.stat().st_size:
                return FileResponse(path=str(fp), media_type="image/jpeg", headers=_image_cache_headers())
            tmp = thumb.with_suffix(".tmp.jpg")
            tmp.write_bytes(data)
            tmp.replace(thumb)
        return FileResponse(path=str(thumb), media_type="image/jpeg", headers=_image_cache_headers())
    except Exception:
        return FileResponse(path=str(fp), media_type="image/jpeg", headers=_image_cache_headers())


def _cover_cache_hit(cache_key: str):
    """媒体库封面响应 120s 进程内缓存：此前每张封面请求都重算成员/样本
    （AV 分类逐个匹配全表），看板 7-22 张封面串行排队。"""
    with _cover_resp_lock:
        hit = _cover_resp_cache.get(cache_key)
        if hit and time.time() - hit[0] < 120:
            return Response(content=hit[1], media_type=hit[2], headers=_image_cache_headers())
    return None


def _cover_store(cache_key: str, content: bytes, content_type: str, width: int):
    if width and content_type.startswith("image/"):
        content = _resize_image_bytes(content, width)
        content_type = "image/jpeg"
    with _cover_resp_lock:
        if len(_cover_resp_cache) > 256:
            _cover_resp_cache.clear()
        _cover_resp_cache[cache_key] = (time.time(), content, content_type)
    return Response(content=content, media_type=content_type, headers=_image_cache_headers())


def _get_item_image_impl(request: Request, item_id: str, image_type: str,
                         index: int = 0, raw: int = 0, level: str = "",
                         tag: str = "", w: int = 0, max_width: int = 0,
                         aspect: str = "", ratio: str = ""):
    _tw = _thumb_width(w) or _max_width_bucket(max_width)
    # M1 强校验：若带 V3 凭据（单 scope 会话 / ApiToken / AdminToken），强制先过 authorize()
    if request.scope.get("vl_resolved_cred") is not None:
        from ..core.security import _enforce_v3_emby_authorize
        _enforce_v3_emby_authorize(request)
    # 层级跟当前位置走：显式 level（Web 预览/一键生成）> 播放器回传的
    # ImageTag 前缀（主映射 vl1- / 合集内 vl2-）> 当前升主状态 > 固有位置。
    # 不由 Primary/Backdrop 请求类型决定方向。
    # SEC-04（v2.5.21）：可信网段本身不等于已登录（超管设了密码时
    # 局域网未登录也不得看个人封面）；未授权只允许非个人作品海报。
    _authed = bool(request.scope.get("vl_auth_ok")
                   or request.scope.get("vl_trusted_super_available"))
    if not _authed:
        _personal = item_id in (HISTORY_ID, FAV_ROOT_ID, RATING_ID, WATCHLIST_ID,
                                WATCHING_ID, MINE_ROOT_ID, TRACK_ROOT_ID, COL_ROOT_ID,
                                SUB_ROOT_ID, TV_ENT_ROOT_ID) or str(item_id).startswith(
            (COL_PREFIX, USER_SMART_PREFIX, SMART_COL_PREFIX, DYN_PREFIX))
        if _personal:
            raise HTTPException(status_code=404, detail="image not found")
    # V3.5 / v3.5.70 三空间强校验：AV 图片必须走 /AV/ 空间且已授权，严禁跨空间或未授权窥探 AV 海报；
    # 兼容 Emby 播放器（Vidora/Infuse/Hills 等）外网/Tailscale 图片组件不带 X-Emby-Token Header 的标准行为：
    # 当且仅当走 /AV/ 前缀且携带服务端签发的准确作品图片 tag（无 tag 或错 tag 仍一律 404）时放行该张图。
    _req_space = str(request.scope.get("vl_space") or "").strip().lower()
    _av_tag_verified = False
    if _req_space == "av" and not _authed and str(tag or "").strip():
        _t_clean = str(tag).strip()
        _t_base = _t_clean.split("_av", 1)[0].split("_ser", 1)[0]
        with Session() as _s_tag:
            _wid_tag = None
            if str(item_id).startswith((AV_SER_PREFIX, AV_SSEA_PREFIX)):
                _vi_t, _ = _av_vser_resolve_entry(_s_tag, str(item_id))
                if _vi_t and _vi_t.get("work_ids"):
                    _wid_tag = _vi_t["work_ids"][0]
            elif str(item_id).startswith(AV_EP_PREFIX):
                _wid_tag = _parse_uuid_hex(str(item_id)[len(AV_EP_PREFIX):])
            else:
                _wid_tag = _parse_uuid_hex(str(item_id))
            if _wid_tag:
                from ..services.classifier import is_av_visible as _is_av_vis_tag
                _w_tag = _s_tag.get(Work, _wid_tag)
                if _w_tag is not None and _is_av_vis_tag(_w_tag):
                    _valid_tags = {
                        _primary_image_tag(_w_tag),
                        _backdrop_image_tag(_w_tag),
                        _thumb_image_tag(_w_tag),
                    }
                    for _ek in ("Logo", "Banner"):
                        _et = _extra_image_tag(_w_tag, _ek)
                        if _et:
                            _valid_tags.add(_et)
                    if _t_clean in _valid_tags or _t_base in _valid_tags:
                        _av_tag_verified = True
    if _req_space == "av" and not _authed and not _av_tag_verified:
        raise HTTPException(status_code=404, detail="image not found")
    if _strict_mode() or (not _authed and not _av_tag_verified):
        with Session() as _s_img:
            _assert_mode_allows_item(_s_img, item_id, force=not _authed)
            # v3.5.23 合集封面空间白名单：样本海报不跨空间（AV 文件夹
            # 封面只进 AV，午夜子片单封面不进常规/AV，订阅封面不进 AV）
            _mm_img = _effective_midnight_mode(_s_img)
            if (_av_grp(item_id) or _av_cat_name(item_id)) and _mm_img != "av_only":
                raise HTTPException(status_code=404, detail="image not found")
            if _mm_img in ("living_room", "av_only") and (
                    str(item_id).startswith((MID_REGION_PREFIX, MID_TIER_PREFIX))
                    or _cat_from_id(str(item_id)) == "午夜剧场"):
                raise HTTPException(status_code=404, detail="image not found")
            if _mm_img == "av_only" and (
                    item_id in (CAL_ROOT_ID, SUB_TODAY_ID, TV_ENT_ROOT_ID)
                    or str(item_id).startswith((SUB_GROUP_PREFIX, CAL_DAY_PREFIX,
                                                TV_ENT_PREFIX, FINE_VIEW_PREFIX,
                                                TOP_GROUP_PREFIX, TOP_REGION_PREFIX,
                                                CN_MOVIE_SUB_PREFIX, FOR_MOVIE_SUB_PREFIX))):
                raise HTTPException(status_code=404, detail="image not found")
            if not _authed and not _av_tag_verified:
                # v3.5.23 未授权只允许常规作品海报：午夜/AV/待审核一律
                # 404（此前存储模式 normal 时午夜海报未授权可取 200，
                # AV 已拦同口径补齐午夜）
                _wid_img = None
                if str(item_id).startswith(EP_PREFIX):
                    _eid_img = _parse_uuid_hex(str(item_id)[len(EP_PREFIX):])
                    _ep_img = _s_img.get(Episode, _eid_img) if _eid_img else None
                    _wid_img = _ep_img.work_id if _ep_img else None
                elif str(item_id).startswith(SEASON_PREFIX):
                    _wid_img = _parse_uuid_hex(
                        str(item_id)[len(SEASON_PREFIX):].rsplit("_", 1)[0])
                else:
                    _wid_img = _parse_uuid_hex(str(item_id))
                _w_img = _s_img.get(Work, _wid_img) if _wid_img else None
                if _w_img is not None and not is_regular_visible(_w_img):
                    raise HTTPException(status_code=404, detail="image not found")
                if _w_img is None and _wid_img is not None:
                    # 人物头像：仅在常规作品出现过的人物未授权可取，
                    # 纯午夜/AV 人物（女优）未授权 404
                    _ent_img = _person_index(_s_img).get(str(item_id).lower())
                    if _ent_img is not None:
                        _pwids = list(_ent_img.get("work_ids") or set())
                        _prows = _s_img.scalars(
                            select(Work).where(Work.work_id.in_(_pwids))).all() if _pwids else []
                        if not any(is_regular_visible(_pw) for _pw in _prows):
                            raise HTTPException(status_code=404, detail="image not found")
    raw_id = item_id
    _season_num_img = None
    if raw_id.startswith(SEASON_PREFIX):
        _sp = raw_id[len(SEASON_PREFIX) :].rsplit("_", 1)
        raw_id = _sp[0]
        if len(_sp) == 2 and _sp[1].lstrip("-").isdigit():
            _season_num_img = int(_sp[1])
    # v3.5.25 季海报：有 TMDB 季图用季图，无则回退剧海报（下方）
    if _season_num_img is not None and image_type.lower() == "primary" and _authed:
        _wid_season = _parse_uuid_hex(raw_id)
        if _wid_season:
            with Session() as _s_season:
                _w_season = _s_season.get(Work, _wid_season)
                if _w_season is not None and _mode_allows_work(_w_season, _s_season, allow_pending=True):
                    _sm_img = _season_meta(_w_season, _season_num_img)
                    _pf = _sm_img.get("poster_file")
                    if _pf is not None:
                        return _thumb_file_response(_pf, _tw)
    # v3.5.24 额外剧照（Backdrop index>=1）：空间校验已在上方完成，
    # 再按作品所属空间复核，跨空间一律 404。
    if index >= 1 and image_type.lower() == "backdrop":
        _wid_bd = _parse_uuid_hex(raw_id)
        if _wid_bd:
            with Session() as _s_bd:
                _w_bd = _s_bd.get(Work, _wid_bd)
                if _w_bd is not None and _mode_allows_work(_w_bd, _s_bd, allow_pending=True):
                    from ..services.backdrop_gallery import backdrop_extra_bytes
                    _bd = backdrop_extra_bytes(_s_bd, _w_bd, index)
                    if _bd:
                        if _tw:
                            _bd = _resize_image_bytes(_bd, _tw)
                        return Response(content=_bd, media_type="image/jpeg",
                                        headers=_image_cache_headers())
        raise HTTPException(status_code=404, detail="image not found")
    # v3.5.26 Logo/Banner：有源（meta.logo_path/banner_path
    # URL 或 TMDB 路径）拉取落盘缓存，无源 404 不拿海报冒充
    if image_type.lower() in ("logo", "banner"):
        _wid_lb = _parse_uuid_hex(raw_id)
        _kind_lb = image_type.capitalize()
        with Session() as _s_lb:
            _w_lb = _s_lb.get(Work, _wid_lb) if _wid_lb else None
            if _w_lb is None or not _mode_allows_work(_w_lb, _s_lb, allow_pending=True):
                raise HTTPException(status_code=404, detail="image not found")
            _src_lb = _extra_image_source(_w_lb, _kind_lb)
            if not _src_lb:
                raise HTTPException(status_code=404, detail="image not found")
            _fp_lb = (config.POSTER_DIR / "extra_images"
                      / f"{_w_lb.work_id.hex}_{_kind_lb.lower()}_"
                        f"{hashlib.md5(_src_lb.encode()).hexdigest()[:8]}.jpg")
            try:
                if _fp_lb.is_file() and _fp_lb.stat().st_size > 500:
                    return _thumb_file_response(_fp_lb, _tw)
                _url_lb = _src_lb if _src_lb.startswith("http") else \
                    f"https://image.tmdb.org/t/p/original{_src_lb}"
                with httpx.Client(timeout=8.0, trust_env=False,
                                  follow_redirects=True) as _cli_lb:
                    _r_lb = _cli_lb.get(_url_lb)
                if _r_lb.status_code == 200 and len(_r_lb.content) > 500:
                    _fp_lb.parent.mkdir(parents=True, exist_ok=True)
                    _fp_lb.write_bytes(_r_lb.content)
                    return _thumb_file_response(_fp_lb, _tw)
            except HTTPException:
                raise
            except Exception:
                pass
            raise HTTPException(status_code=404, detail="image not found")
    if normalize_cover_level(level) or cover_level_from_tag(tag) \
            or not _is_promotable_cover_id(raw_id):
        _lv = _position_level(None, raw_id, level=level, tag=tag)
    else:
        with Session() as _s_lv:
            _lv = _position_level(_s_lv, raw_id, level=level, tag=tag)
    if image_type.lower() == "primary" and _outside_lookup(raw_id):
        with Session() as _s_out:
            _ob = _outside_poster_bytes(_s_out, raw_id, _authed)
        if _ob:
            if _tw:
                _ob = _resize_image_bytes(_ob, _tw)
            return Response(content=_ob, media_type="image/jpeg",
                            headers=_image_cache_headers())
        _oent = _outside_lookup(raw_id) or {}
        return Response(
            content=_monogram_bytes(str(_oent.get("title") or "未入库")),
            media_type="image/jpeg", headers=_image_cache_headers())
    _custom = load_custom_cover(_cover_mode(), raw_id, image_type, level=_lv) if _authed else None
    if _custom:
        _data, _ctype, _tag = _custom
        if _tw and _ctype.startswith("image/"):
            _data = _resize_image_bytes(_data, _tw)
            _ctype = "image/jpeg"
        return Response(
            content=_data,
            media_type=_ctype,
            headers=_image_cache_headers({"ETag": _tag}),
        )
    # v3.5.7 封面缓存命中（鉴权/空间校验已在上方完成，键含空间不串图）
    _cover_key = f"{_req_space}|{raw_id}|{image_type}|{_lv}|{_tw}|{int(_authed)}"
    _is_cover_id = raw_id in (SUB_ROOT_ID, TV_ENT_ROOT_ID, COL_ROOT_ID, FAV_ROOT_ID, HISTORY_ID, REWATCH_ID, TRACK_ROOT_ID, MINE_ROOT_ID, RATING_ID, PENDING_ID, SUB_TODAY_ID, CAL_ROOT_ID, WATCHLIST_ID, WATCHING_ID) or raw_id.startswith(
        (DYN_PREFIX, SUB_GROUP_PREFIX, MID_REGION_PREFIX, MID_TIER_PREFIX, USER_SMART_PREFIX,
         TV_ENT_PREFIX, FINE_VIEW_PREFIX, CN_MOVIE_SUB_PREFIX, FOR_MOVIE_SUB_PREFIX,
         TOP_GROUP_PREFIX, TOP_REGION_PREFIX, AV_GRP_PREFIX, AV_CAT_PREFIX, COL_PREFIX,
         SMART_COL_PREFIX, CAL_DAY_PREFIX)
    ) or _cat_from_id(raw_id)
    if _is_cover_id:
        _hit = _cover_cache_hit(_cover_key)
        if _hit is not None:
            return _hit
    # Web 端 raw=1 静态海报/背景图三空间物理分目录零 DB 极速直出（严守空间边界，杜绝跨空间串图）
    # V3.5.63：带 aspect / ratio 画幅适配参数时不得短路直出原图，必须下沉走 C26 后端高斯模糊无损合成
    if raw and not aspect and not ratio and not raw_id.startswith(
        (COL_PREFIX, SMART_COL_PREFIX, EP_PREFIX, DYN_PREFIX, SUB_GROUP_PREFIX, MID_REGION_PREFIX,
         TV_ENT_PREFIX, CAL_DAY_PREFIX, USER_SMART_PREFIX, MID_TIER_PREFIX,
         FINE_VIEW_PREFIX, CN_MOVIE_SUB_PREFIX, FOR_MOVIE_SUB_PREFIX,
         TOP_GROUP_PREFIX, TOP_REGION_PREFIX)
    ) and raw_id not in (SUB_ROOT_ID, TV_ENT_ROOT_ID, COL_ROOT_ID, SUB_TODAY_ID, CAL_ROOT_ID, WATCHLIST_ID, WATCHING_ID, FAV_ROOT_ID, HISTORY_ID, REWATCH_ID, TRACK_ROOT_ID, MINE_ROOT_ID, RATING_ID):
        wid_fast = _parse_uuid_hex(raw_id)
        if wid_fast:
            kind = "backdrop" if image_type.lower() == "backdrop" else "primary"
            if _req_space == "av":
                # AV 空间只允许读 POSTER_DIR/av/，且必须已授权
                if not _authed:
                    raise HTTPException(status_code=404, detail="image not found")
                for stem in (str(wid_fast), wid_fast.hex):
                    fp = config.POSTER_DIR / "av" / f"{stem}_{kind}.jpg"
                    if fp.is_file() and fp.stat().st_size > 0:
                        return _thumb_file_response(fp, _tw)
            else:
                # 常规/午夜空间绝不读 POSTER_DIR/av/；优先读本空间目录，再兼容旧版扁平目录
                space_dirs = (["midnight"] if _req_space == "midnight" else ["regular", "midnight"])
                for sp_dir in space_dirs:
                    for stem in (str(wid_fast), wid_fast.hex):
                        fp = config.POSTER_DIR / sp_dir / f"{stem}_{kind}.jpg"
                        if fp.is_file() and fp.stat().st_size > 0:
                            return _thumb_file_response(fp, _tw)
                for stem in (str(wid_fast), wid_fast.hex):
                    fp_old = config.POSTER_DIR / f"{stem}_{kind}.jpg"
                    if fp_old.is_file() and fp_old.stat().st_size > 0:
                        return _thumb_file_response(fp_old, _tw)
    with Session() as s:
        w = None
        if raw_id in (SUB_ROOT_ID, TV_ENT_ROOT_ID, COL_ROOT_ID, FAV_ROOT_ID, HISTORY_ID, REWATCH_ID, TRACK_ROOT_ID, MINE_ROOT_ID, RATING_ID, PENDING_ID) or raw_id.startswith(
            (DYN_PREFIX, SUB_GROUP_PREFIX, MID_REGION_PREFIX, MID_TIER_PREFIX, USER_SMART_PREFIX,
             TV_ENT_PREFIX, FINE_VIEW_PREFIX, CN_MOVIE_SUB_PREFIX, FOR_MOVIE_SUB_PREFIX,
             TOP_GROUP_PREFIX, TOP_REGION_PREFIX, AV_GRP_PREFIX, AV_CAT_PREFIX)
        ) or _cat_from_id(raw_id):
            _dead = _active_tombstone_work_ids(s)
            _label, _count, _sample_ids = "片单", 0, []
            if raw_id == PENDING_ID:
                _label = "待审核"
                _ids = _parent_work_ids(s, _dead, PENDING_ID) or []
                _count = len(_ids)
                _sample_ids = _ids[:8]
            elif raw_id in (HISTORY_ID, REWATCH_ID, RATING_ID):
                _label = {"cat_history": "观看历史", "cat_rewatch": "百看不厌", "cat_ratings": "评分中心"}[raw_id]
                _ids = (_history_work_ids(s, _dead) if raw_id == HISTORY_ID
                        else _rated_work_ids(s, _dead) if raw_id == RATING_ID
                        else [w.work_id for w in _dyn_works(s, _dead, "rewatch")])
                _count = len(_ids)
                _sample_ids = _ids[:8]
            elif raw_id in (SUB_ROOT_ID, TV_ENT_ROOT_ID, COL_ROOT_ID, FAV_ROOT_ID, TRACK_ROOT_ID, MINE_ROOT_ID):
                _label = {"subs_root": "订阅中心", "tv_ent_root": "电视剧与娱乐",
                          "col_root": "我的片单", "fav_root": "我的收藏",
                          "track_root": "追看", "mine_root": "我的"}[raw_id]
                if raw_id == SUB_ROOT_ID and _effective_midnight_mode(s) == "av_only":
                    _ids = _av_sub_work_ids(s, _dead)
                    _count = len(_ids)
                    _sample_ids = _ids[:8]
                else:
                    _boxsets = _root_boxsets(s, get_server_id(s), _dead, raw_id) or []
                    _count = len(_boxsets)
                    _ids = []
                    for bs in _boxsets:
                        _ids.extend(_parent_work_ids(s, _dead, bs["Id"]) or [])
                    if raw_id == FAV_ROOT_ID:
                        _ids = [w.work_id for w in _dyn_works(s, _dead, "favorites")]
                    # 封面部数显示作品数（追看/我的/我的片单等根库不显示子片单个数）
                    if _ids:
                        _count = len(set(_ids))
                    _sample_ids = _ids[:8]
            elif raw_id.startswith(FINE_VIEW_PREFIX):
                _label = _fine_view_from_id(raw_id) or "影视库"
                _ids = _parent_work_ids(s, _dead, raw_id) or []
                _count = len(_ids)
                _sample_ids = _ids[:8]
            elif _top_group_from_id(raw_id):
                _label = _top_group_from_id(raw_id)
                _ids = _parent_work_ids(s, _dead, raw_id) or []
                _count = len(_ids)
                _sample_ids = _ids[:8]
            elif _av_grp(raw_id) or _av_cat_name(raw_id):
                from ..infra.av_store import query_av_by_category
                _label = _av_grp(raw_id)[0] if _av_grp(raw_id) else _av_cat_name(raw_id)
                _ids = [w.work_id for w, _m in query_av_by_category(s, _label)
                        if w.work_id not in _dead
                        and getattr(w, "review_status", "") != "pending"]
                _count = len(_ids)
                _sample_ids = _ids[:8]
            elif _cat_from_id(raw_id):
                # 标准分类库（如午夜剧场 cat_xx）此前取图 404，现走同一封面引擎
                _label = _cat_from_id(raw_id) or "影视库"
                _ids = [w.work_id for w in _top_group_works(s, _dead, _label)]
                if not _ids:
                    _ids = [w.work_id for w in _alive_works(s, _dead)
                            if (w.primary_category or "") == _label]
                _count = len(_ids)
                _sample_ids = _ids[:8]
            else:
                for bs in _root_boxsets(s, get_server_id(s), _dead, _root_for_sublist(raw_id), include_hidden=True) or []:
                    if bs["Id"] == raw_id:
                        _label, _count = bs["Name"], int(bs.get("ChildCount") or 0)
                        break
                else:
                    dyn_bs = _dyn_boxset(s, get_server_id(s), _dead, raw_id)
                    if dyn_bs:
                        _label, _count = dyn_bs["Name"], int(dyn_bs.get("ChildCount") or 0)
                _sample_ids = (_parent_work_ids(s, _dead, raw_id) or [])[:8]
            sample_works = [w_obj for wid in _sample_ids
                            if (w_obj := s.get(Work, wid)) is not None]
            variant = "wide" if _lv == "primary" else "poster"
            content, content_type = get_or_render_collection_cover(
                s, title=_label, count=_count, sample_works=sample_works,
                subtitle="自动整理 · 媒体库映射", smart_key=raw_id, variant=variant, level=_lv)
            return _cover_store(_cover_key, content, content_type, _tw)
        if raw_id in (SUB_TODAY_ID, CAL_ROOT_ID) or raw_id.startswith(CAL_DAY_PREFIX):
            if raw_id == CAL_ROOT_ID:
                cal = _calendar_data()
                ids = []
                for lst in cal.get("days") or []:
                    for r in lst:
                        wid = _parse_uuid_hex(str(r.get("work_id") or ""))
                        if wid:
                            ids.append(wid)
                ids = _filter_sub_ids_by_mode(s, ids)
                label = "播出日历"
            else:
                ids = _calendar_work_ids(raw_id, s)
                label = "今日更新" if raw_id == SUB_TODAY_ID else next(
                    (bs["Name"] for bs in _calendar_boxsets(get_server_id(s)) if bs["Id"] == raw_id), "播出日历")
            sample_works = [w_obj for wid in ids[:8] if (w_obj := s.get(Work, wid)) is not None]
            variant = "wide" if _lv == "primary" else "poster"
            content, content_type = get_or_render_collection_cover(
                s, title=label, count=len(set(ids)), sample_works=sample_works,
                subtitle="订阅中心自动整理", smart_key=raw_id, variant=variant, level=_lv)
            return _cover_store(_cover_key, content, content_type, _tw)
        if raw_id in (WATCHLIST_ID, WATCHING_ID):
            _ids = bucket_ids(_watch_queue(s), "queued" if raw_id == WATCHLIST_ID else "watching")
            label = "待观看" if raw_id == WATCHLIST_ID else "观看中"
            sample_works = [w_obj for wid in _ids[:8] if (w_obj := s.get(Work, wid)) is not None]
            variant = "wide" if _lv == "primary" else "poster"
            content, content_type = get_or_render_collection_cover(
                s, title=label, count=len(_ids), sample_works=sample_works,
                subtitle="订阅/收藏追踪 · 集级证据分区" if raw_id == WATCHLIST_ID else "已开看未看完 · 含等待更新",
                smart_key=raw_id, variant=variant, level=_lv)
            return _cover_store(_cover_key, content, content_type, _tw)
        if raw_id.startswith(COL_PREFIX):
            cid = _parse_uuid_hex(raw_id[len(COL_PREFIX) :])
            col = s.get(Collection, cid) if cid else None
            if not col:
                raise HTTPException(status_code=404, detail="collection not found")
            cnt = s.scalar(select(func.count(CollectionItem.id)).where(CollectionItem.collection_id == cid)) or 0
            sample_wids = s.scalars(
                select(CollectionItem.work_id)
                .where(CollectionItem.collection_id == cid)
                .order_by(asc(CollectionItem.sort_order), asc(CollectionItem.created_at))
                .limit(8)
            ).all()
            sample_works = [w_obj for wid in sample_wids if (w_obj := s.get(Work, wid)) is not None]
            variant = "wide" if _lv == "primary" else "poster"
            content, content_type = get_or_render_collection_cover(
                s,
                title=col.name,
                count=int(cnt),
                sample_works=sample_works,
                subtitle=col.description or "",
                smart_key=raw_id,
                variant=variant,
                level=_lv,
            )
            return _cover_store(_cover_key, content, content_type, _tw)
        elif raw_id.startswith(SMART_COL_PREFIX):
            skey = raw_id[len(SMART_COL_PREFIX) :]
            cands = s.scalars(
                select(Work)
                .where(Work.merged_into_work_id.is_(None), *_rewatch_cond(s))
                .order_by(desc(Work.personal_rating).nullslast(), desc(Work.rewatch_count), desc(Work.rating).nullslast())
            ).all()
            matched = [
                c for c in cands
                if (skey == "ten" and c.personal_rating == 10) or (skey != "ten" and skey in (c.personal_tags or []))
            ]
            label = "10分殿堂" if skey == "ten" else skey
            variant = "wide" if _lv == "primary" else "poster"
            content, content_type = get_or_render_collection_cover(
                s,
                title=label,
                count=len(matched),
                sample_works=matched[:8],
                smart_key=skey,
                variant=variant,
                level=_lv,
            )
            return _cover_store(_cover_key, content, content_type, _tw)
        _av_ser_ep_count = 0
        if raw_id.startswith(AV_SER_PREFIX):
            _vi_img, _ = _av_vser_resolve_entry(s, raw_id)
            if _vi_img and _vi_img.get("work_ids"):
                w = s.get(Work, _vi_img["work_ids"][0])
                _av_ser_ep_count = len(_vi_img["work_ids"])
            else:
                w = None
        elif raw_id.startswith(AV_SSEA_PREFIX):
            _vi_img, _ = _av_vser_resolve_entry(s, raw_id)
            w = s.get(Work, _vi_img["work_ids"][0]) if (_vi_img and _vi_img.get("work_ids")) else None
        elif raw_id.startswith(AV_EP_PREFIX):
            _wid_ae_img = _parse_uuid_hex(raw_id[len(AV_EP_PREFIX):])
            w = s.get(Work, _wid_ae_img) if _wid_ae_img else None
        elif raw_id.startswith(EP_PREFIX):
            eid = _parse_uuid_hex(raw_id[len(EP_PREFIX) :])
            ep = s.get(Episode, eid) if eid else None
            if ep:
                w = s.get(Work, ep.work_id)
                # v3.5.25 集剧照：Primary/Thumb 优先 still_path 剧照
                if w is not None and image_type.lower() in ("primary", "thumb") \
                        and _mode_allows_work(w, s, allow_pending=True):
                    _still = _episode_still_bytes(ep)
                    if _still:
                        if _tw:
                            _still = _resize_image_bytes(_still, _tw)
                        return Response(content=_still, media_type="image/jpeg",
                                        headers=_image_cache_headers())
            elif eid:
                w, _ep_synth = _synthetic_episode(s, eid)
        else:
            wid = _parse_uuid_hex(raw_id)
            w = s.get(Work, wid) if wid else None
        if w is not None:
            # P0-8 / C1：无论是否走无前缀 /emby/Items/{id}/Images/，必须按当前用户授权与空间前缀复核作品空间
            from ..core.security import enforce_work_space_access
            from ..services.classifier import is_av_visible
            if _req_space == "" and is_av_visible(w):
                raise HTTPException(status_code=404, detail="image not found")
            if not _av_tag_verified:
                try:
                    enforce_work_space_access(w, session=s, request=request)
                except HTTPException:
                    raise HTTPException(status_code=404, detail="image not found")
        if not w:
            avatar = _person_avatar_bytes(s, raw_id)
            if avatar:
                return Response(content=avatar, media_type="image/jpeg",
                                headers=_image_cache_headers())
            named = _named_entity_dto(s, raw_id, get_server_id(s))
            if named:
                # v3.5.25 Genre/Studio/Tag/Year 有图：成员样本渲染
                # 封面（计数按空间），无样本回退首字图
                try:
                    _rows_n, _tot_n = _query_works(
                        s, parent_id=raw_id, limit=8,
                        sort_by="CommunityRating", sort_order="Descending")
                    if _rows_n:
                        _content_n, _ctype_n = get_or_render_collection_cover(
                            s, title=named["Name"],
                            count=int(named.get("ChildCount") or _tot_n),
                            sample_works=list(_rows_n),
                            subtitle="自动整理 · 媒体库映射",
                            smart_key=raw_id, variant="poster",
                            level="secondary")
                        if _tw and _ctype_n.startswith("image/"):
                            _content_n = _resize_image_bytes(_content_n, _tw)
                            _ctype_n = "image/jpeg"
                        return Response(content=_content_n, media_type=_ctype_n,
                                        headers=_image_cache_headers())
                except Exception:
                    pass
                return Response(content=_monogram_bytes(named["Name"]),
                                media_type="image/jpeg",
                                headers=_image_cache_headers())
            if _authed:
                # v2.5.50 已登录取图无图兜底默认封面，不再 404 破图
                return Response(content=_monogram_bytes("暂无封面", wide=_lv == "primary"),
                                media_type="image/jpeg",
                                headers=_image_cache_headers())
            raise HTTPException(status_code=404, detail="image not found")
        # C26 AV 容器画幅无损适配：带 aspect/ratio 参数或带 avl169/avl32/avp23 标签时
        # 返回与容器严格一致的横/竖版适配图（异形图走高斯模糊居中合成，不切脸）
        # v3.5.74 方案 A：虚拟剧集分集 avep_ 的 Primary/Thumb 默认按 avl169 适配（即使客户端省略 tag 也不截脸）
        _is_av_w = (getattr(w, "classification_state", "") == "av" or getattr(w, "primary_category", "") == "AV")
        _adapted_code = None
        _img_low = image_type.lower()
        if _is_av_w and (_img_low == "primary" or (_img_low == "thumb" and raw_id.startswith(AV_EP_PREFIX))):
            from ..services.poster_cache import get_or_fetch_adapted_av_poster, parse_aspect_from_params
            _adapted_code = parse_aspect_from_params(aspect=aspect, ratio=ratio, tag=tag)
            if not _adapted_code and raw_id.startswith(AV_EP_PREFIX):
                _adapted_code = "avl169"
            if _adapted_code:
                res = get_or_fetch_adapted_av_poster(s, w, aspect_code=_adapted_code)
            else:
                res = get_or_fetch_poster(s, w, img_type=image_type)
        else:
            res = get_or_fetch_poster(s, w, img_type=image_type)
        if not res:
            # 无海报作品生成标题兜底图，不再 404 弹响应错误
            _mono = _monogram_bytes(w.canonical_title or "未命名",
                                    wide=(image_type.lower() == "backdrop" or _adapted_code in ("avl169", "avl32")))
            return Response(
                content=_mono,
                media_type="image/jpeg",
                headers=_image_cache_headers())
    content, content_type = res
    if _av_ser_ep_count >= 2 and image_type.lower() in ("primary", "thumb") and content_type.startswith("image/"):
        content = _render_av_series_badge(content, _av_ser_ep_count)
        content_type = "image/jpeg"
    if _tw and content_type.startswith("image/"):
        content = _resize_image_bytes(content, _tw)
        content_type = "image/jpeg"
    return Response(
        content=content,
        media_type=content_type,
        headers=_image_cache_headers(),
    )


@router.get("/Items/{item_id}/Images/{image_type}")
@router.get("/emby/Items/{item_id}/Images/{image_type}")
@router.get("/Items/{item_id}/Images/{image_type}/{index}")
@router.get("/emby/Items/{item_id}/Images/{image_type}/{index}")
def get_item_image(request: Request, item_id: str, image_type: str,
                   index: int = 0, raw: int = Query(default=0),
                   level: str = Query(default=""), tag: str = Query(default=""),
                   w: int = Query(default=0),
                   MaxWidth: int = Query(default=0),
                   MaxHeight: int = Query(default=0),
                   Width: int = Query(default=0),
                   aspect: str = Query(default=""),
                   ratio: str = Query(default="")):
    """取图入口（v3.5.26）：MaxWidth/Width 缩放 + ETag/304 + C26 AV 画幅适配。"""
    resp = _get_item_image_impl(
        request, item_id, image_type, index=index, raw=raw, level=level,
        tag=tag, w=w, max_width=MaxWidth or Width, aspect=aspect, ratio=ratio)
    # ETag：FileResponse 用文件指纹，Response 用内容哈希
    etag = ""
    try:
        _fp = getattr(resp, "path", None)
        if _fp:
            import os as _os
            _st = _os.stat(_fp)
            etag = hashlib.md5(
                f"{_fp}:{_st.st_size}:{_st.st_mtime_ns}".encode()
            ).hexdigest()[:20]
        elif getattr(resp, "body", None):
            etag = hashlib.md5(resp.body).hexdigest()[:20]
    except Exception:
        etag = ""
    if etag:
        quoted = f'"{etag}"'
        inm = str(request.headers.get("if-none-match") or "")
        if quoted in inm or etag in inm:
            return Response(status_code=304, headers={
                **_image_cache_headers(), "ETag": quoted})
        try:
            resp.headers["ETag"] = quoted
        except Exception:
            pass
    return resp


def _cover_target_known(session, item_id: str) -> bool:
    if item_id in {v["Id"] for v in user_views(EMBY_USER_ID)["Items"]}:
        return True
    if _cat_from_id(item_id) or item_id.startswith(
            (DYN_PREFIX, SUB_GROUP_PREFIX, MID_REGION_PREFIX, MID_TIER_PREFIX,
             USER_SMART_PREFIX, TV_ENT_PREFIX, FINE_VIEW_PREFIX, CN_MOVIE_SUB_PREFIX,
             FOR_MOVIE_SUB_PREFIX, TOP_GROUP_PREFIX, TOP_REGION_PREFIX,
             CAL_DAY_PREFIX, SMART_COL_PREFIX, AV_GRP_PREFIX, AV_CAT_PREFIX)):
        return True
    if item_id in (SUB_ROOT_ID, TV_ENT_ROOT_ID, COL_ROOT_ID, FAV_ROOT_ID, HISTORY_ID,
                   REWATCH_ID, TRACK_ROOT_ID, MINE_ROOT_ID, RATING_ID,
                   SUB_TODAY_ID, CAL_ROOT_ID, WATCHLIST_ID, WATCHING_ID):
        return True
    if item_id.startswith(COL_PREFIX):
        cid = _parse_uuid_hex(item_id[len(COL_PREFIX):])
        return bool(cid and session.get(Collection, cid))
    wid = _parse_uuid_hex(item_id)
    return bool(wid and session.get(Work, wid))


@router.post("/Items/{item_id}/Images/{image_type}", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Items/{item_id}/Images/{image_type}", dependencies=[Depends(require_emby_auth)])
async def upload_item_image(
    item_id: str,
    image_type: str,
    request: Request,
    level: str = Query(default=""),
    cover_scope: str = Query(default=""),
):
    """外部工具（如动态封面工坊）上传媒体库封面：Emby 标准 base64 正文。

    经三地址上传只作用对应模式（隔离），经旧地址上传三模式共用；
    模式专属封面优先。删除封面即恢复自生成封面。
    level 指定当前位置层级（一级横版/二级竖版分别存、互不影响）；
    未指定时按当前升主状态落位。
    """
    if image_type.lower() not in ("primary", "backdrop", "thumb", "logo", "banner", "art"):
        raise HTTPException(status_code=400, detail="unsupported image type")
    raw = await request.body()
    if len(raw) > 28 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="image too large")
    def _upload_sync():
        body = raw.strip()
        if body[:3] == b"\xff\xd8\xff" or body[:8] == b"\x89PNG\r\n\x1a\n" \
                or body[:6] in (b"GIF87a", b"GIF89a") or body[:4] == b"RIFF":
            data = body
        else:
            try:
                data = base64.b64decode(body, validate=False)
            except (binascii.Error, ValueError):
                raise HTTPException(status_code=400, detail="invalid base64 image")
        with Session() as s:
            if _strict_mode():
                _assert_mode_allows_item(s, item_id)
            if not _cover_target_known(s, item_id):
                raise HTTPException(status_code=404, detail="item not found")
            _lv = _position_level(s, item_id, level=level)
        raw_scope = "shared" if str(cover_scope or "").strip().lower() == "shared" else (get_emby_mode_override() or "shared")
        scope = _users.cover_scope(raw_scope)
        try:
            tag = save_custom_cover(scope, item_id, image_type, data, level=_lv)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return tag
    tag = await run_in_threadpool(_upload_sync)
    return Response(status_code=204, headers={"ETag": tag})


@router.delete("/Items/{item_id}/Images/{image_type}", dependencies=[Depends(require_emby_auth)])
@router.delete("/emby/Items/{item_id}/Images/{image_type}", dependencies=[Depends(require_emby_auth)])
@router.post("/Items/{item_id}/Images/{image_type}/Delete", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Items/{item_id}/Images/{image_type}/Delete", dependencies=[Depends(require_emby_auth)])
def delete_item_image(item_id: str, image_type: str, level: str = Query(default=""), cover_scope: str = Query(default="")):
    # 只删当前位置层级的上传图恢复自生成，另一级保留
    with Session() as s:
        _lv = _position_level(s, item_id, level=level)
    raw_scope = "shared" if str(cover_scope or "").strip().lower() == "shared" else (get_emby_mode_override() or "shared")
    scope = _users.cover_scope(raw_scope)
    delete_custom_cover(scope, item_id, image_type, level=_lv)
    return Response(status_code=204)


# ---------------- 7. 收藏 / 已观看 / 播放进度实时回调 ----------------

def _resolve_work_id_from_item(session, item_id: str) -> Optional[uuid.UUID]:
    """将 Movie / Series / Season(s_) / Episode(ep_) / 虚拟AV剧集(avser_/avssea_/avep_) 统一解析为所属 Work UUID。"""
    if item_id.startswith((AV_SER_PREFIX, AV_SSEA_PREFIX)):
        _vi, _ = _av_vser_resolve_entry(session, item_id)
        return _vi["work_ids"][0] if (_vi and _vi.get("work_ids")) else None
    if item_id.startswith(AV_EP_PREFIX):
        wid = _parse_uuid_hex(item_id[len(AV_EP_PREFIX):])
        return wid if (wid and session.get(Work, wid)) else None
    if item_id.startswith(EP_PREFIX):
        eid = _parse_uuid_hex(item_id[len(EP_PREFIX) :])
        ep = session.get(Episode, eid) if eid else None
        return ep.work_id if ep else None
    if item_id.startswith(SEASON_PREFIX):
        parts = item_id[len(SEASON_PREFIX) :].rsplit("_", 1)
        return _parse_uuid_hex(parts[0]) if len(parts) == 2 else None
    wid = _parse_uuid_hex(item_id)
    if wid and session.get(Work, wid):
        return wid
    if wid:
        ep = session.get(Episode, wid)
        if ep:
            return ep.work_id
    return None


def _sync_series_played_from_episodes(session, work: Work, now) -> None:
    """若剧集所有正片集均已观看，自动将整剧标记为已看（触发从待观看归入对应媒体库）。"""
    if not _player_is_series(work):
        return
    total_eps = session.scalar(
        select(func.count(Episode.episode_id)).where(Episode.work_id == work.work_id, Episode.season_number > 0)
    ) or 0
    if total_eps <= 0:
        return
    unplayed = session.scalar(
        select(func.count(Episode.episode_id)).where(
            Episode.work_id == work.work_id, Episode.season_number > 0, Episode.is_played.is_(False)
        )
    ) or 0
    if unplayed == 0:
        work.is_played = True
        work.last_played_at = now
        clear_want_favorite_on_finished(session, work)
        session.merge(WatchState(work_id=work.work_id, status="watched", progress_seconds=0))


def _set_favorite(item_id: str, fav: bool) -> Dict[str, Any]:
    with Session() as s:
        _assert_mode_allows_item(s, item_id)
        wid = _resolve_work_id_from_item(s, item_id)
        if not wid and _outside_lookup(item_id):
            # v3.5.31 合成条目点收藏：登记意向入账（播放器收藏=想看），
            # 此后走账本正常口径；取消收藏无账本时幂等返回。
            _oent = _outside_lookup(item_id) or {}
            _ospace, _oamode = _outside_space(s)
            if str(_oent.get("_space") or "") != _ospace:
                raise HTTPException(status_code=404, detail="item not found")
            if not fav:
                return {"PlaybackPositionTicks": 0, "PlayCount": 0,
                        "IsFavorite": False, "Played": False, "Key": item_id}
            if _ospace == "av":
                from ..models.schema import AvWorkMeta as _AvMeta
                _code = str(_oent.get("number") or "").strip().upper()
                _exist = s.scalars(
                    select(Work).join(_AvMeta, _AvMeta.work_id == Work.work_id)
                    .where(_AvMeta.canonical_code == _code,
                           Work.merged_into_work_id.is_(None))).first()
                if _exist is not None:
                    wid = _exist.work_id
                else:
                    _nw = Work(
                        work_id=uuid.uuid4(), media_type="movie",
                        canonical_title=str(_oent.get("title") or _code),
                        year=_oent.get("year"), overview=str(_oent.get("overview") or ""),
                        rating=_oent.get("rating"),
                        primary_category="AV", classification_state="av",
                        review_status="confirmed", asset_status="intent",
                        genres=[], meta_json={"av_people": [{
                            "name": str(_oent.get("_person_name") or ""),
                            "role": "女优", "type": "Actor"}]})
                    s.add(_nw)
                    s.flush()
                    s.add(_AvMeta(
                        work_id=_nw.work_id, canonical_code=_code,
                        primary_av_category=str(_oent.get("primary_av_category") or "有码"),
                        studio=str(_oent.get("studio") or ""),
                        release_date=str(_oent.get("release_date") or ""),
                        actresses=[str(_oent.get("_person_name") or "")],
                        has_zh_sub=bool(_oent.get("has_zh_sub"))))
                    wid = _nw.work_id
            else:
                from ..services.sync_engine import _find_or_create_work
                _dead_o = set(s.scalars(select(Tombstone.work_id).where(
                    Tombstone.active.is_(True), Tombstone.scope == "work",
                    Tombstone.work_id.is_not(None))).all())
                # v3.5.35 午夜空间点收藏归午夜（与 Web 人物想看同口径），
                # 不靠 TMDB adult 标记，防三级片无信号混进常规收藏。
                _o_midnight = bool(_oent.get("adult")) or _ospace == "midnight"
                _nw2, _is_new_o = _find_or_create_work(
                    s, media_type=("movie" if _oent.get("media_type") == "movie" else "tv"),
                    title=str(_oent.get("title") or ""), year=_oent.get("year"),
                    genres=["情色"] if _o_midnight else [],
                    meta_json={"midnight_intake": True} if _o_midnight else None,
                    tmdb_id=str(_oent.get("tmdb_id") or ""),
                    intake_kind="person_want",
                    intake_label=f"播放器人物全集收藏想看:{_oent.get('_person_name')}",
                    asset_status="intent", dead_work_ids=_dead_o)
                if _nw2 is None:
                    raise HTTPException(status_code=409,
                                        detail="该作品已手动删除（墓碑），不自动加回")
                if _oent.get("poster_path") and not _nw2.poster_path:
                    _nw2.poster_path = (
                        f"https://image.tmdb.org/t/p/w500{_oent['poster_path']}")
                _meta_o = dict(_nw2.meta_json or {})
                _ppl_o = list(_meta_o.get("people") or [])
                if not any(isinstance(x, dict) and str(
                        x.get("Name") or "").strip().lower()
                        == str(_oent.get("_person_name") or "").lower()
                        for x in _ppl_o):
                    _ppl_o.append({"Name": str(_oent.get("_person_name") or ""),
                                   "Role": "演员", "Type": "Actor"})
                    _meta_o["people"] = _ppl_o
                    _nw2.meta_json = _meta_o
                wid = _nw2.work_id
            _ow = s.get(Work, wid)
            # C7 契约：VL 映射虚拟服（含库外人物全集）点红心 = 真收藏 loved
            apply_work_favorite(s, _ow, True, note="VL 虚拟服人物全集收藏",
                                loved=True)
            s.commit()
            if _ospace == "av":
                try:
                    from ..services.avdb_sync import (
                        maybe_auto_subscribe_on_favorite)
                    maybe_auto_subscribe_on_favorite(s, _ow)
                except Exception:
                    pass
            invalidate_light_caches(wid, {})
            _OUTSIDE_PERSON_CACHE.clear()
            return {"PlaybackPositionTicks": 0, "PlayCount": 0,
                    "IsFavorite": True, "Played": False, "Key": item_id}
        if not wid:
            # 兼容 Vidora 对演职员（Person）点击收藏/取消收藏
            fav_persons = get_favorite_persons(s)
            pid_low = item_id.strip().lower()
            _scope = _person_fav_scope_for_mode(_effective_midnight_mode(s))
            if not fav:
                next_p = [p for p in fav_persons if not (
                    str(p.get("person_id") or "").lower() == pid_low
                    and person_fav_scope(p) == _scope)]
                if len(next_p) != len(fav_persons):
                    save_favorite_persons(s, next_p)
                    invalidate_light_caches()
                    return {"PlaybackPositionTicks": 0, "PlayCount": 0, "IsFavorite": False, "Played": False, "Key": item_id}
            else:
                if any(str(p.get("person_id") or "").lower() == pid_low
                       and person_fav_scope(p) == _scope for p in fav_persons):
                    return {"PlaybackPositionTicks": 0, "PlayCount": 0, "IsFavorite": True, "Played": False, "Key": item_id}
                # 人物索引统一口径（v3.5.17，含 av_people/actresses）；
                # 且须在本空间有作品才写入，防跨空间收藏污染。
                _ent = _person_index(s).get(pid_low)
                if _ent and _ent.get("work_ids"):
                    _rows = s.scalars(select(Work).where(
                        Work.work_id.in_(list(_ent["work_ids"])))).all()
                    if any(_mode_allows_work(_w, s) for _w in _rows):
                        fav_persons.insert(0, {
                            "person_id": _det_id("person", _ent["name"]),
                            "name": _ent["name"],
                            "role": "导演" if _ent.get("type") == "Director" else "演员",
                            "note": "",
                            "created_at": utcnow().isoformat(),
                            "scope": _scope,
                        })
                        save_favorite_persons(s, fav_persons)
                        invalidate_light_caches()
                        return {"PlaybackPositionTicks": 0, "PlayCount": 0, "IsFavorite": True, "Played": False, "Key": item_id}
            raise HTTPException(status_code=404, detail="item not found")
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        # C7 契约：VL 映射的三个虚拟服主动收藏 = 真收藏 loved（不随看完自动消退）
        intent = apply_work_favorite(s, w, fav, note="VL 虚拟服收藏", loved=True)
        if not _users.is_admin():
            s.commit()
            _wq_ok = refresh_watch_queue_entry(s, wid)
            invalidate_light_caches(wid, {}, watch_queue=not _wq_ok)
            st = _users.get_work_state(s, wid)
            return {"PlaybackPositionTicks": int(st.playback_position_ticks or 0),
                    "PlayCount": 1 if st.is_played else 0, "IsFavorite": fav,
                    "Played": bool(st.is_played),
                    "PlayedPercentage": 100.0 if st.is_played else 0.0, "Key": item_id}
        if fav:
            existing_intake = s.scalar(
                select(IntakeRecord).where(
                    IntakeRecord.work_id == wid, IntakeRecord.intake_kind == "vidora_favorite"
                )
            )
            if existing_intake:
                existing_intake.last_seen_at = utcnow()
            else:
                s.add(
                    IntakeRecord(
                        work_id=wid,
                        intake_kind="vidora_favorite",
                        intake_key=wid.hex,
                        label="Vidora 收藏",
                    )
                )
            tags = list(w.intake_tags or [])
            if "Vidora 收藏" not in tags:
                tags.append("Vidora 收藏")
                w.intake_tags = tags
        else:
            f_row = s.get(Favorite, wid)
            if f_row:
                s.delete(f_row)
        s.commit()
        _wq_ok = refresh_watch_queue_entry(s, wid)
        invalidate_light_caches(wid, {}, watch_queue=not _wq_ok, history=True)
        pos = int(w.playback_position_ticks or 0)
        played = bool(w.is_played)
        lp = _fmt_emby_dt(w.last_played_at) if w.last_played_at else None
    out: Dict[str, Any] = {
        "PlaybackPositionTicks": pos,
        "PlayCount": 1 if played else 0,
        "IsFavorite": fav,
        "Played": played,
        "PlayedPercentage": 100.0 if played else 0.0,
        "Key": item_id,
    }
    if lp:
        out["LastPlayedDate"] = lp
    return out


@router.post("/Users/{user_id}/FavoriteItems/{item_id}", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Users/{user_id}/FavoriteItems/{item_id}", dependencies=[Depends(require_emby_auth)])
def mark_favorite(user_id: str, item_id: str):
    return _set_favorite(item_id, True)


@router.delete("/Users/{user_id}/FavoriteItems/{item_id}", dependencies=[Depends(require_emby_auth)])
@router.delete("/emby/Users/{user_id}/FavoriteItems/{item_id}", dependencies=[Depends(require_emby_auth)])
@router.post("/Users/{user_id}/FavoriteItems/{item_id}/Delete", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Users/{user_id}/FavoriteItems/{item_id}/Delete", dependencies=[Depends(require_emby_auth)])
def unmark_favorite(user_id: str, item_id: str):
    return _set_favorite(item_id, False)



def _set_played_overlay(item_id: str, played: bool) -> Dict[str, Any]:
    """普通用户已看标记走 overlay，绝不写共享 works/episodes。
    v3.5.26 重复已看/未看幂等：无状态迁移不写 WatchEvent、
    不重复 rewatch_count+1。"""
    if item_id.startswith(AV_EP_PREFIX):
        item_id = item_id[len(AV_EP_PREFIX):]
    now = utcnow()
    _changed = False
    with Session() as s:
        _assert_mode_allows_item(s, item_id)
        wid = None
        ep = None
        if item_id.startswith(EP_PREFIX):
            eid = _parse_uuid_hex(item_id[len(EP_PREFIX):])
            ep = s.get(Episode, eid) if eid else None
            if not ep:
                raise HTTPException(status_code=404, detail="episode not found")
            wid = ep.work_id
        elif item_id.startswith(SEASON_PREFIX):
            parts = item_id[len(SEASON_PREFIX):].rsplit("_", 1)
            wid = _parse_uuid_hex(parts[0]) if len(parts) == 2 else None
            w0 = s.get(Work, wid) if wid else None
            if not w0:
                raise HTTPException(status_code=404, detail="season not found")
            for e in s.scalars(select(Episode).where(
                    Episode.work_id == wid, Episode.season_number == int(parts[1]))).all():
                es = _users.get_episode_state(s, e.episode_id)
                if bool(es.is_played) != played:
                    _changed = True
                    es.is_played = played
                    if played:
                        es.playback_position_ticks = 0
                        es.last_played_at = now
        else:
            wid = _parse_uuid_hex(item_id)
            w0 = s.get(Work, wid) if wid else None
            if not w0 and wid:
                ep = s.get(Episode, wid)
                if ep:
                    wid = ep.work_id
            if not w0 and not ep:
                raise HTTPException(status_code=404, detail="work not found")
            if w0:
                st = _users.get_work_state(s, wid)
                if bool(st.is_played) != played:
                    _changed = True
                    st.is_played = played
                    if played:
                        st.playback_position_ticks = 0
                        st.last_played_at = now
                        st.rewatch_count = int(st.rewatch_count or 0) + 1
                        clear_want_favorite_on_finished(s, w0)
                if _player_is_series(w0):
                    for e in s.scalars(select(Episode).where(Episode.work_id == wid)).all():
                        es = _users.get_episode_state(s, e.episode_id)
                        if bool(es.is_played) != played:
                            _changed = True
                            es.is_played = played
                            if played:
                                es.playback_position_ticks = 0
                                es.last_played_at = now
        if ep is not None:
            es = _users.get_episode_state(s, ep.episode_id)
            if bool(es.is_played) != played:
                _changed = True
                es.is_played = played
                if played:
                    es.playback_position_ticks = 0
                    es.last_played_at = now
            if _changed:
                s.add(WatchEvent(work_id=wid, episode_id=ep.episode_id,
                                 kind="played" if played else "unplayed",
                                 user_id=_users.current_user_id()))
        elif _changed:
            s.add(WatchEvent(work_id=wid, kind="played" if played else "unplayed",
                             user_id=_users.current_user_id()))
        st = _users.get_work_state(s, wid)
        fav = bool(st.is_favorite)
        s.commit()
        _wq_ok = refresh_watch_queue_entry(s, wid)
        # 已写入 WatchEvent：历史失效（SWR 过期保留旧值后台重建）
        invalidate_light_caches(wid, {}, watch_queue=not _wq_ok, history=True)
        return {"PlaybackPositionTicks": 0, "PlayCount": 1 if played else 0,
                "IsFavorite": fav, "Played": played,
                "PlayedPercentage": 100.0 if played else 0.0,
                "LastPlayedDate": _fmt_emby_dt(now) if played else None, "Key": item_id}


def _mark_manual_lock(obj, played: bool, now: datetime) -> None:
    """M2 手动标记加锁：记录 last_played_source='manual' 与 meta_json.manual_locked=True，阻断自动同步覆盖。"""
    obj.is_played = played
    obj.last_played_source = "manual"
    meta = dict(obj.meta_json) if isinstance(getattr(obj, "meta_json", None), dict) else {}
    meta["manual_locked"] = True
    meta["manual_locked_at"] = now.isoformat()
    obj.meta_json = meta
    if played:
        obj.playback_position_ticks = 0
        obj.last_played_at = now


def _set_played(item_id: str, played: bool) -> Dict[str, Any]:
    if item_id.startswith(AV_EP_PREFIX):
        item_id = item_id[len(AV_EP_PREFIX):]
    if not _users.is_admin():
        return _set_played_overlay(item_id, played)
    now = utcnow()
    with Session() as s:
        _assert_mode_allows_item(s, item_id)
        if item_id.startswith((AV_SER_PREFIX, AV_SSEA_PREFIX)):
            _vi, _ = _av_vser_resolve_entry(s, item_id)
            if not _vi or not _vi.get("works"):
                raise HTTPException(status_code=404, detail="series not found")
            for mw in _vi["works"]:
                if bool(mw.is_played) != played:
                    _mark_manual_lock(mw, played, now)
                    s.add(WatchEvent(work_id=mw.work_id, kind="played" if played else "unplayed"))
            s.commit()
            for mw in _vi["works"]:
                patch_work_snapshot(mw.work_id, {"is_played": bool(mw.is_played), "last_played_at": mw.last_played_at})
            invalidate_light_caches(_vi["works"][0].work_id, {}, watch_queue=True, history=True)
            return {
                "PlaybackPositionTicks": 0,
                "PlayCount": len(_vi["works"]) if played else 0,
                "IsFavorite": any(bool(m.is_favorite) for m in _vi["works"]),
                "Played": played,
                "PlayedPercentage": 100.0 if played else 0.0,
                "LastPlayedDate": _fmt_emby_dt(now) if played else None,
                "Key": item_id,
            }
        if item_id.startswith(EP_PREFIX):
            eid = _parse_uuid_hex(item_id[len(EP_PREFIX) :])
            ep = s.get(Episode, eid) if eid else None
            if not ep:
                raise HTTPException(status_code=404, detail="episode not found")
            _ep_changed = bool(ep.is_played) != played
            if _ep_changed:
                _mark_manual_lock(ep, played, now)
                s.add(WatchEvent(work_id=ep.work_id, episode_id=ep.episode_id, kind="played" if played else "unplayed"))
            w = s.get(Work, ep.work_id)
            if w and played and _ep_changed:
                _sync_series_played_from_episodes(s, w, now)
            elif w and not played and _ep_changed:
                w.is_played = False
            s.commit()
            if w:
                patch_work_snapshot(w.work_id, {"is_played": bool(w.is_played),
                                                "last_played_at": w.last_played_at})
                _wq_ok = refresh_watch_queue_entry(s, w.work_id)
                invalidate_light_caches(w.work_id, {}, watch_queue=not _wq_ok, history=True)
            return {
                "PlaybackPositionTicks": 0,
                "PlayCount": 1 if played else 0,
                "IsFavorite": bool(w.is_favorite) if w else False,
                "Played": played,
                "PlayedPercentage": 100.0 if played else 0.0,
                "LastPlayedDate": _fmt_emby_dt(now) if played else None,
                "Key": item_id,
            }
        if item_id.startswith(SEASON_PREFIX):
            parts = item_id[len(SEASON_PREFIX) :].rsplit("_", 1)
            wid = _parse_uuid_hex(parts[0]) if len(parts) == 2 else None
            w = s.get(Work, wid) if wid else None
            if not w:
                raise HTTPException(status_code=404, detail="season not found")
            snum = int(parts[1])
            eps = s.scalars(select(Episode).where(Episode.work_id == wid, Episode.season_number == snum)).all()
            _season_changed = False
            for ep in eps:
                if bool(ep.is_played) != played:
                    _season_changed = True
                    _mark_manual_lock(ep, played, now)
            if _season_changed:
                if played:
                    _sync_series_played_from_episodes(s, w, now)
                else:
                    w.is_played = False
                s.add(WatchEvent(work_id=wid, kind="played" if played else "unplayed"))
            s.commit()
            patch_work_snapshot(wid, {"is_played": bool(w.is_played),
                                      "last_played_at": w.last_played_at})
            _wq_ok = refresh_watch_queue_entry(s, wid)
            invalidate_light_caches(wid, {}, watch_queue=not _wq_ok, history=True)
            return {
                "PlaybackPositionTicks": 0,
                "PlayCount": 1 if played else 0,
                "IsFavorite": bool(w.is_favorite),
                "Played": played,
                "PlayedPercentage": 100.0 if played else 0.0,
                "Key": item_id,
            }
        wid = _parse_uuid_hex(item_id)
        w = s.get(Work, wid) if wid else None
        if not w and wid:
            # 兜底支持不带 ep_ 前缀的单集 UUID
            ep = s.get(Episode, wid)
            if ep:
                return _set_played(f"{EP_PREFIX}{ep.episode_id.hex}", played)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        _work_changed = bool(w.is_played) != played
        _eps_changed = False
        if _work_changed:
            _mark_manual_lock(w, played, now)
            if played:
                w.rewatch_count = int(w.rewatch_count or 0) + 1
                clear_want_favorite_on_finished(s, w)
        if _player_is_series(w):
            for ep in s.scalars(select(Episode).where(Episode.work_id == wid)).all():
                if bool(ep.is_played) != played:
                    _eps_changed = True
                    _mark_manual_lock(ep, played, now)
        if _work_changed or _eps_changed:
            s.merge(WatchState(work_id=wid, status="watched" if played else "unwatched", progress_seconds=0))
            s.add(WatchEvent(work_id=wid, kind="played" if played else "unplayed"))
        s.commit()
        patch_work_snapshot(wid, {"is_played": bool(w.is_played),
                                  "is_favorite": bool(w.is_favorite),
                                  "last_played_at": w.last_played_at,
                                  "playback_position_ticks": int(w.playback_position_ticks or 0),
                                  "rewatch_count": int(w.rewatch_count or 0)})
        _wq_ok = refresh_watch_queue_entry(s, wid)
        invalidate_light_caches(wid, {}, watch_queue=not _wq_ok, history=True)
        from ..services.classifier import is_av_visible
        if played and _work_changed and not is_av_visible(w):
            push_trakt_watched_async(wid)
        return {
            "PlaybackPositionTicks": 0,
            "PlayCount": 1 if played else 0,
            "IsFavorite": bool(w.is_favorite),
            "Played": played,
            "PlayedPercentage": 100.0 if played else 0.0,
            "LastPlayedDate": _fmt_emby_dt(now) if played else None,
            "Key": item_id,
        }


@router.post("/Users/{user_id}/PlayedItems/{item_id}", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Users/{user_id}/PlayedItems/{item_id}", dependencies=[Depends(require_emby_auth)])
def mark_played(user_id: str, item_id: str):
    return _set_played(item_id, True)


@router.delete("/Users/{user_id}/PlayedItems/{item_id}", dependencies=[Depends(require_emby_auth)])
@router.delete("/emby/Users/{user_id}/PlayedItems/{item_id}", dependencies=[Depends(require_emby_auth)])
@router.post("/Users/{user_id}/PlayedItems/{item_id}/Delete", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Users/{user_id}/PlayedItems/{item_id}/Delete", dependencies=[Depends(require_emby_auth)])
def unmark_played(user_id: str, item_id: str):
    return _set_played(item_id, False)



def _set_rating(item_id: str, rating) -> Dict[str, Any]:
    """播放器 UserData Rating 入站（v2.5.24 一期）：映射 personal_rating，
    复用 Web 联动（>=8 自动收藏 optout 不强加、10 分值得重刷、Trakt 回写）。
    Rating 0/null 清分不动收藏。"""
    with Session() as s:
        _assert_mode_allows_item(s, item_id)
        wid = _resolve_work_id_from_item(s, item_id)
        if not wid:
            raise HTTPException(status_code=404, detail="item not found")
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        t = w if _users.is_admin() else _users.get_work_state(s, wid)
        if rating is None:
            val = None
        else:
            try:
                fv = float(rating)
            except Exception:
                raise HTTPException(status_code=400, detail="bad rating")
            # v3.5.26 7.5 不进位 8：定稿自动收藏只认原始 >=8。
            # 超管 Float 存 7.5；普通用户 Integer 截断存 7（半星限制）。
            if fv <= 0:
                val = None
            elif _users.is_admin():
                val = max(1.0, min(10.0, fv))
                if float(val).is_integer():
                    val = int(val)
            else:
                val = max(1, min(10, int(fv)))
        t.personal_rating = val
        t.personal_rating_updated_at = utcnow()
        # C8 契约：评分 ≥ 9 分自动标「值得重刷」进入「百看不厌」
        if val is not None and float(val) >= 9:
            t.rewatch_worthy = True
        maybe_rating_auto_favorite(s, w)
        s.commit()
        if _users.is_admin():
            if val:
                push_trakt_rating_async(wid, int(float(val)), rated_at=t.personal_rating_updated_at)
            else:
                push_trakt_rating_remove_async(wid)
        _fields = {
            "personal_rating": val,
            "rewatch_worthy": bool(t.rewatch_worthy),
            "is_favorite": bool(t.is_favorite),
            "meta_json": dict(t.meta_json or {}),
        } if _users.is_admin() else {}
        _wq_ok = refresh_watch_queue_entry(s, wid)
        invalidate_light_caches(wid, _fields, watch_queue=not _wq_ok)
        out = {"PlaybackPositionTicks": int(getattr(t, "playback_position_ticks", 0) or 0),
               "PlayCount": 1 if getattr(t, "is_played", False) else 0,
               "IsFavorite": bool(t.is_favorite), "Played": bool(getattr(t, "is_played", False)),
               "Key": item_id}
        if val:
            out["Rating"] = float(val)
        return out


def _current_userdata(item_id: str) -> Dict[str, Any]:
    """v3.5.26 回读真实 UserData（当前用户口径）；不存在 404。
    此前 UserData POST 无字段回写死假状态、进度字段被忽略。"""
    with Session() as s:
        _assert_mode_allows_item(s, item_id)
        wid = _resolve_work_id_from_item(s, item_id)
        if not wid:
            raise HTTPException(status_code=404, detail="item not found")
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="item not found")
        ep = None
        if item_id.startswith(EP_PREFIX):
            eid = _parse_uuid_hex(item_id[len(EP_PREFIX):])
            ep = s.get(Episode, eid) if eid else None
        elif not item_id.startswith(SEASON_PREFIX):
            _raw = _parse_uuid_hex(item_id)
            if _raw and _raw != wid:
                ep = s.get(Episode, _raw)
        if _users.is_admin():
            src = ep or w
            pos = int(getattr(src, "playback_position_ticks", 0) or 0)
            played = bool(getattr(src, "is_played", False))
            fav = bool(w.is_favorite)
            rating = getattr(w, "personal_rating", None)
            last = getattr(src, "last_played_at", None)
            play_count = int(getattr(w, "rewatch_count", 0) or 0)
            if item_id.startswith(SEASON_PREFIX):
                _snum = int(item_id[len(SEASON_PREFIX):].rsplit("_", 1)[1])
                _eps = s.scalars(select(Episode).where(
                    Episode.work_id == wid,
                    Episode.season_number == _snum)).all()
                played = bool(_eps) and all(e.is_played for e in _eps)
                pos = 0
        else:
            st = _users.get_work_state(s, wid)
            fav = bool(st.is_favorite)
            rating = st.personal_rating
            play_count = int(st.rewatch_count or 0)
            if ep is not None:
                es = _users.get_episode_state(s, ep.episode_id)
                pos = int(es.playback_position_ticks or 0)
                played = bool(es.is_played)
                last = es.last_played_at
            elif item_id.startswith(SEASON_PREFIX):
                _snum = int(item_id[len(SEASON_PREFIX):].rsplit("_", 1)[1])
                _eps = s.scalars(select(Episode).where(
                    Episode.work_id == wid,
                    Episode.season_number == _snum)).all()
                _states = [_users.get_episode_state(s, e.episode_id) for e in _eps]
                played = bool(_states) and all(x.is_played for x in _states)
                pos = 0
                last = st.last_played_at
            else:
                pos = int(st.playback_position_ticks or 0)
                played = bool(st.is_played)
                last = st.last_played_at
        out: Dict[str, Any] = {
            "PlaybackPositionTicks": pos,
            "PlayCount": max(play_count, 1 if played else 0),
            "IsFavorite": fav, "Played": played,
            "PlayedPercentage": 100.0 if played else 0.0,
            "Key": item_id,
        }
        if rating:
            out["Rating"] = float(rating)
        if last:
            out["LastPlayedDate"] = _fmt_emby_dt(last)
        return out


def _set_progress(item_id: str, pos: int, play_count=None) -> None:
    """v3.5.26 UserData/Sessions 进度写入（含 0 清断点）。"""
    pos = max(0, int(pos or 0))
    now = utcnow()
    with Session() as s:
        _assert_mode_allows_item(s, item_id)
        wid = _resolve_work_id_from_item(s, item_id)
        if not wid:
            raise HTTPException(status_code=404, detail="item not found")
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="item not found")
        ep = None
        if item_id.startswith(EP_PREFIX):
            eid = _parse_uuid_hex(item_id[len(EP_PREFIX):])
            ep = s.get(Episode, eid) if eid else None
        elif not item_id.startswith(SEASON_PREFIX):
            _raw = _parse_uuid_hex(item_id)
            if _raw and _raw != wid:
                ep = s.get(Episode, _raw)
        if _users.is_admin():
            src = ep or w
            src.playback_position_ticks = pos
            if pos > 0:
                src.last_played_at = now
            if play_count is not None and ep is None:
                w.rewatch_count = max(0, int(play_count))
            if ep is None and _player_is_movie(w):
                s.merge(WatchState(
                    work_id=wid,
                    status="watched" if w.is_played else "watching",
                    progress_seconds=pos // 10_000_000))
        else:
            if ep is not None:
                es = _users.get_episode_state(s, ep.episode_id)
                es.playback_position_ticks = pos
                if pos > 0:
                    es.last_played_at = now
            else:
                st = _users.get_work_state(s, wid)
                st.playback_position_ticks = pos
                if pos > 0:
                    st.last_played_at = now
                if play_count is not None:
                    st.rewatch_count = max(0, int(play_count))
        s.commit()
        _wq_ok = refresh_watch_queue_entry(s, wid)
        invalidate_light_caches(wid, {}, watch_queue=not _wq_ok, history=True)

@router.post("/Users/{user_id}/Items/{item_id}/UserData", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Users/{user_id}/Items/{item_id}/UserData", dependencies=[Depends(require_emby_auth)])
async def update_item_userdata(user_id: str, item_id: str, request: Request):
    """Emby 4.x 通用 UserData 更新入口（部分播放器直接 POST IsFavorite/Played 到此路径）。"""
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    def _userdata_sync():
        # v3.5.26 不存在 404；进度/PlayCount 生效；回真实状态
        _current_userdata(item_id)
        if "IsFavorite" in body:
            _set_favorite(item_id, bool(body["IsFavorite"]))
        if "Played" in body:
            _set_played(item_id, bool(body["Played"]))
        if "Rating" in body:
            _set_rating(item_id, body.get("Rating"))
        _pos = body.get("PlaybackPositionTicks", body.get("PositionTicks"))
        _pc = body.get("PlayCount")
        if _pos is not None or _pc is not None:
            try:
                _pos_i = int(float(_pos)) if _pos is not None else None
            except Exception:
                raise HTTPException(status_code=400, detail="bad position")
            if _pos_i is None:
                _pos_i = _current_userdata(item_id)["PlaybackPositionTicks"]
            _set_progress(item_id, _pos_i, play_count=_pc)
        return _current_userdata(item_id)
    return await run_in_threadpool(_userdata_sync)



# v3.5.26 Sessions 注册表（进程内）：分事件 start/progress/
# stopped/ping，GET /Sessions 返回未过期会话。此前四端点共用
# 不分事件、PositionTicks=0 被丢弃、无 GET /Sessions。
_session_registry: Dict[str, Dict[str, Any]] = {}
_session_registry_lock = threading.Lock()


def _session_event_from_path(path: str) -> str:
    pth = str(path or "").rstrip("/").lower()
    if pth.endswith("/progress"):
        return "progress"
    if pth.endswith("/stopped"):
        return "stopped"
    if pth.endswith("/ping"):
        return "ping"
    return "start"


def _touch_session_registry(request, body, event, item_id, pos):
    now = utcnow()
    ident = {}
    try:
        ident = parse_emby_client_identity(
            request.headers.get("x-emby-authorization")
            or request.headers.get("authorization") or "") or {}
    except Exception:
        ident = {}
    device_id = str(body.get("DeviceId") or ident.get("deviceid")
                    or request.headers.get("x-emby-device-id") or "")
    client = str(body.get("Client") or ident.get("client")
                 or request.headers.get("x-emby-client") or "")
    device_name = str(body.get("DeviceName") or ident.get("device")
                      or request.headers.get("x-emby-device-name") or "")
    uid = str(_users.current_user_id() or EMBY_USER_ID)
    sid = str(body.get("PlaySessionId") or body.get("SessionId") or "")
    if not sid:
        sid = hashlib.md5(f"{uid}|{device_id}|{client}".encode()).hexdigest()
    is_paused = body.get("IsPaused")
    if isinstance(is_paused, str):
        is_paused = is_paused.lower() in ("true", "1", "yes")
    with _session_registry_lock:
        # 清理 30 分钟未活动
        for k in [k for k, v in _session_registry.items()
                  if (now - v["_seen"]).total_seconds() > 1800]:
            _session_registry.pop(k, None)
        if event == "stopped":
            _session_registry.pop(sid, None)
            return sid
        entry = _session_registry.get(sid) or {
            "Id": sid, "UserId": uid, "UserName": "",
            "Client": client, "DeviceName": device_name,
            "DeviceId": device_id,
            "PlayState": {"PositionTicks": 0, "IsPaused": False,
                          "IsMuted": False, "RepeatMode": "RepeatNone"},
            "NowPlayingItem": None,
        }
        entry["LastActivityDate"] = _fmt_emby_dt(now)
        entry["_seen"] = now
        if item_id:
            entry["NowPlayingItem"] = {"Id": item_id}
        entry["PlayState"]["PositionTicks"] = int(pos or 0)
        if is_paused is not None:
            entry["PlayState"]["IsPaused"] = bool(is_paused)
        _session_registry[sid] = entry
    return sid


@router.get("/Sessions", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Sessions", dependencies=[Depends(require_emby_auth)])
def list_sessions():
    now = utcnow()
    with _session_registry_lock:
        for k in [k for k, v in _session_registry.items()
                  if (now - v["_seen"]).total_seconds() > 1800]:
            _session_registry.pop(k, None)
        out = []
        for v in _session_registry.values():
            d = {k: val for k, val in v.items() if not k.startswith("_")}
            out.append(d)
    return out

@router.post("/Sessions/Playing", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Sessions/Playing", dependencies=[Depends(require_emby_auth)])
@router.post("/Sessions/Playing/Progress", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Sessions/Playing/Progress", dependencies=[Depends(require_emby_auth)])
@router.post("/Sessions/Playing/Stopped", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Sessions/Playing/Stopped", dependencies=[Depends(require_emby_auth)])
@router.post("/Sessions/Playing/Ping", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Sessions/Playing/Ping", dependencies=[Depends(require_emby_auth)])
async def session_playing(request: Request):
    """接管播放器播放进度汇报：自动记录断点（供 Resume 恢复），播超 90% 自动标已看。
    SenPlayer/Infuse 上报格式不一（空体/表单/字符串数字）一律 204 不报错。"""
    body: Dict[str, Any] = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        body = {}
    if not body:
        body = dict(request.query_params)
    _event = _session_event_from_path(request.url.path)
    def _playing_sync():
        item_id = str(body.get("ItemId") or body.get("itemId") or "").strip()
        if item_id.startswith(AV_EP_PREFIX):
            item_id = item_id[len(AV_EP_PREFIX):]
        try:
            pos = int(float(body.get("PositionTicks") or 0))
        except Exception:
            pos = 0
        pos = max(0, pos)
        _touch_session_registry(request, body, _event, item_id, pos)
        if not item_id or _event == "ping":
            return Response(status_code=204)
        if _event == "start":
            # start 只登记会话；pos>0 记录断点但不触发 >=90% 已看，
            # pos=0 不清已有 Resume
            if pos > 0:
                try:
                    _set_progress(item_id, pos)
                except HTTPException:
                    pass
            return Response(status_code=204)
        if pos == 0:
            # progress/stopped 的 0 生效：清断点（此前被丢弃）
            try:
                _set_progress(item_id, 0)
            except HTTPException:
                pass
            return Response(status_code=204)
        now = utcnow()
        if not _users.is_admin():
            with Session() as s:
                try:
                    _assert_mode_allows_item(s, item_id)
                except HTTPException:
                    return Response(status_code=204)
                ep = None
                wid = None
                if item_id.startswith(EP_PREFIX):
                    eid = _parse_uuid_hex(item_id[len(EP_PREFIX):])
                    ep = s.get(Episode, eid) if eid else None
                else:
                    wid = _parse_uuid_hex(item_id)
                    w0 = s.get(Work, wid) if wid else None
                    if w0 and _player_is_movie(w0):
                        rt = int((w0.meta_json or {}).get("runtime_ticks") or 0)
                        st = _users.get_work_state(s, wid)
                        if rt > 0 and pos >= int(rt * 0.9):
                            st.is_played = True
                            st.playback_position_ticks = 0
                            lp = st.last_played_at
                            if lp is not None and lp.tzinfo is None:
                                lp = lp.replace(tzinfo=now.tzinfo)
                            if not lp or (now - lp).total_seconds() > 600:
                                st.rewatch_count = int(st.rewatch_count or 0) + 1
                            clear_want_favorite_on_finished(s, w0)
                        else:
                            st.playback_position_ticks = pos
                        st.last_played_at = now
                        st.last_played_source = "vidora"
                        if rt > 0 and pos >= int(rt * 0.9):
                            s.add(WatchEvent(
                                user_id=_users.current_user_id(),
                                work_id=wid, kind="played",
                                detail={"source": "vidora", "via": "session_playing"},
                            ))
                        s.commit()
                        _wq_ok = refresh_watch_queue_entry(s, wid)
                        invalidate_light_caches(wid, {}, watch_queue=not _wq_ok)
                        return Response(status_code=204)
                    if not w0 and wid:
                        ep = s.get(Episode, wid)
                if ep:
                    rt = int((ep.meta_json or {}).get("runtime_ticks") or 0)
                    es = _users.get_episode_state(s, ep.episode_id)
                    if rt > 0 and pos >= int(rt * 0.9):
                        es.is_played = True
                        es.playback_position_ticks = 0
                    else:
                        es.playback_position_ticks = pos
                    es.last_played_at = now
                    s.commit()
                    _wq_ok = refresh_watch_queue_entry(s, ep.work_id)
                    invalidate_light_caches(ep.work_id, {}, watch_queue=not _wq_ok)
            return Response(status_code=204)
        with Session() as s:
            try:
                _assert_mode_allows_item(s, item_id)
            except HTTPException:
                return Response(status_code=204)
            if item_id.startswith(EP_PREFIX):
                eid = _parse_uuid_hex(item_id[len(EP_PREFIX) :])
                ep = s.get(Episode, eid) if eid else None
                if ep:
                    rt = int((ep.meta_json or {}).get("runtime_ticks") or 0)
                    if rt > 0 and pos >= int(rt * 0.9):
                        ep.is_played = True
                        ep.playback_position_ticks = 0
                        w_parent = s.get(Work, ep.work_id)
                        if w_parent:
                            _sync_series_played_from_episodes(s, w_parent, now)
                        ep.last_played_at = now
                        s.commit()
                        if w_parent:
                            patch_work_snapshot(w_parent.work_id,
                                                {"is_played": bool(w_parent.is_played),
                                                 "last_played_at": w_parent.last_played_at})
                        _wq_ok = refresh_watch_queue_entry(s, ep.work_id)
                        invalidate_light_caches(ep.work_id, {}, watch_queue=not _wq_ok)
                        push_trakt_watched_async(ep.work_id, ep.episode_id)
                    else:
                        ep.playback_position_ticks = pos
                        ep.last_played_at = now
                        s.commit()
            else:
                wid = _parse_uuid_hex(item_id)
                w = s.get(Work, wid) if wid else None
                if w and _player_is_movie(w):
                    rt = int((w.meta_json or {}).get("runtime_ticks") or 0)
                    if rt > 0 and pos >= int(rt * 0.9):
                        w.is_played = True
                        w.playback_position_ticks = 0
                        # 距离上次计次超过 10 分钟才累计观看频次，避免进度条连续回调重复 +1
                        lp = w.last_played_at
                        if lp is not None and lp.tzinfo is None:
                            lp = lp.replace(tzinfo=now.tzinfo)
                        if not lp or (now - lp).total_seconds() > 600:
                            w.rewatch_count = int(w.rewatch_count or 0) + 1
                        s.merge(WatchState(work_id=wid, status="watched", progress_seconds=0))
                        w.last_played_at = now
                        w.last_played_source = "vidora"
                        s.add(WatchEvent(
                            work_id=wid, kind="played",
                            detail={"source": "vidora", "via": "session_playing"},
                        ))
                        clear_want_favorite_on_finished(s, w)
                        s.commit()
                        clear_root_boxsets_cache()
                        patch_work_snapshot(wid, {"is_played": True,
                                                  "is_favorite": bool(w.is_favorite),
                                                  "last_played_at": now,
                                                  "last_played_source": "vidora",
                                                  "playback_position_ticks": 0,
                                                  "rewatch_count": int(w.rewatch_count or 0)})
                        _wq_ok = refresh_watch_queue_entry(s, wid)
                        invalidate_light_caches(wid, {}, watch_queue=not _wq_ok, history=True)
                        push_trakt_watched_async(wid)
                    else:
                        w.playback_position_ticks = pos
                        s.merge(WatchState(work_id=wid, status="watching", progress_seconds=pos // 10_000_000))
                        w.last_played_at = now
                        w.last_played_source = "vidora"
                        s.commit()
                        _wq_ok = refresh_watch_queue_entry(s, wid)
                        invalidate_light_caches(wid, {}, watch_queue=not _wq_ok, history=True)
                elif not w and wid:
                    ep = s.get(Episode, wid)
                    if ep:
                        rt = int((ep.meta_json or {}).get("runtime_ticks") or 0)
                        if rt > 0 and pos >= int(rt * 0.9):
                            ep.is_played = True
                            ep.playback_position_ticks = 0
                        else:
                            ep.playback_position_ticks = pos
                        ep.last_played_at = now
                        s.commit()
        return Response(status_code=204)
    return await run_in_threadpool(_playing_sync)


@router.post("/Sessions/Capabilities/Full", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Sessions/Capabilities/Full", dependencies=[Depends(require_emby_auth)])
@router.post("/Sessions/Capabilities", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Sessions/Capabilities", dependencies=[Depends(require_emby_auth)])
async def session_capabilities(request: Request):
    return Response(status_code=204)


def _resolve_work_and_ep(session, item_id: str):
    if item_id.startswith(AV_EP_PREFIX):
        wid = _parse_uuid_hex(item_id[len(AV_EP_PREFIX):])
        return (session.get(Work, wid), None) if wid else (None, None)
    if item_id.startswith((AV_SER_PREFIX, AV_SSEA_PREFIX)):
        _vi, _ = _av_vser_resolve_entry(session, item_id)
        if _vi and _vi.get("works"):
            # 选首部未看集作为系列直播代表
            pick = next((m for m in _vi["works"] if not m.is_played), _vi["works"][0])
            return pick, None
        return None, None
    if item_id.startswith(EP_PREFIX):
        eid = _parse_uuid_hex(item_id[len(EP_PREFIX) :])
        ep = session.get(Episode, eid) if eid else None
        if ep:
            return session.get(Work, ep.work_id), ep
        return None, None
    wid = _parse_uuid_hex(item_id)
    if not wid:
        return None, None
    w = session.get(Work, wid)
    if w:
        return w, None
    ep = session.get(Episode, wid)
    if ep:
        return session.get(Work, ep.work_id), ep
    return None, None


def _representative_episode(session, work: Work) -> Optional[Episode]:
    """剧集级选线路用代表集：优先未看且已播的首集，否则第一集。"""
    eps = session.scalars(
        select(Episode).where(Episode.work_id == work.work_id)
        .order_by(asc(Episode.season_number), asc(Episode.episode_number))
    ).all()
    if not eps:
        return None
    today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    for ep in eps:
        prem = str((ep.meta_json or {}).get("premiere_date") or "")[:10]
        if not ep.is_played and (not prem or prem <= today):
            return ep
    return eps[0]


@router.get("/Users/{user_id}/Items/{item_id}/PlaybackInfo", dependencies=[Depends(require_emby_auth)])
@router.post("/Users/{user_id}/Items/{item_id}/PlaybackInfo", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Users/{user_id}/Items/{item_id}/PlaybackInfo", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Users/{user_id}/Items/{item_id}/PlaybackInfo", dependencies=[Depends(require_emby_auth)])
@router.get("/Items/{item_id}/PlaybackInfo", dependencies=[Depends(require_emby_auth)])
@router.post("/Items/{item_id}/PlaybackInfo", dependencies=[Depends(require_emby_auth)])
@router.get("/emby/Items/{item_id}/PlaybackInfo", dependencies=[Depends(require_emby_auth)])
@router.post("/emby/Items/{item_id}/PlaybackInfo", dependencies=[Depends(require_emby_auth)])
async def playback_info(request: Request, item_id: str, user_id: str = EMBY_USER_ID):
    """PlaybackInfo：推荐 5 条（口径不变）+ DeviceProfile 转码透传供源。
    DirectStreamUrl/TranscodingUrl 均为虚拟服地址（代理转发），供源不外露。"""
    body: Dict[str, Any] = {}
    if request.method == "POST":
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = {}
    qp = dict(request.query_params)

    def _pick_int(*keys: str) -> Optional[int]:
        for k in keys:
            v = body.get(k, qp.get(k))
            if v is not None and str(v) != "":
                try:
                    return int(float(v))
                except Exception:
                    continue
        return None

    device_profile = body.get("DeviceProfile") if isinstance(body.get("DeviceProfile"), dict) else None
    max_bitrate = _pick_int("MaxStreamingBitrate", "MaxBitrate")
    audio_idx = _pick_int("AudioStreamIndex")
    subtitle_idx = _pick_int("SubtitleStreamIndex")
    start_ticks = _pick_int("StartTimeTicks")
    enable_transcoding = body.get("EnableTranscoding", qp.get("EnableTranscoding", True))
    if isinstance(enable_transcoding, str):
        enable_transcoding = enable_transcoding.lower() not in ("false", "0", "no")
    play_session_id = uuid.uuid4().hex

    client_identity = parse_emby_client_identity(
        request.headers.get("x-emby-authorization") or request.headers.get("authorization") or ""
    )
    def _prepare_sync():
        media_sources: List[Dict[str, Any]] = []
        jobs: Dict[str, Optional[Dict[str, Any]]] = {}
        with Session() as s:
            _assert_mode_allows_item(s, item_id)
            # v3.5.26 不存在条目不返假源，直接 404
            _exists_w, _exists_ep = _resolve_work_and_ep(s, item_id)
            if not _exists_w:
                raise HTTPException(status_code=404, detail="item not found")
            if _users.is_admin():  # v2.5.31 PlaybackInfo 触发拉该作品进度（异步节流）
                _pw, _pep = _resolve_work_and_ep(s, item_id)
                if _pw:
                    trigger_progress_pull_async(_pw.work_id)
            vms = get_virtual_media_source_enabled(s)
            ps = get_provider_settings(s)
            resolved: List[Dict[str, Any]] = []
            if ps.get("passthrough_302", True):
                w, ep = _resolve_work_and_ep(s, item_id)
                if w:
                    if ep is None and _player_is_series(w):
                        ep = _representative_episode(s, w)
                    try:
                        resolved = resolve_streams_for_work(
                            s, w, episode=ep, client_identity=client_identity, on_demand=True
                        ).get("streams") or []
                    except Exception:
                        resolved = []
                    if resolved:
                        _is_av_pb = str(getattr(w, "classification_state", "") or "") == "av" or str(w.primary_category or "") == "AV"
                        media_sources = build_emby_media_sources(item_id, resolved, limit=8 if _is_av_pb else 5)
                        _ms_ids = {str(m.get("Id") or "") for m in media_sources}
                        for st in resolved:
                            if str(st.get("stream_key")) in _ms_ids:
                                jobs[str(st.get("stream_key"))] = prepare_transcode_job(s, st)
            if not media_sources and vms:
                w2, ep2 = _resolve_work_and_ep(s, item_id)
                if w2 and ep2:
                    local = _local_media_sources(s, w2, ep2)
                    media_sources = local or _virtual_media_sources(
                        item_id, ep2.title or w2.canonical_title, ep2.best_quality or w2.best_quality or "",
                        display=f"[暂无可用线路] {w2.canonical_title} S{ep2.season_number:02d}E{ep2.episode_number:02d}",
                        playable=False)
                elif w2:
                    local = _local_media_sources(s, w2)
                    # 无真实线路：不可播占位（SupportsDirectPlay=False
                    # 由 _virtual_media_sources playable=False 保证），
                    # 不假装可播、不编轨
                    media_sources = local or _virtual_media_sources(
                        item_id, w2.canonical_title, w2.best_quality or "",
                        display=f"[暂无可用线路] {w2.canonical_title}",
                        playable=False)
                else:
                    raise HTTPException(status_code=404, detail="item not found")
                # 本地归档线路同样透传转码（本地服 302/HLS 都经虚拟服代理）
                for ms in media_sources:
                    ms_id = str(ms.get("Id") or "")
                    if ms_id.startswith("local_"):
                        rid = _parse_uuid_hex(ms_id[len("local_"):])
                        rv = s.get(ResourceVersion, rid) if rid else None
                        if rv:
                            jobs[ms_id] = prepare_local_transcode_job(
                                s, str(rv.source_id), rv.emby_item_id, rv.media_source_id)

        return media_sources, jobs
    media_sources, jobs = await run_in_threadpool(_prepare_sync)

    # 并行透传供源 PlaybackInfo 补真实转码能力/HLS（单条失败不影响直放）
    if enable_transcoding and jobs:
        def _fetch(job: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            return fetch_transcoding_info(
                job, device_profile=device_profile, play_session_id=play_session_id,
                max_streaming_bitrate=max_bitrate, audio_stream_index=audio_idx,
                subtitle_stream_index=subtitle_idx, start_time_ticks=start_ticks,
                client_identity=client_identity)

        loop = asyncio.get_running_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, len(jobs))) as ex:
            futs = {
                ms_id: loop.run_in_executor(ex, _fetch, job)
                for ms_id, job in jobs.items() if job
            }
            results: Dict[str, Optional[Dict[str, Any]]] = {}
            for ms_id, fut in futs.items():
                try:
                    results[ms_id] = await asyncio.wait_for(fut, timeout=20)
                except Exception:
                    results[ms_id] = None
        for ms in media_sources:
            info = results.get(str(ms.get("Id") or ""))
            if info is None:
                continue
            if info.get("transcoding_url"):
                try:
                    key = register_proxy_url(
                        str(info["transcoding_url"]),
                        {"kind": "hls", "item_id": item_id, "media_source_id": ms.get("Id")},
                        prefix="tc")
                except ValueError:
                    ms.pop("TranscodingUrl", None)  # P1-1 拒绝登记不外露
                else:
                    ms["TranscodingUrl"] = prefix_emby_url(f"/emby/StreamProxy/{key}/master.m3u8")
                    ms["SupportsTranscoding"] = True
                    ms["TranscodingSubProtocol"] = info.get("transcoding_sub_protocol") or "hls"
                    ms["TranscodingContainer"] = info.get("transcoding_container") or "ts"
            elif info.get("supports_transcoding") is False:
                ms["SupportsTranscoding"] = False
                ms.pop("TranscodingUrl", None)
            if isinstance(info.get("default_audio_stream_index"), int):
                ms["DefaultAudioStreamIndex"] = int(info["default_audio_stream_index"])
            if isinstance(info.get("default_subtitle_stream_index"), int):
                ms["DefaultSubtitleStreamIndex"] = int(info["default_subtitle_stream_index"])
            # 供源 PlaybackInfo 的 MediaStreams 带外挂字幕 DeliveryUrl（已改写代理）时优先
            if info.get("media_streams"):
                ms["MediaStreams"] = info["media_streams"]

    # 播放关键 URL 给绝对地址（按请求 Host），SenPlayer/Infuse 无需再拼
    for ms in media_sources:
        for field in ("DirectStreamUrl", "TranscodingUrl"):
            if ms.get(field):
                ms[field] = _absolutize(request, str(ms[field]))
        for st in ms.get("MediaStreams") or []:
            if isinstance(st, dict) and st.get("DeliveryUrl"):
                st["DeliveryUrl"] = _absolutize(request, str(st["DeliveryUrl"]))

    return JSONResponse({"MediaSources": media_sources, "PlaySessionId": play_session_id})


# ---------------- 虚拟服代理转发（本地/外部供源统一） ----------------

_PROXY_TIMEOUT = httpx.Timeout(connect=8.0, read=120.0, write=30.0, pool=10.0)
_PROXY_PASS_HEADERS = (
    "content-type", "content-length", "content-range", "accept-ranges",
    "etag", "last-modified", "cache-control",
)


def _proxy_request_headers(request: Request) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for h in ("range", "if-range", "user-agent", "accept", "accept-language"):
        v = request.headers.get(h)
        if v:
            headers[h] = v
    headers["accept-encoding"] = "identity"
    return headers


def _rewrite_hls_playlist(text: str, upstream_url: str) -> str:
    """HLS 清单改写：分片/密钥/子清单全部换成虚拟服不透明代理地址。"""
    def _proxied(raw: str) -> str:
        raw = raw.strip()
        if not raw or raw.startswith("#"):
            return raw
        absolute = urllib.parse.urljoin(upstream_url, raw)
        name = urllib.parse.urlparse(absolute).path.rsplit("/", 1)[-1] or "segment.ts"
        if "." not in name:
            name += ".ts"
        try:
            key = register_proxy_url(absolute, {"kind": "hls-segment"}, prefix="px")
        except ValueError:
            # P1-1：分片指向元数据/链路本地/内嵌凭据，换成不存在的代理键，
            # 绝不把原地址写回清单让播放器直连
            return prefix_emby_url("/emby/StreamProxy/blocked/segment.ts")
        return prefix_emby_url(f"/emby/StreamProxy/{key}/{urllib.parse.quote(name)}")

    out_lines: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            line = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{_proxied(m.group(1))}"', line)
            out_lines.append(line)
        elif stripped:
            out_lines.append(_proxied(stripped))
        else:
            out_lines.append(line)
    return "\n".join(out_lines) + "\n"


async def _proxy_upstream(
    request: Request,
    candidates: List[str],
    filename: str = "",
) -> Response:
    """流式代理转发：Range/206/HEAD 透传，大文件不全量载入内存；
    供源 302 在服务端跟随（播放器不见供源地址），连接失败/401/403/404/410/5xx 自动切下一条。"""
    method = request.method.upper()
    headers = _proxy_request_headers(request)
    last_status = 502
    auth_failed = False
    for upstream_url in candidates:
        if not upstream_url:
            continue
        url = upstream_url
        if "{host}" in url:
            req_host = (request.headers.get("host") or request.url.hostname or "").split(":", 1)[0].strip()
            url = url.replace("{host}", req_host or "192.168.1.100")
        # P1-1 请求侧复检：登记后存量/候选拼接进来的地址也一样拒
        # 云元数据/链路本地/内嵌账号密码，跳过该候选切下一条。
        from ..services.outbound import validate_stream_upstream_url
        try:
            validate_stream_upstream_url(url)
        except ValueError:
            last_status = 502
            continue
        # 每线代理规则（v2.4.69）：按线路 URL 匹配 route_mode，默认直连；
        # transport 错误或 GET/HEAD 502/503/504 切另一路，冷却期走备用、
        # 到期探优先路径自动切回（状态机见 route_policy）。
        _mode, _rkey = route_mode_for_url(url)
        _order = _route.attempt_order(_mode, url, _rkey)
        if "proxy" in _order and not _route.proxy_url_for(url):
            _order = [r for r in _order if r != "proxy"] or ["direct"]
            if _mode == "proxy":
                last_status = 502
                continue  # 只走代理但未配置代理：不静默直连，切下一候选
        _attempts = []
        resp = None
        client = None
        for _idx, _rt in enumerate(_order):
            _has_next = _idx + 1 < len(_order)
            _proxy = _route.proxy_url_for(url) if _rt == "proxy" else None
            # 重定向手动跟随逐跳复检（P1-1/P1-2）：httpx 自动跟随会把
            # 请求带去元数据地址且不剥自定义凭据头。
            client = httpx.AsyncClient(timeout=_PROXY_TIMEOUT, follow_redirects=False,
                                       trust_env=False, proxy=_proxy)
            try:
                from ..services.outbound import (
                    strip_cross_host_credentials as _strip_creds,
                    validate_stream_upstream_url as _validate_up,
                )
                _cur_url, _cur_headers = url, dict(headers)
                resp = None
                for _hop in range(11):
                    _validate_up(_cur_url)
                    req = client.build_request(method, _cur_url, headers=_cur_headers)
                    resp = await client.send(req, stream=True)
                    if resp.status_code not in (301, 302, 303, 307, 308):
                        break
                    _loc = resp.headers.get("location") or ""
                    if not _loc:
                        break
                    _nxt = urllib.parse.urljoin(_cur_url, _loc)
                    _cur_headers = _strip_creds(_cur_headers, _cur_url, _nxt)
                    await resp.aclose()
                    resp = None
                    _cur_url = _nxt
                if resp is None:
                    raise httpx.TooManyRedirects("stream redirect loop")
            except Exception:
                await client.aclose()
                client = None
                resp = None
                _attempts.append((_rt, False))
                last_status = 502
                if _has_next:
                    continue
                break
            if method in ("GET", "HEAD") and resp.status_code in _route.FALLBACK_STATUS and _has_next:
                _attempts.append((_rt, False))
                last_status = resp.status_code
                await resp.aclose()
                await client.aclose()
                client = None
                resp = None
                continue
            _attempts.append((_rt, not (method in ("GET", "HEAD")
                                        and resp.status_code in _route.FALLBACK_STATUS)))
            break
        if _attempts:
            _route.record_attempt_result(_mode, url, _rkey, _attempts)
        if resp is None or client is None:
            continue
        # 401/403（供源授权失效）与 404/410/5xx 一样切下一条候选（v2.4.50）：
        # 原样透传会让播放器空转，且不抛异常会断掉上层自愈重查链。
        # 416 保留透传（Range 语义需要），200/206 正常流式转发。
        if resp.status_code in (401, 403, 404, 410) or resp.status_code >= 500:
            last_status = resp.status_code
            auth_failed = auth_failed or resp.status_code in (401, 403)
            await resp.aclose()
            await client.aclose()
            continue
        out_headers = {
            h: resp.headers[h] for h in _PROXY_PASS_HEADERS if h in resp.headers
        }
        if "accept-ranges" not in out_headers and resp.status_code in (200, 206):
            out_headers["accept-ranges"] = "bytes"
        content_type = (resp.headers.get("content-type") or "").lower()
        is_playlist = (
            "mpegurl" in content_type
            or filename.lower().endswith((".m3u8", ".m3u"))
            or urllib.parse.urlparse(str(resp.url)).path.lower().endswith((".m3u8", ".m3u"))
        )
        if is_playlist and method == "GET" and resp.status_code == 200:
            try:
                raw = await resp.aread()
            finally:
                await resp.aclose()
                await client.aclose()
            if len(raw) > 4 * 1024 * 1024:
                raise HTTPException(status_code=502, detail="playlist too large")
            text = _rewrite_hls_playlist(raw.decode("utf-8", "replace"), str(resp.url))
            return Response(content=text, media_type="application/vnd.apple.mpegurl",
                            headers={"cache-control": "no-cache"})
        if method == "HEAD":
            await resp.aclose()
            await client.aclose()
            return Response(status_code=resp.status_code, headers=out_headers)

        async def _body():
            try:
                async for chunk in resp.aiter_bytes(262144):
                    yield chunk
            finally:
                await resp.aclose()
                await client.aclose()

        return StreamingResponse(
            _body(), status_code=resp.status_code, headers=out_headers,
            media_type=resp.headers.get("content-type"))
    raise HTTPException(
        status_code=last_status if last_status in (404, 410) else 502,
        detail="stream unavailable: upstream authorization failed" if auth_failed else "stream unavailable")


def _local_candidate_url(session, media_source_id: str,
                         work_id=None) -> Optional[str]:
    if not media_source_id.startswith("local_"):
        return None
    rid = _parse_uuid_hex(media_source_id[len("local_"):])
    rv = session.get(ResourceVersion, rid) if rid else None
    if not rv:
        return None
    # v3.5.23：指定作品时本地线路必须属于该作品且同空间
    if work_id is not None and rv.work_id != work_id:
        return None
    _rv_work = session.get(Work, rv.work_id)
    if _rv_work is not None and not _mode_allows_work(_rv_work, session):
        return None
    return build_local_upstream_url(
        session, str(rv.source_id), rv.emby_item_id, rv.media_source_id, rv.container or "mkv")


@router.api_route("/Videos/{item_id}/stream", methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
@router.api_route("/emby/Videos/{item_id}/stream", methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
@router.api_route("/Videos/{item_id}/stream.{ext}", methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
@router.api_route("/emby/Videos/{item_id}/stream.{ext}", methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
@router.api_route("/Videos/{item_id}/original.{ext}", methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
@router.api_route("/emby/Videos/{item_id}/original.{ext}", methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
async def video_stream(request: Request, item_id: str, ext: str = "mkv",
                       MediaSourceId: str = Query(default="")):
    """播放流入口：支持智能（局域网代理/远程302）/流式代理/302直连三模式，均内置四级缓存失效自愈闭环与真实设备透传。"""
    client_identity = parse_emby_client_identity(
        request.headers.get("x-emby-authorization") or request.headers.get("authorization") or ""
    )
    req_host = (request.headers.get("host") or request.url.hostname or "").split(":", 1)[0].strip()
    def _candidates_sync():
        candidates: List[str] = []
        cand_meta_by_url: Dict[str, Dict[str, Any]] = {}
        fallback_302 = ""
        work_ref: Optional[uuid.UUID] = None
        ep_ref: Optional[uuid.UUID] = None
        use_proxy = True
        stream_network = "lan"
        stream_mode = "smart"
        with Session() as s:
            _assert_mode_allows_item(s, item_id)
            ps = get_provider_settings(s)
            use_proxy, stream_network, stream_mode = _stream_transport_decision(ps, request)
            w, ep = _resolve_work_and_ep(s, item_id)
            if not w:
                # v3.5.23：条目不存在/跨空间一律 404，不再凭 MediaSourceId
                # 缓存键取任意作品的流（选线校验空间归属）
                raise HTTPException(status_code=404, detail="item not found")
            # v3.5.23 本地线路必须属于本作品：常规条目 + AV 的 local_
            # MediaSourceId 此前可直接播 AV
            local_url = _local_candidate_url(s, MediaSourceId, work_id=w.work_id)
            if local_url:
                candidates.append(local_url)
            # 优先线路键必须绑定本作品，无绑定/跨作品键忽略（只作排序提示）
            _pref_key = MediaSourceId
            if _pref_key and not _pref_key.startswith("local_"):
                _pmeta = lookup_stream_meta(_pref_key)
                _pwid = str(_pmeta.get("work_id") or "").replace("-", "")
                if _pwid != w.work_id.hex:
                    _pref_key = ""
            if w:
                work_ref = w.work_id
                if ep is None and _player_is_series(w):
                    ep = _representative_episode(s, w)
                if ep:
                    ep_ref = ep.episode_id
                if use_proxy:
                    for _key, url, _meta in ordered_stream_candidates(
                            s, w, preferred_stream_key=_pref_key, episode=ep, client_identity=client_identity):
                        if url not in candidates:
                            candidates.append(url)
                            cand_meta_by_url[url] = _meta
                else:
                    fallback_302 = pick_healthy_stream_url(
                        s, w, preferred_stream_key=_pref_key, episode=ep,
                        client_identity=client_identity, req_host=req_host) or ""
        return candidates, cand_meta_by_url, fallback_302, work_ref, ep_ref, use_proxy, stream_network, stream_mode
    (candidates, cand_meta_by_url, fallback_302, work_ref, ep_ref,
     use_proxy, stream_network, stream_mode) = await run_in_threadpool(_candidates_sync)
    if not use_proxy:
        target_url = fallback_302 or (candidates[0] if candidates else "")
        if not target_url:
            raise HTTPException(status_code=404, detail="stream url unavailable")
        if "{host}" in target_url:
            target_url = target_url.replace("{host}", req_host or "192.168.1.100")
        # 本地归档源服务端地址（host.docker.internal/localhost）播放器不可达：
        # 302 时换成播放器实际连接的主机（局域网/Tailscale IP），端口保留上游端口。
        _parts = urllib.parse.urlparse(target_url)
        if _parts.hostname in ("host.docker.internal", "localhost", "127.0.0.1") and req_host:
            _netloc = req_host + (f":{_parts.port}" if _parts.port else "")
            target_url = urllib.parse.urlunparse(_parts._replace(netloc=_netloc))
        # v2.5.23：302 保留但不暴露供源 token——含凭据直链换不透明代理键
        from ..services.stream_redirect import redirect_target as _redir_target
        from ..db.session import EMBY_MODE_SLUGS as _SLUGS, get_emby_mode_override as _gmo
        try:
            _loc = _redir_target(target_url, ext=ext, mode_slug=_SLUGS.get(_gmo() or ""))
        except ValueError:
            raise HTTPException(status_code=502, detail="stream unavailable")
        resp = RedirectResponse(url=_loc, status_code=302)
        resp.headers["X-VL-Stream-Transport"] = "redirect_302"
        resp.headers["X-VL-Stream-Network"] = stream_network
        resp.headers["X-VL-Stream-Mode"] = stream_mode
        return resp
    if not candidates:
        raise HTTPException(status_code=404, detail="stream url unavailable")
    try:
        resp = await _proxy_upstream(request, candidates, filename=f"stream.{ext}")
        resp.headers["X-VL-Stream-Transport"] = "proxy"
        resp.headers["X-VL-Stream-Network"] = stream_network
        resp.headers["X-VL-Stream-Mode"] = stream_mode
        return resp
    except HTTPException as exc:
        # 第 3 级自愈（代理模式）：若缓存候选全部 404/410/5xx，自动实时全服重查一次并重试转发
        if work_ref and exc.status_code in (404, 410, 502, 503):
            def _fresh_sync():
                fresh_cands: List[str] = []
                with Session() as s:
                    w2 = s.get(Work, work_ref)
                    ep2 = s.get(Episode, ep_ref) if ep_ref else None
                    if w2:
                        for _k, url, _m in ordered_stream_candidates(
                            s, w2, preferred_stream_key="", episode=ep2,
                            client_identity=client_identity, force_refresh=True
                        ):
                            if url not in fresh_cands:
                                fresh_cands.append(url)
                return fresh_cands
            fresh_cands = await run_in_threadpool(_fresh_sync)
            if fresh_cands:
                return await _proxy_upstream(request, fresh_cands, filename=f"stream.{ext}")
        raise


@router.api_route("/StreamProxy/{key}", methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
@router.api_route("/emby/StreamProxy/{key}", methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
@router.api_route("/StreamProxy/{key}/{filename}", methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
@router.api_route("/emby/StreamProxy/{key}/{filename}", methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
async def stream_proxy(request: Request, key: str, filename: str = ""):
    """不透明代理键入口：HLS 主清单/分片/外挂字幕统一经虚拟服转发。

    v3.5.23 空间归属校验：代理键登记时绑定空间（vl_mode）与条目，
    跨空间使用一律 404（常规 token + AV 代理键此前可直接取流）。
    """
    meta = lookup_stream_meta(key)
    upstream = lookup_stream_url(key)
    if not upstream:
        raise HTTPException(status_code=404, detail="proxy stream expired")
    _bound_mode = str(meta.get("vl_mode") or "")
    _bound_item = str(meta.get("item_id") or meta.get("work_id") or "")
    def _check_sync():
        with Session() as s:
            _eff = _effective_midnight_mode(s)
            if _bound_item:
                _assert_mode_allows_item(s, _bound_item)
            if _bound_mode in ("living_room", "midnight_only", "av_only") \
                    and _eff != _bound_mode:
                raise HTTPException(status_code=404, detail="proxy stream expired")
            if _bound_mode == "normal" and _eff == "av_only":
                raise HTTPException(status_code=404, detail="proxy stream expired")
            if _bound_mode == "av_only" and _eff == "normal":
                raise HTTPException(status_code=404, detail="proxy stream expired")
    await run_in_threadpool(_check_sync)
    return await _proxy_upstream(request, [upstream], filename=filename)


@router.api_route("/Videos/{item_id}/{media_source_id}/Subtitles/{index}/Stream.{fmt}",
                  methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
@router.api_route("/emby/Videos/{item_id}/{media_source_id}/Subtitles/{index}/Stream.{fmt}",
                  methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])
async def subtitle_stream(request: Request, item_id: str, media_source_id: str,
                          index: int, fmt: str = "srt"):
    """Emby 标准字幕流入口代理到供源（M1 强制反查 item_id 与 media_source_id 空间归属）。"""
    def _subtitle_sync():
        upstream = ""
        with Session() as s:
            # 1. 强校验 item_id 空间归属（跨空间直接 404）
            _assert_mode_allows_item(s, item_id, force=True)
            _sub_w, _sub_ep = _resolve_work_and_ep(s, item_id)
            if not _sub_w:
                raise HTTPException(status_code=404, detail="item not found")
            # 2. 若 media_source_id 指向本地 ResourceVersion，强反查其 Work 空间归属
            if str(media_source_id or "").startswith("local_"):
                rid = _parse_uuid_hex(media_source_id[len("local_"):])
                rv_chk = s.get(ResourceVersion, rid) if rid else None
                if rv_chk is not None:
                    w_chk = s.get(Work, rv_chk.work_id)
                    # v3.5.23：本地线路必须属于本作品且同空间
                    if rv_chk.work_id != _sub_w.work_id or not _mode_allows_work(w_chk, s):
                        raise HTTPException(status_code=404, detail="item not found")
            else:
                rv_by_msid = s.scalar(
                    select(ResourceVersion).where(ResourceVersion.media_source_id == media_source_id)
                )
                if rv_by_msid is not None:
                    w_chk = s.get(Work, rv_by_msid.work_id)
                    if rv_by_msid.work_id != _sub_w.work_id or not _mode_allows_work(w_chk, s):
                        raise HTTPException(status_code=404, detail="item not found")
                _ms_meta = lookup_stream_meta(media_source_id)
                _ms_wid = str(_ms_meta.get("work_id") or "").replace("-", "")
                if _ms_wid and _ms_wid != _sub_w.work_id.hex:
                    raise HTTPException(status_code=404, detail="item not found")

            job = provider_credentials_for_stream(s, media_source_id)
            if job:
                qs = urllib.parse.urlencode({"api_key": job["token"], **({"UserId": job["user_id"]} if job.get("user_id") else {})})
                upstream = (
                    f"{job['base_url']}/emby/Videos/{job['remote_item_id']}/"
                    f"{job['remote_media_source_id']}/Subtitles/{index}/Stream.{fmt}?{qs}")
            else:
                local_url = _local_candidate_url(s, media_source_id, work_id=_sub_w.work_id)
                if local_url:
                    rid = _parse_uuid_hex(media_source_id[len("local_"):])
                    rv = s.get(ResourceVersion, rid) if rid else None
                    job2 = prepare_local_transcode_job(
                        s, str(rv.source_id), rv.emby_item_id, rv.media_source_id) if rv else None
                    if job2:
                        qs = urllib.parse.urlencode({"api_key": job2["token"], **({"UserId": job2["user_id"]} if job2.get("user_id") else {})})
                        upstream = (
                            f"{job2['base_url']}/emby/Videos/{job2['remote_item_id']}/"
                            f"{job2['remote_media_source_id']}/Subtitles/{index}/Stream.{fmt}?{qs}")
        return upstream
    upstream = await run_in_threadpool(_subtitle_sync)
    if not upstream:
        raise HTTPException(status_code=404, detail="subtitle unavailable")
    return await _proxy_upstream(request, [upstream], filename=f"subtitle.{fmt}")


# v2.5.48 阶段 2：回调注册（perf_cache 不再反向 import 本模块）。
def _warm_emby_views_caches() -> None:
    from ..db.session import (EMBY_USER_ID, reset_emby_mode_override,
                              set_emby_mode_override)
    try:  # v3.5.16 预热人物索引，收藏页首开不冷扫全表
        with Session() as _ps:
            _person_index(_ps)
    except Exception:
        pass
    for _mmode in ("living_room", "normal", "midnight_only", "av_only"):  # v3.5.13 预热补 AV
        _tok = set_emby_mode_override(_mmode)
        try:
            user_views(EMBY_USER_ID)
            items_counts()
        finally:
            reset_emby_mode_override(_tok)


register_cache_invalidator("root_boxsets", clear_root_boxsets_cache)
register_warm_hook("emby_views", _warm_emby_views_caches)
