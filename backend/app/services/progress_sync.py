"""播放进度同步 + 收藏/历史单向同步（v2.5.31，v2.5.34 哥哥改定）。

口径（不要改）：
- 开开关的服：收藏与历史观看全部单向同步进 VL（分页拉全、新建入库、
  收藏记真收藏 loved、已看/逐集已看/最近观看只增不减、墓碑不复活），
  绝不向任何服推出收藏/历史/评分；外服取消收藏/标未看不传播删除。
- 播放进度（PlaybackPositionTicks + LastPlayedDate）双向：拉进 VL 并
  分发给其他开开关服；分发写 UserData 时原样保留目标服的
  IsFavorite/Played/PlayCount/Rating/Likes，只改进度与最近观看时间。
- 每服一个开关 config_json.progress_sync，默认关；基本盘
  TheOne（New）（config.SOURCE_NAME）未设置时默认开。
- 进度拉取：开开关服 IsResumable 条目，按 TMDB/IMDb（或已知资源条目 ID）
  对齐 VL 已有 Work/Episode（收藏/历史阶段已新建的也在内），最近观看
  为准；已看不回退（不动 is_played，进度为 0 不清断点）。
- 防回声：目标服时间 >= VL 时间不推；台账（AppState
  progress_sync_ledger）记已分发的 (ticks, VL 时间)，未变化不重复定位/
  推送，拉取时与台账同进度同 VL 时间的回声不刷新 VL 时间。
- 无 TMDB 且无 IMDb 的条目直接过滤（v2.5.40 哥哥定）：收藏/历史/逐集/
  进度拉取与分发都不处理，单独计 filtered_no_id，不新建、不标记。
- 触发：标题栏「立即同步」手动全量一轮、开启开关立即对账、详情/PlaybackInfo
  异步拉该作品收藏/历史/进度（1 小时节流、不阻塞），worker 每月全局同步一次
  （收藏/历史/进度，v2.5.41 哥哥定，取代每日对账）+ 进度分发补漏。
- 进度低频（v2.5.41）：拉取 IsResumable 上限 500/服、分发上限 100/服且只推
  近 90 天有观看的进度；日常靠详情触发单作品 + 手动立即同步，不刷各服请求。同一时刻只跑一轮；轮次在跑时新触发
  不丢弃——记待跑标记合并排队，本轮结束后自动补跑一轮（新快照名单，
  逐台开启不漏服，v2.5.37 哥哥定）。
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, select

from ..core import config
from ..db.session import Session
from ..models.schema import (
    AppState,
    Episode,
    Favorite,
    ResourceEpisodeLink,
    ResourceVersion,
    Source,
    Tombstone,
    WatchState,
    Work,
    utcnow,
)
from .base_filter import without_base_filter

EMBY_KINDS = ("emby", "emby_favorites", "emby_provider")
LEDGER_KEY = "progress_sync_ledger"
LAST_RUN_KEY = "progress_sync_last_run"
_DETAIL_THROTTLE_SECONDS = 3600
_PUSH_CAP_PER_SOURCE = 100
_PULL_PAGE = 200
_PULL_CAP = 500

_SYNC_LOCK = threading.Lock()
# 待跑队列（v2.5.37）：全量触发合并为一轮补跑；详情作品逐个补跑，
# 有全量待跑时详情被全量覆盖直接丢弃。
_PENDING_LOCK = threading.Lock()
_PENDING_FULL: list = []          # trigger 名列表，非空=补跑一轮全量
_PENDING_WORKS: Dict[str, str] = {}  # work_id -> trigger
_detail_last: Dict[str, float] = {}
_detail_lock = threading.Lock()


# ---------------------------------------------------------------- 开关
def progress_sync_enabled(src: Source) -> bool:
    """每服进度同步开关：config_json.progress_sync 显式值优先；
    未设置时基本盘 TheOne（New）默认开、其余默认关。"""
    if src is None or src.kind not in EMBY_KINDS or not src.enabled:
        return False
    cfg = src.config_json if isinstance(src.config_json, dict) else {}
    val = cfg.get("progress_sync")
    if isinstance(val, bool):
        return val
    return src.name == config.SOURCE_NAME


def enabled_progress_sources(session) -> List[Source]:
    rows = session.scalars(select(Source).where(Source.kind.in_(EMBY_KINDS))).all()
    return [r for r in rows if progress_sync_enabled(r)]


# ---------------------------------------------------------------- 时间
def parse_dt(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except Exception:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fmt_dt(dt: Optional[datetime]) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- 合并
def apply_progress_candidate(obj, ticks: Any, last_played: Optional[datetime]) -> str:
    """最近观看为准合并一条进度到 Work/Episode（只改 ticks+last_played_at）。

    返回 updated / stale / same / zero / unknown_time。
    已看不回退：不动 is_played；ticks<=0 不清断点（看完状态不属进度同步）。
    """
    try:
        ticks_i = int(ticks or 0)
    except Exception:
        return "zero"
    if ticks_i <= 0:
        return "zero"
    cur_ticks = int(getattr(obj, "playback_position_ticks", 0) or 0)
    cur_last = _aware(getattr(obj, "last_played_at", None))
    cand_last = _aware(last_played)
    if cand_last is None:
        # 无时间无法判新旧：VL 还没有任何进度时才收（不编造时间），否则跳过
        if cur_ticks > 0 or cur_last is not None:
            return "unknown_time"
        obj.playback_position_ticks = ticks_i
        return "updated"
    if cur_last is not None and cand_last <= cur_last:
        return "same" if ticks_i == cur_ticks else "stale"
    if ticks_i == cur_ticks and cur_last is not None:
        # 同进度、时间更新：只刷新最近观看（真重看到同一位置也成立）
        obj.last_played_at = cand_last
        return "updated"
    obj.playback_position_ticks = ticks_i
    obj.last_played_at = cand_last
    return "updated"


def _touch_parent_work(session, work: Work, last_played: Optional[datetime]) -> None:
    """单集进度更新时，父剧最近观看跟随（只前进、不改整剧 ticks/is_played）。"""
    if not last_played:
        return
    cur = _aware(work.last_played_at)
    if cur is None or _aware(last_played) > cur:
        work.last_played_at = _aware(last_played)


def _after_progress_updated(session, work: Work, obj, is_episode: bool) -> None:
    if not is_episode and work.media_type == "movie":
        ticks = int(work.playback_position_ticks or 0)
        if ticks > 0 and not work.is_played:
            session.merge(WatchState(
                work_id=work.work_id, status="watching",
                progress_seconds=ticks // 10_000_000))


def _invalidate_works(work_ids) -> None:
    try:
        from .perf_cache import invalidate_light_caches
        from .watch_queue import refresh_watch_queue_entry
        for wid in work_ids:
            try:
                with Session() as s:
                    ok = refresh_watch_queue_entry(s, wid)
            except Exception:
                ok = False
            invalidate_light_caches(wid, {}, watch_queue=not ok)
    except Exception:
        pass


# ---------------------------------------------------------------- 台账
def _load_ledger(session) -> Dict[str, Any]:
    from .app_state import read_state
    data, _rev = read_state(session, LEDGER_KEY)
    entries = data.get("entries") if isinstance(data, dict) else None
    return entries if isinstance(entries, dict) else {}


def _save_ledger(session, entries: Dict[str, Any]) -> None:
    """合并写台账（与并发详情触发的台账取并集，本轮条目优先），限量防膨胀。"""
    from .app_state import merge_state, read_state
    data, _rev = read_state(session, LEDGER_KEY)
    merged: Dict[str, Any] = {}
    old = data.get("entries") if isinstance(data, dict) else None
    if isinstance(old, dict):
        for sid, per in old.items():
            if isinstance(per, dict):
                merged[str(sid)] = dict(per)
    for sid, per in (entries or {}).items():
        if isinstance(per, dict):
            merged.setdefault(str(sid), {}).update(per)
    # 每服最多保留 2000 条（按 pushed_at 旧的先淘汰）
    for sid, per in list(merged.items()):
        if len(per) > 2000:
            keep = sorted(per.items(),
                          key=lambda kv: str((kv[1] or {}).get("pushed_at") or ""),
                          reverse=True)[:2000]
            merged[sid] = dict(keep)
    merge_state(session, LEDGER_KEY, {"entries": merged})


def _entry_key(work: Work, episode: Optional[Episode]) -> str:
    if episode is not None:
        return f"ep:{episode.episode_id}"
    return f"work:{work.work_id}"


def _ledger_hit(entries: Dict[str, Any], source_id, key: str,
                ticks: int, last_played: Optional[datetime]) -> bool:
    per = entries.get(str(source_id)) or {}
    rec = per.get(key) if isinstance(per, dict) else None
    if not isinstance(rec, dict):
        return False
    return (int(rec.get("ticks") or 0) == int(ticks)
            and str(rec.get("vl_last") or "") == fmt_dt(last_played))


# ---------------------------------------------------------------- 客户端
class _ProgressClient:
    """单服进度同步 HTTP 客户端：走该服最快启用线路的 route 规则，
    401 用已存密码自动重登一次（与供源查询同口径），请求记供源统计。"""

    def __init__(self, src: Source):
        from .stream_resolver import _source_credentials, line_mode_for_base, line_route_key
        self.source_id = str(src.source_id)
        self.name = src.name
        base, tok, uid, _pub = _source_credentials(src)
        self.base = (base or "").rstrip("/")
        self.token = tok or ""
        self.user_id = uid or ""
        self.route_mode = line_mode_for_base(src, self.base) if self.base else "direct"
        self.route_key = line_route_key(self.source_id, self.base)
        self.series_cache: Dict[str, Optional[Dict[str, Any]]] = {}
        self.episodes_cache: Dict[str, List[Dict[str, Any]]] = {}

    def ready(self) -> bool:
        return bool(self.base and self.token)

    def ensure_user_id(self) -> str:
        if self.user_id:
            return self.user_id
        # 基本盘 API Key 无 user_id：查用户列表取管理员/首个（与同步引擎同口径）
        try:
            r = self.request("GET", "/Users", endpoint="progress")
            if r is not None and r.status_code == 200:
                users = r.json() if isinstance(r.json(), list) else []
                for u in users:
                    if isinstance(u, dict) and (u.get("Policy") or {}).get("IsAdministrator") and u.get("Id"):
                        self.user_id = str(u["Id"])
                        return self.user_id
                for u in users:
                    if isinstance(u, dict) and u.get("Id"):
                        self.user_id = str(u["Id"])
                        return self.user_id
        except Exception:
            pass
        return ""

    def request(self, method: str, path: str, params=None, json_body=None,
                endpoint: str = "progress", _retried: bool = False):
        from . import provider_stats as _pstats
        from . import route_policy as _route
        headers = {"X-Emby-Token": self.token, "Accept": "application/json",
                   "Content-Type": "application/json"}
        t0 = time.monotonic()
        try:
            r, _used = _route.routed_request(
                method, self.base + "/emby" + path,
                route_mode=self.route_mode, route_key=self.route_key,
                timeout=30.0, headers=headers, params=params,
                json=json_body, follow_redirects=True)
        except Exception as exc:
            try:
                _pstats.record_request(self.source_id, endpoint, None,
                                       int((time.monotonic() - t0) * 1000),
                                       type(exc).__name__, line_url=self.base)
            except Exception:
                pass
            raise
        try:
            _pstats.record_request(self.source_id, endpoint, int(r.status_code),
                                   int((time.monotonic() - t0) * 1000),
                                   "" if r.status_code < 400 else f"HTTP {r.status_code}",
                                   line_url=self.base)
        except Exception:
            pass
        if r.status_code in (401, 403) and not _retried:
            try:
                from .provider_credentials import auto_relogin_on_auth
                res = auto_relogin_on_auth(self.source_id, failed_token=self.token)
            except Exception:
                res = None
            if res and res.get("token"):
                old_uid = self.user_id
                self.token = str(res["token"])
                self.user_id = str(res.get("user_id") or self.user_id)
                p2 = path
                if old_uid and self.user_id and old_uid != self.user_id:
                    p2 = path.replace(f"/Users/{old_uid}/", f"/Users/{self.user_id}/")
                params2 = dict(params) if isinstance(params, dict) else params
                if isinstance(params2, dict) and params2.get("UserId"):
                    params2["UserId"] = self.user_id
                return self.request(method, p2, params=params2, json_body=json_body,
                                    endpoint=endpoint, _retried=True)
        return r

    def get_json(self, path: str, params=None, endpoint: str = "progress"):
        r = self.request("GET", path, params=params, endpoint=endpoint)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        return r.json()


def _client_for(src: Source) -> Optional[_ProgressClient]:
    try:
        from . import provider_stats as _pstats
        allowed, _why = _pstats.circuit_allows(str(src.source_id))
        if not allowed:
            return None
    except Exception:
        pass
    client = _ProgressClient(src)
    if not client.ready():
        return None
    if not client.ensure_user_id():
        return None
    return client


# ---------------------------------------------------------------- 对齐
def _pid(pids: Any, key: str) -> str:
    if not isinstance(pids, dict):
        return ""
    for k, v in pids.items():
        if str(k).lower() == key.lower() and v:
            return str(v).strip()
    return ""


def _has_external_id(item_or_work) -> bool:
    """有 TMDB 或 IMDb 才同步（v2.5.40）；接受远程条目 dict 或 Work。"""
    if isinstance(item_or_work, dict):
        pids = item_or_work.get("ProviderIds") or {}
        return bool(_pid(pids, "Tmdb") or _pid(pids, "Imdb"))
    return bool(str(getattr(item_or_work, "tmdb_id", "") or "").strip()
                or str(getattr(item_or_work, "imdb_id", "") or "").strip())


class _AlignIndex:
    """VL 已有作品对齐索引：TMDB/IMDb 唯一映射 + 该服已知资源条目 ID。
    多部同 TMDB（存量合并问题）不猜，标 ambiguous 跳过。"""

    def __init__(self, session, source_id):
        self.by_tmdb: Dict[Tuple[str, str], Optional[uuid.UUID]] = {}
        self.by_imdb: Dict[str, Optional[uuid.UUID]] = {}
        for wid, mt, tmdb, imdb in session.execute(
                select(Work.work_id, Work.media_type, Work.tmdb_id, Work.imdb_id)
                .where(Work.merged_into_work_id.is_(None))).all():
            if tmdb:
                k = (str(mt), str(tmdb).strip())
                self.by_tmdb[k] = wid if k not in self.by_tmdb else None
            if imdb:
                k2 = str(imdb).strip().lower()
                self.by_imdb[k2] = wid if k2 not in self.by_imdb else None
        # 该服已知条目：emby_item_id -> (work_id, episode_id|None)
        self.by_remote: Dict[str, Tuple[uuid.UUID, Optional[uuid.UUID]]] = {}
        rows = session.execute(
            select(ResourceVersion.emby_item_id, ResourceVersion.work_id,
                   ResourceEpisodeLink.episode_id)
            .outerjoin(ResourceEpisodeLink,
                       ResourceEpisodeLink.resource_id == ResourceVersion.resource_id)
            .where(ResourceVersion.source_id == source_id,
                   ResourceVersion.work_id.is_not(None))).all()
        for item_id, wid, eid in rows:
            if item_id and wid:
                self.by_remote[str(item_id)] = (wid, eid)

    def work_id_for(self, media_type: str, tmdb: str, imdb: str) -> Optional[uuid.UUID]:
        if tmdb:
            wid = self.by_tmdb.get((media_type, str(tmdb).strip()))
            if wid:
                return wid
        if imdb:
            return self.by_imdb.get(str(imdb).strip().lower())
        return None


def _find_episode(session, work_id, season: Any, number: Any) -> Optional[Episode]:
    try:
        snum, enum = int(season), int(number)
    except Exception:
        return None
    return session.scalar(select(Episode).where(
        Episode.work_id == work_id,
        Episode.season_number == snum,
        Episode.episode_number == enum))


# ---------------------------------------------------------------- 拉取
def _pull_source(session, src: Source, client: _ProgressClient,
                 ledger: Dict[str, Any], only_work_id=None) -> Dict[str, Any]:
    counts = {"fetched": 0, "updated": 0, "stale": 0, "same": 0,
              "unmatched": 0, "skipped": 0, "echo": 0, "errors": 0}
    index = _AlignIndex(session, src.source_id)
    items: List[Dict[str, Any]] = []
    if only_work_id is not None:
        work = session.get(Work, only_work_id)
        if work is None:
            return counts
        items = _fetch_work_items(client, session, src, work, counts)
    else:
        start = 0
        while len(items) < _PULL_CAP:
            data = client.get_json(
                f"/Users/{client.user_id}/Items",
                params={"Recursive": "true", "Filters": "IsResumable",
                        "IncludeItemTypes": "Movie,Episode",
                        "EnableUserData": "true",
                        "Fields": "ProviderIds,SeriesId",
                        "SortBy": "DatePlayed", "SortOrder": "Descending",
                        "StartIndex": start, "Limit": _PULL_PAGE})
            batch = list(data.get("Items") or []) if isinstance(data, dict) else []
            total = int(data.get("TotalRecordCount") or 0) if isinstance(data, dict) else 0
            items.extend(batch)
            start += len(batch)
            if not batch or start >= total:
                break
    counts["fetched"] = len(items)
    updated_works = set()
    for it in items:
        try:
            outcome, wid = _apply_remote_item(session, src, client, index, ledger, it)
        except Exception:
            counts["errors"] += 1
            continue
        if outcome == "updated":
            counts["updated"] += 1
            if wid:
                updated_works.add(wid)
        elif outcome in counts:
            counts[outcome] += 1
        else:
            counts["skipped"] += 1
    session.commit()
    if updated_works:
        _invalidate_works(updated_works)
    counts["_updated_work_ids"] = [str(x) for x in updated_works]
    return counts


def _apply_remote_item(session, src, client, index, ledger, it):
    itype = str(it.get("Type") or "")
    ud = it.get("UserData") or {}
    ticks = int(ud.get("PlaybackPositionTicks") or 0)
    last = parse_dt(ud.get("LastPlayedDate"))
    if ticks <= 0:
        return "skipped", None
    remote_id = str(it.get("Id") or "")
    work = None
    episode = None
    known = index.by_remote.get(remote_id)
    if known:
        work = session.get(Work, known[0])
        if known[1]:
            episode = session.get(Episode, known[1])
    if work is None:
        if itype == "Movie":
            pids = it.get("ProviderIds") or {}
            wid = index.work_id_for("movie", _pid(pids, "Tmdb"), _pid(pids, "Imdb"))
            work = session.get(Work, wid) if wid else None
        elif itype == "Episode":
            series_id = str(it.get("SeriesId") or "")
            series = _fetch_series(client, series_id, str(it.get("SeriesName") or ""))
            if series:
                pids = series.get("ProviderIds") or {}
                wid = index.work_id_for("tv", _pid(pids, "Tmdb"), _pid(pids, "Imdb"))
                work = session.get(Work, wid) if wid else None
            if work is not None:
                episode = _find_episode(session, work.work_id,
                                        it.get("ParentIndexNumber"), it.get("IndexNumber"))
                if episode is None:
                    return "unmatched", None  # VL 无此集，不新建
        else:
            return "skipped", None
    if work is None or work.merged_into_work_id is not None:
        return "unmatched", None  # VL 没有的作品不新建（收藏/历史独立口径）
    if not _has_external_id(work):
        return "skipped", None  # 无 TMDB/IMDb 直接过滤（v2.5.40）
    if itype == "Episode" and episode is None:
        episode = _find_episode(session, work.work_id,
                                it.get("ParentIndexNumber"), it.get("IndexNumber"))
        if episode is None:
            return "unmatched", None
    obj = episode if episode is not None else work
    # 防回声：我们推给该服的进度被原样拉回（同 ticks、VL 时间未变）不刷新时间
    key = _entry_key(work, episode)
    if _ledger_hit(ledger, src.source_id, key,
                    int(obj.playback_position_ticks or 0),
                    _aware(obj.last_played_at)) and \
            ticks == int(obj.playback_position_ticks or 0):
        return "echo", work.work_id
    outcome = apply_progress_candidate(obj, ticks, last)
    if outcome == "updated":
        if episode is not None:
            _touch_parent_work(session, work, last)
        _after_progress_updated(session, work, obj, episode is not None)
        return "updated", work.work_id
    return outcome, work.work_id


def _fetch_series(client: _ProgressClient, series_id: str,
                  series_name: str = "") -> Optional[Dict[str, Any]]:
    """拉剧集条目（拿 ProviderIds/Name）。个别服（如守候）单条详情
    接口返回 400，依次回退：无 Fields、/Items/{id}、Ids 列表查询、
    按剧名搜索 Series 并验名（v2.5.40）。"""
    cache_key = series_id or f"name:{series_name}"
    if cache_key in client.series_cache:
        return client.series_cache[cache_key]
    out = None
    attempts = []
    if series_id:
        attempts = [
            (f"/Users/{client.user_id}/Items/{series_id}",
             {"Fields": _PERSONAL_FIELDS}),
            (f"/Users/{client.user_id}/Items/{series_id}", None),
            (f"/Items/{series_id}", {"Fields": _PERSONAL_FIELDS}),
            (f"/Users/{client.user_id}/Items",
             {"Ids": series_id, "Fields": _PERSONAL_FIELDS}),
            ("/Items", {"Ids": series_id, "Fields": _PERSONAL_FIELDS}),
        ]
    for path, params in attempts:
        try:
            data = client.get_json(path, params=params)
        except Exception:
            continue
        if isinstance(data, dict) and data.get("Items"):
            data = data["Items"][0]
        if isinstance(data, dict) and (data.get("Name") or data.get("ProviderIds")):
            out = data
            break
    if out is None and series_name:
        try:
            data = client.get_json(
                f"/Users/{client.user_id}/Items",
                params={"Recursive": "true", "IncludeItemTypes": "Series",
                        "SearchTerm": series_name, "EnableUserData": "true",
                        "Fields": _PERSONAL_FIELDS, "Limit": 10})
            for c in (data.get("Items") or []) if isinstance(data, dict) else []:
                if str(c.get("Name") or "").strip() == series_name.strip():
                    out = c
                    break
        except Exception:
            pass
    client.series_cache[cache_key] = out
    return out


def _search_remote_work(client: _ProgressClient, work: Work) -> Optional[Dict[str, Any]]:
    """在目标服按 TMDB（不行再 IMDb）精确找 Movie/Series 条目，验 ProviderIds。"""
    item_type = "Movie" if work.media_type == "movie" else "Series"
    tokens = []
    if work.tmdb_id:
        tokens.append((f"tmdb.{work.tmdb_id}", "Tmdb", str(work.tmdb_id)))
    if work.imdb_id:
        tokens.append((f"imdb.{work.imdb_id}", "Imdb", str(work.imdb_id)))
    for token, key, expect in tokens:
        try:
            data = client.get_json(
                f"/Users/{client.user_id}/Items",
                params={"Recursive": "true", "IncludeItemTypes": item_type,
                        "AnyProviderIdEquals": token, "EnableUserData": "true",
                        "Fields": "ProviderIds", "Limit": 5})
        except Exception:
            continue
        for c in (data.get("Items") or []) if isinstance(data, dict) else []:
            got = _pid(c.get("ProviderIds") or {}, key)
            if got and got.lower() == expect.lower():
                return c
    return None


def _remote_episodes(client: _ProgressClient, series_id: str) -> List[Dict[str, Any]]:
    if series_id in client.episodes_cache:
        return client.episodes_cache[series_id]
    out: List[Dict[str, Any]] = []
    start = 0
    while len(out) < 2000:
        try:
            data = client.get_json(
                f"/Shows/{series_id}/Episodes",
                params={"UserId": client.user_id, "EnableUserData": "true",
                        "Fields": "ProviderIds", "StartIndex": start, "Limit": 500})
        except Exception:
            break
        batch = list(data.get("Items") or []) if isinstance(data, dict) else []
        total = int(data.get("TotalRecordCount") or 0) if isinstance(data, dict) else 0
        out.extend(batch)
        start += len(batch)
        if not batch or start >= total:
            break
    client.episodes_cache[series_id] = out
    return out


def _known_remote_id(session, source_id, work: Work,
                     episode: Optional[Episode]) -> str:
    q = (select(ResourceVersion.emby_item_id)
         .where(ResourceVersion.source_id == source_id,
                ResourceVersion.work_id == work.work_id)
         .order_by(ResourceVersion.last_seen_at.desc()).limit(1))
    if episode is not None:
        q = (select(ResourceVersion.emby_item_id)
             .join(ResourceEpisodeLink,
                   ResourceEpisodeLink.resource_id == ResourceVersion.resource_id)
             .where(ResourceVersion.source_id == source_id,
                    ResourceEpisodeLink.episode_id == episode.episode_id)
             .order_by(ResourceVersion.last_seen_at.desc()).limit(1))
    return str(session.scalar(q) or "")


def _fetch_work_items(client, session, src, work: Work, counts) -> List[Dict[str, Any]]:
    """详情触发：只拉这一部在该服的进度条目（电影一条 / 剧集各集）。"""
    remote = None
    known_id = _known_remote_id(session, src.source_id, work, None)
    if known_id and work.media_type == "movie":
        try:
            data = client.get_json(f"/Users/{client.user_id}/Items/{known_id}",
                                   params={"Fields": "ProviderIds"})
            if isinstance(data, dict) and data.get("Id"):
                remote = data
        except Exception:
            remote = None
    if remote is None and work.media_type != "movie":
        series_id = str(session.scalar(
            select(ResourceVersion.emby_series_id).where(
                ResourceVersion.source_id == src.source_id,
                ResourceVersion.work_id == work.work_id,
                ResourceVersion.emby_series_id != "")
            .order_by(ResourceVersion.last_seen_at.desc()).limit(1)) or "")
        if series_id:
            remote = {"Id": series_id, "Type": "Series"}
    if remote is None:
        remote = _search_remote_work(client, work)
    if not remote:
        counts["unmatched"] += 1
        return []
    if work.media_type == "movie":
        return [remote] if int((remote.get("UserData") or {}).get(
            "PlaybackPositionTicks") or 0) > 0 else []
    eps = _remote_episodes(client, str(remote.get("Id") or ""))
    return [e for e in eps
            if int((e.get("UserData") or {}).get("PlaybackPositionTicks") or 0) > 0]


# ---------------------------------------------------------------- 收藏/历史单向拉取
_PERSONAL_FIELDS = ("ProviderIds,Overview,Genres,ProductionLocations,CommunityRating,"
                    "CriticRating,OfficialRating,RunTimeTicks,PremiereDate,ProductionYear,"
                    "EndDate,Status,OriginalTitle,Studios,People,Taglines,SeriesId")
_PERSONAL_PAGE = 500
_PERSONAL_CAP = 50000


def _fetch_filtered_items(client: _ProgressClient, filter_name: str,
                          item_types: str) -> Tuple[List[Dict[str, Any]], int, bool]:
    """分页拉全某类条目（收藏/已看），不设 500 部小上限；安全上限防失控。
    逐条校验 UserData（v2.5.39）：个别服忽略 Filters 返回全库
    （UHD IsPlayed 返回 29975 条），不校验会把全库误记已看来源。"""
    _ud_key = {"IsFavorite": "IsFavorite", "IsPlayed": "Played"}.get(filter_name)
    items: List[Dict[str, Any]] = []
    start = 0
    total = 0
    fetched_raw = 0
    while fetched_raw < _PERSONAL_CAP:
        data = client.get_json(
            f"/Users/{client.user_id}/Items",
            params={"Recursive": "true", "Filters": filter_name,
                    "IncludeItemTypes": item_types,
                    "EnableUserData": "true", "Fields": _PERSONAL_FIELDS,
                    "SortBy": "DatePlayed", "SortOrder": "Descending",
                    "StartIndex": start, "Limit": _PERSONAL_PAGE})
        batch = list(data.get("Items") or []) if isinstance(data, dict) else []
        total = int(data.get("TotalRecordCount") or 0) if isinstance(data, dict) else 0
        raw_len = len(batch)
        fetched_raw += raw_len
        if _ud_key:
            batch = [b for b in batch
                     if (b.get("UserData") or {}).get(_ud_key)]
        items.extend(batch)
        start = fetched_raw
        if fetched_raw >= total or raw_len == 0:
            break
    return items, total, total > fetched_raw


def _dead_work_ids(session) -> set:
    return set(session.scalars(
        select(Tombstone.work_id).where(
            Tombstone.active.is_(True), Tombstone.scope == "work",
            Tombstone.work_id.is_not(None))).all())


def _ensure_remote_work(session, src: Source, item: Dict[str, Any],
                        dead_work_ids: set, intake_kind: str):
    """收藏/历史条目对齐或新建 Work（intent，不冒充已拥有资源；墓碑不复活）。"""
    itype = str(item.get("Type") or "")
    if itype not in ("Movie", "Series"):
        return None, False
    title = str(item.get("Name") or "").strip()
    if not title:
        return None, False
    if not _has_external_id(item):
        return None, "filtered_no_id"  # 无 TMDB/IMDb 直接过滤（v2.5.40）
    from .sync_engine import _extract_rich_meta, _find_or_create_work
    pids = item.get("ProviderIds") or {}
    try:
        rating = float(item["CommunityRating"]) if item.get("CommunityRating") is not None else None
    except Exception:
        rating = None
    try:
        year = int(item["ProductionYear"]) if item.get("ProductionYear") else None
    except Exception:
        year = None
    return _find_or_create_work(
        session,
        media_type="movie" if itype == "Movie" else "tv",
        title=title,
        original_title=str(item.get("OriginalTitle") or "").strip(),
        year=year,
        overview=str(item.get("Overview") or ""),
        rating=rating,
        genres=list(item.get("Genres") or []),
        origin_country=list(item.get("ProductionLocations") or []),
        tmdb_id=_pid(pids, "Tmdb"),
        imdb_id=_pid(pids, "Imdb"),
        douban_id=_pid(pids, "Douban"),
        emby_item_id=str(item.get("Id") or ""),
        source_key=f"embypersonal:{src.source_id.hex}",
        intake_kind=intake_kind,
        intake_label=f"{src.name} 收藏/历史",
        asset_status="intent",
        dead_work_ids=dead_work_ids,
        meta_json=_extract_rich_meta(item),
    )



def _record_personal_source(work: Work, src: Source, fav: bool = False,
                            played: bool = False) -> None:
    """记录作品个人数据来源服（v2.5.38）：供源池无 ResourceVersion 映射，
    历史来源归属不能只看资源映射（否则全回退基本盘、其他服 0 条）。
    meta_json.personal_sync_sources = {服名: {fav, played, at}}，只增不减。"""
    meta = dict(work.meta_json) if isinstance(work.meta_json, dict) else {}
    per = dict(meta.get("personal_sync_sources") or {})
    rec = dict(per.get(src.name) or {})
    rec["fav"] = bool(rec.get("fav")) or bool(fav)
    rec["played"] = bool(rec.get("played")) or bool(played)
    rec["at"] = fmt_dt(utcnow())
    per[src.name] = rec
    meta["personal_sync_sources"] = per
    work.meta_json = meta

def _apply_favorite(session, src: Source, work: Work) -> bool:
    """外服收藏单向进 VL 真收藏（只增不减，取消不传播）。"""
    changed = not work.is_favorite
    work.is_favorite = True
    from .watch_queue import ensure_loved_intent
    ensure_loved_intent(work)
    if not session.get(Favorite, work.work_id):
        session.add(Favorite(work_id=work.work_id,
                             note=f"{src.name} 收藏同步（单向进虚拟库）"))
        changed = True
    return changed


def _apply_played_work(session, work: Work, ud: Dict[str, Any]) -> bool:
    """外服已看单向进 VL（只增不减，未看不传播、不回退）。"""
    if not ud.get("Played"):
        return False
    changed = not work.is_played
    work.is_played = True
    last = parse_dt(ud.get("LastPlayedDate"))
    if last:
        _touch_parent_work(session, work, last)
    ticks = int(ud.get("PlaybackPositionTicks") or 0)
    if ticks <= 0:
        if int(work.playback_position_ticks or 0) != 0:
            changed = True
        work.playback_position_ticks = 0
        session.merge(WatchState(work_id=work.work_id, status="watched",
                                 progress_seconds=0))
    else:
        # 已看完又重看中：进度按最近观看合并，不清断点
        if apply_progress_candidate(work, ticks, last) == "updated":
            changed = True
    return changed


def _apply_played_episode(session, work: Work, episode: Episode,
                          ud: Dict[str, Any]) -> bool:
    if not ud.get("Played"):
        return False
    changed = not episode.is_played
    episode.is_played = True
    last = parse_dt(ud.get("LastPlayedDate"))
    if last:
        cur = _aware(episode.last_played_at)
        if cur is None or last > cur:
            episode.last_played_at = last
            changed = True
        _touch_parent_work(session, work, last)
    ticks = int(ud.get("PlaybackPositionTicks") or 0)
    if ticks <= 0:
        if int(episode.playback_position_ticks or 0) != 0:
            changed = True
        episode.playback_position_ticks = 0
    elif apply_progress_candidate(episode, ticks, last) == "updated":
        changed = True
    return changed


def _pull_personal_source(session, src: Source, client: _ProgressClient,
                          only_work_id=None) -> Dict[str, Any]:
    """收藏+历史全部单向拉进 VL（v2.5.34 哥哥定稿）：新建入库、真收藏、
    已看/逐集已看/最近观看；绝不向任何服推出收藏/历史，取消/未看不传播。"""
    counts: Dict[str, Any] = {
        "favorites_fetched": 0, "history_works_fetched": 0,
        "history_episodes_fetched": 0, "created_works": 0,
        "created_episodes": 0, "favorites_applied": 0,
        "played_works_applied": 0, "played_episodes_applied": 0,
        "tombstone_skipped": 0, "unmatched": 0, "errors": 0, "truncated": 0,
        "filtered_no_id": 0,
    }
    dead = _dead_work_ids(session)
    work_flags: Dict[str, Dict[str, Any]] = {}
    episode_items: List[Dict[str, Any]] = []

    def _flag(item, fav=False, played=False):
        rid = str(item.get("Id") or "")
        if not rid:
            return
        rec = work_flags.setdefault(rid, {"item": item, "fav": False, "played": False})
        # 后到的条目字段更全时覆盖（同一条目两份列表基本一致）
        if len(item) >= len(rec["item"]):
            rec["item"] = item
        rec["fav"] = rec["fav"] or fav
        rec["played"] = rec["played"] or played

    if only_work_id is not None:
        work = session.get(Work, only_work_id)
        if work is None:
            return counts
        remote = _locate_remote(client, session, src, work, None)
        if not remote:
            counts["unmatched"] += 1
            return counts
        ud = remote.get("UserData") or {}
        _flag(remote, fav=bool(ud.get("IsFavorite")), played=bool(ud.get("Played")))
        counts["favorites_fetched"] = 1 if ud.get("IsFavorite") else 0
        counts["history_works_fetched"] = 1 if ud.get("Played") else 0
        if work.media_type != "movie":
            episode_items = [e for e in _remote_episodes(
                client, str(remote.get("Id") or ""))
                if (e.get("UserData") or {}).get("Played")]
            counts["history_episodes_fetched"] = len(episode_items)
    else:
        fav_items, _t, trunc = _fetch_filtered_items(client, "IsFavorite", "Movie,Series")
        counts["favorites_fetched"] = len(fav_items)
        counts["truncated"] += 1 if trunc else 0
        for it in fav_items:
            _flag(it, fav=True,
                  played=bool((it.get("UserData") or {}).get("Played")))
        hist_items, _t, trunc = _fetch_filtered_items(client, "IsPlayed", "Movie,Series")
        counts["history_works_fetched"] = len(hist_items)
        counts["truncated"] += 1 if trunc else 0
        for it in hist_items:
            _flag(it, fav=bool((it.get("UserData") or {}).get("IsFavorite")),
                  played=True)
        episode_items, _t, trunc = _fetch_filtered_items(client, "IsPlayed", "Episode")
        counts["history_episodes_fetched"] = len(episode_items)
        counts["truncated"] += 1 if trunc else 0

    touched = set()
    processed = 0
    for rec in work_flags.values():
        item = rec["item"]
        try:
            work, created = _ensure_remote_work(
                session, src, item, dead,
                "emby_favorite" if rec["fav"] else "emby_history")
            if work is None:
                counts["filtered_no_id" if created == "filtered_no_id"
                       else "tombstone_skipped"] += 1
                continue
            if created:
                counts["created_works"] += 1
            ud = item.get("UserData") or {}
            if rec["fav"]:
                _apply_favorite(session, src, work)
                counts["favorites_applied"] += 1
            if rec["played"]:
                _apply_played_work(session, work, ud)
                counts["played_works_applied"] += 1
            _record_personal_source(work, src, fav=rec["fav"],
                                    played=rec["played"])
            touched.add(work.work_id)
        except Exception:
            session.rollback()
            dead = _dead_work_ids(session)
            counts["errors"] += 1
        processed += 1
        if processed % 200 == 0:
            session.commit()
    session.commit()

    index = _AlignIndex(session, src.source_id)
    touched_tv = set()
    processed = 0
    for it in episode_items:
        try:
            work = None
            episode = None
            known = index.by_remote.get(str(it.get("Id") or ""))
            if known:
                work = session.get(Work, known[0])
                if known[1]:
                    episode = session.get(Episode, known[1])
            if work is None:
                series_id = str(it.get("SeriesId") or "")
                series = _fetch_series(client, series_id, str(it.get("SeriesName") or ""))
                if series:
                    # _fetch_series 只带 ProviderIds 时补拉全字段建作品
                    if not series.get("Name"):
                        try:
                            full = client.get_json(
                                f"/Users/{client.user_id}/Items/{series_id}",
                                params={"Fields": _PERSONAL_FIELDS})
                            if isinstance(full, dict) and full.get("Name"):
                                series = full
                        except Exception:
                            pass
                    work, created = _ensure_remote_work(
                        session, src, series, dead, "emby_history")
                    if work is None:
                        counts["filtered_no_id" if created == "filtered_no_id"
                               else "tombstone_skipped"] += 1
                        continue
                    if created:
                        counts["created_works"] += 1
            if work is None or work.merged_into_work_id is not None:
                counts["unmatched"] += 1
                continue
            if not _has_external_id(work):
                counts["filtered_no_id"] += 1
                continue
            if work.work_id in dead:
                counts["tombstone_skipped"] += 1
                continue
            if episode is None:
                episode = _find_episode(session, work.work_id,
                                        it.get("ParentIndexNumber"),
                                        it.get("IndexNumber"))
            if episode is None:
                try:
                    snum = int(it.get("ParentIndexNumber"))
                    enum = int(it.get("IndexNumber"))
                except Exception:
                    counts["unmatched"] += 1
                    continue
                if enum <= 0:
                    counts["unmatched"] += 1
                    continue
                episode = Episode(
                    work_id=work.work_id, season_number=snum,
                    episode_number=enum,
                    title=str(it.get("Name") or "")[:512],
                    overview=str(it.get("Overview") or ""),
                    meta_json={"emby_item_id": str(it.get("Id") or "")},
                    identity_status=work.identity_status)
                session.add(episode)
                session.flush()
                counts["created_episodes"] += 1
            _apply_played_episode(session, work, episode, it.get("UserData") or {})
            counts["played_episodes_applied"] += 1
            _record_personal_source(work, src, played=True)
            touched.add(work.work_id)
            touched_tv.add(work.work_id)
        except Exception:
            session.rollback()
            dead = _dead_work_ids(session)
            index = _AlignIndex(session, src.source_id)
            counts["errors"] += 1
        processed += 1
        if processed % 200 == 0:
            session.commit()
    # 刷新触达剧集的季/集派生汇总（新建单集后计数才对）
    for wid in touched_tv:
        w = session.get(Work, wid)
        if w is None:
            continue
        ep_cnt = session.scalar(select(func.count(Episode.episode_id)).where(
            Episode.work_id == wid)) or 0
        s_cnt = session.scalar(select(func.count(func.distinct(
            Episode.season_number))).where(Episode.work_id == wid)) or 0
        w.episode_count = int(ep_cnt)
        w.season_count = int(s_cnt)
    session.commit()
    if touched:
        _invalidate_works(touched)
    return counts


# ---------------------------------------------------------------- 分发
def _vl_progress_entries(session, only_work_id=None):
    """VL 现有进度条目：电影 Work + 单集 Episode（ticks>0），最近观看优先。"""
    entries = []
    mq = select(Work).where(Work.media_type == "movie",
                            Work.playback_position_ticks > 0,
                            Work.merged_into_work_id.is_(None))
    if only_work_id is not None:
        mq = mq.where(Work.work_id == only_work_id)
    for w in session.scalars(mq).all():
        if _has_external_id(w):  # 无 TMDB/IMDb 不分发（v2.5.40）
            entries.append((w, None))
    eq = (select(Episode, Work).join(Work, Work.work_id == Episode.work_id)
          .where(Episode.playback_position_ticks > 0,
                 Work.merged_into_work_id.is_(None)))
    if only_work_id is not None:
        eq = eq.where(Episode.work_id == only_work_id)
    for ep, w in session.execute(eq).all():
        if _has_external_id(w):
            entries.append((w, ep))
    _cutoff = utcnow() - timedelta(days=90)
    entries = [(w, ep) for w, ep in entries
               if (_aware((ep or w).last_played_at) is None
                   or _aware((ep or w).last_played_at) >= _cutoff)]
    entries.sort(key=lambda we: _aware((we[1] or we[0]).last_played_at)
                 or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return entries


def _locate_remote(client, session, src, work: Work,
                   episode: Optional[Episode]) -> Optional[Dict[str, Any]]:
    known_id = _known_remote_id(session, src.source_id, work, episode)
    if known_id:
        try:
            data = client.get_json(f"/Users/{client.user_id}/Items/{known_id}",
                                   params={"Fields": "ProviderIds"})
            if isinstance(data, dict) and data.get("Id"):
                return data
        except Exception:
            pass  # 已知条目失效则走搜索定位
    remote_work = _search_remote_work(client, work)
    if not remote_work:
        return None
    if episode is None:
        return remote_work
    for e in _remote_episodes(client, str(remote_work.get("Id") or "")):
        try:
            if (int(e.get("ParentIndexNumber")) == int(episode.season_number)
                    and int(e.get("IndexNumber")) == int(episode.episode_number)):
                return e
        except Exception:
            continue
    return None


def _push_source(session, src: Source, client: _ProgressClient,
                 ledger: Dict[str, Any], only_work_id=None) -> Dict[str, Any]:
    counts = {"candidates": 0, "pushed": 0, "same": 0, "target_newer": 0,
              "missing": 0, "ledger_skip": 0, "errors": 0, "truncated": 0}
    entries = _vl_progress_entries(session, only_work_id=only_work_id)
    counts["candidates"] = len(entries)
    if len(entries) > _PUSH_CAP_PER_SOURCE:
        counts["truncated"] = len(entries) - _PUSH_CAP_PER_SOURCE
        entries = entries[:_PUSH_CAP_PER_SOURCE]
    per_ledger = ledger.setdefault(str(src.source_id), {})
    for work, episode in entries:
        obj = episode if episode is not None else work
        vl_ticks = int(obj.playback_position_ticks or 0)
        vl_last = _aware(obj.last_played_at)
        key = _entry_key(work, episode)
        if _ledger_hit(ledger, src.source_id, key, vl_ticks, vl_last):
            counts["ledger_skip"] += 1
            continue
        try:
            remote = _locate_remote(client, session, src, work, episode)
        except Exception:
            counts["errors"] += 1
            continue
        if not remote or not remote.get("Id"):
            counts["missing"] += 1  # 缺片跳过，不记台账（片到了下轮再推）
            continue
        ud = remote.get("UserData") or {}
        target_ticks = int(ud.get("PlaybackPositionTicks") or 0)
        target_last = parse_dt(ud.get("LastPlayedDate"))
        if target_ticks == vl_ticks:
            per_ledger[key] = {"ticks": vl_ticks, "vl_last": fmt_dt(vl_last),
                               "pushed_at": fmt_dt(utcnow())}
            counts["same"] += 1
            continue
        if target_last is not None and vl_last is not None and target_last >= vl_last:
            # 目标服更新（或已看完）：不覆盖、不回退；记台账防每日重复定位
            per_ledger[key] = {"ticks": vl_ticks, "vl_last": fmt_dt(vl_last),
                               "pushed_at": fmt_dt(utcnow())}
            counts["target_newer"] += 1
            continue
        if target_last is not None and vl_last is None and (target_ticks > 0 or ud.get("Played")):
            counts["target_newer"] += 1  # VL 无时间不覆盖目标服有时间的进度
            continue
        payload: Dict[str, Any] = {
            # 原样保留目标服收藏/已看/次数/评分，只改进度（口径：不动收藏历史）
            "IsFavorite": bool(ud.get("IsFavorite")),
            "Played": bool(ud.get("Played")),
            "PlayCount": int(ud.get("PlayCount") or 0),
            "PlaybackPositionTicks": vl_ticks,
        }
        if ud.get("Rating") is not None:
            payload["Rating"] = ud.get("Rating")
        if ud.get("Likes") is not None:
            payload["Likes"] = bool(ud.get("Likes"))
        if vl_last is not None:
            payload["LastPlayedDate"] = fmt_dt(vl_last)
        try:
            r = client.request(
                "POST", f"/Users/{client.user_id}/Items/{remote['Id']}/UserData",
                json_body=payload, endpoint="progress")
        except Exception:
            counts["errors"] += 1
            continue
        if r.status_code in (200, 204):
            per_ledger[key] = {"ticks": vl_ticks, "vl_last": fmt_dt(vl_last),
                               "pushed_at": fmt_dt(utcnow())}
            counts["pushed"] += 1
        else:
            counts["errors"] += 1
    return counts


# ---------------------------------------------------------------- 入口
def _acquire_or_queue_full(trigger: str) -> bool:
    """抢锁或排队（与持锁方收尾同临界区，防排队后无人补跑的竞态）。"""
    with _PENDING_LOCK:
        if _SYNC_LOCK.acquire(blocking=False):
            return True
        _PENDING_FULL.append(trigger)
        _PENDING_WORKS.clear()  # 全量补跑覆盖详情待跑
        return False


def _acquire_or_queue_work(work_id, trigger: str) -> bool:
    with _PENDING_LOCK:
        if _SYNC_LOCK.acquire(blocking=False):
            return True
        if not _PENDING_FULL:
            _PENDING_WORKS[str(work_id)] = trigger
        return False


def _next_or_release():
    """取下一个待跑轮次（全量优先合并触发，其次详情作品）；
    无待跑则在同临界区释放同步锁并返回 None。"""
    with _PENDING_LOCK:
        if _PENDING_FULL:
            trig = _PENDING_FULL[-1]
            _PENDING_FULL.clear()
            _PENDING_WORKS.clear()
            return trig, None
        if _PENDING_WORKS:
            wid, trig = next(iter(_PENDING_WORKS.items()))
            del _PENDING_WORKS[wid]
            return trig, uuid.UUID(wid)
        _SYNC_LOCK.release()
    return None


def _run_rounds(trigger: str, only_work_id) -> Dict[str, Any]:
    """持锁跑轮次并排空待跑队列，收尾释放锁；返回首轮结果。
    调用方须已持 _SYNC_LOCK，且不要再自行释放。"""
    first = None
    cur_trigger, cur_work = trigger, only_work_id
    while True:
        try:
            res = _sync_progress(trigger=cur_trigger, only_work_id=cur_work)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("同步轮次失败 trigger=%s", cur_trigger)
            res = {"ok": False, "trigger": cur_trigger, "error": "sync round failed"}
        if first is None:
            first = res
        nxt = _next_or_release()
        if nxt is None:
            return first
        cur_trigger, cur_work = nxt


@without_base_filter
def sync_progress_all(trigger: str = "monthly") -> Dict[str, Any]:
    """月度全局/开启对账：先从全部开开关服单向拉收藏/历史/进度，再分发进度。
    已有轮次在跑时排队合并补跑，不再跳过丢弃（v2.5.37）。"""
    if not _acquire_or_queue_full(trigger):
        return {"ok": True, "queued": True, "trigger": trigger,
                "reason": "progress sync already running, queued for rerun"}
    return _run_rounds(trigger, None)


@without_base_filter
def sync_progress_for_work(work_id, trigger: str = "detail") -> Dict[str, Any]:
    """详情触发：拉该作品收藏/历史/进度，再分发该作品进度。
    已有轮次在跑时排队补跑该作品（全量待跑则被覆盖）。"""
    try:
        wid = work_id if isinstance(work_id, uuid.UUID) else uuid.UUID(str(work_id))
    except Exception:
        return {"ok": False, "error": "bad work_id"}
    if not _acquire_or_queue_work(wid, trigger):
        return {"ok": True, "queued": True, "trigger": trigger,
                "reason": "progress sync already running, queued for rerun"}
    return _run_rounds(trigger, wid)


def _sync_progress(trigger: str, only_work_id) -> Dict[str, Any]:
    started = utcnow()
    result: Dict[str, Any] = {"ok": True, "trigger": trigger,
                              "started_at": fmt_dt(started), "sources": {}}
    with Session() as s:
        sources = enabled_progress_sources(s)
        ledger = _load_ledger(s)
        source_rows = [(src.source_id, src.name) for src in sources]
    if not source_rows:
        result["note"] = "无开启同步的服务器"
        return result
    clients: Dict[str, Optional[_ProgressClient]] = {}
    for sid, _name in source_rows:
        with Session() as s:
            src = s.get(Source, sid)
            clients[str(sid)] = _client_for(src) if src else None
    # 1) 拉取
    for sid, name in source_rows:
        client = clients.get(str(sid))
        entry = result["sources"].setdefault(name, {})
        if client is None:
            entry["pull"] = {"error": "未配置凭据/熔断冷却/无用户，已跳过"}
            continue
        try:
            with Session() as s:
                src = s.get(Source, sid)
                entry["personal_pull"] = _pull_personal_source(
                    s, src, client, only_work_id=only_work_id)
        except Exception as exc:
            entry["personal_pull"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        try:
            with Session() as s:
                src = s.get(Source, sid)
                entry["pull"] = _pull_source(s, src, client, ledger,
                                             only_work_id=only_work_id)
                entry["pull"].pop("_updated_work_ids", None)
        except Exception as exc:
            entry["pull"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    # 2) 分发
    for sid, name in source_rows:
        client = clients.get(str(sid))
        entry = result["sources"].setdefault(name, {})
        if client is None:
            entry["push"] = {"error": "未配置凭据/熔断冷却/无用户，已跳过"}
            continue
        try:
            with Session() as s:
                src = s.get(Source, sid)
                entry["push"] = _push_source(s, src, client, ledger,
                                             only_work_id=only_work_id)
        except Exception as exc:
            entry["push"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    result["finished_at"] = fmt_dt(utcnow())
    try:
        with Session() as s:
            _save_ledger(s, ledger)
            from .app_state import merge_state
            merge_state(s, LAST_RUN_KEY, result)
            s.commit()
    except Exception:
        pass
    return result


def progress_sync_running() -> bool:
    """是否有同步轮次（每日/详情/开启/手动）在跑。"""
    return _SYNC_LOCK.locked()


def trigger_progress_sync_async(trigger: str = "manual") -> str:
    """标题栏「立即同步」/单服同步按钮：后台跑一轮全部开开关服
    （收藏/历史单向进 VL 不推出、进度双向分发）。
    返回 "started"（已启动）或 "queued"（已有轮次在跑，已排队补跑，
    不丢弃、不叠加并发，v2.5.37）。"""
    if not _acquire_or_queue_full(trigger):
        return "queued"

    def _run():
        try:
            from .base_filter import disable_base_filter
            with disable_base_filter():
                _run_rounds(trigger, None)  # 收尾自行释放锁
        except Exception:
            import logging
            logging.getLogger(__name__).exception("立即同步后台轮次失败")
            if _SYNC_LOCK.locked():
                try:
                    _SYNC_LOCK.release()
                except RuntimeError:
                    pass

    threading.Thread(target=_run, daemon=True,
                     name="vl-progress-manual").start()
    return "started"


def trigger_progress_pull_async(work_id) -> bool:
    """详情/PlaybackInfo 触发：异步拉该作品进度，5 分钟内同作品不重复，不阻塞。"""
    key = str(work_id or "")
    if not key:
        return False
    now = time.monotonic()
    with _detail_lock:
        if now - _detail_last.get(key, 0.0) < _DETAIL_THROTTLE_SECONDS:
            return False
        _detail_last[key] = now
        if len(_detail_last) > 2000:
            _detail_last.clear()
            _detail_last[key] = now

    def _run():
        try:
            sync_progress_for_work(key, trigger="detail")
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name="vl-progress-detail").start()
    return True
