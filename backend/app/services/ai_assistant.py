"""Virtual Library Gemini AI 影视助手服务层（仅限常规 / 午夜影视域）。

严格遵守 ARCHITECTURE.md 六大红线与 C1 ~ C24 核心契约：
- C1 / C2：代码层硬拦截 AV 独立域（adult_mode == "av" 或 AV 作品一律 403 拒绝），绝不外发任何 AV 数据；
- C3：元数据/待审核识别仅返回只读建议草稿，绝不自动覆写人工锁定或数据库字段；
- C5：API Key 统一走 secret_vault Fernet 加密存储，公开状态接口绝不回显明文；
- C15 / C23：零硬依赖优雅降级，未配置 Key 或停用时静默不可用；外网请求接入 45s 熔断；
- C22：PostgreSQL 短事务铁律——先短事务读库并关闭 Session，再调用 Gemini 外网 API，最后按需短事务落库。
"""
from __future__ import annotations

import json
import os
import re
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import select

from ..adapters.gemini import (
    DEFAULT_GEMINI_BASE_URL,
    DEFAULT_GEMINI_MODEL,
    PRESET_GEMINI_MODELS,
    GeminiApiError,
    GeminiClient,
    reset_gemini_circuit,
)
from ..adapters.gemini.client import normalize_base_url, normalize_model_name
from ..db.session import Session
from ..models.schema import AppState, Collection, CollectionItem, ResourceVersion, Work
from . import users as _users
from .app_state import merge_state, read_state
from .classifier import (
    REGION_CODE_LABELS,
    STANDARD_CATEGORIES,
    is_av_visible,
    is_midnight_visible,
    is_regular_visible,
    work_region_code,
)
from .insights import runtime_minutes, work_year
from .perf_cache import expire_response_keys, get_alive_works_snapshot, invalidate_response_keys
from .secret_vault import decrypt_value, encrypt_value

STATE_KEY = "gemini_settings"

VALID_FILM_CATEGORIES = tuple(STANDARD_CATEGORIES)
VALID_STATUS_FILTERS = ("all", "fav", "played", "unplayed", "watching", "unrated_played", "no_source", "stale")
VALID_SUB_GROUPS = ("", "movie", "tv", "anime", "variety", "doc", "kids", "concert")
VALID_REGIONS = ("", "cn", "hktw", "western", "kr", "jp", "sea", "other")
VALID_DECADES = ("", "2020s", "2010s", "2000s", "90s", "classic")
VALID_QUALITY_TIERS = ("", "4k", "hdr_dv", "1080p", "low_res")
VALID_MIDNIGHT_TIERS = ("", "art", "adult")
VALID_SORT_BY = ("recent", "featured", "my_rating", "rewatch", "rating", "year", "played", "title", "random")
VALID_SORT_ORDER = ("desc", "asc")


def assert_film_adult_mode(adult_mode: str) -> str:
    """C1 / C2 硬守卫：AI 能力仅限常规（exclude）与午夜（only）影视域，严禁 AV 域接入。"""
    mode = str(adult_mode or "exclude").strip().lower()
    if mode in ("regular", "normal", ""):
        mode = "exclude"
    elif mode == "midnight":
        mode = "only"
    if mode == "av":
        raise HTTPException(status_code=403, detail="AV 独立域遵循零外泄红线，永久禁止接入 Gemini AI")
    if mode not in ("exclude", "only"):
        raise HTTPException(status_code=400, detail="AI 助手仅支持常规或午夜影视空间")
    return mode


def _is_av_work(work: Work) -> bool:
    if work is None:
        return False
    if is_av_visible(work):
        return True
    st = str(getattr(work, "classification_state", "") or "").strip().lower()
    cat = str(getattr(work, "primary_category", "") or "").strip().upper()
    return st == "av" or cat == "AV"


def _space_name(mode: str) -> str:
    return "午夜影视空间" if mode == "only" else "常规影视空间"


def get_gemini_settings_raw(session) -> Dict[str, Any]:
    raw, _rev = read_state(session, STATE_KEY)
    api_key = decrypt_value(raw.get("api_key", "")) if raw.get("api_key") else ""
    env_key = os.environ.get("VL_GEMINI_API_KEY", "").strip()
    effective_key = api_key or env_key
    source = "page" if api_key else ("env" if env_key else "none")
    base_url = str(raw.get("base_url") or os.environ.get("VL_GEMINI_BASE_URL", "") or "").strip()
    model = normalize_model_name(str(raw.get("model") or os.environ.get("VL_GEMINI_MODEL", "") or DEFAULT_GEMINI_MODEL))
    enabled = bool(raw.get("enabled", True))
    return {
        "api_key": effective_key,
        "key_source": source,
        "base_url": base_url,
        "model": model,
        "enabled": enabled,
        "last_tested_at": str(raw.get("last_tested_at") or ""),
        "last_test_ok": raw.get("last_test_ok"),
        "last_test_error": str(raw.get("last_test_error") or ""),
        "last_latency_ms": raw.get("last_latency_ms"),
    }


def get_gemini_public_status(session, *, include_config: bool = True) -> Dict[str, Any]:
    """返回不含明文密钥的公开状态（绝不泄露 api_key）。"""
    cfg = get_gemini_settings_raw(session)
    configured = bool(cfg["api_key"])
    enabled = bool(cfg["enabled"])
    ready = configured and enabled
    base: Dict[str, Any] = {
        "configured": configured,
        "enabled": enabled,
        "ready": ready,
        "model": cfg["model"],
    }
    if include_config:
        base.update(
            {
                "key_source": cfg["key_source"],
                "base_url": cfg["base_url"],
                "default_base_url": DEFAULT_GEMINI_BASE_URL,
                "default_model": DEFAULT_GEMINI_MODEL,
                "preset_models": PRESET_GEMINI_MODELS,
                "last_tested_at": cfg["last_tested_at"],
                "last_test_ok": cfg["last_test_ok"],
                "last_test_error": cfg["last_test_error"],
                "last_latency_ms": cfg["last_latency_ms"],
            }
        )
    return base


def save_gemini_settings(
    session,
    *,
    api_key: Optional[str] = None,
    clear_api_key: bool = False,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    cur, _rev = read_state(session, STATE_KEY)

    if clear_api_key:
        cur["api_key"] = ""
    elif api_key is not None and api_key.strip():
        cur["api_key"] = encrypt_value(api_key.strip())

    if base_url is not None:
        cleaned = base_url.strip().rstrip("/")
        cur["base_url"] = normalize_base_url(cleaned) if cleaned else ""

    if model is not None:
        cur["model"] = normalize_model_name(model)

    if enabled is not None:
        cur["enabled"] = bool(enabled)
    elif "enabled" not in cur:
        cur["enabled"] = True

    merge_state(session, STATE_KEY, cur)
    session.commit()
    reset_gemini_circuit()
    invalidate_response_keys("dashboard:")
    return get_gemini_public_status(session, include_config=True)


def _load_ready_client_config() -> Tuple[str, str, str]:
    """短事务读取并校验 Gemini 已启用配置，立即关闭 Session（对齐 C22）。"""
    with Session() as s:
        cfg = get_gemini_settings_raw(s)
    if not cfg["api_key"]:
        raise HTTPException(status_code=400, detail="尚未配置 Gemini API Key，请前往「同步与配置 → Gemini AI」填写")
    if not cfg["enabled"]:
        raise HTTPException(status_code=400, detail="Gemini AI 助手当前已停用，请在设置页开启")
    return cfg["api_key"], cfg["model"], cfg["base_url"] or DEFAULT_GEMINI_BASE_URL


def test_gemini_connection(
    *,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """测试 Gemini 连通性：短事务读配置 → 关事务发外网请求 → 短事务记录结果（对齐 C22）。"""
    with Session() as s:
        stored = get_gemini_settings_raw(s)

    eff_key = (api_key or "").strip() or stored["api_key"]
    eff_base = (base_url.strip() if base_url is not None else stored["base_url"]) or DEFAULT_GEMINI_BASE_URL
    eff_model = normalize_model_name(model if (model is not None and model.strip()) else stored["model"])

    if not eff_key:
        raise HTTPException(status_code=400, detail="请先填写 Gemini API Key 再测试连通性")

    client = GeminiClient(eff_key, model=eff_model, base_url=eff_base, timeout=15.0)
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        res = client.test_connection()
    except GeminiApiError as exc:
        with Session() as s:
            cur, _rev = read_state(s, STATE_KEY)
            cur.update(
                {
                    "last_tested_at": now_iso,
                    "last_test_ok": False,
                    "last_test_error": exc.message[:300],
                    "last_latency_ms": None,
                }
            )
            merge_state(s, STATE_KEY, cur)
            s.commit()
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    with Session() as s:
        cur, _rev = read_state(s, STATE_KEY)
        cur.update(
            {
                "last_tested_at": now_iso,
                "last_test_ok": True,
                "last_test_error": "",
                "last_latency_ms": res["latency_ms"],
            }
        )
        merge_state(s, STATE_KEY, cur)
        s.commit()
    return res


def _space_visible_works(session, mode: str) -> List[Work]:
    """获取当前常规/午夜空间可见作品并叠加当前用户的个人状态（严格排除 AV 与待审核）。"""
    works = get_alive_works_snapshot()[0]
    if mode == "only":
        scoped = [w for w in works if is_midnight_visible(w) and not _is_av_work(w)]
    else:
        scoped = [w for w in works if is_regular_visible(w) and not _is_av_work(w)]
    return _users.personalize_works(session, scoped)


def _brief_work_line(idx: int, w: Work) -> Dict[str, Any]:
    rm = runtime_minutes(w)
    y = work_year(w)
    region_code = work_region_code(w, midnight=(getattr(w, "primary_category", "") == "午夜剧场"))
    region_lbl = REGION_CODE_LABELS.get(region_code, "")
    genres = [str(g) for g in (getattr(w, "genres", None) or [])[:4]]
    overview = re.sub(r"\s+", " ", str(getattr(w, "overview", "") or "")).strip()[:70]
    item: Dict[str, Any] = {
        "idx": idx,
        "t": str(getattr(w, "canonical_title", "") or "")[:60],
        "mt": "剧" if getattr(w, "media_type", "") == "tv" else "影",
        "cat": str(getattr(w, "primary_category", "") or ""),
        "y": y,
        "reg": region_lbl,
        "g": genres,
        "r": round(float(w.rating), 1) if getattr(w, "rating", None) is not None else None,
        "pr": round(float(w.personal_rating), 1) if getattr(w, "personal_rating", None) is not None else None,
        "p": bool(getattr(w, "is_played", False)),
        "f": bool(getattr(w, "is_favorite", False)),
        "lib": getattr(w, "asset_status", "") == "owned",
        "q": str(getattr(w, "best_quality", "") or "")[:24],
    }
    if rm:
        item["min"] = rm
    if overview:
        item["ov"] = overview
    return item


def _score_candidate(w: Work, prompt_lower: str, tokens: List[str]) -> float:
    score = 0.0
    if getattr(w, "asset_status", "") == "owned":
        score += 3.0
    r = getattr(w, "rating", None)
    if r is not None:
        try:
            score += min(10.0, float(r)) * 0.45
        except (TypeError, ValueError):
            pass
    if getattr(w, "is_favorite", False):
        score += 1.2
    if not getattr(w, "is_played", False):
        score += 0.8

    # 需求关键词命中加权（标题、类型、地区、简介、分类、标签）
    hay = " ".join(
        [
            str(getattr(w, "canonical_title", "") or ""),
            str(getattr(w, "original_title", "") or ""),
            str(getattr(w, "primary_category", "") or ""),
            str(getattr(w, "sub_category", "") or ""),
            " ".join(str(x) for x in (getattr(w, "genres", None) or [])),
            " ".join(str(x) for x in (getattr(w, "personal_tags", None) or [])),
            str(getattr(w, "overview", "") or "")[:120],
        ]
    ).lower()
    for tok in tokens:
        if tok in hay:
            score += 4.5

    # 片长偏好
    rm = runtime_minutes(w)
    if rm and any(k in prompt_lower for k in ("两小时内", "2小时内", "90分钟", "短一点", "不太长", "轻松")):
        if rm <= 120:
            score += 2.8
        elif rm >= 150:
            score -= 2.0

    # 4K / 画质偏好
    q_low = str(getattr(w, "best_quality", "") or "").lower()
    if any(k in prompt_lower for k in ("4k", "2160", "杜比", "hdr", "视听")):
        if "2160" in q_low or "4k" in q_low or "dv" in q_low or "hdr" in q_low:
            score += 3.5

    # 电影 / 剧集偏好
    if any(k in prompt_lower for k in ("电影", "影片", "大片")) and getattr(w, "media_type", "") == "movie":
        score += 2.0
    if any(k in prompt_lower for k in ("剧", "美剧", "日剧", "韩剧", "国剧", "动漫", "番")) and getattr(w, "media_type", "") == "tv":
        score += 2.0

    # 年份偏好
    y = work_year(w)
    if y:
        if any(k in prompt_lower for k in ("最新", "今年", "近几年", "新片", "最近")) and y >= 2022:
            score += 2.5
        if any(k in prompt_lower for k in ("老片", "经典", "90年代", "怀旧")) and y <= 2005:
            score += 2.5

    return score


def _extract_prompt_tokens(prompt: str) -> List[str]:
    raw = str(prompt or "").strip().lower()
    # 提取中英文关键词（过滤常见虚词）
    stop = {"想看", "推荐", "一部", "几部", "一些", "今晚", "今天", "给我", "帮我", "挑", "找", "电影", "剧集", "可以", "直接", "播放", "库里", "有的", "类似", "风格"}
    parts = re.findall(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,4}", raw)
    out: List[str] = []
    for p in parts:
        if p in stop or p in out:
            continue
        out.append(p)
        if len(out) >= 12:
            break
    return out


# ---------------- 功能 1：私人选片顾问 + 一键建片单 ----------------


def recommend_works(
    adult_mode: str,
    prompt: str,
    *,
    limit: int = 8,
    playable_only: bool = True,
    unplayed_only: bool = False,
) -> Dict[str, Any]:
    mode = assert_film_adult_mode(adult_mode)
    user_req = str(prompt or "").strip()
    if not user_req:
        raise HTTPException(status_code=400, detail="请先描述你想看什么类型的作品")
    limit = max(3, min(15, int(limit or 8)))

    api_key, model, base_url = _load_ready_client_config()

    # 短事务 1：只读拉取口味画像与候选集，构造纯内存 dict 后立刻释放 DB 连接
    with Session() as s:
        scoped = _space_visible_works(s, mode)

        # 口味画像（最多 18 部高分/重刷/收藏代表作）
        liked = [
            w for w in scoped
            if (getattr(w, "personal_rating", None) is not None and float(w.personal_rating) >= 8.0)
            or bool(getattr(w, "rewatch_worthy", False))
        ]
        liked.sort(
            key=lambda x: (
                float(getattr(x, "personal_rating", 0) or 0),
                1 if getattr(x, "rewatch_worthy", False) else 0,
                float(getattr(x, "rating", 0) or 0),
            ),
            reverse=True,
        )
        taste_profile = []
        for w in liked[:15]:
            entry: Dict[str, Any] = {
                "title": str(w.canonical_title or "")[:50],
                "year": work_year(w),
                "category": w.primary_category,
                "genres": list(w.genres or [])[:3],
                "my_rating": w.personal_rating,
                "rewatch": bool(w.rewatch_worthy),
            }
            if w.personal_tags:
                entry["tags"] = list(w.personal_tags)[:4]
            note = (w.personal_review or w.personal_note or "").strip()
            if note:
                entry["note"] = note[:60]
            taste_profile.append(entry)

        # 过滤候选池
        pool = list(scoped)
        if playable_only:
            owned_pool = [w for w in pool if getattr(w, "asset_status", "") == "owned"]
            if owned_pool:
                pool = owned_pool
        if unplayed_only:
            unplayed_pool = [w for w in pool if not getattr(w, "is_played", False)]
            if unplayed_pool:
                pool = unplayed_pool

        if not pool:
            return {
                "ok": True,
                "space": "midnight" if mode == "only" else "regular",
                "summary": "当前空间片库暂无符合基础筛选条件的作品。",
                "suggested_playlist_name": "",
                "picks": [],
                "candidate_count": 0,
                "model": model,
            }

        tokens = _extract_prompt_tokens(user_req)
        p_low = user_req.lower()
        pool.sort(key=lambda w: _score_candidate(w, p_low, tokens), reverse=True)
        candidates = pool[:95]

        idx_to_meta: Dict[int, Dict[str, Any]] = {}
        candidate_lines: List[Dict[str, Any]] = []
        for i, w in enumerate(candidates, start=1):
            candidate_lines.append(_brief_work_line(i, w))
            idx_to_meta[i] = {
                "work_id": str(w.work_id),
                "emby_id": w.work_id.hex,
                "poster_url": f"/{'midnight' if mode == 'only' else 'regular'}/emby/Items/{w.work_id.hex}/Images/Primary?raw=1",
                "media_type": w.media_type,
                "title": w.canonical_title or "",
                "original_title": w.original_title or "",
                "year": work_year(w),
                "rating": round(float(w.rating), 1) if w.rating is not None else None,
                "personal_rating": w.personal_rating,
                "category": w.primary_category or "",
                "best_quality": w.best_quality or "",
                "in_library": w.asset_status == "owned",
                "is_played": bool(w.is_played),
                "is_favorite": bool(w.is_favorite),
                "runtime_minutes": runtime_minutes(w),
                "overview": (w.overview or "")[:140],
            }

    # DB 事务已关闭，发起外网调用 Gemini
    sys_prompt = (
        f"你是 Virtual Library（个人虚拟影院）的私人选片顾问，当前服务于{_space_name(mode)}。\n"
        "请结合用户的个人观影口味画像与本次选片需求，**严格仅从提供的候选片库列表（idx 编号）中**挑选最契合的作品。\n"
        "严格要求：\n"
        "1. 绝不允许编造候选列表之外的影片，只能返回候选列表中存在的整数 idx；\n"
        f"2. 挑选 {min(limit, len(candidate_lines))} 部（若高度匹配较少可少选，但尽量给足）；\n"
        "3. 推荐理由用自然中文、简短切中要点（25~60字），可呼应用户的口味偏好或片库状态（如未看/高画质/片长合适）；\n"
        "4. 必须严格输出如下 JSON 对象：\n"
        '{"summary": "一句话总结本次选片思路", "suggested_playlist_name": "简洁有质感的片单名（8~16字）", '
        '"picks": [{"idx": 1, "match_tag": "2~6字亮点标签", "reason": "贴合口味的推荐理由"}]}'
    )
    user_payload = json.dumps(
        {
            "user_request": user_req,
            "constraints": {"playable_only": playable_only, "unplayed_only": unplayed_only, "limit": limit},
            "user_taste_profile": taste_profile,
            "candidates": candidate_lines,
        },
        ensure_ascii=False,
    )

    client = GeminiClient(api_key, model=model, base_url=base_url, timeout=40.0)
    try:
        res = client.generate_json(
            system_instruction=sys_prompt,
            user_prompt=user_payload,
            temperature=0.45,
            max_output_tokens=2048,
        )
    except GeminiApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    raw_picks = res.get("picks") if isinstance(res.get("picks"), list) else []
    picks: List[Dict[str, Any]] = []
    seen_idx: set[int] = set()
    for p in raw_picks:
        if not isinstance(p, dict):
            continue
        try:
            idx = int(p.get("idx"))
        except (TypeError, ValueError):
            continue
        if idx in seen_idx or idx not in idx_to_meta:
            continue
        seen_idx.add(idx)
        card = dict(idx_to_meta[idx])
        card["reason"] = str(p.get("reason") or "").strip()[:160]
        card["match_tag"] = str(p.get("match_tag") or "").strip()[:24]
        picks.append(card)
        if len(picks) >= limit:
            break

    return {
        "ok": True,
        "space": "midnight" if mode == "only" else "regular",
        "summary": str(res.get("summary") or "已为你从当前片库挑选出最契合的作品。").strip()[:240],
        "suggested_playlist_name": str(res.get("suggested_playlist_name") or "").strip()[:48],
        "picks": picks,
        "candidate_count": len(candidate_lines),
        "model": model,
    }


def save_recommendations_to_collection(
    adult_mode: str,
    name: str,
    description: str,
    work_ids: List[str],
) -> Dict[str, Any]:
    """将 AI 选片结果一键创建为 VL 自定义片单（自动同步映射至 Vidora / Emby 客户端）。"""
    mode = assert_film_adult_mode(adult_mode)
    clean_name = re.sub(r"\s+", " ", str(name or "")).strip()[:64]
    if not clean_name:
        raise HTTPException(status_code=400, detail="请输入片单名称")
    if not work_ids:
        raise HTTPException(status_code=400, detail="片单至少需要包含 1 部作品")

    parsed_ids: List[uuid.UUID] = []
    for wid_s in work_ids:
        try:
            u = uuid.UUID(str(wid_s))
            if u not in parsed_ids:
                parsed_ids.append(u)
        except ValueError:
            continue
    if not parsed_ids:
        raise HTTPException(status_code=400, detail="未提供有效的作品 ID")

    with Session() as s:
        # 检查片单重名
        owner_id = None if _users.is_admin() else _users.current_user_id()
        existing_names = {
            str(c.name or "").strip().lower()
            for c in s.scalars(select(Collection)).all()
            if c.owner_user_id == owner_id
        }
        final_name = clean_name
        if final_name.lower() in existing_names:
            suffix = datetime.now().strftime("%m%d-%H%M")
            final_name = f"{clean_name[:50]} ({suffix})"

        # 严格过滤：只允许当前空间对应非 AV 活跃作品加入
        valid_works: List[Work] = []
        for u in parsed_ids:
            w = s.get(Work, u)
            if not w or w.merged_into_work_id or _is_av_work(w):
                continue
            if mode == "only" and not is_midnight_visible(w):
                continue
            if mode == "exclude" and not is_regular_visible(w):
                continue
            valid_works.append(w)

        if not valid_works:
            raise HTTPException(status_code=400, detail="没有符合当前影视空间的有效作品可加入片单")

        col = Collection(
            name=final_name,
            description=str(description or "由 Gemini AI 选片顾问生成").strip()[:300],
            owner_user_id=owner_id,
        )
        s.add(col)
        s.flush()
        for w in valid_works:
            s.add(CollectionItem(collection_id=col.collection_id, work_id=w.work_id))
        s.commit()
        cid, cname, added = str(col.collection_id), col.name, len(valid_works)

    invalidate_response_keys("collections:", "dashboard:", "works:")
    expire_response_keys("emby-views:", "mapping-sublists:")
    try:
        from ..emby_server.router import clear_root_boxsets_cache

        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True, "collection_id": cid, "name": cname, "added_count": added}


# ---------------- 功能 2：自然语言语义搜库（零片库内容外发） ----------------


def _sanitize_semantic_filters(raw: Any, mode: str) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}

    q = str(raw.get("q") or "").strip()[:80]
    if q:
        out["q"] = q

    st = str(raw.get("status") or "").strip()
    if st in VALID_STATUS_FILTERS and st != "all":
        out["status"] = st

    sg = str(raw.get("sub_group") or "").strip()
    if sg in VALID_SUB_GROUPS and sg:
        out["sub_group"] = sg

    cat = str(raw.get("category") or "").strip()
    if cat in VALID_FILM_CATEGORIES:
        if mode == "exclude" and cat != "午夜剧场":
            out["category"] = cat
        elif mode == "only" and cat == "午夜剧场":
            out["category"] = cat

    reg = str(raw.get("region") or "").strip()
    if reg in VALID_REGIONS and reg:
        out["region"] = reg

    dec = str(raw.get("decade") or "").strip()
    if dec in VALID_DECADES and dec:
        out["decade"] = dec

    if raw.get("year") not in (None, "", 0):
        try:
            y = int(raw["year"])
            if 1900 <= y <= 2100:
                out["year"] = y
        except (TypeError, ValueError):
            pass

    if raw.get("min_rating") not in (None, "", 0):
        try:
            mr = round(float(raw["min_rating"]), 1)
            if 1.0 <= mr <= 10.0:
                out["min_rating"] = mr
        except (TypeError, ValueError):
            pass

    qt = str(raw.get("quality_tier") or "").strip()
    if qt in VALID_QUALITY_TIERS and qt:
        out["quality_tier"] = qt

    if mode == "only":
        mt = str(raw.get("midnight_tier") or "").strip()
        if mt in VALID_MIDNIGHT_TIERS and mt:
            out["midnight_tier"] = mt

    if raw.get("only_zh_sub") is True:
        out["only_zh_sub"] = True
    if raw.get("favorite_only") is True:
        out["favorite_only"] = True

    sb = str(raw.get("sort_by") or "").strip()
    if sb in VALID_SORT_BY:
        out["sort_by"] = sb
    so = str(raw.get("sort_order") or "").strip()
    if so in VALID_SORT_ORDER:
        out["sort_order"] = so

    return out


def parse_semantic_search(adult_mode: str, query: str) -> Dict[str, Any]:
    """把自然语言搜库意图解析为 VL 结构化筛选参数（零片库内容外发）。"""
    mode = assert_film_adult_mode(adult_mode)
    text = str(query or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="请输入你想找的影视描述")

    api_key, model, base_url = _load_ready_client_config()

    sys_prompt = (
        f"你是 Virtual Library 的自然语言筛选解析器，当前空间为{_space_name(mode)}。\n"
        "请将用户的自然语言找片需求精准转译为结构化筛选字段 JSON，只填写用户明确表达的条件，未提及字段请省略或置空。\n"
        "允许的字段与合法枚举值：\n"
        "- q: string（仅在用户提到具体片名/演员/导演/题材词且无法被下方枚举表达时填入，如 '悬疑'、'诺兰'）\n"
        "- status: 'all' | 'fav'(收藏) | 'played'(已看) | 'unplayed'(未看) | 'watching'(在看) | 'unrated_played'(已看未评分) | 'no_source'(缺源) | 'stale'(疑似失源)\n"
        "- sub_group: '' | 'movie'(电影) | 'tv'(电视剧) | 'anime'(动漫) | 'variety'(综艺) | 'doc'(纪录片) | 'kids'(儿童片) | 'concert'(演唱会)\n"
        "- category: 可选具体分类，仅限 " + "、".join(VALID_FILM_CATEGORIES) + "\n"
        "- region: '' | 'cn'(大陆) | 'hktw'(港台) | 'western'(欧美) | 'kr'(韩国) | 'jp'(日本) | 'sea'(东南亚) | 'other'(其他)\n"
        "- decade: '' | '2020s' | '2010s' | '2000s' | '90s' | 'classic'(90年代前)\n"
        "- year: integer（仅指明具体单个年份时填，如 2023；若指一个年代请用 decade）\n"
        "- min_rating: number（最低公共评分 1~10，如高分可设 8.0）\n"
        "- quality_tier: '' | '4k' | 'hdr_dv'(杜比/HDR) | '1080p' | 'low_res'\n"
        + ("- midnight_tier: '' | 'art'(艺术情色) | 'adult'(感官三级)\n" if mode == "only" else "")
        + "- only_zh_sub: boolean（仅看中文字幕）\n"
        "- favorite_only: boolean（仅看收藏）\n"
        "- sort_by: 'recent'(最新入库) | 'featured'(综合精选) | 'my_rating'(我的评分) | 'rewatch'(观看频次) | 'rating'(公共评分) | 'year'(上映年份) | 'played'(最近观看) | 'title'(片名) | 'random'(随机)\n"
        "- sort_order: 'desc' | 'asc'\n\n"
        '严格返回 JSON：{"explanation": "用一句话说明解析后的条件", "tags": ["条件1", "条件2"], "filters": { ... }}'
    )

    client = GeminiClient(api_key, model=model, base_url=base_url, timeout=25.0)
    try:
        res = client.generate_json(
            system_instruction=sys_prompt,
            user_prompt=text,
            temperature=0.1,
            max_output_tokens=768,
        )
    except GeminiApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    filters = _sanitize_semantic_filters(res.get("filters"), mode)
    tags = [str(t).strip()[:28] for t in (res.get("tags") or []) if str(t).strip()][:8]
    explanation = str(res.get("explanation") or "已为你解析筛选条件").strip()[:200]
    return {
        "ok": True,
        "query": text,
        "explanation": explanation,
        "tags": tags,
        "filters": filters,
        "model": model,
    }


# ---------------- 功能 3：AI 观影画像报告 ----------------


def generate_viewing_insights(adult_mode: str) -> Dict[str, Any]:
    """按需生成当前用户当前影视空间的 AI 观影画像报告（手动触发，绝不后台自动烧额度）。"""
    mode = assert_film_adult_mode(adult_mode)
    api_key, model, base_url = _load_ready_client_config()

    # 短事务读取统计摘要（仅常规或午夜，绝不含 AV）
    with Session() as s:
        scoped = _space_visible_works(s, mode)
        total_works = len(scoped)
        owned_cnt = sum(1 for w in scoped if w.asset_status == "owned")
        played_works = [w for w in scoped if w.is_played]
        fav_works = [w for w in scoped if w.is_favorite]
        rated_works = [w for w in scoped if w.personal_rating is not None]
        rewatch_works = [w for w in scoped if w.rewatch_worthy]
        movies_cnt = sum(1 for w in scoped if w.media_type == "movie")
        tv_cnt = sum(1 for w in scoped if w.media_type == "tv")

        # 统计口径优先看「已看 / 收藏 / 已评分」，若尚未积累足够观看记录则退回全库统计
        basis = [w for w in scoped if w.is_played or w.is_favorite or w.personal_rating is not None]
        basis_label = "已看/收藏/评分记录"
        if len(basis) < 5:
            basis = scoped
            basis_label = "当前片库藏片结构"

        genre_counter: Counter[str] = Counter()
        region_counter: Counter[str] = Counter()
        decade_counter: Counter[str] = Counter()
        tag_counter: Counter[str] = Counter()
        rating_dist: Counter[str] = Counter()

        for w in basis:
            for g in (w.genres or [])[:4]:
                if str(g).strip():
                    genre_counter[str(g).strip()] += 1
            rc = work_region_code(w, midnight=(w.primary_category == "午夜剧场"))
            rl = REGION_CODE_LABELS.get(rc, "其他")
            region_counter[rl] += 1
            y = work_year(w)
            if y:
                decade_counter[f"{(y // 10) * 10}s"] += 1
            for tg in (w.personal_tags or []):
                if str(tg).strip():
                    tag_counter[str(tg).strip()] += 1

        for w in rated_works:
            rating_dist[str(int(round(float(w.personal_rating))))] += 1

        # 9-10 分殿堂代表作与百看不厌
        top_rated = sorted(
            [w for w in rated_works if float(w.personal_rating) >= 8.0],
            key=lambda x: (float(x.personal_rating or 0), 1 if x.rewatch_worthy else 0),
            reverse=True,
        )[:15]
        recent_played = sorted(
            [w for w in played_works if w.last_played_at is not None],
            key=lambda x: x.last_played_at,
            reverse=True,
        )[:12]

        stats_payload = {
            "space": _space_name(mode),
            "analysis_basis": basis_label,
            "counts": {
                "total_works": total_works,
                "owned": owned_cnt,
                "movies": movies_cnt,
                "series": tv_cnt,
                "played": len(played_works),
                "favorites": len(fav_works),
                "rated": len(rated_works),
                "rewatch_worthy": len(rewatch_works),
            },
            "top_genres": genre_counter.most_common(10),
            "top_regions": region_counter.most_common(8),
            "top_decades": decade_counter.most_common(6),
            "top_personal_tags": tag_counter.most_common(8),
            "personal_rating_distribution": dict(sorted(rating_dist.items(), key=lambda kv: int(kv[0]), reverse=True)),
            "hall_of_fame_samples": [
                {
                    "title": w.canonical_title,
                    "year": work_year(w),
                    "my_rating": w.personal_rating,
                    "rewatch": bool(w.rewatch_worthy),
                    "review": (w.personal_review or w.personal_note or "")[:60],
                }
                for w in top_rated
            ],
            "recent_watched": [
                {"title": w.canonical_title, "year": work_year(w), "category": w.primary_category}
                for w in recent_played
            ],
        }

    # DB 事务已关闭，调用 Gemini 生成结构化影迷画像
    sys_prompt = (
        "你是 Virtual Library 的专业影迷数据分析师，请根据用户的个人观影账本数据，撰写一份生动、克制、有洞察力的中文「AI 观影画像报告」。\n"
        "严格要求：\n"
        "1. 一切结论必须基于提供的真实数据与片名，绝不编造用户没看过/没藏过的影片；\n"
        "2. 如果已看/评分数据较少，请坦诚基于当前藏片结构分析并鼓励记录评分；\n"
        "3. 必须严格输出如下 JSON：\n"
        '{"persona_title": "4~12字专属影迷称号", '
        '"summary": "80~160字整体口味画像综述", '
        '"taste_tags": ["4~6个简短口味关键词"], '
        '"highlights": [{"title": "亮点标题", "detail": "结合具体数据或代表作的洞察（35~75字）"}], '
        '"blind_spots": [{"direction": "值得探索的新方向", "reason": "为什么适合尝试（30~60字）"}]}'
    )

    client = GeminiClient(api_key, model=model, base_url=base_url, timeout=40.0)
    try:
        res = client.generate_json(
            system_instruction=sys_prompt,
            user_prompt=json.dumps(stats_payload, ensure_ascii=False),
            temperature=0.55,
            max_output_tokens=2048,
        )
    except GeminiApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    highlights = []
    for h in (res.get("highlights") or []):
        if isinstance(h, dict) and (h.get("title") or h.get("detail")):
            highlights.append(
                {"title": str(h.get("title") or "").strip()[:32], "detail": str(h.get("detail") or "").strip()[:180]}
            )
    blind_spots = []
    for b in (res.get("blind_spots") or []):
        if isinstance(b, dict) and (b.get("direction") or b.get("reason")):
            blind_spots.append(
                {
                    "direction": str(b.get("direction") or "").strip()[:36],
                    "reason": str(b.get("reason") or "").strip()[:160],
                }
            )
    taste_tags = [str(t).strip()[:16] for t in (res.get("taste_tags") or []) if str(t).strip()][:8]

    return {
        "ok": True,
        "space": "midnight" if mode == "only" else "regular",
        "persona_title": str(res.get("persona_title") or "私藏影院策展人").strip()[:32],
        "summary": str(res.get("summary") or "").strip()[:400],
        "taste_tags": taste_tags,
        "highlights": highlights[:5],
        "blind_spots": blind_spots[:4],
        "basis_label": stats_payload["analysis_basis"],
        "stats_snapshot": stats_payload["counts"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "model": model,
    }


# ---------------- 功能 4：疑难元数据 / pending 辅助识别（只出草稿、绝不自动改库） ----------------


def suggest_work_metadata(work_id: str) -> Dict[str, Any]:
    """为常规/午夜影视作品（含 pending 待审核）生成元数据规范化与 TMDB 检索建议。

    严格遵守 C2（硬拒 AV 作品）与 C3（纯建议草稿，绝不自动写入 DB）。
    """
    try:
        wid = uuid.UUID(str(work_id))
    except ValueError:
        raise HTTPException(status_code=400, detail="无效的 work_id")

    api_key, model, base_url = _load_ready_client_config()

    # 短事务读单部作品与脱敏文件名样本
    with Session() as s:
        w = s.get(Work, wid)
        if not w or w.merged_into_work_id:
            raise HTTPException(status_code=404, detail="作品不存在")
        if _is_av_work(w):
            raise HTTPException(status_code=403, detail="AV 独立域作品永久禁止发送至 Gemini 识别")

        rv_rows = s.scalars(select(ResourceVersion).where(ResourceVersion.work_id == wid).limit(4)).all()
        file_hints: List[str] = []
        for rv in rv_rows:
            p = str(getattr(rv, "file_name", "") or "").strip()
            if p:
                # 仅取文件名（脱敏本地目录路径）
                bn = p.replace("\\", "/").rsplit("/", 1)[-1]
                if bn and bn not in file_hints:
                    file_hints.append(bn[:120])

        work_payload = {
            "media_type": w.media_type,
            "canonical_title": w.canonical_title or "",
            "original_title": w.original_title or "",
            "year": work_year(w),
            "primary_category": w.primary_category or "",
            "classification_state": w.classification_state or "normal",
            "review_status": w.review_status or "confirmed",
            "tmdb_id": w.tmdb_id or "",
            "imdb_id": w.imdb_id or "",
            "genres": list(w.genres or [])[:6],
            "origin_country": list(w.origin_country or [])[:5],
            "overview": (w.overview or "")[:240],
            "file_name_hints": file_hints,
        }

    # DB 事务已关闭，请求 Gemini 生成建议草稿（只读返回，不落库）
    sys_prompt = (
        "你是影视资料库元数据编目专家。请根据作品当前的混乱标题、原名、年份、文件名线索与已有简介，"
        "推理并给出规范化编目建议，供管理员人工确认后再保存。\n"
        "严格要求：\n"
        "1. 不要编造 TMDB ID 数字（TMDB ID 须由管理员点搜候选绑定），只需给出精准的 tmdb_search_query；\n"
        "2. suggested_category 必须严格从以下列表中选择：" + "、".join(VALID_FILM_CATEGORIES) + "；\n"
        "3. suggested_space 只能是 'regular' 或 'midnight'；media_type 只能是 'movie' 或 'tv'；\n"
        "4. 若信息不足以确定，请如实把 confidence 标为 'low' 并在 reasoning 说明原因，绝不强行胡猜；\n"
        "5. 必须严格输出如下 JSON：\n"
        '{"media_type": "movie|tv", "canonical_title": "规范简体中文片名", "original_title": "原语言片名（可选）", '
        '"year": 2024, "tmdb_search_query": "最易命中TMDB的关键词", "suggested_category": "合法大类", '
        '"suggested_space": "regular|midnight", "overview": "80~160字简体中文剧情简介（不剧透结局）", '
        '"confidence": "high|medium|low", "reasoning": "简短判断依据（30~80字）"}'
    )

    client = GeminiClient(api_key, model=model, base_url=base_url, timeout=35.0)
    try:
        res = client.generate_json(
            system_instruction=sys_prompt,
            user_prompt=json.dumps(work_payload, ensure_ascii=False),
            temperature=0.2,
            max_output_tokens=1024,
        )
    except GeminiApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    mt = str(res.get("media_type") or work_payload["media_type"]).strip().lower()
    if mt not in ("movie", "tv"):
        mt = work_payload["media_type"] if work_payload["media_type"] in ("movie", "tv") else "movie"

    cat = str(res.get("suggested_category") or "").strip()
    if cat not in VALID_FILM_CATEGORIES:
        cat = work_payload["primary_category"] if work_payload["primary_category"] in VALID_FILM_CATEGORIES else "其他电影"

    sp = str(res.get("suggested_space") or "regular").strip().lower()
    if sp not in ("regular", "midnight"):
        sp = "midnight" if cat == "午夜剧场" else "regular"

    conf = str(res.get("confidence") or "medium").strip().lower()
    if conf not in ("high", "medium", "low"):
        conf = "medium"

    year_val: Optional[int] = None
    if res.get("year") not in (None, "", 0):
        try:
            yv = int(res["year"])
            if 1895 <= yv <= 2100:
                year_val = yv
        except (TypeError, ValueError):
            pass

    return {
        "ok": True,
        "work_id": str(wid),
        "draft_only": True,
        "suggestion": {
            "media_type": mt,
            "canonical_title": str(res.get("canonical_title") or work_payload["canonical_title"]).strip()[:120],
            "original_title": str(res.get("original_title") or work_payload["original_title"]).strip()[:120],
            "year": year_val,
            "tmdb_search_query": str(res.get("tmdb_search_query") or res.get("canonical_title") or "").strip()[:100],
            "suggested_category": cat,
            "suggested_space": sp,
            "overview": str(res.get("overview") or "").strip()[:400],
            "confidence": conf,
            "reasoning": str(res.get("reasoning") or "").strip()[:220],
        },
        "model": model,
    }


def chat_with_library(
    adult_mode: str,
    messages: List[Dict[str, str]],
) -> Dict[str, Any]:
    """V3.5.61 多轮自由聊电影：结合当前空间片库与个人口味连续追问，返回自然回复与库内可点击片单。"""
    mode = assert_film_adult_mode(adult_mode)
    clean_msgs: List[Dict[str, str]] = []
    for m in (messages or [])[-16:]:
        if not isinstance(m, dict):
            continue
        role = "assistant" if str(m.get("role") or "").strip().lower() in ("assistant", "model") else "user"
        txt = str(m.get("content") or "").strip()[:1200]
        if txt:
            clean_msgs.append({"role": role, "content": txt})
    if not clean_msgs or clean_msgs[-1]["role"] != "user":
        raise HTTPException(status_code=400, detail="请输入想聊的内容")

    api_key, model, base_url = _load_ready_client_config()
    latest_user = clean_msgs[-1]["content"]
    prior_history = clean_msgs[:-1]

    # C22 短事务：拉取口味摘要 + 与当前对话最相关的 75 部库内候选后立即关闭 DB 事务
    with Session() as s:
        scoped = _space_visible_works(s, mode)
        loved = [w for w in scoped if (w.personal_rating or 0) >= 8 or w.rewatch_worthy or w.is_favorite]
        loved.sort(
            key=lambda w: (
                int(w.personal_rating or 0),
                1 if w.rewatch_worthy else 0,
                float(w.rating or 0.0),
            ),
            reverse=True,
        )
        taste_summary = [
            {
                "title": w.canonical_title,
                "year": work_year(w),
                "category": w.primary_category,
                "my_rating": w.personal_rating,
                "genres": list(w.genres or [])[:3],
            }
            for w in loved[:18]
        ]

        query_blob = " ".join(m["content"] for m in clean_msgs[-3:])
        tokens = _extract_prompt_tokens(query_blob)
        q_low = query_blob.lower()
        pool = list(scoped)
        pool.sort(key=lambda w: _score_candidate(w, q_low, tokens), reverse=True)
        candidates = pool[:75]

        idx_to_meta: Dict[int, Dict[str, Any]] = {}
        candidate_lines: List[Dict[str, Any]] = []
        img_pref = "/midnight" if mode == "only" else "/regular"
        for i, w in enumerate(candidates, start=1):
            candidate_lines.append(_brief_work_line(i, w))
            idx_to_meta[i] = {
                "work_id": str(w.work_id),
                "emby_id": w.work_id.hex,
                "poster_url": f"{img_pref}/emby/Items/{w.work_id.hex}/Images/Primary?raw=1",
                "media_type": w.media_type,
                "title": w.canonical_title or "",
                "original_title": w.original_title or "",
                "year": work_year(w),
                "rating": round(float(w.rating), 1) if w.rating is not None else None,
                "personal_rating": w.personal_rating,
                "category": w.primary_category or "",
                "best_quality": w.best_quality or "",
                "in_library": w.asset_status == "owned",
                "is_played": bool(w.is_played),
                "is_favorite": bool(w.is_favorite),
                "runtime_minutes": runtime_minutes(w),
                "overview": (w.overview or "")[:140],
            }
        lib_stats = {
            "total": len(scoped),
            "owned": sum(1 for w in scoped if w.asset_status == "owned"),
            "played": sum(1 for w in scoped if w.is_played),
        }

    sys_prompt = (
        f"你是 Virtual Library（个人虚拟影院）的私人影迷对话助手，当前服务于{_space_name(mode)}。\n"
        "你可以陪用户自由聊电影/剧集、解析导演风格、对比口碑、按心情推荐库内已有影片或科普影史。\n"
        "严格要求：\n"
        "1. 回复自然、有温度、有影迷洞察力，使用简体中文，篇幅精炼清晰（支持分段或要点）；\n"
        "2. 当你要推荐或提及用户片库里真实存在的影片时，请从提供的 library_candidates 中引用其整数 idx 放入 picks（最多 6 部），绝不编造不存在的 idx；\n"
        "3. 如果用户只是在纯聊影评、追问某部电影或聊库外电影，picks 可以为空数组 []，正常回答即可；\n"
        "4. 给出 2~3 条简短自然的下一句追问建议（followups，每条 8~18 字）；\n"
        "5. 必须严格输出如下 JSON 对象：\n"
        '{"reply": "你的自然中文回复", "picks": [{"idx": 1, "match_tag": "2~6字亮点", "reason": "简短理由"}], '
        '"followups": ["追问建议1", "追问建议2"]}'
    )
    user_payload = json.dumps(
        {
            "user_message": latest_user,
            "space_stats": lib_stats,
            "user_taste_profile": taste_summary,
            "library_candidates": candidate_lines,
        },
        ensure_ascii=False,
    )

    client = GeminiClient(api_key, model=model, base_url=base_url, timeout=40.0)
    try:
        res = client.generate_json(
            system_instruction=sys_prompt,
            user_prompt=user_payload,
            history=prior_history,
            max_output_tokens=2048,
        )
    except GeminiApiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    picks: List[Dict[str, Any]] = []
    seen_wids: set[str] = set()
    for p in res.get("picks") if isinstance(res.get("picks"), list) else []:
        if not isinstance(p, dict):
            continue
        try:
            idx = int(p.get("idx"))
        except (TypeError, ValueError):
            continue
        meta = idx_to_meta.get(idx)
        if not meta or meta["work_id"] in seen_wids:
            continue
        seen_wids.add(meta["work_id"])
        picks.append(
            {
                **meta,
                "match_tag": str(p.get("match_tag") or "").strip()[:24],
                "reason": str(p.get("reason") or "").strip()[:140],
            }
        )
        if len(picks) >= 6:
            break

    followups = [
        str(x).strip()[:40]
        for x in (res.get("followups") if isinstance(res.get("followups"), list) else [])
        if str(x).strip()
    ][:3]

    return {
        "ok": True,
        "space": "midnight" if mode == "only" else "regular",
        "reply": str(res.get("reply") or "").strip() or "我收到啦，可以再说说你更偏好的风格或年代吗？",
        "picks": picks,
        "followups": followups,
        "model": model,
    }
