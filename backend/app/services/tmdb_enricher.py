"""TMDB 元数据与高清海报自动刮削补全服务（用于外部片单 / 文本 / AI 导入作品）。

未配置 TMDB API Key 时安全静默跳过，绝不影响主流程；
配置后自动补全 tmdb_id、imdb_id、评分、简介、体裁、国家地区与本地离线海报，
使外部片单导入的作品在 Vidora 中可直接触发跨服聚合播放。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy import select

from ..core import config
from ..db.session import Session
from ..models.schema import AppState, Episode, ExternalId, Work
from .classifier import apply_assessment, assess_midnight, classify_work
from .base_filter import without_base_filter

TMDB_API_BASE = "https://api.themoviedb.org/3"
TMDB_IMG_BASE = "https://image.tmdb.org/t/p"


def get_tmdb_api_key(session=None) -> str:
    """优先从数据库 AppState 读取，其次读取环境变量 TMDB_API_KEY。"""
    if session is not None:
        row = session.get(AppState, "tmdb_settings")
        if row and isinstance(row.value, dict) and str(row.value.get("api_key") or "").strip():
            from .secret_vault import decrypt_value

            return decrypt_value(row.value["api_key"]).strip()
    return (config.TMDB_API_KEY or "").strip()


def _download_tmdb_image(client: httpx.Client, img_path: str, work_id_hex: str, kind: str = "primary") -> bool:
    if not img_path:
        return False
    size = "w500" if kind == "primary" else "w1280"
    dest = config.POSTER_DIR / f"{work_id_hex}_{kind}.jpg"
    if dest.exists() and dest.stat().st_size > 1000:
        return True
    try:
        # 图片直连优先，避免代理不可达时每张等超时
        with httpx.Client(timeout=15.0, trust_env=False) as direct:
            r = direct.get(f"{TMDB_IMG_BASE}/{size}{img_path}")
        if r.status_code == 200 and len(r.content) > 1000:
            config.POSTER_DIR.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(r.content)
            return True
    except Exception:
        return False
    return False


def _has_cjk(text: Any) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in str(text or ""))


def _tmdb_get(client: httpx.Client, path: str, api_key: str, **params: Any) -> Optional[Dict[str, Any]]:
    """TMDB zh-CN 请求；代理不可达时直连重试（2026-12-15 代理 .66 断、直连通）。"""
    q = {"api_key": api_key, "language": "zh-CN", **params}
    # 直连优先（TMDB 直连可达；代理 .66 断时每请求等超时太慢），直连失败再走代理 client
    try:
        with httpx.Client(timeout=10.0, trust_env=False,
                          headers={"Accept": "application/json"}) as direct:
            r = direct.get(f"{TMDB_API_BASE}{path}", params=q)
    except Exception:
        try:
            r = client.get(f"{TMDB_API_BASE}{path}", params=q, timeout=10.0)
        except Exception:
            return None
    try:
        if r.status_code != 200:
            return None
        data = r.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None



def _norm_title(t):
    import re as _re
    return _re.sub(r"[^0-9a-z\u4e00-\u9fff]+","",str(t or "").lower())

def _imdb_suggest(work) -> str:
    """缺 TMDB 时按片名+年份查 IMDb 公开建议接口回填 tt 号（v2.5.66 哥哥定）。
    只认年份吻合（±1）且类型吻合的唯一/首位结果，拿不准不填防串片。"""
    import urllib.parse as _up
    titles=[]
    for t in (work.canonical_title, work.original_title):
        t=str(t or "").strip()
        if t and t not in titles: titles.append(t)
    want_q = {"movie"} if work.media_type=="movie" else {"tvSeries","tvMiniSeries","tvSpecial"}
    for title in titles:
        try:
            with httpx.Client(timeout=10.0, trust_env=False, headers={"User-Agent":"Mozilla/5.0","Accept":"application/json"}) as c:
                r=c.get("https://v3.sg.media-imdb.com/suggestion/x/"+_up.quote(title)+".json")
            if r.status_code!=200: continue
            rows=[x for x in (r.json().get("d") or []) if isinstance(x,dict)
                  and str(x.get("id") or "").startswith("tt") and x.get("qid") in want_q]
        except Exception:
            continue
        if work.year:
            rows=[x for x in rows if x.get("y") and abs(int(x["y"])-int(work.year))<=1]
        if not rows: continue
        exact=[x for x in rows if _norm_title(x.get("l")) in {_norm_title(t) for t in titles}]
        pick=(exact or rows)[0] if (exact or len(rows)==1 or rows[0].get("y")==work.year) else None
        if pick: return str(pick["id"])
    return ""

def _ensure_external_id(session, work, provider, scope, ext):
    if not ext: return
    ex=session.scalar(select(ExternalId.id).where(ExternalId.provider==provider,
        ExternalId.provider_scope==scope, ExternalId.external_id==ext))
    if not ex:
        session.add(ExternalId(work_id=work.work_id, provider=provider,
            provider_scope=scope, external_id=ext, source_key=""))

@without_base_filter
def enrich_work_with_tmdb(session, work: Work, api_key: str, client: Optional[httpx.Client] = None,
                          batch: bool = False) -> bool:
    """按 tmdb_id / imdb_id / 片名+年份反查 TMDB 并就地补全 work 元数据与本地离线海报。"""
    from .classifier import is_av_visible
    if not api_key or work is None or is_av_visible(work):
        return False
    own_client = client is None
    cli = client or httpx.Client(timeout=15.0, headers={"Accept": "application/json"})
    try:
        mt = "movie" if work.media_type == "movie" else "tv"
        tid = (work.tmdb_id or "").strip()

        # 0. 缺 TMDB 且缺 IMDb：先自动补 IMDb（有 IMDb 不算 ID 缺失），再用它反查 TMDB
        if not tid and not (work.imdb_id or "").strip():
            _im=_imdb_suggest(work)
            if _im:
                work.imdb_id=_im
                _ensure_external_id(session, work, "imdb", mt, _im)
        # 1. 若无 tmdb_id，优先按 imdb_id 精确反查
        if not tid and (work.imdb_id or "").strip():
            found = _tmdb_get(cli, f"/find/{work.imdb_id.strip()}", api_key, external_source="imdb_id")
            if found:
                bucket = found.get("movie_results" if mt == "movie" else "tv_results") or []
                if not bucket:
                    bucket = (found.get("movie_results") or []) + (found.get("tv_results") or [])
                if bucket and bucket[0].get("id"):
                    tid = str(bucket[0]["id"])

        # 2. 仍无 tmdb_id，按片名 + 年份搜索（v2.5.82：include_adult=true，
        # 否则午夜/成人片被 TMDB 搜索默认过滤永远 no_match；候选须验
        # 片名精确匹配或年份吻合，不再盲取第一条防串片。年份常差 1 年
        # （如红高粱库内 1987/TMDB 1988），带年份无结果放宽再搜。）
        if not tid and (work.canonical_title or "").strip():
            _titles = []
            for _t in (work.original_title, work.canonical_title):
                _t = str(_t or "").strip()
                if _t and _t not in _titles:
                    _titles.append(_t)
            _cands = []
            for _q in _titles:
                for _with_year in ((True, False) if work.year else (False,)):
                    sp: Dict[str, Any] = {"query": _q, "include_adult": "true"}
                    if _with_year:
                        sp["year" if mt == "movie" else "first_air_date_year"] = int(work.year)
                    searched = _tmdb_get(cli, f"/search/{mt}", api_key, **sp)
                    _cands.extend((searched or {}).get("results") or [])
                    if _cands:
                        break
                if _cands:
                    break
            _want = {_norm_title(t) for t in _titles}
            def _score(r):
                _rt = {_norm_title(r.get("title") or r.get("name") or ""),
                       _norm_title(r.get("original_title") or r.get("original_name") or "")}
                _exact = bool(_want & _rt)
                _rel = str(r.get("release_date") or r.get("first_air_date") or "")[:4]
                _yd = abs(int(_rel) - int(work.year)) if (_rel.isdigit() and work.year) else 99
                return (0 if _exact else 1, _yd, -float(r.get("popularity") or 0))
            _cands = [r for r in _cands if isinstance(r, dict) and r.get("id")]
            if _cands:
                _best = sorted(_cands, key=_score)[0]
                _sc = _score(_best)
                # 精确片名（年份差≤2 或无年份）或年份完全吻合才认
                if (_sc[0] == 0 and _sc[1] <= 2) or _sc[1] == 0:
                    tid = str(_best["id"])

        if not tid:
            return bool((work.imdb_id or "").strip())

        # v2.5.82 重复守卫：该 TMDB ID 已属库内另一部（同名重复意向，
        # 如红高粱 1987 午夜意向 vs 1988 已入库），强写会撞唯一索引整部
        # 回滚且原因误记 no_match。标记 duplicate 分类，不写 ID、不合并
        # （跨午夜/常规分类不擅自合并，等哥哥在重复治理里定）。
        _dup = session.scalar(select(Work.work_id).where(
            Work.tmdb_id == tid, Work.media_type == mt,
            Work.work_id != work.work_id, Work.merged_into_work_id.is_(None)))
        if _dup:
            meta = dict(work.meta_json or {})
            meta["tmdb_enrich_attempt"] = {
                "at": datetime.now(timezone.utc).isoformat(),
                "reason": "duplicate", "duplicate_tmdb_id": tid}
            work.meta_json = meta
            return False

        # v2.5.82 批量补全提速：已有 TMDB ID 且演职员齐全时用轻详情
        # （不带 credits/translations 大包），缺 ID/演职员才拉全量。
        _light = batch and bool((work.tmdb_id or "").strip()) and bool(
            ((work.meta_json or {}).get("people")))
        detail = _tmdb_get(cli, f"/{mt}/{tid}", api_key,
                           **({} if _light else
                              {"append_to_response":
                               "external_ids,credits,alternative_titles,translations"}))
        if not detail:
            return False

        work.tmdb_id = tid
        ext_ids = detail.get("external_ids") or {}
        imdb = str(detail.get("imdb_id") or ext_ids.get("imdb_id") or "").strip()
        if imdb and not work.imdb_id:
            work.imdb_id = imdb
        if work.imdb_id:
            _ensure_external_id(session, work, "imdb", mt, str(work.imdb_id).strip())

        orig_t = str(detail.get("original_title") or detail.get("original_name") or "").strip()
        if orig_t and not work.original_title:
            work.original_title = orig_t
        # 片名全中文（老板 2026-12-15）：TMDB zh-CN 名有中文且现名无中文时换中文名，
        # 英文名保留在 original_title 不丢
        zh_title = str(detail.get("title") or detail.get("name") or "").strip()
        if not _has_cjk(zh_title):
            # TMDB 主名仍英文时取中文别名/翻译（CN 优先，如 Severance->人生切割术）
            _cands = []
            _tr = ((detail.get("translations") or {}).get("translations") or [])
            for _x in _tr:
                if _x.get("iso_639_1") == "zh":
                    _t = str((_x.get("data") or {}).get("title") or (_x.get("data") or {}).get("name") or "").strip()
                    if _t and _has_cjk(_t):
                        _cands.append(({"CN": 0, "SG": 1, "TW": 2, "HK": 3}.get(_x.get("iso_3166_1"), 4), _t))
            _at = detail.get("alternative_titles") or {}
            for _x in (_at.get("titles") or _at.get("results") or []):
                _t = str(_x.get("title") or "").strip()
                if _t and _has_cjk(_t) and _x.get("iso_3166_1") in ("CN", "SG", "TW", "HK"):
                    _cands.append(({"CN": 0, "SG": 1, "TW": 2, "HK": 3}.get(_x.get("iso_3166_1"), 4) + 10, _t))
            if _cands:
                zh_title = sorted(_cands)[0][1]
        if zh_title and _has_cjk(zh_title) and not _has_cjk(work.canonical_title):
            if not work.original_title or work.original_title == zh_title:
                work.original_title = work.canonical_title
            work.canonical_title = zh_title[:512]
            work.sort_title = zh_title.lower()[:512]

        rel = str(detail.get("release_date") or detail.get("first_air_date") or "").strip()
        if rel and len(rel) >= 4 and rel[:4].isdigit() and not work.year:
            work.year = int(rel[:4])

        if detail.get("overview") and (not work.overview
                                        or (not _has_cjk(work.overview) and _has_cjk(detail["overview"]))):
            work.overview = str(detail["overview"]).strip()
        if detail.get("vote_average") and not work.rating:
            work.rating = round(float(detail["vote_average"]), 1)

        genres = [str(g.get("name")).strip() for g in (detail.get("genres") or []) if isinstance(g, dict) and g.get("name")]
        if genres:
            work.genres = genres

        countries = [
            str(c.get("iso_3166_1") or c.get("name") or "").strip()
            for c in (detail.get("production_countries") or [])
            if isinstance(c, dict) and (c.get("iso_3166_1") or c.get("name"))
        ]
        if not countries and isinstance(detail.get("origin_country"), list):
            countries = [str(x).strip() for x in detail["origin_country"] if x]
        if countries:
            work.origin_country = countries

        meta = dict(work.meta_json or {})
        if detail.get("vote_count") is not None:
            meta["tmdb_vote_count"] = int(detail.get("vote_count") or 0)
        if mt == "tv" and detail.get("number_of_episodes"):
            meta["tmdb_aired_episodes"] = int(detail.get("number_of_episodes") or 0)
        if mt == "tv":
            # 连载状态/下一集/上一集每次刷新（旧逻辑只填空，状态会过期）
            if detail.get("status"):
                meta["status"] = str(detail["status"])
            for _k in ("next_episode_to_air", "last_episode_to_air"):
                _v = detail.get(_k)
                if isinstance(_v, dict) and _v.get("air_date"):
                    meta[_k] = {
                        "season_number": _v.get("season_number"),
                        "episode_number": _v.get("episode_number"),
                        "name": str(_v.get("name") or ""),
                        "overview": str(_v.get("overview") or ""),
                        "air_date": str(_v.get("air_date") or ""),
                        "runtime": _v.get("runtime"),
                        "rating": _v.get("vote_average"),
                    }
                elif _k == "next_episode_to_air":
                    meta.pop(_k, None)
        if rel and not meta.get("premiere_date"):
            meta["premiere_date"] = f"{rel}T00:00:00.0000000Z"
        if detail.get("status") and not meta.get("status"):
            meta["status"] = str(detail["status"])
        rt_min = detail.get("runtime") or ((detail.get("episode_run_time") or [0])[0] if isinstance(detail.get("episode_run_time"), list) else 0)
        if rt_min and not meta.get("runtime_ticks"):
            meta["runtime_ticks"] = int(rt_min) * 60 * 10_000_000
        if detail.get("tagline") and not meta.get("taglines"):
            meta["taglines"] = [str(detail["tagline"])]
        if not meta.get("studios"):
            studios = [
                {"Name": str(p["name"]), "Id": str(p.get("id") or "")}
                for p in (detail.get("production_companies") or [])[:5]
                if isinstance(p, dict) and p.get("name")
            ]
            if studios:
                meta["studios"] = studios
        credits = detail.get("credits") or {}
        if not meta.get("people"):
            people: List[Dict[str, str]] = []
            for cr in (credits.get("crew") or []):
                if isinstance(cr, dict) and cr.get("job") == "Director" and cr.get("name"):
                    entry = {"Name": str(cr["name"]), "Role": "Director", "Type": "Director"}
                    if cr.get("id"):
                        entry["TmdbPersonId"] = str(cr["id"])
                    if cr.get("profile_path"):
                        entry["ProfilePath"] = str(cr["profile_path"])
                    people.append(entry)
            for ca in (credits.get("cast") or [])[:10]:
                if isinstance(ca, dict) and ca.get("name"):
                    entry = {"Name": str(ca["name"]), "Role": str(ca.get("character") or ""), "Type": "Actor"}
                    if ca.get("id"):
                        entry["TmdbPersonId"] = str(ca["id"])
                    if ca.get("profile_path"):
                        entry["ProfilePath"] = str(ca["profile_path"])
                    people.append(entry)
            if people:
                meta["people"] = people
        else:
            # 已有演职表：按姓名/角色匹配 TMDB credits，补人物 ID 与头像路径
            cand = [c for c in (credits.get("cast") or []) + (credits.get("crew") or [])
                    if isinstance(c, dict) and c.get("name")]
            by_name = {}
            by_char = {}
            for c in cand:
                by_name.setdefault(str(c["name"]), c)
                if c.get("original_name"):
                    by_name.setdefault(str(c["original_name"]), c)
                if c.get("character"):
                    by_char.setdefault(str(c["character"]), c)
            changed = False
            for p in meta.get("people") or []:
                if not isinstance(p, dict) or (p.get("ProfilePath") and p.get("TmdbPersonId")):
                    continue
                hit = by_name.get(str(p.get("Name") or "")) or by_char.get(str(p.get("Role") or ""))
                if hit:
                    if hit.get("id") and not p.get("TmdbPersonId"):
                        p["TmdbPersonId"] = str(hit["id"]); changed = True
                    if hit.get("profile_path") and not p.get("ProfilePath"):
                        p["ProfilePath"] = str(hit["profile_path"]); changed = True
            if changed:
                meta["people"] = list(meta["people"])
        work.meta_json = meta

        # 写入 TMDB 外部 ID 映射（幂等）
        ex = session.scalar(
            select(ExternalId.id).where(
                ExternalId.provider == "tmdb",
                ExternalId.provider_scope == mt,
                ExternalId.external_id == tid,
            )
        )
        if not ex:
            session.add(ExternalId(work_id=work.work_id, provider="tmdb", provider_scope=mt, external_id=tid, source_key=""))

        # 自动重算精准分类（v2.5.76：手动锁定优先，自动补全不覆盖）
        cat, src = classify_work(
            media_type=mt,
            title=work.canonical_title or "",
            genres=work.genres or [],
            origin_country=work.origin_country or [],
            original_title=work.original_title or work.canonical_title or "",
            official_rating=str(meta.get("official_rating") or ""),
            tags=list(meta.get("tags") or []),
            is_erotic=(work.primary_category == "午夜剧场"
                       or bool(meta.get("source_midnight"))
                       or bool(meta.get("nude_curated"))
                       or bool(meta.get("midnight_intake"))),
        )
        _a = assess_midnight(
            genres=work.genres or [], tags=list(meta.get("tags") or []),
            official_rating=str(meta.get("official_rating") or ""),
            curated_midnight=bool(meta.get("nude_curated") or meta.get("midnight_intake")),
            source_midnight=bool(meta.get("source_midnight")))
        if work.classification_state == "av" or work.primary_category == "AV":
            pass  # v3.5.30：AV 两轴不被 TMDB 补全分类翻回常规/confirmed
        elif meta.get("manual_category_override"):
            apply_assessment(work, _a, manual_single=True)
        elif _a["classification_state"] == "midnight" or _a["review_status"] == "pending":
            apply_assessment(work, _a, bulk_lock=bool(
                work.category_locked and work.category_source == "manual"))
            if _a["classification_state"] != "midnight" and cat != "午夜剧场" \
                    and not work.category_locked:
                work.primary_category = cat
                work.category_source = src
        elif not work.category_locked:
            work.primary_category = cat
            work.category_source = src
            work.classification_state = "normal"
            work.review_status = "confirmed"
            work.classification_evidence = _a

        # v2.5.50 回写海报/背景路径字段（此前只下文件不写字段，
        # 缺海报计数永远清不掉、自动补全反复跑同一批）
        if detail.get("poster_path") and not (work.poster_path or "").strip():
            work.poster_path = str(detail["poster_path"])
        if detail.get("backdrop_path") and not (work.backdrop_path or "").strip():
            work.backdrop_path = str(detail["backdrop_path"])
        # 下载离线高清海报与背景横幅（v2.5.82 批量只下主海报，背景
        # w1280 大图拖慢整轮，详情/海报缓存按需再拉）
        _download_tmdb_image(cli, str(detail.get("poster_path") or ""), work.work_id.hex, "primary")
        if not batch:
            _download_tmdb_image(cli, str(detail.get("backdrop_path") or ""), work.work_id.hex, "backdrop")
        return True
    finally:
        if own_client:
            cli.close()



_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _is_generic_ep_title(t: Any) -> bool:
    import re as _re
    return bool(_re.fullmatch(r"(第\s*\d+\s*集|Episode\s*\d+|E\d+)", str(t or "").strip(), _re.I))


def backfill_episode_metadata(session, work: Work, api_key: str, client: Optional[httpx.Client] = None) -> Dict[str, Any]:
    """TMDB 季集补全（老板 2026-12-15：集信息能补全补）。

    - 存量集：补标题（真标题覆盖通用标题）、简介、播出日、片长、评分、TMDB 集 ID、剧照路径
    - 未播集：air_date 在未来且库里无记录的，存 work.meta_json.future_episodes，
      播放器据此显示下一集播出日/未播集；不建 Episode 行，不污染已看/缺集统计
    - AirDays：按下集/未来集/最近已播集的星期推导
    只补空/通用，不覆盖源服已有的真实简介与播出日（TMDB 与源服不一致时以源服为准）。
    """
    stats = {"seasons": 0, "eps_seen": 0, "eps_updated": 0, "future": 0}
    if not api_key or work.media_type != "tv" or not (work.tmdb_id or "").strip():
        return stats
    from datetime import datetime, timedelta, timezone
    today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    own = client is None
    cli = client or httpx.Client(timeout=15.0, headers={"Accept": "application/json"})
    try:
        detail = _tmdb_get(cli, f"/tv/{work.tmdb_id.strip()}", api_key)
        if not detail:
            return stats
        meta = dict(work.meta_json or {})
        if detail.get("status"):
            meta["status"] = str(detail["status"])
        if detail.get("number_of_episodes"):
            meta["tmdb_aired_episodes"] = int(detail.get("number_of_episodes") or 0)
        for _k in ("next_episode_to_air", "last_episode_to_air"):
            _v = detail.get(_k)
            if isinstance(_v, dict) and _v.get("air_date"):
                meta[_k] = {"season_number": _v.get("season_number"),
                            "episode_number": _v.get("episode_number"),
                            "name": str(_v.get("name") or ""),
                            "overview": str(_v.get("overview") or ""),
                            "air_date": str(_v.get("air_date") or ""),
                            "runtime": _v.get("runtime"), "rating": _v.get("vote_average")}
            elif _k == "next_episode_to_air":
                meta.pop(_k, None)
        eps = session.scalars(select(Episode).where(Episode.work_id == work.work_id)).all()
        ep_map = {(e.season_number, e.episode_number): e for e in eps}
        have_seasons = {e.season_number for e in eps}
        season_nums = []
        for sn in (detail.get("seasons") or []):
            if isinstance(sn, dict) and sn.get("season_number") is not None and int(sn.get("episode_count") or 0) > 0:
                season_nums.append(int(sn["season_number"]))
        # 只拉已有季 + 最新季（含未播季），避免长剧全季重拉
        want = sorted(have_seasons | ({max(season_nums)} if season_nums else set()))
        future: List[Dict[str, Any]] = []
        last_aired_weekday = None
        for snum in want:
            sdetail = _tmdb_get(cli, f"/tv/{work.tmdb_id.strip()}/season/{snum}", api_key)
            if not sdetail:
                continue
            stats["seasons"] += 1
            for te in (sdetail.get("episodes") or []):
                if not isinstance(te, dict) or not te.get("episode_number"):
                    continue
                enum = int(te["episode_number"])
                air = str(te.get("air_date") or "")[:10]
                stats["eps_seen"] += 1
                ep = ep_map.get((snum, enum))
                if ep is None:
                    if air and air > today:
                        future.append({
                            "season_number": snum, "episode_number": enum,
                            "name": str(te.get("name") or ""),
                            "overview": str(te.get("overview") or ""),
                            "air_date": air,
                            "runtime_ticks": int(te["runtime"]) * 60 * 10_000_000 if te.get("runtime") else 0,
                            "rating": te.get("vote_average"),
                            "tmdb_id": str(te.get("id") or ""),
                        })
                    continue
                changed = False
                tname = str(te.get("name") or "").strip()
                if tname and not _is_generic_ep_title(tname) and (
                        _is_generic_ep_title(ep.title)
                        or (not _has_cjk(ep.title) and _has_cjk(tname))):
                    ep.title = tname[:512]
                    changed = True
                tov = str(te.get("overview") or "").strip()
                if tov and (not (ep.overview or "").strip()
                            or (not _has_cjk(ep.overview) and _has_cjk(tov))):
                    ep.overview = tov
                    changed = True
                em = dict(ep.meta_json or {})
                if air and not em.get("premiere_date"):
                    em["premiere_date"] = f"{air}T00:00:00.0000000Z"
                    changed = True
                if te.get("runtime") and not em.get("runtime_ticks"):
                    em["runtime_ticks"] = int(te["runtime"]) * 60 * 10_000_000
                    changed = True
                if te.get("vote_average") and not em.get("community_rating"):
                    em["community_rating"] = te.get("vote_average")
                    changed = True
                if te.get("id") and not em.get("tmdb_id"):
                    em["tmdb_id"] = str(te["id"])
                    changed = True
                if te.get("still_path") and not em.get("still_path"):
                    em["still_path"] = str(te["still_path"])
                    changed = True
                if changed:
                    ep.meta_json = em
                    stats["eps_updated"] += 1
                if air and air <= today:
                    try:
                        last_aired_weekday = datetime.strptime(air, "%Y-%m-%d").weekday()
                    except Exception:
                        pass
        future.sort(key=lambda x: (x["season_number"], x["episode_number"]))
        meta["future_episodes"] = future[:60]
        stats["future"] = len(meta["future_episodes"])
        # AirDays：下集 > 未来集 > 最近已播集星期
        air_day = None
        nxt = meta.get("next_episode_to_air") or {}
        cand = str(nxt.get("air_date") or "")[:10] or (future[0]["air_date"] if future else "")
        if cand:
            try:
                from datetime import datetime as _dt
                air_day = _WEEKDAYS[_dt.strptime(cand, "%Y-%m-%d").weekday()]
            except Exception:
                air_day = None
        if not air_day and last_aired_weekday is not None:
            air_day = _WEEKDAYS[last_aired_weekday]
        if air_day and not meta.get("air_days"):
            meta["air_days"] = [air_day]
        work.meta_json = meta
        return stats
    finally:
        if own:
            cli.close()


def backfill_all_episode_metadata(limit: int = 400) -> Dict[str, Any]:
    """批量补全全部剧集集信息：连载中优先，其次集简介/播出日缺失的（C2 排除 AV、C22 短事务）。"""
    with Session() as s:
        api_key = get_tmdb_api_key(s)
        if not api_key:
            return {"ok": False, "error": "no tmdb key"}
        works = s.scalars(
            select(Work).where(Work.media_type == "tv", Work.merged_into_work_id.is_(None),
                               Work.classification_state != "av", Work.primary_category != "AV",
                               Work.tmdb_id != "")
        ).all()
        def _prio(w: Work):
            st = str((w.meta_json or {}).get("status") or "")
            return (0 if st == "Continuing" else 1, -(w.episode_count or 0))
        works.sort(key=_prio)
        work_ids = [w.work_id for w in works[:max(1, limit)]]
    total = {"works": 0, "eps_updated": 0, "future": 0, "seasons": 0}
    with httpx.Client(timeout=15.0, headers={"Accept": "application/json"}) as cli:
        for wid in work_ids:
            with Session() as s_one:
                w = s_one.get(Work, wid)
                if w is None:
                    continue
                try:
                    st = backfill_episode_metadata(s_one, w, api_key, client=cli)
                    total["works"] += 1
                    total["eps_updated"] += st["eps_updated"]
                    total["future"] += st["future"]
                    total["seasons"] += st["seasons"]
                    s_one.commit()
                except Exception:
                    s_one.rollback()
    return {"ok": True, **total}



def backfill_chinese_metadata(limit: int = 600) -> Dict[str, Any]:
    """片名/介绍全中文批量补全：无中文片名、无中文或空简介的作品走 TMDB zh-CN（C2 排除 AV、C22 短事务）。"""
    with Session() as s:
        api_key = get_tmdb_api_key(s)
        if not api_key:
            return {"ok": False, "error": "no tmdb key"}
        works = s.scalars(
            select(Work).where(Work.merged_into_work_id.is_(None),
                               Work.classification_state != "av", Work.primary_category != "AV",
                               Work.tmdb_id != "")
        ).all()
        cand_ids = [w.work_id for w in works
                    if not _has_cjk(w.canonical_title)
                    or not (w.overview or "").strip()
                    or not _has_cjk(w.overview)][:max(1, limit)]
    done = 0
    with httpx.Client(timeout=10.0, headers={"Accept": "application/json"}) as cli:
        for wid in cand_ids:
            with Session() as s_one:
                w = s_one.get(Work, wid)
                if w is None:
                    continue
                try:
                    if enrich_work_with_tmdb(s_one, w, api_key, client=cli):
                        done += 1
                    s_one.commit()
                except Exception:
                    s_one.rollback()
    return {"ok": True, "candidates": len(cand_ids), "enriched": done}


# v2.5.50 TMDB 自动补全：后台周期/手动触发，全部补齐不靠逐批点；
# 补不上的记原因+退避重试（TMDB 暂无数据 7 天、请求失败 1 小时），
# 页面显示剩余数/进度/原因分类。30 部只是旧版单次上限，不是真缺数。
ENRICH_STATE_KEY = "tmdb_enrich_state"
_ENRICH_LOCK = threading.Lock()
_REASON_LABELS = {"no_match": "TMDB 没搜到匹配", "no_rating": "TMDB 暂无评分",
                  "no_overview": "TMDB 暂无简介", "no_poster": "TMDB 暂无海报",
                  "failed": "请求失败待重试",
                  "duplicate": "与库内已有作品重复（同 TMDB ID）"}


def _film_only_clause():
    """AV 独立域作品严禁进入 TMDB 刮削/缺元数据统计。"""
    return (
        Work.merged_into_work_id.is_(None),
        (Work.classification_state.is_(None) | (Work.classification_state != "av")),
        (Work.primary_category.is_(None) | (Work.primary_category != "AV")),
    )


def _missing_clause():
    return (*_film_only_clause(),
            (((Work.tmdb_id == "") | (Work.tmdb_id.is_(None)))
             & ((Work.imdb_id == "") | (Work.imdb_id.is_(None))))
            | Work.rating.is_(None)
            | (Work.overview == "") | (Work.overview.is_(None))
            | (Work.poster_path == "") | (Work.poster_path.is_(None)))


def _is_missing(w: Work) -> bool:
    if getattr(w, "classification_state", "") == "av" or getattr(w, "primary_category", "") == "AV":
        return False
    return ((not (w.tmdb_id or "").strip() and not (w.imdb_id or "").strip()) or w.rating is None
            or not (w.overview or "").strip()
            or not (w.poster_path or "").strip())


def _missing_reason(w: Work) -> str:
    att = (w.meta_json or {}).get("tmdb_enrich_attempt") or {}
    if att.get("reason"):
        return str(att["reason"])
    if not (w.tmdb_id or "").strip() and not (w.imdb_id or "").strip():
        return "no_match"
    if w.rating is None:
        return "no_rating"
    if not (w.overview or "").strip():
        return "no_overview"
    return "no_poster"


def tmdb_missing_stats() -> Dict[str, Any]:
    """真缺计数：剩余=缺 TMDB ID/评分/简介/海报任一的作品数。"""
    from sqlalchemy import func
    with Session() as s:
        base = select(Work).where(*_film_only_clause())
        total = s.scalar(select(func.count()).select_from(base.subquery())) or 0
        rows = s.scalars(select(Work).where(*_missing_clause())).all()
        reasons: Dict[str, int] = {}
        for w in rows:
            r = _missing_reason(w)
            reasons[r] = reasons.get(r, 0) + 1
        _all = s.scalars(select(Work).where(*_film_only_clause())).all()
        _no_tmdb = [w for w in _all if not (w.tmdb_id or "").strip()]
        stats = {
            "total": int(total), "remaining": len(rows),
            "no_tmdb_id": len(_no_tmdb),
            "no_tmdb_with_imdb": sum(1 for w in _no_tmdb if (w.imdb_id or "").strip()),
            "no_tmdb_no_imdb": sum(1 for w in _no_tmdb if not (w.imdb_id or "").strip()),
            "no_rating": sum(1 for w in rows if w.rating is None),
            "no_overview": sum(1 for w in rows if not (w.overview or "").strip()),
            "no_poster": sum(1 for w in rows if not (w.poster_path or "").strip()),
            "reasons": {k: {"label": _REASON_LABELS.get(k, k), "count": v}
                        for k, v in sorted(reasons.items())},
            # v2.5.83 剩余分类再分可立即补/退避中，进度不假停也不假完成
            "due_remaining": sum(1 for w in rows if _attempt_due(w, False)),
            "backoff_remaining": sum(1 for w in rows if not _attempt_due(w, False)),
            "configured": bool(get_tmdb_api_key(s)),
        }
    try:
        from .app_state import read_state
        with Session() as s:
            state, _ = read_state(s, ENRICH_STATE_KEY)
        stats["state"] = state or {}
    except Exception:
        stats["state"] = {}
    stats["running"] = _enrich_running_fresh(stats.get("state") or {})
    _st = stats.get("state") or {}
    if stats["running"] and _st.get("total"):
        _st["percent"] = round(100.0 * int(_st.get("checked") or 0)
                               / max(1, int(_st["total"])), 1)
    return stats


def _set_enrich_state(**kw) -> None:
    """v2.5.82 merge_state 是整值替换不是合并：此前只写 checked/percent
    会把 running/total/started_at 抹掉，前端轮询见 running 缺失判完成
    自动结束、进度假停 0%。这里读-改-写保留全部字段并刷心跳。"""
    try:
        from .app_state import merge_state, read_state
        with Session() as s:
            cur, _ = read_state(s, ENRICH_STATE_KEY)
            cur = dict(cur or {})
            cur.update(kw)
            cur["updated_at"] = datetime.now(timezone.utc).isoformat()
            merge_state(s, ENRICH_STATE_KEY, cur)
            s.commit()
    except Exception:
        pass


def _enrich_running_fresh(state: Dict[str, Any]) -> bool:
    """跨进程 running 判定：本地锁或 DB 状态 running 且心跳 180s 内。"""
    if _ENRICH_LOCK.locked():
        return True
    if not (state or {}).get("running"):
        return False
    try:
        ts = datetime.fromisoformat(
            str(state.get("updated_at") or state.get("started_at") or "")
            .replace("Z", "+00:00")).timestamp()
    except Exception:
        return False
    return (time.time() - ts) < 180


def _attempt_due(w: Work, force: bool) -> bool:
    if force:
        return True
    att = (w.meta_json or {}).get("tmdb_enrich_attempt") or {}
    at = str(att.get("at") or "")
    if not at:
        return True
    try:
        ts = datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()
    except Exception:
        return True
    wait = 3600 if att.get("reason") == "failed" else 7 * 24 * 3600
    return (time.time() - ts) >= wait


@without_base_filter
def enrich_missing_works(limit: int = 30, force: bool = False,
                         trigger: str = "manual") -> Dict[str, Any]:
    """自动补齐全部缺失（分批限流跑完为止，不再只补 30 部）。

    v2.5.82：4 并行（单部 detail+海报约 1-3s，串行 2000 部要 40 分钟
    且进度假停被误判卡死）；缺 TMDB/IMDb 优先，其次评分/简介，海报
    最后，真缺先分类清楚；跨进程只跑一轮（DB 心跳判定），手动 force
    撞上 worker 轮次时记 pending_force，本轮结束自动补跑 force 轮。"""
    if not _ENRICH_LOCK.acquire(blocking=False):
        if force:
            _set_enrich_state(pending_force=True)
        return {"ok": True, "running": True, "queued": bool(force),
                "message": "TMDB 自动补全正在运行", **tmdb_missing_stats()}
    # 跨进程：另一进程（worker/app）正在跑且心跳新鲜，不重复开轮
    try:
        from .app_state import read_state
        with Session() as s:
            _cur, _ = read_state(s, ENRICH_STATE_KEY)
        # 本进程刚拿到锁，DB running 只可能来自另一进程
        if _cur and _cur.get("running"):
            _hb = str(_cur.get("updated_at") or _cur.get("started_at") or "")
            try:
                _ts = datetime.fromisoformat(_hb.replace("Z", "+00:00")).timestamp()
            except Exception:
                _ts = 0
            if time.time() - _ts < 180:
                if force:
                    _set_enrich_state(pending_force=True)
                _ENRICH_LOCK.release()
                return {"ok": True, "running": True, "queued": bool(force),
                        "message": "TMDB 自动补全正在运行（另一进程）",
                        **tmdb_missing_stats()}
    except Exception:
        pass
    batch = max(1, min(int(limit or 30), 100))
    started = datetime.now(timezone.utc).isoformat()
    checked = enriched = 0
    # v2.5.83 心跳线程：单批海报下载慢/网络抖动超过 180s 时状态不再
    # 被判假停、也不会被另一进程误开第二轮并发互覆。
    import threading as _th
    _hb_stop = _th.Event()
    def _hb():
        while not _hb_stop.wait(30):
            _set_enrich_state(running=True)
    _hb_thread = _th.Thread(target=_hb, daemon=True, name="vl-tmdb-heartbeat")
    _hb_thread.start()
    try:
        with Session() as s:
            api_key = get_tmdb_api_key(s)
        if not api_key:
            return {"ok": False, "error": "尚未配置 TMDB API Key，请先在设置页填入",
                    "enriched": 0, "checked": 0, **tmdb_missing_stats()}
        before = tmdb_missing_stats()["remaining"]
        _set_enrich_state(running=True, trigger=trigger, started_at=started,
                          finished_at=None, total=before, checked=0,
                          enriched=0, remaining=before, error=None,
                          percent=0.0, pending_force=False if force else None)
        seen: set = set()

        def _one(wid, cli):
            with Session() as s:
                w = s.get(Work, wid)
                if w is None or not _is_missing(w):
                    return 0
                try:
                    ok = enrich_work_with_tmdb(s, w, api_key, client=cli,
                                               batch=True)
                except Exception:
                    ok = False
                    s.rollback()
                    w = s.get(Work, wid)
                    if w is None:
                        return 0
                got = 0
                if ok and not _is_missing(w):
                    got = 1
                    meta = dict(w.meta_json or {})
                    meta.pop("tmdb_enrich_attempt", None)
                    w.meta_json = meta
                elif _is_missing(w):
                    _att = (w.meta_json or {}).get("tmdb_enrich_attempt") or {}
                    if _att.get("reason") == "duplicate":
                        pass  # 重复分类已由 enrich 写入，不覆盖
                    else:
                        reason = ("failed" if not ok and (w.tmdb_id or "").strip()
                                  else _missing_reason(w))
                        meta = dict(w.meta_json or {})
                        meta["tmdb_enrich_attempt"] = {
                            "at": datetime.now(timezone.utc).isoformat(),
                            "reason": reason}
                        w.meta_json = meta
                try:
                    s.commit()
                except Exception:
                    s.rollback()
                    return 0
                return got

        def _prio(w: Work):
            if not (w.tmdb_id or "").strip() and not (w.imdb_id or "").strip():
                return 0
            if w.rating is None or not (w.overview or "").strip():
                return 1
            return 2

        from concurrent.futures import ThreadPoolExecutor, as_completed
        with httpx.Client(timeout=15.0, headers={"Accept": "application/json"}) as cli:
            while True:
                with Session() as s:
                    cands = [w for w in s.scalars(
                        select(Work).where(*_missing_clause())).all()
                        if str(w.work_id) not in seen and _attempt_due(w, force)]
                    cands.sort(key=_prio)
                    ids = [w.work_id for w in cands[:batch]]
                if not ids:
                    break
                for wid in ids:
                    seen.add(str(wid))
                with ThreadPoolExecutor(max_workers=4,
                                        thread_name_prefix="vl-tmdb") as ex:
                    futs = [ex.submit(_one, wid, cli) for wid in ids]
                    for fut in as_completed(futs):
                        checked += 1
                        try:
                            enriched += int(fut.result() or 0)
                        except Exception:
                            pass
                        if checked % 5 == 0:
                            _set_enrich_state(
                                running=True, total=before, checked=checked,
                                enriched=enriched,
                                percent=round(100.0 * checked / before, 1) if before else 100.0)
                _set_enrich_state(running=True, total=before, checked=checked,
                                  enriched=enriched,
                                  percent=round(100.0 * checked / before, 1) if before else 100.0,
                                  remaining=tmdb_missing_stats()["remaining"])
                if not force:
                    # v2.5.82 手动「立即补全全部」排队时本轮批间让路，
                    # 不等 worker 轮跑完一小时才重试退避中的真缺。
                    try:
                        from .app_state import read_state
                        with Session() as _s:
                            _cur, _ = read_state(_s, ENRICH_STATE_KEY)
                        if (_cur or {}).get("pending_force"):
                            break
                    except Exception:
                        pass
        stats = tmdb_missing_stats()
        # 剩余>0 不报 100% 假完成：百分比按已检查/(已检查+剩余)，
        # 剩余已按 reasons 分类、退避后 worker 自动接着补。
        _pct = (100.0 if not stats["remaining"] else
                round(100.0 * checked / max(1, checked + stats["remaining"]), 1))
        _set_enrich_state(running=False, checked=checked, enriched=enriched,
                          remaining=stats["remaining"], percent=_pct,
                          due_remaining=stats.get("due_remaining"),
                          backoff_remaining=stats.get("backoff_remaining"),
                          reasons=stats.get("reasons"),
                          finished_at=datetime.now(timezone.utc).isoformat())
        result = {"ok": True, "checked": checked, "enriched": enriched, **stats}
    except Exception as exc:
        _set_enrich_state(running=False, error=f"{type(exc).__name__}: {exc}"[:300],
                          finished_at=datetime.now(timezone.utc).isoformat())
        raise
    finally:
        try:
            _hb_stop.set()
        except Exception:
            pass
        _ENRICH_LOCK.release()
    # 手动 force 排队补跑（撞 worker 轮次时不丢）
    try:
        from .app_state import read_state
        with Session() as s:
            _cur, _ = read_state(s, ENRICH_STATE_KEY)
        if (_cur or {}).get("pending_force") and not force:
            _set_enrich_state(pending_force=False)
            return enrich_missing_works(limit=limit, force=True,
                                        trigger="manual-queued")
    except Exception:
        pass
    return result


def trigger_tmdb_enrich_async(trigger: str = "manual", force: bool = False) -> str:
    _running = _ENRICH_LOCK.locked()
    if not _running:
        try:
            from .app_state import read_state
            with Session() as _s:
                _cur, _ = read_state(_s, ENRICH_STATE_KEY)
            _running = _enrich_running_fresh(_cur or {})
        except Exception:
            _running = False
    if _running:
        if force:
            _set_enrich_state(pending_force=True)
        return "running"
    if not force:
        # v2.5.82 worker 每 5s 触发：上轮刚结束（剩余皆退避中）10 分钟
        # 内不空转开新轮刷状态；手动 force 不受限。
        try:
            from .app_state import read_state
            with Session() as _s:
                _cur, _ = read_state(_s, ENRICH_STATE_KEY)
            _fin = str((_cur or {}).get("finished_at") or "")
            if _fin:
                _ts = datetime.fromisoformat(_fin.replace("Z", "+00:00")).timestamp()
                if time.time() - _ts < 600:
                    return "throttled"
        except Exception:
            pass
    def _continuous():
        # v2.5.83 连续跑完：本轮结束仍有可立即补的剩余（轮次中新增/
        # 失败到期）自动接着下一轮，不等 worker 10 分钟节流；只剩
        # 退避中（TMDB 暂无数据）才停，分类留在状态里。后续轮不
        # force，避免把 7 天退避的无数据反复硬刷。
        _force = force
        for _round in range(20):
            enrich_missing_works(limit=50, force=_force, trigger=trigger)
            _force = False
            try:
                _st = tmdb_missing_stats()
            except Exception:
                break
            if not _st.get("remaining") or not _st.get("due_remaining"):
                break
    threading.Thread(target=_continuous,
                     daemon=True, name="vl-tmdb-enrich").start()
    return "started"
