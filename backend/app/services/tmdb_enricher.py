"""TMDB 元数据与高清海报自动刮削补全服务（用于外部片单 / 文本 / AI 导入作品）。

未配置 TMDB API Key 时安全静默跳过，绝不影响主流程；
配置后自动补全 tmdb_id、imdb_id、评分、简介、体裁、国家地区与本地离线海报，
使外部片单导入的作品在 Vidora 中可直接触发跨服聚合播放。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy import select

from ..core import config
from ..db.session import Session
from ..models.schema import AppState, Episode, ExternalId, Work
from .classifier import classify_work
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


@without_base_filter
def enrich_work_with_tmdb(session, work: Work, api_key: str, client: Optional[httpx.Client] = None) -> bool:
    """按 tmdb_id / imdb_id / 片名+年份反查 TMDB 并就地补全 work 元数据与本地离线海报。"""
    if not api_key:
        return False
    own_client = client is None
    cli = client or httpx.Client(timeout=15.0, headers={"Accept": "application/json"})
    try:
        mt = "movie" if work.media_type == "movie" else "tv"
        tid = (work.tmdb_id or "").strip()

        # 1. 若无 tmdb_id，优先按 imdb_id 精确反查
        if not tid and (work.imdb_id or "").strip():
            found = _tmdb_get(cli, f"/find/{work.imdb_id.strip()}", api_key, external_source="imdb_id")
            if found:
                bucket = found.get("movie_results" if mt == "movie" else "tv_results") or []
                if not bucket:
                    bucket = (found.get("movie_results") or []) + (found.get("tv_results") or [])
                if bucket and bucket[0].get("id"):
                    tid = str(bucket[0]["id"])

        # 2. 仍无 tmdb_id，按片名 + 年份搜索
        if not tid and (work.canonical_title or "").strip():
            sp: Dict[str, Any] = {"query": work.canonical_title.strip()}
            if work.year:
                sp["year" if mt == "movie" else "first_air_date_year"] = int(work.year)
            searched = _tmdb_get(cli, f"/search/{mt}", api_key, **sp)
            results = (searched or {}).get("results") or []
            if not results and work.year:
                # 放宽年份再试一次
                searched = _tmdb_get(cli, f"/search/{mt}", api_key, query=work.canonical_title.strip())
                results = (searched or {}).get("results") or []
            if results and results[0].get("id"):
                tid = str(results[0]["id"])

        if not tid:
            return False

        detail = _tmdb_get(cli, f"/{mt}/{tid}", api_key, append_to_response="external_ids,credits,alternative_titles,translations")
        if not detail:
            return False

        work.tmdb_id = tid
        ext_ids = detail.get("external_ids") or {}
        imdb = str(detail.get("imdb_id") or ext_ids.get("imdb_id") or "").strip()
        if imdb and not work.imdb_id:
            work.imdb_id = imdb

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

        # 自动重算精准分类
        if not work.category_locked:
            cat, src = classify_work(
                media_type=mt,
                title=work.canonical_title or "",
                genres=work.genres or [],
                origin_country=work.origin_country or [],
                original_title=work.original_title or work.canonical_title or "",
                official_rating=str(meta.get("official_rating") or ""),
                is_erotic=(work.primary_category == "午夜剧场" or bool(meta.get("source_midnight"))),
            )
            work.primary_category = cat
            work.category_source = src

        # 下载离线高清海报与背景横幅
        _download_tmdb_image(cli, str(detail.get("poster_path") or ""), work.work_id.hex, "primary")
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
    """批量补全全部剧集集信息：连载中优先，其次集简介/播出日缺失的。"""
    with Session() as s:
        api_key = get_tmdb_api_key(s)
        if not api_key:
            return {"ok": False, "error": "no tmdb key"}
        works = s.scalars(
            select(Work).where(Work.media_type == "tv", Work.merged_into_work_id.is_(None),
                               Work.tmdb_id != "")
        ).all()
        def _prio(w: Work):
            st = str((w.meta_json or {}).get("status") or "")
            return (0 if st == "Continuing" else 1, -(w.episode_count or 0))
        works.sort(key=_prio)
        works = works[:max(1, limit)]
        total = {"works": 0, "eps_updated": 0, "future": 0, "seasons": 0}
        with httpx.Client(timeout=15.0, headers={"Accept": "application/json"}) as cli:
            for w in works:
                try:
                    st = backfill_episode_metadata(s, w, api_key, client=cli)
                    total["works"] += 1
                    total["eps_updated"] += st["eps_updated"]
                    total["future"] += st["future"]
                    total["seasons"] += st["seasons"]
                    s.commit()
                except Exception:
                    s.rollback()
        return {"ok": True, **total}



def backfill_chinese_metadata(limit: int = 600) -> Dict[str, Any]:
    """片名/介绍全中文批量补全：无中文片名、无中文或空简介的作品走 TMDB zh-CN。"""
    with Session() as s:
        api_key = get_tmdb_api_key(s)
        if not api_key:
            return {"ok": False, "error": "no tmdb key"}
        works = s.scalars(
            select(Work).where(Work.merged_into_work_id.is_(None), Work.tmdb_id != "")
        ).all()
        cands = [w for w in works
                 if not _has_cjk(w.canonical_title)
                 or not (w.overview or "").strip()
                 or not _has_cjk(w.overview)][:max(1, limit)]
        done = 0
        with httpx.Client(timeout=10.0, headers={"Accept": "application/json"}) as cli:
            for w in cands:
                try:
                    if enrich_work_with_tmdb(s, w, api_key, client=cli):
                        done += 1
                    s.commit()
                except Exception:
                    s.rollback()
        return {"ok": True, "candidates": len(cands), "enriched": done}


@without_base_filter
def enrich_missing_works(limit: int = 30) -> Dict[str, Any]:
    """批量补全缺少 TMDB ID 或评分/简介的作品元数据。"""
    with Session() as s:
        api_key = get_tmdb_api_key(s)
        if not api_key:
            return {"ok": False, "error": "尚未配置 TMDB API Key，请先在「同步与挂载」中填入", "enriched": 0, "checked": 0}
        candidates = s.scalars(
            select(Work)
            .where(Work.merged_into_work_id.is_(None), (Work.tmdb_id == "") | (Work.rating.is_(None)) | (Work.overview == ""))
            .limit(max(1, min(limit, 100)))
        ).all()
        enriched = 0
        with httpx.Client(timeout=15.0, headers={"Accept": "application/json"}) as cli:
            for w in candidates:
                if enrich_work_with_tmdb(s, w, api_key, client=cli):
                    enriched += 1
        s.commit()
    return {"ok": True, "checked": len(candidates), "enriched": enriched}
