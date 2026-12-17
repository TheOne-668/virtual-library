"""Virtual Library 日常使用层纯逻辑：待观看队列、智能片单规则、自然语言找片。

全部为纯函数（鸭子类型读 Work 字段），便于离线单测，不触碰数据库与网络。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .classifier import REGION_CODE_LABELS, work_region_code

GENRE_ALIASES = {
    "悬疑": ("悬疑", "mystery", "thriller", "惊悚"),
    "科幻": ("科幻", "science fiction", "sci-fi"),
    "喜剧": ("喜剧", "comedy"),
    "爱情": ("爱情", "romance"),
    "动作": ("动作", "action"),
    "犯罪": ("犯罪", "crime"),
    "恐怖": ("恐怖", "horror"),
    "动画": ("动画", "animation"),
    "纪录": ("纪录", "documentary"),
    "战争": ("战争", "war"),
    "历史": ("历史", "history"),
    "家庭": ("家庭", "family"),
    "剧情": ("剧情", "drama"),
    "奇幻": ("奇幻", "fantasy"),
    "冒险": ("冒险", "adventure"),
}
REGION_ALIASES = {
    "日本": ("japan", "日本", "jp"),
    "韩国": ("south korea", "korea", "韩国", "kr"),
    "香港": ("hong kong", "香港", "hk"),
    "日韩": ("japan", "south korea", "korea", "日本", "韩国"),
    "华语": ("china", "hong kong", "taiwan", "中国", "香港", "台湾"),
    "欧美": ("united states", "usa", "france", "italy", "germany", "spain", "uk", "美国", "法国"),
}


def _meta(work: Any) -> dict:
    m = getattr(work, "meta_json", None)
    return m if isinstance(m, dict) else {}


def runtime_minutes(work: Any) -> Optional[int]:
    ticks = _meta(work).get("runtime_ticks")
    try:
        ticks = int(ticks or 0)
    except (TypeError, ValueError):
        ticks = 0
    if ticks > 0:
        return max(1, round(ticks / 600_000_000))
    return None


def work_year(work: Any) -> Optional[int]:
    y = getattr(work, "year", None)
    if y:
        try:
            y = int(y)
            if 1800 < y < 2200:
                return y
        except (TypeError, ValueError):
            pass
    pd = str(_meta(work).get("premiere_date") or "")
    m = re.match(r"(\d{4})-", pd)
    if m:
        y = int(m.group(1))
        if 1800 < y < 2200:
            return y
    return None


def _genre_hit(work: Any, genre: str) -> bool:
    keys = GENRE_ALIASES.get(genre, (genre.lower(),))
    gs = [str(g).lower() for g in (getattr(work, "genres", None) or [])]
    return any(any(k in g for k in keys) for g in gs)


def _origin_hit(work: Any, region: str) -> bool:
    # 地区标签与全库归类同口径（含自动修复保护），如大陆/港台/东南亚/欧美。
    if region in REGION_CODE_LABELS.values():
        return REGION_CODE_LABELS[work_region_code(work, midnight=getattr(work, "primary_category", "") == "午夜剧场")] == region
    if region == "香港":
        return work_region_code(work) == "hktw"
    if region == "华语":
        return work_region_code(work) in ("cn", "hktw")
    if region == "日韩":
        return work_region_code(work) in ("jp", "kr")
    keys = REGION_ALIASES.get(region, (region.lower(),))
    origins = [str(c).lower() for c in (getattr(work, "origin_country", None) or [])]
    if any(any(k == o or k in o for k in keys) for o in origins):
        return True
    if getattr(work, "sub_category", "") == region:
        return True
    cat = getattr(work, "primary_category", "") or ""
    return region in cat


def _rule_float(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _rule_int(v: Any) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def evaluate_rule(work: Any, rule: Dict[str, Any], playable: Optional[bool] = None, watch_bucket: Optional[str] = None) -> bool:
    """智能片单动态规则求值。rule 为空视为全命中；坏规则值不命中、不崩（防毒丸规则打挂片单列表）。"""
    if not isinstance(rule, dict):
        return False
    if not rule:
        return True
    if rule.get("media_type") and getattr(work, "media_type", "") != rule["media_type"]:
        return False
    if rule.get("category") and getattr(work, "primary_category", "") != rule["category"]:
        return False
    if rule.get("sub_category") and getattr(work, "sub_category", "") != rule["sub_category"]:
        return False
    if rule.get("genre") and not _genre_hit(work, str(rule["genre"])):
        return False
    if rule.get("region") and not _origin_hit(work, str(rule["region"])):
        return False
    if rule.get("min_rating") is not None:
        r = getattr(work, "rating", None)
        mr = _rule_float(rule["min_rating"])
        if mr is None or r is None or float(r) < mr:
            return False
    if rule.get("max_runtime_minutes") is not None:
        rm = runtime_minutes(work)
        lim = _rule_int(rule["max_runtime_minutes"])
        if lim is None or rm is None or rm > lim:
            return False
    if rule.get("min_runtime_minutes") is not None:
        rm = runtime_minutes(work)
        lim = _rule_int(rule["min_runtime_minutes"])
        if lim is None or rm is None or rm < lim:
            return False
    if "played" in rule and bool(getattr(work, "is_played", False)) != bool(rule["played"]):
        return False
    if "favorite" in rule and bool(getattr(work, "is_favorite", False)) != bool(rule["favorite"]):
        return False
    y = work_year(work)
    yf = _rule_int(rule.get("year_from"))
    if rule.get("year_from") is not None and (yf is None or y is None or y < yf):
        return False
    yt = _rule_int(rule.get("year_to"))
    if rule.get("year_to") is not None and (yt is None or y is None or y > yt):
        return False
    dec = _rule_int(rule.get("decade"))
    if rule.get("decade") is not None and (dec is None or y is None or y // 10 * 10 != dec):
        return False
    if rule.get("quality_contains"):
        if str(rule["quality_contains"]).lower() not in str(getattr(work, "best_quality", "") or "").lower():
            return False
    if rule.get("personal_tag"):
        tags = getattr(work, "personal_tags", None) or []
        if str(rule["personal_tag"]) not in [str(t) for t in tags]:
            return False
    if rule.get("person"):
        people = _meta(work).get("people") or []
        names = [str(p.get("Name") or "") for p in people if isinstance(p, dict)]
        if not any(str(rule["person"]) in n for n in names):
            return False
    if "playable" in rule and playable is not None and bool(playable) != bool(rule["playable"]):
        return False
    if rule.get("watch_bucket"):
        want = str(rule["watch_bucket"])
        if want == "watching":
            ok = watch_bucket in ("watching", "caught_up")
        else:
            ok = watch_bucket == want
        if not ok:
            return False
    if "watching" in rule:
        # 观看中以集级派生分区为准；无分区信息时回退整剧进度
        if watch_bucket is not None:
            is_watching = watch_bucket in ("watching", "caught_up")
        else:
            is_watching = int(getattr(work, "playback_position_ticks", 0) or 0) > 0 and not bool(getattr(work, "is_played", False))
        if is_watching != bool(rule["watching"]):
            return False
    if rule.get("personal_min_rating") is not None:
        pr = getattr(work, "personal_rating", None)
        pmr = _rule_float(rule["personal_min_rating"])
        if pmr is None or pr is None or float(pr) < pmr:
            return False
    now = datetime.now(timezone.utc)
    if rule.get("recent_days") is not None:
        ls = getattr(work, "last_seen_at", None)
        try:
            rd = _rule_int(rule["recent_days"])
            if rd is None or ls is None or (now - ls).days > rd:
                return False
        except TypeError:
            return False
    if rule.get("favorite_age_days") is not None:
        fs = getattr(work, "first_seen_at", None)
        try:
            fad = _rule_int(rule["favorite_age_days"])
            if fad is None or fs is None or (now - fs).days < fad:
                return False
        except TypeError:
            return False
    return True


SMART_PRESETS: List[Dict[str, Any]] = [
    {"name": "高分未看", "description": "评分 8.0 以上且未观看", "rule": {"min_rating": 8.0, "played": False}},
    {"name": "经典必看", "description": "评分 8.5 以上的经典", "rule": {"min_rating": 8.5}},
    {"name": "可播高分未看", "description": "有实体源、评分 8.0 以上、未观看，今晚直接能看", "rule": {"min_rating": 8.0, "played": False, "playable": True}},
    {"name": "90 分钟内", "description": "片长不超过 90 分钟的未看电影", "rule": {"media_type": "movie", "max_runtime_minutes": 90, "played": False}},
    {"name": "两小时内佳片", "description": "两小时内、评分 7.5 以上的未看电影", "rule": {"media_type": "movie", "max_runtime_minutes": 120, "min_rating": 7.5, "played": False}},
    {"name": "4K 未看", "description": "2160p 画质且未观看", "rule": {"quality_contains": "2160", "played": False}},
    {"name": "杜比精选", "description": "带杜比视界的作品", "rule": {"quality_contains": "DV"}},
    {"name": "收藏待看", "description": "已收藏未观看（待观看队列）", "rule": {"favorite": True, "played": False}},
    {"name": "收藏久未看", "description": "收藏超过半年还没看", "rule": {"favorite": True, "played": False, "favorite_age_days": 180}},
    {"name": "在看待续", "description": "已开看未看完，接着看", "rule": {"watching": True}},
    {"name": "待观看队列", "description": "订阅/收藏/想看/手动追踪且未开看", "rule": {"watch_bucket": "queued"}},
    {"name": "观看中", "description": "已开看未看完（含等待更新）", "rule": {"watch_bucket": "watching"}},
    {"name": "最近入库未看", "description": "近 30 天入库且未观看", "rule": {"recent_days": 30, "played": False}},
    {"name": "无源想看", "description": "已收藏但暂无实体源的想看清单", "rule": {"favorite": True, "playable": False}},
    {"name": "日韩悬疑未看", "description": "日韩悬疑/惊悚，未观看", "rule": {"region": "日韩", "genre": "悬疑", "played": False}},
    {"name": "华语经典", "description": "华语地区评分 8.0 以上", "rule": {"region": "华语", "min_rating": 8.0}},
    {"name": "动画电影高分", "description": "动画电影评分 8.0 以上", "rule": {"category": "动画电影", "min_rating": 8.0}},
    {"name": "国漫追更", "description": "国漫未看完", "rule": {"category": "国漫", "played": False}},
    {"name": "日漫精选", "description": "日漫评分 8.0 以上", "rule": {"category": "日漫", "min_rating": 8.0}},
    {"name": "纪录片精选", "description": "纪录片评分 8.0 以上", "rule": {"category": "纪录片", "min_rating": 8.0}},
    {"name": "儿童家庭", "description": "儿童片与家庭题材", "rule": {"category": "儿童片"}},
    {"name": "演唱会现场", "description": "演唱会分类全部", "rule": {"category": "演唱会"}},
    {"name": "我的高分二刷", "description": "个人评分 8 分以上且已看，值得二刷", "rule": {"personal_min_rating": 8.0, "played": True}},
    {"name": "午夜·韩国", "description": "午夜剧场韩国地区", "rule": {"category": "午夜剧场", "sub_category": "韩国"}},
    {"name": "午夜·日本", "description": "午夜剧场日本地区", "rule": {"category": "午夜剧场", "sub_category": "日本"}},
    {"name": "午夜·港台", "description": "午夜剧场港台地区", "rule": {"category": "午夜剧场", "sub_category": "港台"}},
    {"name": "午夜·大陆", "description": "午夜剧场大陆地区", "rule": {"category": "午夜剧场", "sub_category": "大陆"}},
    {"name": "午夜·东南亚", "description": "午夜剧场东南亚地区", "rule": {"category": "午夜剧场", "sub_category": "东南亚"}},
    {"name": "午夜·欧美", "description": "午夜剧场欧美地区", "rule": {"category": "午夜剧场", "sub_category": "欧美"}},
    {"name": "午夜·其他", "description": "午夜剧场其他地区", "rule": {"category": "午夜剧场", "sub_category": "其他"}},
]


