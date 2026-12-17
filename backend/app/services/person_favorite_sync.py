"""人物收藏 → 自动纳入相关影视作品（v2.3.4，老板 2026-12-14 定）。

口径：
- 收藏某位人物时，拉 TMDB combined_credits 全部相关作品（cast 全部 +
  crew 主要职位 Director/Writer/Screenplay/Creator），逐部登记进影视库。
- 已存在的只补关联/元信息不重复建；不存在的新建 intent（意向，非已入库），
  来源轨迹 intake_kind="person_favorite"，人物-作品关联写 meta_json.people。
- 手动删除墓碑作品严格拦截不加回（复用 _find_or_create_work）。
- 只记 ID 与元信息不存文件；不触发下载/转存/MP 订阅/扣积分。
- 取消收藏人物不删除已纳入作品（只增不减）。
- 无 TMDB 人物 ID 时按姓名精确匹配反查并回写收藏记录；查不到跳过记日志。
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy import select

from ..db.session import Session, get_favorite_persons, save_favorite_persons
from ..models.schema import AuditEvent, IntakeRecord, Tombstone, utcnow
from .sync_engine import _find_or_create_work
from .tmdb_enricher import _tmdb_get, get_tmdb_api_key

log = logging.getLogger("person_favorite_sync")

CREW_JOBS = {"Director", "Writer", "Screenplay", "Creator"}
_GENRE_CACHE: Dict[str, Dict[int, str]] = {}
_lock = threading.Lock()


def _genre_map(cli: httpx.Client, api_key: str, media_type: str) -> Dict[int, str]:
    if media_type not in _GENRE_CACHE:
        data = _tmdb_get(cli, f"/genre/{media_type}/list", api_key) or {}
        _GENRE_CACHE[media_type] = {
            int(g["id"]): str(g["name"])
            for g in (data.get("genres") or [])
            if isinstance(g, dict) and g.get("id") and g.get("name")
        }
    return _GENRE_CACHE[media_type]


def resolve_person_tmdb_id(cli: httpx.Client, api_key: str, name: str) -> Optional[Dict[str, Any]]:
    """按姓名精确匹配（name/original_name）反查 TMDB 人物，取知名度最高者。"""
    data = _tmdb_get(cli, "/search/person", api_key, query=name, include_adult="true") or {}
    nl = name.strip().lower()
    exact = [
        p for p in (data.get("results") or [])
        if isinstance(p, dict) and p.get("id")
        and nl in (str(p.get("name") or "").strip().lower(),
                   str(p.get("original_name") or "").strip().lower())
    ]
    if not exact:
        return None
    exact.sort(key=lambda p: float(p.get("popularity") or 0), reverse=True)
    return exact[0]


def _collect_entries(credits: Dict[str, Any]) -> List[Dict[str, Any]]:
    """合并 cast + 主要 crew，按 (media_type, tmdb_id) 去重并汇总角色。"""
    entries: Dict[tuple, Dict[str, Any]] = {}

    def _add(item: Dict[str, Any], role_label: str, role_type: str) -> None:
        mt = str(item.get("media_type") or "").strip()
        tid = str(item.get("id") or "").strip()
        title = str(item.get("title") or item.get("name") or "").strip()
        if mt not in ("movie", "tv") or not tid or not title:
            return
        key = (mt, tid)
        e = entries.get(key)
        if e is None:
            e = {"item": item, "media_type": mt, "tmdb_id": tid, "title": title, "roles": []}
            entries[key] = e
        if role_label and role_label not in [r[0] for r in e["roles"]]:
            e["roles"].append((role_label, role_type))

    for c in credits.get("cast") or []:
        if isinstance(c, dict):
            _add(c, str(c.get("character") or "演员").strip() or "演员", "Actor")
    for c in credits.get("crew") or []:
        if isinstance(c, dict) and str(c.get("job") or "") in CREW_JOBS:
            job = str(c["job"])
            _add(c, job, "Director" if job == "Director" else "Writer")
    return list(entries.values())


def sync_person_works(person: Dict[str, Any], trigger: str = "favorite") -> Dict[str, Any]:
    """把一位收藏人物的全部相关作品纳入影视库，返回计数。"""
    name = str(person.get("name") or "").strip()
    counts: Dict[str, Any] = {
        "person": name, "trigger": trigger, "tmdb_person_id": person.get("tmdb_person_id"),
        "total_credits": 0, "created": 0, "existing": 0,
        "skipped_tombstone": 0, "skipped_invalid": 0, "error": "",
    }
    if not name:
        counts["error"] = "empty name"
        return counts
    with Session() as s:
        api_key = get_tmdb_api_key(s)
    if not api_key:
        counts["error"] = "TMDB API Key 未配置"
        log.warning("person_favorite_sync %s 跳过: %s", name, counts["error"])
        return counts

    with httpx.Client(timeout=20.0, headers={"Accept": "application/json"}) as cli:
        pid = person.get("tmdb_person_id")
        if not pid:
            found = resolve_person_tmdb_id(cli, api_key, name)
            if not found:
                counts["error"] = "TMDB 未精确匹配到该人物"
                log.warning("person_favorite_sync %s 跳过: %s", name, counts["error"])
                return counts
            pid = int(found["id"])
            counts["tmdb_person_id"] = pid
            # 回写收藏记录的 tmdb_person_id/头像，下次直达
            try:
                with Session() as s:
                    favs = get_favorite_persons(s)
                    for p in favs:
                        if str(p.get("name") or "").strip().lower() == name.lower():
                            p["tmdb_person_id"] = pid
                            if not p.get("avatar_path") and found.get("profile_path"):
                                p["avatar_path"] = str(found["profile_path"])
                    save_favorite_persons(s, favs)
            except Exception:
                log.exception("person_favorite_sync 回写 tmdb_person_id 失败 %s", name)

        credits = _tmdb_get(cli, f"/person/{pid}/combined_credits", api_key)
        if not credits:
            counts["error"] = "combined_credits 拉取失败"
            log.warning("person_favorite_sync %s 跳过: %s", name, counts["error"])
            return counts
        entries = _collect_entries(credits)
        counts["total_credits"] = len(entries)
        genre_maps = {mt: _genre_map(cli, api_key, mt) for mt in ("movie", "tv")}

        with Session() as s:
            dead = set(s.scalars(select(Tombstone.work_id).where(
                Tombstone.active.is_(True), Tombstone.scope == "work",
                Tombstone.work_id.is_not(None))).all())
            for e in entries:
                item = e["item"]
                try:
                    rel = str(item.get("release_date") or item.get("first_air_date") or "")
                    year = int(rel[:4]) if len(rel) >= 4 and rel[:4].isdigit() else None
                    genres = [genre_maps[e["media_type"]][int(gid)]
                              for gid in (item.get("genre_ids") or [])
                              if str(gid).isdigit() and int(gid) in genre_maps[e["media_type"]]]
                    if item.get("adult") and "情色" not in genres:
                        genres.append("情色")  # 成人作品归午夜剧场隔离
                    w, is_new = _find_or_create_work(
                        s,
                        media_type=e["media_type"],
                        title=e["title"],
                        original_title=str(item.get("original_title") or item.get("original_name") or ""),
                        year=year,
                        overview=str(item.get("overview") or ""),
                        rating=round(float(item["vote_average"]), 1) if item.get("vote_average") else None,
                        genres=genres,
                        origin_country=[str(x) for x in (item.get("origin_country") or []) if x],
                        tmdb_id=e["tmdb_id"],
                        intake_kind="person_favorite",
                        intake_label=f"人物收藏:{name}",
                        source_key=str(pid),
                        asset_status="intent",
                        dead_work_ids=dead,
                    )
                    if w is None:
                        counts["skipped_tombstone"] += 1
                        continue
                    counts["created" if is_new else "existing"] += 1
                    if item.get("poster_path") and not w.poster_path:
                        w.poster_path = f"https://image.tmdb.org/t/p/w500{item['poster_path']}"
                    if item.get("backdrop_path") and not w.backdrop_path:
                        w.backdrop_path = f"https://image.tmdb.org/t/p/w1280{item['backdrop_path']}"
                    # 人物-作品关联：meta_json.people 补该人物（已有同名不重复）
                    meta = dict(w.meta_json or {})
                    people = list(meta.get("people") or [])
                    if not any(isinstance(x, dict)
                               and str(x.get("Name") or "").strip().lower() == name.lower()
                               for x in people):
                        role_label, role_type = e["roles"][0] if e["roles"] else ("演员", "Actor")
                        people.append({"Name": name, "Role": role_label, "Type": role_type,
                                       "TmdbPersonId": str(pid)})
                        meta["people"] = people
                        w.meta_json = meta
                    # 来源轨迹明细补角色
                    ir = s.scalar(select(IntakeRecord).where(
                        IntakeRecord.work_id == w.work_id,
                        IntakeRecord.intake_kind == "person_favorite",
                        IntakeRecord.intake_key == f"person_favorite:{pid}"))
                    if ir:
                        ir.detail = {"person": name, "tmdb_person_id": pid,
                                     "roles": [r[0] for r in e["roles"]], "trigger": trigger}
                        ir.last_seen_at = utcnow()
                except Exception:
                    counts["skipped_invalid"] += 1
                    log.exception("person_favorite_sync 单部跳过 %s %s", name, e.get("title"))
            s.add(AuditEvent(kind="person_favorite_sync", actor="system", detail=dict(counts)))
            s.commit()

    try:
        from .perf_cache import invalidate_all_read_caches, warm_startup_caches
        invalidate_all_read_caches()
        warm_startup_caches()
    except Exception:
        pass
    log.info("person_favorite_sync %s", counts)
    return counts


def sync_all_favorite_persons(trigger: str = "backfill") -> Dict[str, Any]:
    """已收藏人物一次性回填（幂等，可重复跑）。"""
    with Session() as s:
        favs = get_favorite_persons(s)
    results = []
    for p in favs:
        try:
            results.append(sync_person_works(dict(p), trigger=trigger))
        except Exception:
            log.exception("person_favorite_sync 回填失败 %s", p.get("name"))
            results.append({"person": p.get("name"), "error": "exception"})
    total_created = sum(int(r.get("created") or 0) for r in results)
    log.info("person_favorite_sync 回填完成 persons=%d created=%d", len(results), total_created)
    return {"persons": len(results), "created": total_created, "results": results}


def start_async_person_sync(person: Dict[str, Any], trigger: str = "favorite") -> None:
    """收藏接口异步触发，不阻塞收藏响应；并发串行化。"""
    def _run() -> None:
        with _lock:
            try:
                sync_person_works(person, trigger=trigger)
            except Exception:
                log.exception("person_favorite_sync 异步失败 %s", person.get("name"))
    threading.Thread(target=_run, daemon=True).start()
