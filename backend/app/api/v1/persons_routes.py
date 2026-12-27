"""人物收藏/搜索/头像路由（阶段3拆分：自 routes.py 原样迁出，行为不变）。

router 无前缀，由 routes.py 在原位置 include_router，路径/顺序/依赖与拆分前一致。
"""
from __future__ import annotations

import hashlib
import httpx
import urllib.parse
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field

from ...core import config
from ...core.security import require_api_auth
from ...db.session import Session, get_favorite_persons, person_fav_scope, save_favorite_persons
from ...models.schema import Work, utcnow
from ...services.perf_cache import expire_response_keys, get_alive_works_snapshot, invalidate_response_keys
from ...services.tmdb_enricher import get_tmdb_api_key
from ...services.watch_queue import favorite_intent_of
from ._works_query import (
    _alive_works_list,
    _filter_works_adult_mode,
    work_image_url,
    work_provider_playable_info,
)

router = APIRouter()


class FavoritePersonReq(BaseModel):
    name: str
    scope: str = ""  # regular=常规 / midnight=午夜，人物收藏隔离集
    role: str = "演员"
    note: str = ""
    tmdb_person_id: Optional[int] = None
    avatar_path: str = ""
    known_for: List[str] = Field(default_factory=list)


def _person_det_id(name: str) -> str:
    return hashlib.md5(f"person:{name}".encode("utf-8")).hexdigest()


@router.get("/persons/avatar")
def get_person_avatar(path: str = Query(default="")):
    """代理并永久本地缓存 TMDB 人物真人头像（防止内网浏览器直连 image.tmdb.org 裂图）。"""
    import re as _re
    p = str(path or "").strip()
    if not _re.match(r"^/[A-Za-z0-9_.\-]+\.(jpg|jpeg|png|webp)$", p, _re.I):
        raise HTTPException(status_code=400, detail="invalid avatar path")
    cache_dir = config.POSTER_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    fp = cache_dir / f"person_{hashlib.md5(p.encode('utf-8')).hexdigest()}.jpg"
    if fp.is_file() and fp.stat().st_size > 200:
        return Response(content=fp.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "public, max-age=2592000"})
    try:
        from ...services.outbound import TMDB_HOSTS, fetch_fixed_service
        content, ctype, _final = fetch_fixed_service(
            f"https://image.tmdb.org/t/p/w185{p}", allowed_hosts=TMDB_HOSTS,
            max_bytes=5 * 1024 * 1024, timeout=15.0)
        if content and len(content) > 200:
            fp.write_bytes(content)
            return Response(content=content, media_type=ctype or "image/jpeg", headers={"Cache-Control": "public, max-age=2592000"})
    except Exception:
        pass
    raise HTTPException(status_code=404, detail="avatar not found")


@router.get("/persons/av-avatar", dependencies=[Depends(require_api_auth)])
def get_av_person_avatar(name: str = Query(default="")):
    """AV 独立域女优头像代理（强制 AV 空间权限 + AVDB Gfriends 代理 + POSTER_DIR/av 本地持久化）。"""
    from ...core.security import enforce_web_space_access

    enforce_web_space_access("av")
    nm = str(name or "").strip()
    if not nm or len(nm) > 64:
        raise HTTPException(status_code=400, detail="invalid actor name")
    cache_dir = config.POSTER_DIR / "av"
    cache_dir.mkdir(parents=True, exist_ok=True)
    fp = cache_dir / f"person_{hashlib.md5(nm.lower().encode('utf-8')).hexdigest()}.jpg"
    if fp.is_file() and fp.stat().st_size > 200:
        return Response(content=fp.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})
    try:
        from ...adapters.av_metadata import search_av_actor_avatar_bytes
        with Session() as s:
            got = search_av_actor_avatar_bytes(s, nm)
        if got and got[0] and len(got[0]) > 200:
            fp.write_bytes(got[0])
            return Response(content=got[0], media_type=got[1] or "image/jpeg", headers={"Cache-Control": "private, max-age=604800"})
    except Exception:
        pass
    raise HTTPException(status_code=404, detail="avatar not found")


@router.get("/persons/search", dependencies=[Depends(require_api_auth)])
def search_persons(q: str = Query(default=""), adult_mode: str = Query(default="exclude")):
    """搜索演员/导演候选列表（融合 TMDB 真人头像与代表作 + 本地库内参演作品数），确认后再收藏。"""
    kw = str(q or "").strip()
    if not kw:
        return {"query": "", "items": []}
    dept_map = {"Acting": "演员", "Directing": "导演", "Writing": "编剧", "Production": "制片人"}
    from ...services.watch_queue import compute_watch_queue
    with Session() as s:
        _wq = compute_watch_queue(s, adult_mode="all")
        api_key = get_tmdb_api_key(s)
        # 人物样本/计数按当前档过滤（v2.5.23）：常规不露午夜样本，反之亦然
        live_works = _filter_works_adult_mode(_alive_works_list(s), adult_mode)
        fav_names = {str(x.get("name") or "").strip().lower() for x in get_favorite_persons(s, adult_mode)}

    def _local_hits(name_list: List[str]):
        lows = [n.strip().lower() for n in name_list if n and n.strip()]
        if not lows:
            return 0, []
        matched = []
        for w in live_works:
            ppl = (w.meta_json or {}).get("people") or []
            if any(isinstance(x, dict) and any(nl == str(x.get("Name") or "").strip().lower() or nl in str(x.get("Name") or "").lower() for nl in lows) for x in ppl):
                matched.append(w)
        matched.sort(key=lambda w: (w.rating or 0, w.year or 0), reverse=True)
        return len(matched), [w.canonical_title for w in matched[:4]]

    items: List[Dict[str, Any]] = []
    seen_names = set()
    kw_low = kw.lower()

    # V3.4.3 建议 B：AV 独立域优先从本地 AV 账本女优 + 主播/创作者联想，不请求 TMDB
    if str(adult_mode or "").strip().lower() == "av":
        from sqlalchemy import select
        from ...models.schema import AvWorkMeta
        with Session() as s:
            av_rows = s.execute(
                select(AvWorkMeta, Work)
                .join(Work, Work.work_id == AvWorkMeta.work_id)
                .where(Work.classification_state == "av", Work.merged_into_work_id.is_(None))
            ).all()
        av_people: Dict[str, tuple[str, List[Work]]] = {}
        for am, w in av_rows:
            for act in (am.actresses or []):
                anm = str(act or "").strip()
                if anm and kw_low in anm.lower():
                    av_people.setdefault(anm, ("女优", []))[1].append(w)
            cg = str(am.creator_group or "").strip()
            if cg and kw_low in cg.lower():
                av_people.setdefault(cg, ("主播/创作者", []))[1].append(w)
            for p in (w.meta_json or {}).get("people") or []:
                if isinstance(p, dict):
                    pnm = str(p.get("Name") or "").strip()
                    if pnm and kw_low in pnm.lower():
                        av_people.setdefault(pnm, ("女优", []))[1].append(w)
        for pnm, (role_lbl, wlist) in sorted(av_people.items(), key=lambda kv: -len(kv[1][1]))[:12]:
            seen_names.add(pnm.lower())
            items.append({
                "tmdb_person_id": None,
                "name": pnm,
                "original_name": "",
                "role": role_lbl,
                "avatar_path": "",
                "avatar_url": work_image_url(wlist[0]) if wlist else "",
                "known_for": [w.canonical_title for w in wlist[:4]],
                "local_work_count": len(wlist),
                "local_samples": [w.canonical_title for w in wlist[:4]],
                "popularity": 0,
                "already_fav": pnm.lower() in fav_names,
                "source": "av_local",
            })
        return {"query": kw, "items": items[:10]}

    if api_key:
        try:
            with httpx.Client(timeout=12.0, follow_redirects=True) as client:
                r = client.get(
                    "https://api.themoviedb.org/3/search/person",
                    params={"api_key": api_key, "query": kw, "language": "zh-CN", "include_adult": "true"},
                )
                if r.status_code == 200:
                    for p in (r.json().get("results") or [])[:10]:
                        nm = str(p.get("name") or "").strip()
                        orig = str(p.get("original_name") or "").strip()
                        if not nm:
                            continue
                        prof = str(p.get("profile_path") or "").strip()
                        role = dept_map.get(str(p.get("known_for_department") or ""), "演员")
                        kf = []
                        for k in (p.get("known_for") or [])[:4]:
                            t = str(k.get("title") or k.get("name") or "").strip()
                            yr = str(k.get("release_date") or k.get("first_air_date") or "")[:4]
                            if t:
                                kf.append(f"{t}({yr})" if yr else t)
                        lcnt, lsamples = _local_hits([nm, orig, kw if kw.lower() in (nm.lower(), orig.lower()) else ""])
                        seen_names.add(nm.lower())
                        items.append({
                            "tmdb_person_id": p.get("id"),
                            "name": nm,
                            "original_name": orig if orig and orig.lower() != nm.lower() else "",
                            "role": role,
                            "avatar_path": prof,
                            "avatar_url": f"/api/v1/persons/avatar?path={urllib.parse.quote(prof)}" if prof else "",
                            "known_for": kf,
                            "local_work_count": lcnt,
                            "local_samples": lsamples,
                            "popularity": round(float(p.get("popularity") or 0), 1),
                            "already_fav": nm.lower() in fav_names,
                            "source": "tmdb",
                        })
        except Exception:
            pass

    # 补充本地库内演职员中精确包含关键字但 TMDB 未返回的候选
    local_people: Dict[str, List[Work]] = {}
    kw_low = kw.lower()
    for w in live_works:
        for p in (w.meta_json or {}).get("people") or []:
            if not isinstance(p, dict):
                continue
            pnm = str(p.get("Name") or "").strip()
            if pnm and kw_low in pnm.lower() and pnm.lower() not in seen_names:
                local_people.setdefault(pnm, []).append(w)
    for pnm, wlist in sorted(local_people.items(), key=lambda kv: -len(kv[1]))[:6]:
        wlist.sort(key=lambda w: (w.rating or 0, w.year or 0), reverse=True)
        items.append({
            "tmdb_person_id": None,
            "name": pnm,
            "original_name": "",
            "role": "演员",
            "avatar_path": "",
            "avatar_url": work_image_url(wlist[0]) if wlist else "",
            "known_for": [f"{w.canonical_title}({w.year})" if w.year else w.canonical_title for w in wlist[:4]],
            "local_work_count": len(wlist),
            "local_samples": [w.canonical_title for w in wlist[:4]],
            "popularity": 0,
            "already_fav": pnm.lower() in fav_names,
            "source": "local",
        })

    # 优先把库内有作品且知名度高的人物排在最前
    items.sort(key=lambda x: (0 if x["name"].lower() == kw_low else 1, -x["local_work_count"], -x["popularity"]))
    return {"query": kw, "items": items[:10]}


@router.get("/persons/favorites", dependencies=[Depends(require_api_auth)])
def list_favorite_persons(adult_mode: str = Query(default=""), scope: str = Query(default="")):
    """列出已收藏人物（演员/导演），并实时聚合库内参演作品数与真人/代表作头像。

    三档隔离：常规只见常规人物、午夜只见午夜人物、AV 只见 AV 人物。
    """
    from ...core.security import enforce_web_space_access

    _scope_map = {"regular": "exclude", "midnight": "only", "av": "av"}
    amode = str(adult_mode or _scope_map.get(str(scope or "").strip().lower(), "") or "all").strip().lower()
    enforce_web_space_access(amode)
    live_works_all, _by_id, _dead = get_alive_works_snapshot()
    live_works = _filter_works_adult_mode(live_works_all, amode) if amode == "av" else [
        w for w in live_works_all if getattr(w, "classification_state", "") != "av" and getattr(w, "primary_category", "") != "AV"
    ]
    av_meta_map = {}
    with Session() as s:
        favs = get_favorite_persons(s, amode)
        if amode == "av" and live_works:
            from sqlalchemy import select as _sel
            from ...models.schema import AvWorkMeta as _AvM
            av_meta_map = {
                r.work_id: r
                for r in s.scalars(_sel(_AvM).where(_AvM.work_id.in_([w.work_id for w in live_works]))).all()
            }
    out = []
    for p in favs:
        name = str(p.get("name") or "").strip()
        if not name:
            continue
        nl = name.lower()
        matched = []
        for w in live_works:
            ppl = (w.meta_json or {}).get("people") or []
            hit = any(isinstance(x, dict) and nl == str(x.get("Name") or "").strip().lower() for x in ppl)
            if not hit and amode == "av":
                am = av_meta_map.get(w.work_id)
                if am is not None:
                    hit = any(nl == str(a or "").strip().lower() for a in (am.actresses or [])) or (
                        bool(am.creator_group) and nl == str(am.creator_group).strip().lower()
                    )
                if not hit:
                    av_ppl = (w.meta_json or {}).get("av_people") or []
                    hit = any(isinstance(x, dict) and nl == str(x.get("name") or "").strip().lower() for x in av_ppl)
            if hit:
                matched.append(w)
        matched.sort(key=lambda w: (w.rating or 0, w.year or 0), reverse=True)
        ap = str(p.get("avatar_path") or "").strip()
        if amode == "av":
            ava_url = f"/api/v1/persons/av-avatar?name={urllib.parse.quote(name)}" if name else (f"/AV/emby/Items/{matched[0].work_id.hex}/Images/Primary?raw=1" if matched else "")
        else:
            _pref = "/midnight" if amode == "only" else "/regular"
            ava_url = f"/api/v1/persons/avatar?path={urllib.parse.quote(ap)}" if ap else (f"{_pref}/emby/Items/{matched[0].work_id.hex}/Images/Primary?raw=1" if matched else "")
        out.append(
            {
                "person_id": str(p.get("person_id") or _person_det_id(name)),
                "tmdb_person_id": p.get("tmdb_person_id"),
                "name": name,
                "role": str(p.get("role") or "演员"),
                "note": str(p.get("note") or ""),
                "known_for": list(p.get("known_for") or []),
                "created_at": p.get("created_at") or "",
                "work_count": len(matched),
                "tmdb_work_count": p.get("tmdb_work_count"),
                "sample_titles": [w.canonical_title for w in matched[:4]],
                "avatar_url": ava_url,
                "scope": person_fav_scope(p),
            }
        )
    return out


@router.post("/persons/favorites", dependencies=[Depends(require_api_auth)])
def add_favorite_person(body: FavoritePersonReq):
    from ...core.security import enforce_web_space_access

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="请输入人物姓名")
    raw_sc = str(body.scope or "").strip().lower()
    scope = raw_sc if raw_sc in ("regular", "midnight", "av") else "regular"
    enforce_web_space_access({"regular": "exclude", "midnight": "only", "av": "av"}[scope])
    with Session() as s:
        favs = get_favorite_persons(s)
        ex = next((p for p in favs if str(p.get("name") or "").strip().lower() == name.lower()
                   and person_fav_scope(p) == scope), None)
        if ex:
            if body.role.strip():
                ex["role"] = body.role.strip()
            if body.note is not None and body.note.strip():
                ex["note"] = body.note.strip()
            if body.tmdb_person_id:
                ex["tmdb_person_id"] = int(body.tmdb_person_id)
            if body.avatar_path.strip():
                ex["avatar_path"] = body.avatar_path.strip()
            if body.known_for:
                ex["known_for"] = list(body.known_for)[:4]
        else:
            favs.insert(
                0,
                {
                    "person_id": _person_det_id(name),
                    "tmdb_person_id": int(body.tmdb_person_id) if body.tmdb_person_id else None,
                    "name": name,
                    "role": body.role.strip() or "演员",
                    "note": body.note.strip(),
                    "avatar_path": body.avatar_path.strip(),
                    "known_for": list(body.known_for)[:4],
                    "created_at": utcnow().isoformat(),
                    "scope": scope,
                },
            )
        save_favorite_persons(s, favs)
        fav_person = dict(next((x for x in favs if str(x.get("name") or "").strip().lower() == name.lower()
                                and person_fav_scope(x) == scope), {"name": name}))
    invalidate_response_keys("dashboard:")
    expire_response_keys("emby-views:", "mapping-sublists:")
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    # v2.5.83 哥哥新口径：收藏人物不自动把全部作品加入 VL 库，
    # 未入库只在人物全部作品页标记；不再触发 person_favorite_sync 建意向。
    return {"ok": True, "name": name, "person_works_sync": "disabled_no_auto_add"}


@router.delete("/persons/favorites/{name}", dependencies=[Depends(require_api_auth)])
def delete_favorite_person(name: str, scope: str = Query(default="")):
    from ...core.security import enforce_web_space_access

    nl = name.strip().lower()
    sc = str(scope or "").strip().lower()
    if sc in ("regular", "midnight", "av"):
        enforce_web_space_access({"regular": "exclude", "midnight": "only", "av": "av"}[sc])
    with Session() as s:
        favs = get_favorite_persons(s)
        if sc in ("regular", "midnight", "av"):
            next_favs = [p for p in favs if not (
                str(p.get("name") or "").strip().lower() == nl and person_fav_scope(p) == sc)]
        else:
            next_favs = [p for p in favs if str(p.get("name") or "").strip().lower() != nl]
        save_favorite_persons(s, next_favs)
    invalidate_response_keys("dashboard:")
    expire_response_keys("emby-views:", "mapping-sublists:")
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True}



# ---------------------------------------------------------------- 人物全部作品
# v2.5.82 哥哥定：查看全部作品显示 TMDB 全部作品（电影+剧集），不局限
# VL 库内已有；库内标记已入库/意向，库外可收藏想看。模式隔离：常规
# 不露午夜作品，午夜人物在午夜模式显其全部（含未归午夜大类的意向），
# 全库全显。
class PersonWorkWantReq(BaseModel):
    name: str
    tmdb_id: str
    media_type: str = "movie"
    title: str
    year: Optional[int] = None
    poster_path: str = ""
    adult: bool = False
    scope: str = ""
    value: bool = True  # v2.5.84 小心心开关：True 收藏想看 / False 取消


def _resolve_fav_person(session, name: str, adult_mode: str):
    favs = get_favorite_persons(session)
    nl = name.strip().lower()
    cands = [p for p in favs
             if str(p.get("name") or "").strip().lower() == nl]
    if not cands:
        return None
    want_scope = {"exclude": "regular", "only": "midnight", "av": "av"}.get(adult_mode)
    if want_scope:
        for p in cands:
            if person_fav_scope(p) == want_scope:
                return p
    return cands[0]



def _pw_badge_fields(work, wq):
    """人物墙角标字段与全局 PosterCard 同口径（含 C25 外服可播状态）。"""
    info = (wq or {}).get(work.work_id) or {}
    pp_ok, pp_cnt, pp_srcs = work_provider_playable_info(work)
    return {
        "favorite_intent": favorite_intent_of(work),
        "personal_rating": work.personal_rating,
        "rewatch_worthy": bool(work.rewatch_worthy),
        "rewatch_count": int(work.rewatch_count or 0),
        "is_pinned": bool(work.is_pinned),
        "progress_pct": info.get("progress_pct"),
        "in_library": work.asset_status == "owned",
        "provider_playable": pp_ok,
        "provider_line_count": pp_cnt,
        "provider_sources": pp_srcs,
    }

@router.get("/persons/works", dependencies=[Depends(require_api_auth)])
def person_all_works(name: str = Query(default=""),
                     adult_mode: str = Query(default="exclude")):
    """人物全部作品：TMDB combined_credits ∪ VL 库内 people 匹配。

    每条标 state：owned=已入库 / intent=库内意向 / outside=库外；
    TMDB 拉不到时退回库内列表并标 tmdb_ok=false，不假报全部。"""
    from ...services.classifier import is_av_visible, is_midnight_visible, is_regular_visible
    from ...services.person_favorite_sync import _collect_entries, resolve_person_tmdb_id
    from ...services.tmdb_enricher import _tmdb_get
    from ...services.watch_queue import compute_watch_queue

    person_name = str(name or "").strip()
    if not person_name:
        raise HTTPException(status_code=400, detail="请输入人物姓名")
    amode = str(adult_mode or "exclude").strip().lower()
    if amode not in ("exclude", "only", "all", "av"):
        amode = "exclude"
    if amode == "av":
        from ...adapters.av_metadata.provider import get_av_person_all_works
        from ...core.security import enforce_web_space_access

        enforce_web_space_access("av")
        with Session() as s:
            return get_av_person_all_works(s, person_name)
    live_works, _by_id, _dead = get_alive_works_snapshot()
    with Session() as s:
        api_key = get_tmdb_api_key(s)
        fav = _resolve_fav_person(s, person_name, amode)
        try:
            _wq = compute_watch_queue(s, adult_mode="all")
        except Exception:
            _wq = {}
    scope = person_fav_scope(fav) if fav else (
        "av" if amode == "av" else ("midnight" if amode == "only" else "regular"))
    pid = (fav or {}).get("tmdb_person_id")

    # VL 库内：TMDB ID 索引 + people 精确姓名匹配
    by_tmdb = {}
    for w in live_works:
        if (w.tmdb_id or "").strip():
            by_tmdb.setdefault((w.media_type, str(w.tmdb_id).strip()), w)
    nl = person_name.lower()
    local_matched = [w for w in live_works
                     if any(isinstance(x, dict)
                            and nl == str(x.get("Name") or "").strip().lower()
                            for x in ((w.meta_json or {}).get("people") or []))]

    entries = []
    tmdb_ok = False
    if api_key and amode != "av":
        try:
            with httpx.Client(timeout=20.0,
                              headers={"Accept": "application/json"}) as cli:
                if not pid:
                    found = resolve_person_tmdb_id(cli, api_key, person_name)
                    if found:
                        pid = int(found["id"])
                if pid:
                    credits = _tmdb_get(cli, f"/person/{pid}/combined_credits",
                                        api_key)
                    if credits:
                        entries = _collect_entries(credits)
                        tmdb_ok = True
        except Exception:
            entries = []

    items = []
    seen_keys = set()

    def _mode_keep(work, adult_flag: bool) -> bool:
        if amode == "av":
            return work is not None and is_av_visible(work)
        if work is not None and is_av_visible(work):
            return False
        if amode == "all":
            return True
        if amode == "exclude":
            if adult_flag:
                return False
            return work is None or is_regular_visible(work)
        # only：午夜人物的全部作品都显（含未归午夜大类）；常规人物
        # 在午夜模式只显其午夜作品，不串常规。
        if scope == "midnight":
            return True
        if adult_flag:
            return True
        return work is not None and is_midnight_visible(work)

    for e in entries:
        mt, tid = e["media_type"], e["tmdb_id"]
        seen_keys.add((mt, tid))
        item = e["item"]
        work = by_tmdb.get((mt, tid))
        adult_flag = bool(item.get("adult")) or (
            work is not None and is_midnight_visible(work))
        if not _mode_keep(work, adult_flag):
            continue
        rel = str(item.get("release_date") or item.get("first_air_date") or "")
        year = int(rel[:4]) if len(rel) >= 4 and rel[:4].isdigit() else None
        poster = str(item.get("poster_path") or "")
        if work is not None:
            state = "owned" if work.asset_status == "owned" else "intent"
            items.append({
                "title": work.canonical_title, "year": work.year or year,
                "media_type": mt, "tmdb_id": tid, "work_id": str(work.work_id),
                "state": state, "is_favorite": bool(work.is_favorite), "watch_bucket": (_wq.get(work.work_id) or {}).get("bucket", ""),
                "is_played": bool(work.is_played), "is_finished": bool((_wq.get(work.work_id) or {}).get("is_finished")),
                "rating": work.rating, "adult": adult_flag,
                "roles": [r[0] for r in e["roles"]],
                "poster_url": work_image_url(work),
                "poster_path": poster,
                "overview": (work.overview or str(item.get("overview") or ""))[:140],
                **_pw_badge_fields(work, _wq),
            })
        else:
            items.append({
                "title": e["title"], "year": year, "media_type": mt,
                "tmdb_id": tid, "work_id": "", "state": "outside",
                "is_favorite": False, "is_played": False,
                "rating": (round(float(item["vote_average"]), 1)
                           if item.get("vote_average") else None),
                "adult": adult_flag, "roles": [r[0] for r in e["roles"]],
                "overview": str(item.get("overview") or "")[:140],
                "poster_url": (f"/api/v1/persons/avatar?path="
                               f"{urllib.parse.quote(poster)}" if poster else ""),
                "poster_path": poster,
            })
    # 库内 people 匹配但 TMDB credits 没有的（本地独有/无 TMDB ID）补上
    for w in local_matched:
        key = (w.media_type, str(w.tmdb_id or "").strip())
        if key[1] and key in seen_keys:
            continue
        adult_flag = is_midnight_visible(w)
        if not _mode_keep(w, adult_flag):
            continue
        items.append({
            "title": w.canonical_title, "year": w.year,
            "media_type": w.media_type, "tmdb_id": str(w.tmdb_id or ""),
            "work_id": str(w.work_id),
            "state": "owned" if w.asset_status == "owned" else "intent",
            "is_favorite": bool(w.is_favorite), "watch_bucket": (_wq.get(w.work_id) or {}).get("bucket", ""), "is_played": bool(w.is_played), "is_finished": bool((_wq.get(w.work_id) or {}).get("is_finished")),
            "rating": w.rating,
            "adult": adult_flag, "roles": [],
            "overview": (w.overview or "")[:140],
            **_pw_badge_fields(w, _wq),
            "poster_url": work_image_url(w),
            "poster_path": "",
        })
    items.sort(key=lambda x: (-(x["year"] or 0), -(x["rating"] or 0),
                              x["title"]))
    counts = {"total": len(items),
              "owned": sum(1 for x in items if x["state"] == "owned"),
              "intent": sum(1 for x in items if x["state"] == "intent"),
              "outside": sum(1 for x in items if x["state"] == "outside"),
              "not_in_library": sum(1 for x in items if x["state"] != "owned"),
              "movie": sum(1 for x in items if x["media_type"] == "movie"),
              "tv": sum(1 for x in items if x["media_type"] != "movie")}
    return {"name": person_name, "scope": scope, "adult_mode": amode,
            "tmdb_person_id": pid, "tmdb_ok": tmdb_ok,
            "counts": counts, "items": items}


@router.get("/persons/avdb-image", dependencies=[Depends(require_api_auth)])
def avdb_cover_proxy_route(url: str = Query(default=""), number: str = Query(default="")):
    """V3.5.2 AV 独立域图片代理：拉取本机 AVDB / JavDB 封面图（严格校验 AV 空间权限）。"""
    from fastapi.responses import Response as _Resp

    from ...adapters.av_metadata.provider import fetch_avdb_cover_proxy_bytes
    from ...core.security import enforce_web_space_access

    enforce_web_space_access("av")
    with Session() as s:
        got = fetch_avdb_cover_proxy_bytes(s, url, number=number)
    if not got:
        raise HTTPException(status_code=404, detail="image not found")
    return _Resp(content=got[0], media_type=got[1], headers={"Cache-Control": "private, no-store"})


@router.get("/persons/provider-image", dependencies=[Depends(require_api_auth)])
def av_provider_cover_proxy_route(
    source_id: str = Query(default=""),
    item_id: str = Query(default=""),
):
    """C20 契约：AV 女优库外作品供源服兜底封面代理（仅允许已配置 AV 域源，严格校验 AV 空间权限）。"""
    from fastapi.responses import Response as _Resp

    from ...adapters.av_metadata.provider import fetch_av_provider_item_image_bytes
    from ...core.security import enforce_web_space_access

    enforce_web_space_access("av")
    with Session() as s:
        got = fetch_av_provider_item_image_bytes(s, source_id, item_id)
    if not got:
        raise HTTPException(status_code=404, detail="image not found")
    return _Resp(content=got[0], media_type=got[1], headers={"Cache-Control": "private, max-age=3600"})


@router.post("/persons/works/want", dependencies=[Depends(require_api_auth)])
def person_work_want(body: PersonWorkWantReq):
    """人物作品收藏想看开关（小心心）：登记意向作品 + 真收藏（VL 内点收藏口径）。

    墓碑作品拦截不复活；已在库则直接收藏。"""
    from sqlalchemy import select as _select

    from ...models.schema import Tombstone
    from ...services.sync_engine import _find_or_create_work
    from ...services.watch_queue import apply_work_favorite

    mt = "movie" if body.media_type == "movie" else "tv"
    if not body.tmdb_id.strip() or not body.title.strip():
        raise HTTPException(status_code=400, detail="缺少 TMDB ID 或片名")
    if not body.value:
        # v2.5.84 小心心再点取消：只清收藏（与详情取消收藏同口径），
        # 不删作品/不建墓碑，意向记录保留可再点恢复；库外无作品幂等返回。
        with Session() as s:
            w = s.scalars(_select(Work).where(
                Work.tmdb_id == body.tmdb_id.strip(),
                Work.media_type == mt,
                Work.merged_into_work_id.is_(None))).first()
            if w is None:
                return {"ok": True, "work_id": "", "created": False,
                        "state": "outside", "is_favorite": False}
            apply_work_favorite(s, w, False, note="人物作品取消收藏想看")
            s.commit()
            result = {"ok": True, "work_id": str(w.work_id),
                      "created": False,
                      "state": "owned" if w.asset_status == "owned" else "intent",
                      "is_favorite": False}
        invalidate_response_keys("dashboard:")
        expire_response_keys("emby-views:", "mapping-sublists:")
        return result
    with Session() as s:
        dead = set(s.scalars(_select(Tombstone.work_id).where(
            Tombstone.active.is_(True), Tombstone.scope == "work",
            Tombstone.work_id.is_not(None))).all())
        fav = _resolve_fav_person(s, body.name, "all")
        pid = (fav or {}).get("tmdb_person_id") or ""
        # v3.5.35 空间决定分类：午夜人物/午夜空间点收藏的作品归午夜，
        # 不靠 TMDB adult 标记（港产三级片 TMDB adult=false，此前
        # 《外賣情人》《靈界誘惑》无信号判 normal 混进常规收藏）。
        # body.scope 前端可传；没传时按人物收藏 scope 兜底。
        _want_scope = str(body.scope or "").strip().lower() or \
            person_fav_scope(fav or {})
        _want_midnight = bool(body.adult) or _want_scope in ("midnight", "only")
        w, is_new = _find_or_create_work(
            s, media_type=mt, title=body.title.strip(), year=body.year,
            genres=["情色"] if _want_midnight else [],
            meta_json={"midnight_intake": True} if _want_midnight else None,
            tmdb_id=body.tmdb_id.strip(),
            intake_kind="person_want",
            intake_label=f"人物作品收藏想看:{body.name}",
            source_key=str(pid), asset_status="intent",
            dead_work_ids=dead)
        if w is None:
            raise HTTPException(status_code=409,
                                detail="该作品已手动删除（墓碑），不自动加回")
        if body.poster_path and not w.poster_path:
            w.poster_path = f"https://image.tmdb.org/t/p/w500{body.poster_path}"
        meta = dict(w.meta_json or {})
        people = list(meta.get("people") or [])
        if not any(isinstance(x, dict)
                   and str(x.get("Name") or "").strip().lower()
                   == body.name.strip().lower() for x in people):
            people.append({"Name": body.name.strip(), "Role": "演员",
                           "Type": "Actor", "TmdbPersonId": str(pid)})
            meta["people"] = people
            w.meta_json = meta
        apply_work_favorite(s, w, True, note="人物作品收藏想看", loved=True)
        s.commit()
        result = {"ok": True, "work_id": str(w.work_id), "created": bool(is_new),
                  "state": "owned" if w.asset_status == "owned" else "intent",
                  "is_favorite": True}
    invalidate_response_keys("dashboard:")
    expire_response_keys("emby-views:", "mapping-sublists:")
    return result
