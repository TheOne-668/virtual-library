"""智能规则片单统一求值引擎与场景推荐模板市场（v2.1.0）。

Web 管理台片库筛选、实时参数预览、推荐模板与 Vidora/Emby 协议层「我的片单」全部共用本模块，
确保两端口径 100% 一致，且支持常规 / 午夜安全隔离。
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import select

from ..models.schema import CollectionItem, Work
from .classifier import category_top_group, midnight_quality_tier, work_matches_decade, work_region_code

REGION_LABELS = {
    "cn": "大陆",
    "hktw": "港台",
    "western": "欧美",
    "kr": "韩国",
    "jp": "日本",
    "sea": "东南亚",
    "west": "欧美",
    "other": "其他地区",
}
DECADE_LABELS = {
    "2020s": "2020s",
    "2010s": "2010s",
    "2000s": "2000s",
    "1990s": "90年代",
    "90s": "90年代",
    "classic": "经典<90",
}
WATCHED_LABELS = {
    "unwatched": "仅未看",
    "watched": "仅已看",
    "watching": "仅在看",
}
SORT_LABELS = {
    "rating": "按公共分",
    "my_rating": "按个人分",
    "year": "按年份",
    "recent": "按最新入库",
    "runtime": "按片长短→长",
    "diff": "按个人反差",
    "stale_played": "按久未重温",
    "random": "随机探索",
}

SMART_PLAYLIST_TEMPLATES: List[Dict[str, Any]] = [
    {
        "template_key": "tpl_playable_high",
        "name": "可播高分未看",
        "tagline": "随时能秒播的口碑佳作",
        "midnight_only": False,
        "rule": {
            "watched_status": "unwatched",
            "only_playable": True,
            "min_rating": 7.8,
            "sort_by": "rating",
            "limit": 100,
        },
    },
    {
        "template_key": "tpl_4k_unwatched",
        "name": "4K 音画试机",
        "tagline": "高码率 4K 未看，挑一部试机",
        "midnight_only": False,
        "rule": {
            "watched_status": "unwatched",
            "only_4k": True,
            "only_playable": True,
            "sort_by": "rating",
            "limit": 100,
        },
    },
    {
        "template_key": "tpl_bedtime_movie",
        "name": "睡前轻观影",
        "tagline": "105 分钟内紧凑好片，不熬夜",
        "midnight_only": False,
        "rule": {
            "top_group": "电影",
            "watched_status": "unwatched",
            "max_runtime_min": 105,
            "min_rating": 7.5,
            "sort_by": "rating",
            "limit": 80,
        },
    },
    {
        "template_key": "tpl_hktw_classic",
        "name": "港台经典怀旧",
        "tagline": "黄金年代港台佳片合集",
        "midnight_only": False,
        "rule": {
            "top_group": "电影",
            "region": "hktw",
            "year_min": 1980,
            "year_max": 2009,
            "min_rating": 7.2,
            "sort_by": "rating",
            "limit": 100,
        },
    },
    {
        "template_key": "tpl_my_hall",
        "name": "私人高分殿堂",
        "tagline": "个人打 9–10 分的心头挚爱",
        "midnight_only": False,
        "rule": {
            "min_personal_rating": 9,
            "sort_by": "my_rating",
            "limit": 0,
        },
    },
    {
        "template_key": "tpl_hidden_gem",
        "name": "私藏反差神作",
        "tagline": "大众分不高，但我真心喜欢",
        "midnight_only": False,
        "rule": {
            "min_personal_rating": 8,
            "min_diff_vs_public": 1.0,
            "sort_by": "diff",
            "limit": 60,
        },
    },
    {
        "template_key": "tpl_long_no_rewatch",
        "name": "久违的老神作",
        "tagline": "值得重刷且久未回看的经典",
        "midnight_only": False,
        "rule": {
            "only_rewatch": True,
            "min_days_since_played": 90,
            "sort_by": "stale_played",
            "limit": 60,
        },
    },
    {
        "template_key": "tpl_midnight_art",
        "name": "午夜艺术精选",
        "tagline": "高分质感艺术情色专区",
        "midnight_only": True,
        "rule": {
            "top_group": "午夜剧场",
            "midnight_tier": "art",
            "sort_by": "rating",
            "limit": 100,
        },
    },
    # v2.3.57 老板 2026-12-15 13:05：多推荐一些。命中数按库内实时算，<5 部不推（routes 层过滤）。
    {"template_key": "tpl_high_score", "name": "高分精选", "tagline": "公评 8.5 分以上口碑天花板", "midnight_only": False,
     "rule": {"min_rating": 8.5, "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_cn_movie", "name": "大陆华语精选", "tagline": "大陆华语电影高分之选", "midnight_only": False,
     "rule": {"top_group": "电影", "region": "cn", "min_rating": 7.5, "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_jp_pick", "name": "日本精选", "tagline": "日本影视高分精选", "midnight_only": False,
     "rule": {"region": "jp", "min_rating": 7.5, "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_kr_pick", "name": "韩国精选", "tagline": "韩国影视高分精选", "midnight_only": False,
     "rule": {"region": "kr", "min_rating": 7.5, "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_western_pick", "name": "欧美精选", "tagline": "欧美电影 8 分以上佳作", "midnight_only": False,
     "rule": {"top_group": "电影", "region": "western", "min_rating": 8.0, "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_anim_pick", "name": "动漫精选", "tagline": "国漫日漫欧美动漫高分合集", "midnight_only": False,
     "rule": {"top_group": "动漫", "min_rating": 7.5, "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_doc_pick", "name": "纪录片精选", "tagline": "值得静下心看的纪录片", "midnight_only": False,
     "rule": {"top_group": "纪录片", "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_tv_high", "name": "电视剧高分", "tagline": "8 分以上剧集追起来", "midnight_only": False,
     "rule": {"top_group": "电视剧", "min_rating": 8.0, "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_90s_classic", "name": "90年代经典", "tagline": "黄金九十年代电影回望", "midnight_only": False,
     "rule": {"top_group": "电影", "decade": "1990s", "min_rating": 7.5, "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_hdr_pick", "name": "杜比/HDR 精选", "tagline": "杜比视界与 HDR 画质盛宴", "midnight_only": False,
     "rule": {"quality_tier": "hdr_dv", "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_midnight_high", "name": "午夜高分精选", "tagline": "午夜剧场公评 7.5 分以上", "midnight_only": True,
     "rule": {"top_group": "午夜剧场", "min_rating": 7.5, "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_midnight_adult", "name": "午夜感官精选", "tagline": "感官三级专区高分之选", "midnight_only": True,
     "rule": {"top_group": "午夜剧场", "midnight_tier": "adult", "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_midnight_kr", "name": "午夜 · 韩国精选", "tagline": "韩国午夜作品精选", "midnight_only": True,
     "rule": {"top_group": "午夜剧场", "region": "kr", "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_midnight_jp", "name": "午夜 · 日本精选", "tagline": "日本午夜作品精选", "midnight_only": True,
     "rule": {"top_group": "午夜剧场", "region": "jp", "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_midnight_hktw", "name": "午夜 · 港台精选", "tagline": "港台午夜作品精选", "midnight_only": True,
     "rule": {"top_group": "午夜剧场", "region": "hktw", "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_midnight_sea", "name": "午夜 · 东南亚精选", "tagline": "东南亚午夜作品精选", "midnight_only": True,
     "rule": {"top_group": "午夜剧场", "region": "sea", "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_midnight_western", "name": "午夜 · 欧美精选", "tagline": "欧美午夜作品精选", "midnight_only": True,
     "rule": {"top_group": "午夜剧场", "region": "western", "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_midnight_other", "name": "午夜 · 其他地区精选", "tagline": "其他地区午夜作品精选", "midnight_only": True,
     "rule": {"top_group": "午夜剧场", "region": "other", "sort_by": "rating", "limit": 100}},
    {"template_key": "tpl_midnight_cn", "name": "午夜 · 大陆精选", "tagline": "大陆午夜作品精选", "midnight_only": True,
     "rule": {"top_group": "午夜剧场", "region": "cn", "sort_by": "rating", "limit": 100}},
]


def normalize_smart_rule(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    r = dict(raw or {})
    top_group = str(r.get("top_group") or r.get("category") or "").strip()
    region = str(r.get("region") or "").strip().lower()
    if region == "west":
        region = "western"
    decade = str(r.get("decade") or "").strip()
    if decade == "90s":
        decade = "1990s"
    watched_status = str(r.get("watched_status") or "").strip()
    if watched_status not in ("", "unwatched", "watched", "watching"):
        watched_status = ""
    midnight_tier = str(r.get("midnight_tier") or "").strip()
    if midnight_tier not in ("", "art", "adult"):
        midnight_tier = ""
    sort_by = str(r.get("sort_by") or "rating").strip()
    if sort_by not in SORT_LABELS:
        sort_by = "rating"

    def _opt_int(val, lo=0, hi=9999) -> Optional[int]:
        if val in (None, "", 0, "0"):
            return None
        try:
            n = int(float(val))
            return max(lo, min(hi, n))
        except Exception:
            return None

    def _opt_float(val, lo=-10.0, hi=10.0) -> Optional[float]:
        if val in (None, ""):
            return None
        try:
            f = float(val)
            return round(max(lo, min(hi, f)), 1)
        except Exception:
            return None

    min_rating = 0.0
    try:
        min_rating = round(max(0.0, min(10.0, float(r.get("min_rating") or 0))), 1)
    except Exception:
        min_rating = 0.0

    min_personal = 0
    try:
        min_personal = max(0, min(10, int(float(r.get("min_personal_rating") or 0))))
    except Exception:
        min_personal = 0

    limit = 0
    try:
        limit = max(0, min(500, int(float(r.get("limit") or 0))))
    except Exception:
        limit = 0

    return {
        "top_group": top_group,
        "region": region,
        "decade": decade,
        "year_min": _opt_int(r.get("year_min"), 1900, 2100),
        "year_max": _opt_int(r.get("year_max"), 1900, 2100),
        "watched_status": watched_status,
        "only_4k": bool(r.get("only_4k")),
        "quality_tier": str(r.get("quality_tier") or "").strip(),  # "" | 4k | hdr_dv | 1080p | low_res
        "only_playable": bool(r.get("only_playable")),
        "only_anim": bool(r.get("only_anim")),
        "only_favorite": bool(r.get("only_favorite")),
        "only_rewatch": bool(r.get("only_rewatch")),
        "min_rating": min_rating,
        "min_personal_rating": min_personal,
        "min_diff_vs_public": _opt_float(r.get("min_diff_vs_public"), -10.0, 10.0),
        "max_runtime_min": _opt_int(r.get("max_runtime_min"), 10, 600),
        "min_days_since_played": _opt_int(r.get("min_days_since_played"), 1, 3650),
        "midnight_tier": midnight_tier,
        "sort_by": sort_by,
        "limit": limit,
    }


def summarize_smart_rule(rule: Dict[str, Any]) -> str:
    r = normalize_smart_rule(rule)
    parts: List[str] = []
    if r["top_group"]:
        parts.append(r["top_group"])
    if r["region"]:
        parts.append(REGION_LABELS.get(r["region"], r["region"]))
    if r["year_min"] or r["year_max"]:
        parts.append(f"{r['year_min'] or ''}–{r['year_max'] or ''}")
    elif r["decade"]:
        parts.append(DECADE_LABELS.get(r["decade"], r["decade"]))
    if r["watched_status"]:
        parts.append(WATCHED_LABELS[r["watched_status"]])
    if r["quality_tier"] == "hdr_dv":
        parts.append("杜比/HDR")
    elif r["quality_tier"] == "4k" or r["only_4k"]:
        parts.append("4K")
    elif r["quality_tier"] == "1080p":
        parts.append("1080p")
    elif r["quality_tier"] == "low_res":
        parts.append("非4K/待洗版")
    if r["only_playable"]:
        parts.append("有源可播")
    if r["only_anim"]:
        parts.append("动画")
    if r["only_favorite"]:
        parts.append("已收藏")
    if r["only_rewatch"]:
        parts.append("百看不厌")
    if r["min_rating"] > 0:
        parts.append(f"公评≥{r['min_rating']}")
    if r["min_personal_rating"] > 0:
        parts.append(f"个人≥{r['min_personal_rating']}分")
    if r["min_diff_vs_public"] is not None:
        parts.append(f"高于公评≥{r['min_diff_vs_public']}")
    if r["max_runtime_min"]:
        parts.append(f"≤{r['max_runtime_min']}分钟")
    if r["min_days_since_played"]:
        parts.append(f"≥{r['min_days_since_played']}天未看")
    if r["midnight_tier"]:
        parts.append("艺术情色" if r["midnight_tier"] == "art" else "感官三级")
    if r["limit"] > 0:
        parts.append(f"前{r['limit']}部")
    return " · ".join(parts) or "动态智能规则"


def _work_is_playable(w: Work) -> bool:
    if w.asset_status == "owned":
        return True
    m = w.meta_json or {}
    if m.get("provider_availability") == "available":
        return True
    cache = m.get("provider_streams_cache")
    if isinstance(cache, dict):
        for entry in cache.values():
            if isinstance(entry, dict) and (entry.get("streams") or []):
                return True
    return False


def _work_runtime_min(w: Work) -> Optional[int]:
    m = w.meta_json or {}
    ticks = int(m.get("runtime_ticks") or 0)
    if ticks > 0:
        return max(1, int(round(ticks / 600_000_000)))
    rt_min = int(m.get("runtime_minutes") or m.get("runtime") or 0)
    return rt_min if rt_min > 0 else None


def _smart_work_features(works: List[Work], rules: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """批量求值前每部只算一次派生特征（大类/地区/画质/可播/片长）。

    模板市场 20+ 条规则逐条扫全库时，地区判定与 meta 解析不再重复 20+ 次。"""
    need_region = any(r.get("region") for r in rules)
    need_quality = any(r.get("quality_tier") or r.get("only_4k") for r in rules)
    need_playable = any(r.get("only_playable") for r in rules)
    need_runtime = any(r.get("max_runtime_min") or r.get("sort_by") == "runtime" for r in rules)
    feats: Dict[int, Dict[str, Any]] = {}
    for w in works:
        is_mid = (w.primary_category == "午夜剧场")
        f: Dict[str, Any] = {
            "is_mid": is_mid,
            "top_group": category_top_group(w.primary_category or "", w.media_type),
        }
        if need_region:
            f["region"] = work_region_code(w, midnight=is_mid)
        if need_quality:
            bq = f"{w.best_quality or ''} {(w.meta_json or {}).get('provider_best_quality') or ''}".upper()
            f["is_4k"] = ("2160" in bq) or ("4K" in bq)
            f["is_hdr"] = any(k in bq for k in ("DV", "DOLBY", "HDR", "HLG"))
            f["is_1080"] = "1080" in bq
        if need_playable:
            f["playable"] = _work_is_playable(w)
        if need_runtime:
            f["runtime_min"] = _work_runtime_min(w)
        feats[id(w)] = f
    return feats


def eval_smart_playlist_works_batch(
    session,
    works: List[Work],
    raw_rules: List[Dict[str, Any]],
) -> List[List[Work]]:
    """多条规则一次预计算特征后批量求值（模板市场/智能片单列表专用）。"""
    rules = [normalize_smart_rule(r or {}) for r in raw_rules]
    if not rules:
        return []
    feats = _smart_work_features(works, rules)
    curated = None
    if any(r["midnight_tier"] for r in rules):
        from .collection_identity import resolve_collection
        col = resolve_collection(session, name_prefix="情色高分")
        curated = (set(session.scalars(
            select(CollectionItem.work_id).where(
                CollectionItem.collection_id == col.collection_id)).all())
            if col else set())
    return [
        eval_smart_playlist_works(session, works, r,
                                  curated_erotic_ids=curated, _features=feats)
        for r in rules
    ]


def eval_smart_playlist_works(
    session,
    works: List[Work],
    raw_rule: Dict[str, Any],
    curated_erotic_ids: Optional[Set] = None,
    _features: Optional[Dict[int, Dict[str, Any]]] = None,
) -> List[Work]:
    """统一求值入口：支持全部 18 项动态规则参数 + 8 种排序 + 上限截断。"""
    r = normalize_smart_rule(raw_rule)
    allow_midnight = (r["top_group"] == "午夜剧场") or bool(r["midnight_tier"])

    if r["midnight_tier"] and curated_erotic_ids is None:
        from .collection_identity import resolve_collection
        col = resolve_collection(session, name_prefix="情色高分")
        if col:
            curated_erotic_ids = set(
                session.scalars(select(CollectionItem.work_id).where(CollectionItem.collection_id == col.collection_id)).all()
            )
        else:
            curated_erotic_ids = set()

    from .classifier import is_av_visible, is_midnight_visible

    now = datetime.now(timezone.utc)
    out: List[Work] = []

    for w in works:
        if is_av_visible(w) or (getattr(w, "review_status", "") or "confirmed") == "pending":
            continue  # C1/C2/C21：智能片单严禁混入 AV 与未确认 pending 作品
        feat = _features.get(id(w)) if _features else None
        is_mid = feat["is_mid"] if feat else is_midnight_visible(w)
        if not allow_midnight and is_mid:
            continue
        if r["top_group"]:
            top_group = feat["top_group"] if feat else category_top_group(
                w.primary_category or "", w.media_type)
            if top_group != r["top_group"]:
                continue
        if r["region"]:
            region = feat.get("region") if feat else work_region_code(w, midnight=is_mid)
            if region != r["region"]:
                continue
        if r["year_min"] or r["year_max"]:
            if not w.year:
                continue
            if r["year_min"] and w.year < r["year_min"]:
                continue
            if r["year_max"] and w.year > r["year_max"]:
                continue
        elif r["decade"] and not work_matches_decade(w.year, r["decade"]):
            continue

        ws = r["watched_status"]
        if ws == "unwatched":
            if w.is_played or (w.playback_position_ticks or 0) > 0:
                continue
        elif ws == "watched":
            if not w.is_played:
                continue
        elif ws == "watching":
            if w.is_played or (w.playback_position_ticks or 0) <= 0:
                continue

        qt = r["quality_tier"] or ("4k" if r["only_4k"] else "")
        if qt:
            if feat and "is_4k" in feat:
                is_4k, is_hdr, is_1080 = feat["is_4k"], feat["is_hdr"], feat["is_1080"]
            else:
                bq = f"{w.best_quality or ''} {(w.meta_json or {}).get('provider_best_quality') or ''}".upper()
                is_4k = ("2160" in bq) or ("4K" in bq)
                is_hdr = any(k in bq for k in ("DV", "DOLBY", "HDR", "HLG"))
                is_1080 = "1080" in bq
            if qt == "4k" and not is_4k:
                continue
            if qt == "hdr_dv" and not is_hdr:
                continue
            if qt == "1080p" and (is_4k or not is_1080):
                continue
            if qt == "low_res" and is_4k:
                continue

        if r["only_playable"]:
            playable = feat.get("playable") if feat else _work_is_playable(w)
            if not playable:
                continue

        if r["only_anim"] and w.primary_category not in ("动画电影", "国漫", "日漫", "欧美动漫"):
            continue

        # only_favorite 判个人化后的 w.is_favorite（快照已按当前用户 overlay；
        # 超级管理员为存量字段）。不再读共享 Favorite 表，避免普通用户命中超管收藏。
        if r["only_favorite"]:
            from .watch_queue import is_loved_favorite as _is_loved
            if not _is_loved(w):
                continue

        if r["only_rewatch"]:
            is_rw = bool(w.rewatch_worthy) or (int(w.personal_rating or 0) >= 9)
            if not is_rw:
                continue

        if r["min_rating"] > 0 and float(w.rating or 0) < r["min_rating"]:
            continue

        pr = int(w.personal_rating or 0)
        if r["min_personal_rating"] > 0 and pr < r["min_personal_rating"]:
            continue

        if r["min_diff_vs_public"] is not None:
            if pr <= 0 or not w.rating:
                continue
            if (pr - float(w.rating)) < r["min_diff_vs_public"]:
                continue

        if r["max_runtime_min"]:
            rt = feat.get("runtime_min") if feat and "runtime_min" in feat else _work_runtime_min(w)
            if rt is None or rt > r["max_runtime_min"]:
                continue

        if r["min_days_since_played"]:
            lp = w.last_played_at
            if lp is not None:
                if lp.tzinfo is None:
                    lp = lp.replace(tzinfo=timezone.utc)
                if (now - lp) < timedelta(days=r["min_days_since_played"]):
                    continue

        if r["midnight_tier"]:
            if not is_mid:
                continue
            tier = midnight_quality_tier(w, curated_erotic_ids or set())
            if tier != r["midnight_tier"]:
                continue

        out.append(w)

    sb = r["sort_by"]
    if sb == "random":
        random.shuffle(out)
    elif sb == "my_rating":
        out.sort(key=lambda w: (-(w.personal_rating or 0), -(w.rating or 0), -(w.year or 0)))
    elif sb == "year":
        out.sort(key=lambda w: (-(w.year or 0), -(w.rating or 0)))
    elif sb == "recent":
        out.sort(key=lambda w: (w.last_seen_at or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
    elif sb == "runtime":
        def _rt(w):
            if _features:
                f = _features.get(id(w))
                if f is not None and "runtime_min" in f:
                    return f["runtime_min"]
            return _work_runtime_min(w)
        out.sort(key=lambda w: (_rt(w) or 9999, -(w.rating or 0)))
    elif sb == "diff":
        out.sort(key=lambda w: (-((w.personal_rating or 0) - float(w.rating or 0)), -(w.personal_rating or 0)))
    elif sb == "stale_played":
        out.sort(key=lambda w: (w.last_played_at or datetime.min.replace(tzinfo=timezone.utc)))
    else:  # rating
        out.sort(key=lambda w: (-(w.rating or 0), -(w.personal_rating or 0), -(w.year or 0)))

    if r["limit"] > 0:
        out = out[: r["limit"]]
    return out
