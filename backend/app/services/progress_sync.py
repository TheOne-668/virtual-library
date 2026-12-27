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
  近 90 天有观看的进度；日常靠详情触发单作品 + 手动立即同步，不刷各服请求。全量严格逐服一个一个跑（哥哥 2026-12-23 定），绝不并行多服；
  只有详情页单作品提取播放进度可并行多服拉取（落库仍串行防竞态）。
  同一时刻只跑一轮；轮次在跑时新触发
  不丢弃——记待跑标记合并排队，本轮结束后自动补跑一轮（新快照名单，
  逐台开启不漏服，v2.5.37 哥哥定）。
"""
from __future__ import annotations

import re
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
from .time_provenance import TRUST as _TIME_TRUST, record_last_played

EMBY_KINDS = ("emby", "emby_favorites", "emby_provider")
LEDGER_KEY = "progress_sync_ledger"
LAST_RUN_KEY = "progress_sync_last_run"
_DETAIL_THROTTLE_SECONDS = 3600
_PUSH_CAP_PER_SOURCE = 100
_PARTIAL_RETRY_SECONDS = 6 * 3600  # 月度同步 partial 短退避（P1-6）
_PULL_PAGE = 200
_PULL_CAP = 500

_SYNC_LOCK = threading.Lock()
# 待跑队列（v2.5.37）：全量触发合并为一轮补跑；详情作品逐个补跑，
# 有全量待跑时详情被全量覆盖直接丢弃。
_PENDING_LOCK = threading.Lock()
_PENDING_FULL: list = []          # [(trigger, only_source_id|None)] 待跑轮次；None=全部服
_PENDING_WORKS: Dict[str, str] = {}  # work_id -> trigger
_detail_last: Dict[str, float] = {}
_detail_lock = threading.Lock()

# v2.5.49 同步进度状态（外部 Emby 页轮询）：阶段步数为真实进度
# （每服 收藏/历史拉取→进度拉取→进度分发 共 3 步），无步数时
# percent=None，前端只显转圈+已用时，不假报百分比。状态落
# AppState 跨进程可见（worker 月度轮次也能在页面看到）。
STATE_KEY = "progress_sync_state"
_SYNC_STATE: Dict[str, Any] = {"running": False, "queued": False}
_SYNC_STATE_LOCK = threading.Lock()
_STAGE_LABELS = {"personal_pull": "拉取收藏/历史", "pull": "拉取播放进度",
                 "push": "分发播放进度", "starting": "准备中", "done": "已完成"}


def _err_detail(counts, label, exc=None, extra=""):
    """v2.5.82 错误明细落 counts.error_details（脱敏、限 5 条）+ 日志，
    此前只计数不记原文，UHD/守候各剩 1 条错误无从定位。"""
    import logging
    msg = f"{label}: {type(exc).__name__}: {exc}" if exc is not None else f"{label}: {extra}"
    msg = re.sub(r"(?i)(token|api_key|password|secret)[^ &\"']*",
                 r"\1=<redacted>", str(msg))[:300]
    details = counts.setdefault("error_details", [])
    if len(details) < 5 and msg not in details:
        details.append(msg)
    logging.getLogger(__name__).warning("progress_sync %s", msg)


def _set_sync_state(**kw) -> Dict[str, Any]:
    kw = {**_pending_snapshot(), **kw}  # v2.5.64 排队名单随状态落盘
    with _SYNC_STATE_LOCK:
        kw.setdefault("updated_at", fmt_dt(utcnow()))
        _SYNC_STATE.update(kw)
        snap = dict(_SYNC_STATE)
        if isinstance(snap.get("sources"), dict):
            snap["sources"] = {k: dict(v) for k, v in snap["sources"].items()}
    total = snap.get("total_steps")
    done = snap.get("done_steps")
    snap["percent"] = (round(100.0 * done / total, 1)
                       if total and done is not None else None)
    snap["stage_label"] = _STAGE_LABELS.get(str(snap.get("stage") or ""), snap.get("stage") or "")
    try:
        from .app_state import merge_state
        with Session() as s:
            merge_state(s, STATE_KEY, snap)
            s.commit()
    except Exception:
        pass
    return snap


def _pending_snapshot() -> Dict[str, Any]:
    """v2.5.64：排队名单（哥哥定排队与正在同步区分显示）。

    queued_source_ids 按排队顺序；queued_all=True 表示排了一轮
    全部开启服（立即同步/月度），前端对开启服显排队等待。
    """
    with _PENDING_LOCK:
        pending = list(_PENDING_FULL)
    return {
        "queued": bool(pending),
        "queued_all": any(s is None for _t, s in pending),
        "queued_source_ids": [s for _t, s in pending if s],
        "queued_count": len(pending),
    }


def progress_sync_status() -> Dict[str, Any]:
    """轮询状态接口数据：优先 DB 落盘状态（跨进程），无则内存/上次结果。"""
    snap: Dict[str, Any] = {}
    try:
        from .app_state import read_state
        with Session() as s:
            snap, _ = read_state(s, STATE_KEY)
    except Exception:
        snap = {}
    if not snap:
        with _SYNC_STATE_LOCK:
            snap = dict(_SYNC_STATE)
    snap = dict(snap or {})
    snap.setdefault("running", False)
    # v2.5.64：排队名单以本进程内存队列为准实时覆盖（落盘状态
    # 只记 queued 布尔，区分不出哪台在排队、哪台真在跑）。
    snap.update(_pending_snapshot())
    if _SYNC_LOCK.locked():
        snap["running"] = True
    elif snap.get("running"):
        # v2.5.50 僵尸状态自愈：进程重启后旧轮次状态残留 running，
        # 心跳（updated_at，旧状态用 started_at）超 3 分钟判中断，
        # 不再 7 台一起假同步。worker 轮次每阶段都会更新心跳。
        _hb = parse_dt(snap.get("updated_at") or snap.get("started_at"))
        if _hb and (utcnow() - _hb).total_seconds() > 180:
            snap["running"] = False
            snap["stale"] = True
            snap["error"] = "上次同步已中断（进程重启），请重新点同步"
            for _one in (snap.get("sources") or {}).values():
                if isinstance(_one, dict) and _one.get("state") in ("running", "pending"):
                    _one["state"] = "error"
                    _one["error"] = snap["error"]
    total, done = snap.get("total_steps"), snap.get("done_steps")
    snap["percent"] = (round(100.0 * done / total, 1)
                       if total and done is not None else None)
    snap["stage_label"] = _STAGE_LABELS.get(str(snap.get("stage") or ""), snap.get("stage") or "")
    # 已用时由后端 started_at 算，前端也可本地 tick；这里给秒数兜底
    st = parse_dt(snap.get("started_at"))
    ft = parse_dt(snap.get("finished_at"))
    if snap.get("running") and st:
        snap["elapsed_seconds"] = max(0, int((utcnow() - st).total_seconds()))
    elif st and ft:
        snap["duration_seconds"] = round(max(0.0, (ft - st).total_seconds()), 1)
    # 补充每台服的实时已用秒数 / 最终耗时
    if isinstance(snap.get("sources"), dict):
        now_u = utcnow()
        for _one in snap["sources"].values():
            if not isinstance(_one, dict):
                continue
            _ss = parse_dt(_one.get("started_at"))
            _sf = parse_dt(_one.get("finished_at"))
            if _one.get("state") == "running" and _ss:
                _one["elapsed_seconds"] = max(0, int((now_u - _ss).total_seconds()))
            elif _ss and _sf and _one.get("duration_seconds") is None:
                _one["duration_seconds"] = round(max(0.0, (_sf - _ss).total_seconds()), 1)
    return snap


# ---------------------------------------------------------------- 开关
def progress_sync_enabled(src: Source) -> bool:
    """每服进度同步开关：config_json.progress_sync 显式值优先；
    未设置时基本盘 TheOne（New）默认开、其余默认关。
    V3.5.2 解耦：停用线路（enabled=False）仅停止播片选线，不影响「进度:开」的收藏/历史/进度同步。"""
    if src is None or src.kind not in EMBY_KINDS:
        return False
    cfg = src.config_json if isinstance(src.config_json, dict) else {}
    val = cfg.get("progress_sync")
    if isinstance(val, bool):
        return val
    return src.name == config.SOURCE_NAME


def enabled_progress_sources(session) -> List[Source]:
    """开同步开关的服，严格按接入列表展示顺序从上往下（一、影视域 #1..#N → 二、AV 独立域 #1..#M）。"""
    from .base_sources import provider_sort_key

    rows = session.scalars(select(Source).where(Source.kind.in_(EMBY_KINDS)).order_by(Source.created_at)).all()
    enabled = [r for r in rows if progress_sync_enabled(r)]

    def _key(r):
        dom = 1 if str(getattr(r, "default_sync_domain", "film") or "film") == "av" else 0
        return (dom, provider_sort_key(r))

    return sorted(enabled, key=_key)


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
def _sync_stamp(obj) -> datetime:
    """v2.6.7 无时间进度补时间不得盖同步时刻：118 部存量电影被盖今晚
    时间，Resume 前 50 全被挤满、真最近看的雪中被挤出。改用条目
    首次入库时间（first_seen_at）作保守下界，Resume 有日期可见但
    排序不冒充最近观看；无 first_seen 时回退 90 天前。"""
    fs = _aware(getattr(obj, "first_seen_at", None))
    if fs is not None and fs <= utcnow():
        return fs
    return utcnow() - timedelta(days=90)


def _stamp_progress_observed(obj) -> None:
    """v2.6.7 记录进度被 VL 观测到的时刻（meta），Resume 按此排序：
    无日期进度补时间只能用保守下界，排序靠它会把真最近看的挤出
    前 50；观测时刻才是"最近在看"的真实信号。只在拉取更新时写，
    分发/补时间不写，防存量重推再次刷屏。"""
    try:
        meta = dict(obj.meta_json) if isinstance(getattr(obj, "meta_json", None), dict) else {}
        meta["progress_observed_at"] = utcnow().isoformat()
        obj.meta_json = meta
    except Exception:
        pass


def _is_manual_locked(obj) -> bool:
    if str(getattr(obj, "last_played_source", "") or "").strip().lower() == "manual":
        return True
    meta = getattr(obj, "meta_json", None)
    return isinstance(meta, dict) and bool(meta.get("manual_locked"))


def apply_progress_candidate(obj, ticks: Any, last_played: Optional[datetime],
                             remote_played: Optional[bool] = None) -> str:
    """最近观看为准合并一条进度到 Work/Episode（只改 ticks+last_played_at）。

    返回 updated / stale / same / zero / unknown_time / manual_locked。
    M2 铁律：
    1. 人工锁最高优先级（manual_locked=True 时自动同步零容忍覆盖）；
    2. 已看不回退：远程明确 Played=False 且有断点（在看中）时清
       is_played（v3.5.28：此前只增不减，存量已看标记永不清除，
       《凡人修仙传》E206 实体服在看、虚拟服 Resume 被过滤）；
       ticks<=0 不清断点；
    3. 同步补时间绝不刷新 progress_observed_at（防污染继续观看排序）。
    """
    if _is_manual_locked(obj):
        return "manual_locked"
    try:
        ticks_i = int(ticks or 0)
    except Exception:
        return "zero"
    if ticks_i <= 0:
        return "zero"
    cur_ticks = int(getattr(obj, "playback_position_ticks", 0) or 0)
    cur_last = _aware(getattr(obj, "last_played_at", None))
    cur_src = str(getattr(obj, "last_played_source", "") or "unknown").strip().lower()
    cand_last = None if _is_blocked_fake_last(obj, last_played) else _aware(last_played)
    if cand_last is None:
        # M2 诚实时间轴：无时间补录仅用于缺时间存量，绝不调 _stamp_progress_observed() 污染前排排序；
        # 观看历史接口已按 _FAKE_TIME_SOURCES 过滤 "sync"，不会把同步补录算进具体观看日期（#20）。
        if cur_last is not None:
            return "unknown_time"
        if cur_ticks > 0 and cur_ticks != ticks_i:
            return "unknown_time"
        obj.playback_position_ticks = ticks_i
        record_last_played(obj, _sync_stamp(obj), "sync")
        if remote_played is False:
            obj.is_played = False
        return "updated"
    # V3.5.60 出处升级放行：当前为 sync/derived/import/unknown 等低可信伪时间时，
    # 即使上游真实 Emby LastPlayedDate 早于伪时间、或断点 ticks 相同，也允许升级覆盖，
    # 彻底解开“伪时间最大值把真实旧时间永远挡在门外”的死锁。
    if cur_last is not None and _TIME_TRUST.get("emby", 2) > _TIME_TRUST.get(cur_src, 0):
        record_last_played(obj, cand_last, "emby")
        if ticks_i > cur_ticks or cur_ticks <= 0:
            obj.playback_position_ticks = ticks_i
        if remote_played is False:
            obj.is_played = False
        return "updated"
    if cur_last is not None and cand_last <= cur_last:
        if ticks_i == cur_ticks and remote_played is False:
            obj.is_played = False  # 远程在看中与 VL 断点一致：清存量已看
            return "updated"
        return "same" if ticks_i == cur_ticks else "stale"
    if ticks_i == cur_ticks and cur_last is not None:
        # 同进度、时间更新：只刷新最近观看（真重看到同一位置也成立）
        record_last_played(obj, cand_last, "emby")
        if remote_played is False:
            obj.is_played = False
        return "updated"
    obj.playback_position_ticks = ticks_i
    record_last_played(obj, cand_last, "emby")
    _stamp_progress_observed(obj)
    if remote_played is False:
        obj.is_played = False
    return "updated"


def _touch_parent_work(session, work: Work, last_played: Optional[datetime], *, clear_played: bool = False) -> None:
    """更新父作品的最近观看时间（只前进、不改整剧 ticks）。

    P0-1/C11：默认 clear_played=False，严禁把外部已看（_apply_played_work /
    _apply_played_episode）刚置上的 work.is_played=True 清回 False；
    仅在单集断点在看中（_apply_remote_item）显式传 clear_played=True 时清除整剧已看。
    """
    if clear_played and not _is_manual_locked(work):
        work.is_played = False
    if not last_played or _is_blocked_fake_last(work, last_played):
        return
    record_last_played(work, _aware(last_played), "emby")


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
        # C10：子线路全部停用仅停播片选线，进度同步允许回退 base_url / 首条配置线
        base, tok, uid, _pub = _source_credentials(src, allow_disabled_lines=True)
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
        from ..core import http_routing as _route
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


def _is_av_work(work: Any) -> bool:
    return (str(getattr(work, "classification_state", "") or "").lower() == "av"
            or str(getattr(work, "primary_category", "") or "") == "AV")


def _is_av_source(src: Any) -> bool:
    dom = str(getattr(src, "default_sync_domain", "") or "").strip().lower()
    if dom == "av":
        return True
    nm = str(getattr(src, "name", "") or "").lower()
    return "porn" in nm or "🔞" in nm


def _is_mixed_film_av_source(src: Any) -> bool:
    """判断该源是否同时服务影视（常规/午夜）与 AV（例如 Porn服（直连）勾选午夜+AV）。"""
    cfg = getattr(src, "config_json", None) or {}
    scope = cfg.get("category_scope") or cfg.get("provider_scope") or cfg.get("scope")
    if isinstance(scope, (list, tuple, set)):
        low = {str(x).strip().lower() for x in scope}
        if ("midnight" in low or "regular" in low or "film" in low) and "av" in low:
            return True
    elif isinstance(scope, dict):
        if (scope.get("midnight") or scope.get("regular")) and scope.get("av"):
            return True
    role = str(getattr(src, "role", "") or "").strip().lower()
    return role == "provider_stream" and _is_av_source(src)


def _match_existing_film_work(session, item: Dict[str, Any], dead: set) -> Optional[Work]:
    """V3.5.62 混合源影视/午夜条目匹配：带 TMDB/IMDb 或无 AV 番号且与午夜/常规库同名同年份命中。"""
    pids = item.get("ProviderIds") or {}
    tmdb = _pid(pids, "Tmdb")
    imdb = _pid(pids, "Imdb")
    if tmdb:
        w = session.scalars(
            select(Work).where(
                Work.tmdb_id == tmdb,
                Work.merged_into_work_id.is_(None),
                Work.classification_state != "av",
            )
        ).first()
        if w is not None and w.work_id not in dead:
            return w
    if imdb:
        w = session.scalars(
            select(Work).where(
                Work.imdb_id == imdb,
                Work.merged_into_work_id.is_(None),
                Work.classification_state != "av",
            )
        ).first()
        if w is not None and w.work_id not in dead:
            return w
    title = str(item.get("Name") or "").strip()
    if not title or len(title) < 2:
        return None
    yr = None
    try:
        if item.get("ProductionYear"):
            yr = int(item["ProductionYear"])
    except Exception:
        yr = None
    cands = [
        w for w in session.scalars(
            select(Work).where(
                Work.canonical_title == title,
                Work.merged_into_work_id.is_(None),
                Work.classification_state != "av",
                Work.primary_category != "AV",
            )
        ).all()
        if w.work_id not in dead
    ]
    if not cands:
        return None
    if yr is not None:
        yr_hits = [w for w in cands if w.year is not None and abs(int(w.year) - yr) <= 1]
        if yr_hits:
            yr_hits.sort(key=lambda w: (0 if w.classification_state == "midnight" else 1, 0 if w.tmdb_id else 1))
            return yr_hits[0]
    if len(cands) == 1 and cands[0].classification_state == "midnight":
        return cands[0]
    return None


def _item_should_route_to_film(session, src: Source, item: Dict[str, Any], dead: set) -> Tuple[bool, Optional[Work]]:
    """混合源（如 Porn服（直连））条目智能分流：有 TMDB/IMDb 或命中午夜正身且无 AV 番号时走影视域。"""
    if not _is_mixed_film_av_source(src):
        return False, None
    # 若本身带有明确 AV 番号或 FC2 / 日系原生无码日期号，一律留 AV 域
    if _extract_av_code_from_item(item):
        return False, None
    from ..domain.av.identity import parse_av_identity
    raw_name = str(item.get("Path") or item.get("Name") or "").strip()
    ident = parse_av_identity(
        raw_name,
        title=str(item.get("Name") or "").strip(),
        original_title=str(item.get("OriginalTitle") or "").strip(),
    )
    if ident.identity_track in ("strict_code", "western_scene", "episodic"):
        return False, None
    matched = _match_existing_film_work(session, item, dead)
    if matched is not None:
        return True, matched
    if _has_external_id(item):
        return True, None
    return False, None


def reconcile_mixed_av_duplicates(session) -> Dict[str, int]:
    """V3.5.62 存量混合源重复影子一键清理合并：
    将外部供源建出、位于 AV 待复核/无真实番号、且与午夜/常规库同名同年份重合的
    重复影子作品，把收藏/已看/外服可播源合并回午夜/影视正身，并在 AV 侧移入墓碑防复活。
    """
    from ..models.schema import AvWorkMeta, Tombstone
    from .tombstone_service import build_tombstone_fingerprint

    stats = {"scanned": 0, "merged": 0, "skipped_locked": 0}
    av_rows = session.execute(
        select(Work, AvWorkMeta)
        .join(AvWorkMeta, AvWorkMeta.work_id == Work.work_id)
        .where(
            Work.merged_into_work_id.is_(None),
            Work.classification_state == "av",
            Work.asset_status == "intent",
            AvWorkMeta.primary_av_category.in_(("AV未分类（待复核）", "AV院线三级")),
        )
    ).all()
    dead = _dead_work_ids(session)
    for w, m in av_rows:
        if w.work_id in dead:
            continue
        code = str(m.canonical_code or "").strip()
        if code and not code.startswith("FP:"):
            continue
        stats["scanned"] += 1
        mj_pre = w.meta_json if isinstance(w.meta_json, dict) else {}
        if mj_pre.get("manual_category_override") or str(getattr(w, "category_source", "") or "") == "manual":
            stats["skipped_locked"] += 1
            continue
        film = _match_existing_film_work(
            session,
            {"Name": w.canonical_title, "ProductionYear": w.year, "ProviderIds": {}},
            dead,
        )
        if film is None:
            continue
        # 合并个人状态与外服可播来源到午夜/常规正身（只增不减）
        if w.is_favorite:
            film.is_favorite = True
            fmj = dict(film.meta_json or {}) if isinstance(film.meta_json, dict) else {}
            fmj["favorite_intent"] = "loved"
            film.meta_json = fmj
        if w.is_played:
            film.is_played = True
        if w.last_played_at and (film.last_played_at is None or w.last_played_at > film.last_played_at):
            record_last_played(film, w.last_played_at, str(w.last_played_source or "emby"))
        av_psrcs = list(mj_pre.get("provider_sources") or [])
        if av_psrcs:
            fmj = dict(film.meta_json or {}) if isinstance(film.meta_json, dict) else {}
            merged_psrcs = list(fmj.get("provider_sources") or [])
            for sn in av_psrcs:
                if sn and sn not in merged_psrcs:
                    merged_psrcs.append(sn)
            fmj["provider_availability"] = "available"
            fmj["provider_line_count"] = max(int(fmj.get("provider_line_count") or 0), len(merged_psrcs), 1)
            fmj["provider_sources"] = merged_psrcs[:8]
            film.meta_json = fmj
        # 标记 AV 侧影子已合并并入墓碑防回流
        w.merged_into_work_id = film.work_id
        exist_tb = session.scalar(
            select(Tombstone).where(Tombstone.work_id == w.work_id, Tombstone.active.is_(True))
        )
        if exist_tb is None:
            session.add(
                Tombstone(
                    scope="work",
                    work_id=w.work_id,
                    reason=f"混合源午夜/影视作品自动归并回正身（{film.primary_category}）",
                    media_type="av",
                    title_snapshot=(w.canonical_title or "")[:512],
                    year_snapshot=w.year,
                    identity_fingerprint=build_tombstone_fingerprint(w, m),
                )
            )
        stats["merged"] += 1
    session.flush()
    return stats


def _extract_av_code_from_item(item: Dict[str, Any]) -> str:
    """从远程 Emby AV 条目（标题/原名/路径）提取规范化番号。"""
    try:
        from ..services.stream_resolver import _extract_av_codes_from_text
    except Exception:
        return ""
    texts = [
        str(item.get("Name") or ""),
        str(item.get("OriginalTitle") or ""),
        str(item.get("Path") or ""),
    ]
    for txt in texts:
        codes = _extract_av_codes_from_text(txt)
        if codes:
            return str(next(iter(codes))).strip().upper()
    return ""


def _work_can_sync_progress(session, work: Any) -> bool:
    if _has_external_id(work):
        return True
    if _is_av_work(work):
        try:
            from ..models.schema import AvWorkMeta
            am = session.get(AvWorkMeta, work.work_id)
            return bool(am and str(am.canonical_code or "").strip() and not str(am.canonical_code).startswith("EPISODIC:"))
        except Exception:
            return False
    return False


class _AlignIndex:
    """VL 已有作品对齐索引：TMDB/IMDb 唯一映射 + AV 规范番号映射 + 该服已知资源条目 ID。
    多部同 TMDB/同番号（存量合并问题）不猜，标 ambiguous 跳过。"""

    def __init__(self, session, source_id):
        self.by_tmdb: Dict[Tuple[str, str], Optional[uuid.UUID]] = {}
        self.by_imdb: Dict[str, Optional[uuid.UUID]] = {}
        self.by_av_code: Dict[str, Optional[uuid.UUID]] = {}
        for wid, mt, tmdb, imdb in session.execute(
                select(Work.work_id, Work.media_type, Work.tmdb_id, Work.imdb_id)
                .where(Work.merged_into_work_id.is_(None))).all():
            if tmdb:
                k = (str(mt), str(tmdb).strip())
                self.by_tmdb[k] = wid if k not in self.by_tmdb else None
            if imdb:
                k2 = str(imdb).strip().lower()
                self.by_imdb[k2] = wid if k2 not in self.by_imdb else None
        try:
            from ..models.schema import AvWorkMeta
            for wid, code in session.execute(
                    select(AvWorkMeta.work_id, AvWorkMeta.canonical_code)
                    .join(Work, Work.work_id == AvWorkMeta.work_id)
                    .where(Work.classification_state == "av",
                           Work.merged_into_work_id.is_(None))).all():
                ck = str(code or "").strip().upper()
                if ck and not ck.startswith("EPISODIC:"):
                    self.by_av_code[ck] = wid if ck not in self.by_av_code else None
        except Exception:
            pass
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

    def work_id_for_av(self, item: Dict[str, Any]) -> Optional[uuid.UUID]:
        code = _extract_av_code_from_item(item)
        if not code:
            return None
        wid = self.by_av_code.get(code)
        if wid:
            return wid
        # 兼容无短横线比较键
        norm = code.replace("-", "").replace("_", "").upper()
        for k, v in self.by_av_code.items():
            if v and k.replace("-", "").replace("_", "").upper() == norm:
                return v
        return None


def _find_episode(session, work_id, season: Any, number: Any) -> Optional[Episode]:
    try:
        snum, enum = int(season), int(number)
    except Exception:
        return None
    # scalars().first()：存量重复集不抛 MultipleResultsFound（v2.5.46 审计 P0-3）
    return session.scalars(select(Episode).where(
        Episode.work_id == work_id,
        Episode.season_number == snum,
        Episode.episode_number == enum)).first()


def _hydrate_missing_last_played(client: _ProgressClient, items: List[Dict[str, Any]],
                                 *, cap: int = 200) -> int:
    """V3.5.60 补拉 Emby 列表接口省略的 UserData.LastPlayedDate（C22 事务外执行）。

    部分 Emby 版本对 /Users/{uid}/Items?Filters=IsResumable 列表响应会省掉
    LastPlayedDate（实测 57/57 全空），但单条详情 /Users/{uid}/Items/{id}
    完整返回真实观看时间。仅在列表存在缺日期条目时补拉，最多处理 cap 条。
    """
    missing = [
        it for it in items
        if isinstance(it, dict)
        and str(it.get("Id") or "").strip()
        and not (it.get("UserData") or {}).get("LastPlayedDate")
    ][:cap]
    if not missing:
        return 0
    hydrated = 0
    for it in missing:
        iid = str(it.get("Id") or "").strip()
        try:
            detail = client.get_json(f"/Users/{client.user_id}/Items/{iid}")
        except Exception:
            continue
        if not isinstance(detail, dict):
            continue
        d_ud = detail.get("UserData")
        if isinstance(d_ud, dict) and d_ud.get("LastPlayedDate"):
            ud = dict(it.get("UserData") or {})
            ud["LastPlayedDate"] = d_ud["LastPlayedDate"]
            it["UserData"] = ud
            hydrated += 1
    return hydrated


# ---------------------------------------------------------------- 拉取
def _pull_source(session, src: Source, client: _ProgressClient,
                 ledger: Dict[str, Any], only_work_id=None,
                 apply_lock=None, on_progress=None) -> Dict[str, Any]:
    counts = {"fetched": 0, "updated": 0, "stale": 0, "same": 0,
              "unmatched": 0, "skipped": 0, "echo": 0, "errors": 0}
    index = _AlignIndex(session, src.source_id)
    session.rollback()  # v2.5.82 结束事务再走网络，防 idle 超时杀连接
    items: List[Dict[str, Any]] = []
    if only_work_id is not None:
        work = session.get(Work, only_work_id)
        if work is None:
            return counts
        items = _fetch_work_items(client, session, src, work, counts)
    else:
        if on_progress:
            on_progress("正在拉取播放进度…")
        start = 0
        _is_av_src = _is_av_source(src)
        _pull_types = "Movie,Video" if _is_av_src else "Movie,Episode"
        _pull_fields = "ProviderIds,SeriesId,Path,OriginalTitle" if _is_av_src else "ProviderIds,SeriesId"
        while len(items) < _PULL_CAP:
            _pp = {"Recursive": "true", "Filters": "IsResumable",
                        "IncludeItemTypes": _pull_types,
                        "EnableUserData": "true",
                        "Fields": _pull_fields,
                        "SortBy": "DatePlayed", "SortOrder": "Descending",
                        "StartIndex": start, "Limit": _PULL_PAGE}
            try:
                data = client.get_json(f"/Users/{client.user_id}/Items", params=_pp)
            except Exception:
                # v2.5.81 守候实测：Filters=IsResumable 与 /Items/Resume 均回
                # HTTP 400（该服不支持），SortBy 不是根因。兜底按 DatePlayed
                # 倒序拉近期 500 条，客户端筛 PlaybackPositionTicks>0。
                _pp.pop("Filters", None)
                data = client.get_json(f"/Users/{client.user_id}/Items", params=_pp)
                if isinstance(data, dict):
                    data = dict(data)
                    data["Items"] = [b for b in (data.get("Items") or [])
                                     if int((b.get("UserData") or {}).get(
                                         "PlaybackPositionTicks") or 0) > 0]
                    data["TotalRecordCount"] = len(data["Items"])
            batch = list(data.get("Items") or []) if isinstance(data, dict) else []
            total = int(data.get("TotalRecordCount") or 0) if isinstance(data, dict) else 0
            # V3.5.58 兼容回退：部分代理/魔改 Emby（含外部 Porn 服）对
            # Filters=IsResumable 返回 200 空列表而非 400，首轮为空时尝试 /Items/Resume
            if start == 0 and not batch:
                try:
                    rdata = client.get_json(
                        f"/Users/{client.user_id}/Items/Resume",
                        params={
                            "Recursive": "true",
                            "MediaTypes": "Video",
                            "EnableUserData": "true",
                            "Fields": _pull_fields,
                            "Limit": _PULL_PAGE,
                        },
                    )
                    rbatch = list(rdata.get("Items") or []) if isinstance(rdata, dict) else []
                    if rbatch:
                        batch = [
                            b for b in rbatch
                            if int((b.get("UserData") or {}).get("PlaybackPositionTicks") or 0) > 0
                        ]
                        total = len(batch)
                        items.extend(batch)
                        break
                except Exception:
                    pass
            items.extend(batch)
            start += len(batch)
            if on_progress and items:
                on_progress(f"正在拉取播放进度（已扫描 {len(items)} 条）")
            if not batch or start >= total:
                break
    counts["fetched"] = len(items)
    if only_work_id is None and items:
        if any(not (it.get("UserData") or {}).get("LastPlayedDate") for it in items if isinstance(it, dict)):
            if on_progress:
                on_progress("正在补拉缺失的真实观看时间…")
            _hydrate_missing_last_played(client, items)
    if on_progress and only_work_id is None:
        on_progress(f"正在比对写入播放进度（共 {len(items)} 条）")
    # v2.5.82 网络拉取期间不占 DB 事务（60s idle-in-transaction 会杀连接）
    # 详情并行提取：网络拉取已并行完成，落库串行（apply_lock）防同作品竞态
    if apply_lock is not None:
        with apply_lock:
            return _apply_pulled_items(session, src, client, index, ledger, items, counts)
    return _apply_pulled_items(session, src, client, index, ledger, items, counts)


def _apply_pulled_items(session, src, client, index, ledger, items, counts):
    updated_works = set()
    for it in items:
        try:
            outcome, wid = _apply_remote_item(session, src, client, index, ledger, it)
            session.commit()  # v2.5.82 逐条提交：单集拉剧网络慢不拖长事务
        except Exception as exc:
            session.rollback()
            counts["errors"] += 1
            _err_detail(counts, f"pull {it.get('Name') or it.get('Id') or ''}", exc)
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
        if itype in ("Movie", "Video"):
            pids = it.get("ProviderIds") or {}
            wid = index.work_id_for("movie", _pid(pids, "Tmdb"), _pid(pids, "Imdb"))
            if not wid and _is_av_source(src):
                wid = index.work_id_for_av(it)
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
    if not _has_external_id(work) and not _is_av_work(work):
        return "skipped", None  # 无 TMDB/IMDb 且非 AV 直接过滤（v2.5.40 / v3.5.50）
    if itype == "Episode" and episode is None:
        episode = _find_episode(session, work.work_id,
                                it.get("ParentIndexNumber"), it.get("IndexNumber"))
        if episode is None:
            return "unmatched", None
    obj = episode if episode is not None else work
    # 防回声：我们推给该服的进度被原样拉回（同 ticks、VL 时间未变）不刷新时间；
    # 若本地仅为 sync/derived 等低可信伪时间且上游拿到了真实时间，放行升级不跳过。
    key = _entry_key(work, episode)
    _cur_src_low = str(getattr(obj, "last_played_source", "") or "unknown").strip().lower()
    _can_upgrade_provenance = last is not None and _TIME_TRUST.get("emby", 2) > _TIME_TRUST.get(_cur_src_low, 0)
    if (not _can_upgrade_provenance
            and _ledger_hit(ledger, src.source_id, key,
                            int(obj.playback_position_ticks or 0),
                            _aware(obj.last_played_at))
            and ticks == int(obj.playback_position_ticks or 0)):
        return "echo", work.work_id
    outcome = apply_progress_candidate(obj, ticks, last,
                                       remote_played=bool(ud.get("Played")))
    if outcome == "updated":
        if episode is not None:
            _touch_parent_work(session, work, last, clear_played=True)
        _after_progress_updated(session, work, obj, episode is not None)
        # v2.5.75 治本：拉播放进度（在看中）也要记来源服。此前只在
        # 收藏/已看历史阶段记 personal_sync_sources，只有断点证据的
        # 作品（如菊豆/UHD 在看中）历史卡来源为空。
        _record_personal_source(work, src, played=True)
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


def _search_remote_work(client: _ProgressClient, work: Work, session=None) -> Optional[Dict[str, Any]]:
    """在目标服按 TMDB/IMDb（或 AV 规范番号）精确找 Movie/Video/Series 条目。"""
    if _is_av_work(work):
        code = ""
        try:
            from ..models.schema import AvWorkMeta
            if session is not None:
                am = session.get(AvWorkMeta, work.work_id)
                code = str(getattr(am, "canonical_code", "") or "").strip().upper()
        except Exception:
            code = ""
        if not code or code.startswith("EPISODIC:"):
            return None
        norm_expect = code.replace("-", "").replace("_", "").upper()
        try:
            data = client.get_json(
                f"/Users/{client.user_id}/Items",
                params={"Recursive": "true", "IncludeItemTypes": "Movie,Video",
                        "SearchTerm": code, "EnableUserData": "true",
                        "Fields": "Path,OriginalTitle,ProviderIds", "Limit": 15})
        except Exception:
            return None
        for c in (data.get("Items") or []) if isinstance(data, dict) else []:
            got_code = _extract_av_code_from_item(c)
            if got_code and got_code.replace("-", "").replace("_", "").upper() == norm_expect:
                return c
        return None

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
        remote = _search_remote_work(client, work, session=session)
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
# v2.5.81 轻字段：原含 People/Studios/Overview 等重字段，UHD 忽略 Filters
# 返回全库 3 万条时逐页极慢（>6 分钟未完）；收藏/历史对齐只需 ID/年份/
# 体裁/分级/标签，简介演职员由 TMDB 补全与基本盘同步补。
_PERSONAL_FIELDS = ("ProviderIds,Genres,ProductionLocations,CommunityRating,"
                    "OfficialRating,ProductionYear,OriginalTitle,SeriesId,Tags")
_AV_PERSONAL_FIELDS = (
    "ProviderIds,Path,OriginalTitle,PremiereDate,ProductionYear,Studios,"
    "RunTimeTicks,Tags,Overview,People,MediaSources,ImageTags,CommunityRating"
)
_PERSONAL_PAGE = 1000
_PERSONAL_CAP = 50000
# v2.5.44 防污染守卫：单服单轮收藏+历史 distinct 作品超此数直接中止该服
# 个人同步（不新建任何作品）并在 counts 告警。正常服历史量级数百部；
# UHD 曾因忽略 Filters 返回全库 29975 条误建 2.7 万部意向作品。
_PERSONAL_WORK_GUARD = 3000


def _fetch_filtered_items(client: _ProgressClient, filter_name: str,
                          item_types: str, *, fields: Optional[str] = None) -> Tuple[List[Dict[str, Any]], int, bool]:
    """分页拉全某类条目（收藏/已看），不设 500 部小上限；安全上限防失控。
    逐条校验 UserData（v2.5.39）：个别服忽略 Filters 返回全库
    （UHD IsPlayed 返回 29975 条），不校验会把全库误记已看来源。"""
    _ud_key = {"IsFavorite": "IsFavorite", "IsPlayed": "Played"}.get(filter_name)
    _use_fields = fields or _PERSONAL_FIELDS
    items: List[Dict[str, Any]] = []
    start = 0
    total = 0
    fetched_raw = 0
    _page_limit = [_PERSONAL_PAGE]
    while fetched_raw < _PERSONAL_CAP:
        _params = {"Recursive": "true", "Filters": filter_name,
                    "IncludeItemTypes": item_types,
                    "EnableUserData": "true", "Fields": _use_fields,
                    "SortBy": "DatePlayed", "SortOrder": "Descending",
                    "StartIndex": start, "Limit": _page_limit[0]}
        # v2.5.81 部分 Emby 分支忽略 Filters（UHD 返回全库），
        # 同时带布尔参数 IsFavorite/IsPlayed 提高命中；逐条 UserData 校验仍保留。
        if filter_name in ("IsFavorite", "IsPlayed"):
            _params[filter_name] = "true"
        # v2.5.82 守候实测 Limit=1000 回 400 invalid_request（500 正常），
        # v2.5.81 为 UHD 提速把分页升到 1000 后守候 personal 整阶段失败。
        # 自适应降页：1000→500→200，并去掉排序重试，降后的页大小后续沿用。
        while True:
            try:
                data = client.get_json(f"/Users/{client.user_id}/Items",
                                       params=_params)
                break
            except Exception:
                if int(_params.get("Limit") or 0) > 200:
                    _params["Limit"] = max(200, int(_params["Limit"]) // 2)
                    continue
                if "SortBy" in _params:
                    _params.pop("SortBy", None); _params.pop("SortOrder", None)
                    continue
                raise
        _page_limit[0] = int(_params.get("Limit") or _PERSONAL_PAGE)
        batch = list(data.get("Items") or []) if isinstance(data, dict) else []
        total = int(data.get("TotalRecordCount") or 0) if isinstance(data, dict) else 0
        # V3.5.58 外部/魔改 Emby（如 Porn 直连服）首轮回空兼容回退链：
        # 部分代理网关对 SortBy=DatePlayed + 双筛选参数 + 重字段静默回 200 空列表
        if start == 0 and not batch and filter_name in ("IsFavorite", "IsPlayed"):
            _fallback_attempts = [
                {
                    "Recursive": "true",
                    "Filters": filter_name,
                    "IncludeItemTypes": item_types,
                    "EnableUserData": "true",
                    "Fields": "ProviderIds,Path,OriginalTitle,ProductionYear,Overview,ImageTags,CommunityRating",
                    "StartIndex": 0,
                    "Limit": min(200, _page_limit[0]),
                },
                {
                    "Recursive": "true",
                    filter_name: "true",
                    "IncludeItemTypes": item_types,
                    "EnableUserData": "true",
                    "Fields": "ProviderIds,Path,OriginalTitle,ProductionYear,ImageTags",
                    "StartIndex": 0,
                    "Limit": min(200, _page_limit[0]),
                },
                {
                    "Recursive": "true",
                    "Filters": filter_name,
                    "EnableUserData": "true",
                    "StartIndex": 0,
                    "Limit": min(200, _page_limit[0]),
                },
            ]
            for _fb in _fallback_attempts:
                try:
                    _fdata = client.get_json(f"/Users/{client.user_id}/Items", params=_fb)
                    _fbatch = list(_fdata.get("Items") or []) if isinstance(_fdata, dict) else []
                    if _fbatch:
                        batch = _fbatch
                        total = int(_fdata.get("TotalRecordCount") or len(_fbatch))
                        _page_limit[0] = int(_fb.get("Limit") or 200)
                        break
                except Exception:
                    continue
        raw_len = len(batch)
        fetched_raw += raw_len
        if _ud_key and batch:
            # 若上游条目明确携带 UserData，逐条校验防止忽略 Filters 的服灌全库；
            # 若整批均省略了 UserData 键且总条数在合理范围内（<= 1000），信任服务端筛选不误杀清空。
            has_any_ud = any(isinstance(b.get("UserData"), dict) and _ud_key in b["UserData"] for b in batch)
            if has_any_ud:
                batch = [b for b in batch if (b.get("UserData") or {}).get(_ud_key)]
            elif total > 1000:
                batch = []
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
        # v2.5.76：服名不是分类信号。Porn 服里也有普通资源，
        # 只按作品自身情色体裁/露点标签/成人分级自动判断午夜。
        library_name="",
        source_name=src.name,  # v2.5.77 服名仅弱信号 pending，不一刀切午夜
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
    rec["source_id"] = str(src.source_id)  # v2.5.83 来源按 ID 认，不只靠服名防同名串台
    per[src.name] = rec
    meta["personal_sync_sources"] = per
    work.meta_json = meta

def _fav_optout(work: Work) -> bool:
    """用户在 VL 手动取消过收藏（rating_fav_optout）：同步不得强行加回（P1-4）。"""
    meta = work.meta_json if isinstance(work.meta_json, dict) else {}
    return bool(meta.get("rating_fav_optout"))



def _is_blocked_fake_last(work, dt) -> bool:
    """v2.5.74：已扫修的同步冒充假观看时间防回流（源服被污染后拉回）。"""
    if dt is None or work is None:
        return False
    meta = getattr(work, "meta_json", None)
    if not isinstance(meta, dict):
        return False
    for raw in meta.get("blocked_fake_last_played") or []:
        try:
            from datetime import datetime as _dt
            b = _dt.fromisoformat(str(raw).replace("Z", "+00:00"))
            if abs((_aware(dt) - _aware(b)).total_seconds()) < 2:
                return True
        except Exception:
            continue
    return False

def _played_clear_allowed(remote_last, vl_last) -> bool:
    """Played 且 ticks=0 清断点门控（P0-2）：仅当远程 LastPlayedDate
    >= VL last_played_at 才清；远程无时间无法证明更新，不清（防旧已看
    清掉 VL 更新的重看断点）。VL 无时间视为最旧，远程有时间即可清。"""
    remote_last = _aware(remote_last)
    if remote_last is None:
        return False
    vl_last = _aware(vl_last)
    return vl_last is None or remote_last >= vl_last


def _ensure_remote_av_work(session, src: Source, item: Dict[str, Any],
                           dead_work_ids: set, intake_kind: str):
    """C12 边界 A（选项 2）：为外部 AV 服收藏/已看的库外番号自动建 AV intent 意向档。

    4 道硬守卫：
    1. 严拒 Emby 0 字节目录/合集空壳（is_emby_empty_shell）；
    2. 必须提取出有效规范番号（非空、非 EPISODIC:）；
    3. 严守墓碑与防复活指纹（is_av_tombstoned）；
    4. 建档绝不写 TMDB/IMDb、不挂假本地 ResourceVersion（asset_status='intent', is_playable=False）。
    """
    from ..domain.av.classifier import classify_av_work
    from ..domain.av.identity import (
        clean_and_rank_av_people,
        extract_av_identifiers,
        is_emby_empty_shell,
        parse_av_identity,
    )
    from ..infra.av_store import _register_av_identifiers
    from ..models.schema import AvWorkMeta, IntakeRecord
    from .tombstone_service import is_av_tombstoned

    itype = str(item.get("Type") or "")
    if itype not in ("Movie", "Video"):
        return None, "filtered_no_id"
    title = str(item.get("Name") or "").strip()
    orig_title = str(item.get("OriginalTitle") or "").strip()
    raw_path = str(item.get("Path") or "").strip()
    if not title:
        return None, "filtered_no_id"

    code = _extract_av_code_from_item(item)
    if code and code.startswith("EPISODIC:"):
        code = ""

    # 守卫 1：空壳拦截
    ms_list = [m for m in (item.get("MediaSources") or []) if isinstance(m, dict)]
    valid_ms_cnt = sum(1 for m in ms_list if int(m.get("Size") or 0) > 0)
    dur_sec = int(int(item.get("RunTimeTicks") or 0) // 10_000_000)
    raw_people = [p for p in (item.get("People") or []) if isinstance(p, dict)]
    studios = item.get("Studios") or []
    studio_nm = str(studios[0].get("Name") or "").strip() if (studios and isinstance(studios[0], dict)) else ""
    if is_emby_empty_shell(
        raw_path or title,
        media_sources_count=valid_ms_cnt,
        duration_seconds=dur_sec,
        is_folder=bool(item.get("IsFolder")),
        item_type=itype,
        has_code=bool(code),
        has_actresses=bool(raw_people),
        has_studio=bool(studio_nm),
        has_overview=bool(str(item.get("Overview") or "").strip()),
    ):
        return None, "filtered_no_id"

    actresses_raw = tuple(
        str(p.get("Name") or "").strip()
        for p in raw_people
        if str(p.get("Type") or "Actor").strip().lower() in ("actor", "actress", "")
        and str(p.get("Name") or "").strip()
    )
    structured_people, ranked_actresses = clean_and_rank_av_people(
        raw_people, actresses=actresses_raw, title=title,
    )
    ident = parse_av_identity(
        raw_path or title,
        title=title,
        original_title=orig_title,
        studio=studio_nm,
        tags=tuple(str(t) for t in (item.get("Tags") or []) if t),
        actresses=tuple(ranked_actresses),
        duration_seconds=dur_sec,
    )
    # V3.5.58：兼容无标准番号 AV（国产传媒/网红/探花/主播/欧美/短剧），
    # 走四轨身份指纹（norm_title_hash）作为稳定 canonical_code 而不再一刀切静默丢弃
    if not code:
        fb_code = str(getattr(ident, "canonical_code", "") or "").strip()
        if fb_code and not fb_code.startswith("EPISODIC:"):
            code = fb_code
        else:
            nh = str(getattr(ident, "norm_title_hash", "") or "").strip()
            has_real_media = bool(valid_ms_cnt > 0 or dur_sec >= 60 or raw_people or studio_nm)
            if nh and has_real_media:
                code = f"FP:{nh[:16]}"
            else:
                return None, "filtered_no_id"

    # 守卫 3：墓碑与防复活指纹检查
    if is_av_tombstoned(session, canonical_code=code, title=title, dead_work_ids=dead_work_ids):
        return None, False

    # 幂等复查是否已存在同规范番号/指纹 AV 作品
    exist_m = session.scalar(select(AvWorkMeta).where(AvWorkMeta.canonical_code == code))
    if exist_m is not None:
        exist_w = session.get(Work, exist_m.work_id)
        if exist_w is not None and exist_w.merged_into_work_id is None:
            if is_av_tombstoned(session, work_id=exist_w.work_id, dead_work_ids=dead_work_ids):
                return None, False
            # 补充外服可播来源标记（命中 C25「VL 未入库 + 外服可播」）
            _emj = dict(exist_w.meta_json or {})
            _psrcs = list(_emj.get("provider_sources") or [])
            if src.name and src.name not in _psrcs:
                _psrcs.append(src.name)
            _emj["provider_availability"] = "available"
            _emj["provider_line_count"] = max(int(_emj.get("provider_line_count") or 0), len(_psrcs), 1)
            _emj["provider_sources"] = _psrcs[:8]
            exist_w.meta_json = _emj
            return exist_w, False

    # 守卫 4：构建纯 AV 意向作品（零 TMDB/IMDb、记录外服可播来源供 C25 识别）
    now = utcnow()
    rdate = str(item.get("PremiereDate") or "")[:10]
    yr = None
    try:
        if item.get("ProductionYear"):
            yr = int(item["ProductionYear"])
        elif len(rdate) >= 4 and rdate[:4].isdigit():
            yr = int(rdate[:4])
    except Exception:
        yr = None
    try:
        rating = float(item["CommunityRating"]) if item.get("CommunityRating") is not None else None
    except Exception:
        rating = None

    cls_res = classify_av_work(ident, [])
    mj: Dict[str, Any] = {
        "av_primary_source_id": str(src.source_id),
        "av_primary_item_id": str(item.get("Id") or ""),
        "provider_availability": "available",
        "provider_line_count": 1,
        "provider_sources": [src.name] if src.name else [],
    }
    if structured_people:
        mj["av_people"] = structured_people
    if isinstance(item.get("ImageTags"), dict) and item.get("ImageTags"):
        mj["av_image_tags"] = dict(item["ImageTags"])

    w = Work(
        media_type="movie",
        canonical_title=(title if (code and code in title.upper()) else (f"{code} {title}" if (code and not code.startswith("FP:")) else title))[:512],
        original_title=orig_title[:512],
        year=yr,
        overview=str(item.get("Overview") or ""),
        rating=rating,
        tmdb_id="",
        imdb_id="",
        douban_id="",
        primary_category="AV",
        classification_state="av",
        review_status="confirmed",
        asset_status="intent",
        emby_primary_item_id=str(item.get("Id") or ""),
        meta_json=mj,
        intake_tags=[f"{src.name} 收藏/历史"],
        first_seen_at=now,
        last_seen_at=now,
    )
    session.add(w)
    session.flush()

    meta = AvWorkMeta(
        work_id=w.work_id,
        identity_track=ident.identity_track or "strict_code",
        canonical_code=code,
        actresses=list(ranked_actresses),
        studio=studio_nm[:128],
        release_date=rdate,
        is_episodic=False,
        duration_seconds=dur_sec,
        primary_av_category=cls_res.primary_category or "有码",
        version_categories=list(cls_res.version_categories or [cls_res.primary_category or "有码"]),
        av_tags=list(cls_res.av_tags or []),
        has_zh_sub=bool(cls_res.has_zh_sub or "中字" in title or "-C" in title.upper()),
        is_playable=False,
        updated_at=now,
    )
    session.add(meta)
    ikeys = extract_av_identifiers(ident)
    if not any(k[1] == code for k in ikeys):
        ikeys.append(("norm_code", code, 0.95, "emby_personal_sync"))
    _register_av_identifiers(session, w.work_id, ikeys, now)

    session.add(IntakeRecord(
        work_id=w.work_id,
        intake_kind=intake_kind,
        intake_key=f"avpersonal:{src.source_id.hex}:{code}",
        label=f"{src.name} AV 收藏/历史",
        detail={"source_id": str(src.source_id), "code": code, "emby_item_id": str(item.get("Id") or "")},
        first_seen_at=now,
        last_seen_at=now,
    ))
    session.flush()
    return w, True


def _apply_favorite(session, src: Source, work: Work) -> bool:
    """C7 契约（方式 1）：
    - AV 独立域媒体源（🔞Porn / Porn服（直连））与 AV 作品同步红心 = 真收藏 loved；
    - 7 台外部影视 Emby 服同步红心 = 想看 want（不污染 VL 精选收藏）；
    - 只增不减，取消不传播；VL 手动取消过（optout）不强行加回。
    """
    if _fav_optout(work) and not work.is_favorite:
        return False
    is_av = _is_av_work(work) or _is_av_source(src)
    from .watch_queue import apply_work_favorite
    note = f"{src.name} AV 收藏同步（真收藏）" if is_av else f"{src.name} 收藏同步（单向进虚拟库）"
    apply_work_favorite(session, work, True, note=note, auto=True, loved=is_av)
    return True


def _apply_played_work(session, work: Work, ud: Dict[str, Any]) -> bool:
    """外服已看单向进 VL（只增不减，未看不传播、不回退；遵守人工锁与 P0-1 不误清 is_played）。"""
    if not ud.get("Played"):
        return False
    if _is_manual_locked(work):
        return False
    changed = not work.is_played
    work.is_played = True
    last = parse_dt(ud.get("LastPlayedDate"))
    if _is_blocked_fake_last(work, last):
        last = None
    vl_last_before = _aware(work.last_played_at)
    if last:
        _touch_parent_work(session, work, last, clear_played=False)
    ticks = int(ud.get("PlaybackPositionTicks") or 0)
    if ticks <= 0:
        # P0-2：远程已看时间不新于 VL 断点时间时不清断点、不覆盖观看状态
        if _played_clear_allowed(last, vl_last_before):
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
    if _is_manual_locked(episode):
        return False
    changed = not episode.is_played
    episode.is_played = True
    last = parse_dt(ud.get("LastPlayedDate"))
    if _is_blocked_fake_last(work, last):
        last = None
    vl_last_before = _aware(episode.last_played_at)
    if last:
        if record_last_played(episode, last, "emby"):
            changed = True
        _touch_parent_work(session, work, last, clear_played=False)
    ticks = int(ud.get("PlaybackPositionTicks") or 0)
    if ticks <= 0:
        if _played_clear_allowed(last, vl_last_before):  # P0-2 同作品口径
            if int(episode.playback_position_ticks or 0) != 0:
                changed = True
            episode.playback_position_ticks = 0
    elif apply_progress_candidate(episode, ticks, last) == "updated":
        changed = True
    return changed


def _pull_personal_source(session, src: Source, client: _ProgressClient,
                          only_work_id=None, on_progress=None) -> Dict[str, Any]:
    """收藏+历史全部单向拉进 VL（v2.5.34 哥哥定稿）：新建入库、真收藏、
    已看/逐集已看/最近观看；绝不向任何服推出收藏/历史，取消/未看不传播。"""
    counts: Dict[str, Any] = {
        "favorites_fetched": 0, "history_works_fetched": 0,
        "history_episodes_fetched": 0, "created_works": 0,
        "created_episodes": 0, "favorites_applied": 0,
        "played_works_applied": 0, "played_episodes_applied": 0,
        "tombstone_skipped": 0, "unmatched": 0, "errors": 0, "truncated": 0,
        "filtered_no_id": 0, "guard_aborted": 0, "favorites_optout_skipped": 0,
    }
    dead = _dead_work_ids(session)
    # v2.5.82 UHD 根因：收藏/历史分页拉取可达数分钟，事务 idle 超 60s
    # 被 PG 杀连接，拉完第一条落库必报 OperationalError（errors=1）。
    # 网络拉取前先结束事务，落库阶段再开新事务。
    session.rollback()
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
        _is_av_src_fetch = _is_av_source(src)
        _pers_types = "Movie,Series,Video" if _is_av_src_fetch else "Movie,Series"
        _pers_fields = _AV_PERSONAL_FIELDS if _is_av_src_fetch else _PERSONAL_FIELDS
        if on_progress:
            on_progress("正在拉取收藏列表…")
        fav_items, _t, trunc = _fetch_filtered_items(client, "IsFavorite", _pers_types, fields=_pers_fields)
        counts["favorites_fetched"] = len(fav_items)
        counts["truncated"] += 1 if trunc else 0
        for it in fav_items:
            _flag(it, fav=True,
                  played=bool((it.get("UserData") or {}).get("Played")))
        if on_progress:
            on_progress(f"已拉取收藏 {len(fav_items)} 条，正在拉取观看历史…")
        hist_items, _t, trunc = _fetch_filtered_items(client, "IsPlayed", _pers_types, fields=_pers_fields)
        counts["history_works_fetched"] = len(hist_items)
        counts["truncated"] += 1 if trunc else 0
        for it in hist_items:
            _flag(it, fav=bool((it.get("UserData") or {}).get("IsFavorite")),
                  played=True)
        # v2.5.81 逐集历史按已看剧逐部拉：原全局 Episode+IsPlayed 扫描，
        # UHD 等忽略 Filters 的服会返回全库所有集（数万条）极慢且报错，
        # 导致该服永远写不上 last_success_at。已看剧通常数十部，逐部拉快得多。
        episode_items = []
        _played_series = [it for it in hist_items if str(it.get("Type") or "") == "Series"]
        if on_progress:
            on_progress(f"收藏 {len(fav_items)} / 历史 {len(hist_items)}，拉取逐集记录（{len(_played_series)} 部剧）…")
        if not _played_series:
            # v2.5.82 守候类服：Series 本身 Played=false、只有单集已看，
            # 已看剧列表为空时逐部拉无从下手，退回全局 Episode 已看分页
            # （逐条 UserData 校验在 _fetch_filtered_items 内，防忽略筛选服
            # 灌库；守卫 distinct 上限仍兜底）。
            episode_items, _t, trunc = _fetch_filtered_items(
                client, "IsPlayed", "Episode")
            counts["truncated"] += 1 if trunc else 0
        elif len(_played_series) <= 300:
            for _s_idx, _sit in enumerate(_played_series, start=1):
                _sid = str(_sit.get("Id") or "")
                if not _sid:
                    continue
                for _ep in _remote_episodes(client, _sid):
                    if (_ep.get("UserData") or {}).get("Played"):
                        _ep = dict(_ep); _ep.setdefault("SeriesId", _sid)
                        episode_items.append(_ep)
                if on_progress and (_s_idx % 10 == 0 or _s_idx == len(_played_series)):
                    on_progress(f"拉取逐集进度 {_s_idx}/{len(_played_series)} 部剧（已获 {len(episode_items)} 集）")
        else:
            episode_items, _t, trunc = _fetch_filtered_items(client, "IsPlayed", "Episode")
            counts["truncated"] += 1 if trunc else 0
        counts["history_episodes_fetched"] = len(episode_items)
        if on_progress:
            on_progress(f"正在写入收藏/历史（共 {len(work_flags)} 部 · {len(episode_items)} 集）…")

    # v2.5.44 防污染守卫（v2.5.46 P0-1 补口径）：distinct 作品须含逐集
    # 历史的 SeriesId——逐集阶段同样会按 Series 新建作品，只数收藏/历史
    # 作品列表会被逐集灌库绕过。超限整服中止，不新建不应用（UHD 教训）。
    distinct_work_ids = set(work_flags)
    for _ep_it in episode_items:
        _sid = str(_ep_it.get("SeriesId") or "").strip()
        if _sid:
            distinct_work_ids.add(_sid)
    if only_work_id is None and len(distinct_work_ids) > _PERSONAL_WORK_GUARD:
        counts["guard_aborted"] = 1
        counts["guard_distinct_works"] = len(distinct_work_ids)
        counts["guard_reason"] = (
            f"{src.name} 单轮收藏/历史（含逐集所属剧）{len(distinct_work_ids)} 部"
            f"超过守卫上限 {_PERSONAL_WORK_GUARD}，已中止该服个人同步，未新建作品；"
            "请核查该服筛选是否失效后再手动同步")
        return counts

    is_av_src = _is_av_source(src)
    av_index = _AlignIndex(session, src.source_id) if is_av_src else None
    touched = set()
    processed = 0
    for rec in work_flags.values():
        item = rec["item"]
        try:
            work = None
            created = False
            route_to_film = False
            if is_av_src:
                route_to_film, matched_film = _item_should_route_to_film(session, src, item, dead)
                if route_to_film:
                    if matched_film is not None:
                        work = matched_film
                        # 把混合源外服可播来源挂到午夜/影视正身上
                        _fmj = dict(work.meta_json or {}) if isinstance(work.meta_json, dict) else {}
                        _fps = list(_fmj.get("provider_sources") or [])
                        if src.name and src.name not in _fps:
                            _fps.append(src.name)
                        _fmj["provider_availability"] = "available"
                        _fmj["provider_line_count"] = max(int(_fmj.get("provider_line_count") or 0), len(_fps), 1)
                        _fmj["provider_sources"] = _fps[:8]
                        work.meta_json = _fmj
                    else:
                        work, created = _ensure_remote_work(
                            session, src, item, dead,
                            "emby_favorite" if rec["fav"] else "emby_history")
            if work is None and is_av_src and not route_to_film and av_index is not None:
                rid = str(item.get("Id") or "")
                known = av_index.by_remote.get(rid)
                if known:
                    cand = session.get(Work, known[0])
                    if cand is not None and cand.merged_into_work_id is None and cand.work_id not in dead:
                        work = cand
                if work is None:
                    awid = av_index.work_id_for_av(item)
                    if awid and awid not in dead:
                        cand = session.get(Work, awid)
                        if cand is not None and cand.merged_into_work_id is None:
                            work = cand
            if work is None and not route_to_film:
                if is_av_src:
                    work, created = _ensure_remote_av_work(
                        session, src, item, dead,
                        "emby_favorite" if rec["fav"] else "emby_history")
                else:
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
                if _apply_favorite(session, src, work):
                    counts["favorites_applied"] += 1
                else:
                    counts["favorites_optout_skipped"] += 1
            if rec["played"]:
                _apply_played_work(session, work, ud)
                counts["played_works_applied"] += 1
            _record_personal_source(work, src, fav=rec["fav"],
                                    played=rec["played"])
            touched.add(work.work_id)
        except Exception as exc:
            session.rollback()
            dead = _dead_work_ids(session)
            counts["errors"] += 1
            _err_detail(counts, f"personal {item.get('Name') or ''}", exc)
        processed += 1
        if processed % 50 == 0:
            session.commit()
    session.commit()

    index = _AlignIndex(session, src.source_id)
    session.rollback()  # v2.5.82 逐集阶段含网络拉剧，先结束事务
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
                session.commit()  # v2.5.82 拉剧走网络前结束事务防 idle 杀连接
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
        except Exception as exc:
            session.rollback()
            dead = _dead_work_ids(session)
            index = _AlignIndex(session, src.source_id)
            session.rollback()
            counts["errors"] += 1
            _err_detail(counts, f"personal_ep {it.get('SeriesName') or ''} "
                                f"S{it.get('ParentIndexNumber')}E{it.get('IndexNumber')}", exc)
        processed += 1
        if processed % 50 == 0:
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
        if _work_can_sync_progress(session, w):  # 无 TMDB/IMDb 且非有码 AV 不分发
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
    remote_work = _search_remote_work(client, work, session=session)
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
              "missing": 0, "ledger_skip": 0, "errors": 0, "truncated": 0,
              "verify_failed": 0, "time_filled": 0, "played_aligned": 0}
    entries = _vl_progress_entries(session, only_work_id=only_work_id)
    counts["candidates"] = len(entries)
    # v2.6.6 存量无时间进度一次性补同步时刻（不依赖目标服定位成功，
    # 否则缺片条目永远补不上时间、Resume 口径一直缺日期）
    _filled = 0
    for _w, _ep in entries:
        _o = _ep if _ep is not None else _w
        if _aware(_o.last_played_at) is None:
            if record_last_played(_o, _sync_stamp(_o), "sync"):
                _filled += 1
    if _filled:
        session.commit()
        counts["time_filled"] += _filled
    # P1-2：先过滤台账已分发条目再截 100，否则台账命中占满名额，
    # 排在后面的真新进度永远推不出去。
    pending = []
    for _w, _ep in entries:
        _obj = _ep if _ep is not None else _w
        # v2.6.6 无时间进度不吃旧台账跳过：必须进分发补时间重推带日期
        if _aware(_obj.last_played_at) is not None and _ledger_hit(
                ledger, src.source_id, _entry_key(_w, _ep),
                int(_obj.playback_position_ticks or 0),
                _aware(_obj.last_played_at)):
            counts["ledger_skip"] += 1
        else:
            pending.append((_w, _ep))
    if len(pending) > _PUSH_CAP_PER_SOURCE:
        counts["truncated"] = len(pending) - _PUSH_CAP_PER_SOURCE
        pending = pending[:_PUSH_CAP_PER_SOURCE]
    entries = pending
    session.rollback()  # v2.5.82 定位/推送走网络，不占 DB 事务防 idle 杀连接
    per_ledger = ledger.setdefault(str(src.source_id), {})
    for work, episode in entries:
        obj = episode if episode is not None else work
        vl_ticks = int(obj.playback_position_ticks or 0)
        vl_last = _aware(obj.last_played_at)
        key = _entry_key(work, episode)
        try:
            remote = _locate_remote(client, session, src, work, episode)
        except Exception as exc:
            session.rollback()
            counts["errors"] += 1
            _err_detail(counts, f"push_locate {work.canonical_title}", exc)
            continue
        session.rollback()  # 定位查询的事务到此结束，POST 前不占连接
        if not remote or not remote.get("Id"):
            counts["missing"] += 1  # 缺片跳过，不记台账（片到了下轮再推）
            continue
        ud = remote.get("UserData") or {}
        target_ticks = int(ud.get("PlaybackPositionTicks") or 0)
        target_last = parse_dt(ud.get("LastPlayedDate"))
        # v2.6.6 存量无时间进度：分发前以同步时刻补 last_played_at 并落库，
        # 台账 vl_last 随之变化，旧台账（vl_last 空）自然失效重推各源。
        if vl_last is None:
            vl_last = utcnow()
            try:
                fresh = session.get(type(obj), obj.episode_id
                                    if episode is not None else obj.work_id)
                if fresh is not None and _aware(fresh.last_played_at) is None:
                    record_last_played(fresh, vl_last, "sync")
                    session.commit()
                    counts["time_filled"] += 1
                session.rollback()
            except Exception:
                session.rollback()
        vl_is_sync_time = str(getattr(obj, "last_played_source", "")
                              or "").strip().lower() == "sync"
        # M2 硬铁律：只要目标服已看（不论目标是否残留 ticks > 0），进度分发绝不盲写 Played=False
        # 把用户手动已看的剧集打回未看；非手动锁时反而将已看状态对齐回 VL。
        if ud.get("Played"):
            if not getattr(obj, "is_played", False) and not _is_manual_locked(obj):
                try:
                    fresh = session.get(type(obj), obj.episode_id
                                        if episode is not None else obj.work_id)
                    if fresh is not None and not fresh.is_played and not _is_manual_locked(fresh):
                        fresh.is_played = True
                        fresh.playback_position_ticks = 0
                        if target_last is not None:
                            record_last_played(fresh, target_last, "emby")
                        session.commit()
                        counts["played_aligned"] += 1
                    session.rollback()
                except Exception:
                    session.rollback()
            per_ledger[key] = {"ticks": vl_ticks, "vl_last": fmt_dt(vl_last),
                               "pushed_at": fmt_dt(utcnow())}
            counts["target_newer"] += 1
            continue
        if target_ticks == vl_ticks and target_last is not None:
            per_ledger[key] = {"ticks": vl_ticks, "vl_last": fmt_dt(vl_last),
                               "pushed_at": fmt_dt(utcnow())}
            counts["same"] += 1
            continue
        # 同 ticks 但目标无 LastPlayedDate：Resume 不收，必须重推带日期（v2.6.6）
        if target_last is not None and vl_last is not None \
                and not vl_is_sync_time and target_last >= vl_last \
                and target_ticks != vl_ticks:
            # 目标服更新（或已看完）：不覆盖、不回退；记台账防每日重复定位
            per_ledger[key] = {"ticks": vl_ticks, "vl_last": fmt_dt(vl_last),
                               "pushed_at": fmt_dt(utcnow())}
            counts["target_newer"] += 1
            continue
        if target_last is not None and vl_is_sync_time and target_ticks > 0 \
                and target_ticks != vl_ticks:
            counts["target_newer"] += 1  # VL 只有同步补时间，不覆盖目标真实进度
            continue
        payload: Dict[str, Any] = {
            # M2：严禁把已看目标打回 False；此处已保证目标未看，原样保留目标收藏/次数/评分
            "IsFavorite": bool(ud.get("IsFavorite")),
            "Played": bool(ud.get("Played")),
            "PlayCount": int(ud.get("PlayCount") or 0),
            "PlaybackPositionTicks": vl_ticks,
        }
        if ud.get("Rating") is not None:
            payload["Rating"] = ud.get("Rating")
        if ud.get("Likes") is not None:
            payload["Likes"] = bool(ud.get("Likes"))
        payload["LastPlayedDate"] = fmt_dt(vl_last or utcnow())
        try:
            r = client.request(
                "POST", f"/Users/{client.user_id}/Items/{remote['Id']}/UserData",
                json_body=payload, endpoint="progress")
        except Exception as exc:
            counts["errors"] += 1
            _err_detail(counts, f"push {work.canonical_title}", exc)
            continue
        if r.status_code in (200, 204):
            # v2.6.6 回读校验 ticks+LastPlayedDate 才记台账（治 UHD 假成功：
            # POST 200 但服务端丢弃、台账命中后永不重试）。不一致清台账
            # 条目计 verify_failed，下轮重试。
            verified = False
            try:
                back = client.get_json(
                    f"/Users/{client.user_id}/Items/{remote['Id']}",
                    params={"Fields": "ProviderIds"})
                bud = (back or {}).get("UserData") or {}
                verified = (int(bud.get("PlaybackPositionTicks") or 0) == vl_ticks
                            and parse_dt(bud.get("LastPlayedDate")) is not None)
            except Exception:
                verified = False
            if verified:
                per_ledger[key] = {"ticks": vl_ticks, "vl_last": fmt_dt(vl_last),
                                   "pushed_at": fmt_dt(utcnow())}
                counts["pushed"] += 1
            else:
                # 墓碑覆盖旧台账（_save_ledger 并集合并，pop 删不掉已落库条目）
                per_ledger[key] = {"ticks": 0, "vl_last": "verify_failed",
                                   "pushed_at": fmt_dt(utcnow())}
                counts["verify_failed"] += 1
                _err_detail(counts, f"push_verify {work.canonical_title}",
                            extra="回读 ticks/LastPlayedDate 不一致，清台账下轮重试")
        else:
            counts["errors"] += 1
            _err_detail(counts, f"push {work.canonical_title}",
                        extra=f"HTTP {r.status_code} {str(getattr(r, 'text', ''))[:160]}")
    return counts


# ---------------------------------------------------------------- 入口
def _acquire_or_queue_full(trigger: str, only_source_id=None) -> bool:
    """抢锁或排队（与持锁方收尾同临界区，防排队后无人补跑的竞态）。

    v2.5.50：only_source_id 非空=只同步该服（单服按钮/开启对账），
    排队按服去重；None=全部开启服（立即同步/月度），覆盖已排队
    的单服/详情轮次。"""
    only = str(only_source_id) if only_source_id else None
    with _PENDING_LOCK:
        if _SYNC_LOCK.acquire(blocking=False):
            return True
        if only is None:
            # v2.5.83：全量排队不再吞掉已排队的单服轮次（只点 UHD 却
            # 被随后全量覆盖、守候跟着跑的串台观感）；单服先跑、全量后跑，
            # 已有全量待跑则不重复排。
            if not any(s is None for _t, s in _PENDING_FULL):
                _PENDING_FULL.append((trigger, None))
            _PENDING_WORKS.clear()  # 全量补跑覆盖详情待跑
        elif not any(s is None or s == only for _t, s in _PENDING_FULL):
            _PENDING_FULL.append((trigger, only))
        return False


def _acquire_or_queue_work(work_id, trigger: str) -> bool:
    with _PENDING_LOCK:
        if _SYNC_LOCK.acquire(blocking=False):
            return True
        if not any(s is None for _t, s in _PENDING_FULL):
            _PENDING_WORKS[str(work_id)] = trigger
        return False


def _next_or_release():
    """取下一个待跑轮次（全量/单服优先，其次详情作品）；
    无待跑则在同临界区释放同步锁并返回 None。
    返回 (trigger, only_work_id, only_source_id)。"""
    with _PENDING_LOCK:
        if _PENDING_FULL:
            trig, only_src = _PENDING_FULL.pop(0)
            if only_src is None:
                _PENDING_WORKS.clear()
            return trig, None, only_src
        if _PENDING_WORKS:
            wid, trig = next(iter(_PENDING_WORKS.items()))
            del _PENDING_WORKS[wid]
            return trig, uuid.UUID(wid), None
        _SYNC_LOCK.release()
    return None


def _run_rounds(trigger: str, only_work_id, only_source_id=None) -> Dict[str, Any]:
    """持锁跑轮次并排空待跑队列，收尾释放锁；返回首轮结果。
    调用方须已持 _SYNC_LOCK，且不要再自行释放。"""
    first = None
    cur_trigger, cur_work, cur_src = trigger, only_work_id, only_source_id
    while True:
        try:
            res = _sync_progress(trigger=cur_trigger, only_work_id=cur_work,
                                 only_source_id=cur_src)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("同步轮次失败 trigger=%s", cur_trigger)
            res = {"ok": False, "trigger": cur_trigger, "error": "sync round failed"}
        if first is None:
            first = res
        nxt = _next_or_release()
        if nxt is None:
            return first
        cur_trigger, cur_work, cur_src = nxt


@without_base_filter
def sync_progress_all(trigger: str = "monthly") -> Dict[str, Any]:
    """月度全局/开启对账：先从全部开开关服单向拉收藏/历史/进度，再分发进度。
    已有轮次在跑时排队合并补跑，不再跳过丢弃（v2.5.37）。"""
    if not _acquire_or_queue_full(trigger):
        return {"ok": True, "queued": True, "trigger": trigger,
                "reason": "progress sync already running, queued for rerun"}
    return _run_rounds(trigger, None)


@without_base_filter
def sync_progress_source(source_id, trigger: str = "manual-source") -> Dict[str, Any]:
    """只同步一台服（v2.5.50 单服按钮/开启对账）：不牵连其他服；
    已有轮次在跑时按服排队补跑。"""
    only = str(source_id)
    if not _acquire_or_queue_full(trigger, only_source_id=only):
        return {"ok": True, "queued": True, "trigger": trigger,
                "source_id": only,
                "reason": "progress sync already running, queued for rerun"}
    return _run_rounds(trigger, None, only_source_id=only)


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


def _sync_progress(trigger: str, only_work_id, only_source_id=None) -> Dict[str, Any]:
    started = utcnow()
    _only_src = str(only_source_id) if only_source_id else None
    _set_sync_state(running=True, **_pending_snapshot(), trigger=trigger,
                    scope="detail" if only_work_id is not None else ("single" if _only_src else "all"),
                    ok=None, partial=False, note=None,
                    scope_source_id=_only_src,
                    started_at=fmt_dt(started), finished_at=None, error=None,
                    stage="starting", current_source_id=None,
                    current_source_name=None, done_steps=0, total_steps=None,
                    sources={})
    result: Dict[str, Any] = {"ok": True, "trigger": trigger,
                              "started_at": fmt_dt(started), "sources": {}}
    with Session() as s:
        sources = enabled_progress_sources(s)
        if _only_src:
            sources = [src for src in sources
                       if str(src.source_id) == _only_src]
        ledger = _load_ledger(s)
        source_rows = [(src.source_id, src.name) for src in sources]
    if not source_rows:
        result["note"] = "无开启同步的服务器"
        _set_sync_state(running=False, stage="done", finished_at=fmt_dt(utcnow()),
                        error=None, note=result["note"])
        return result
    # v2.5.64 哥哥定：全量/单服同步只做 2 阶段（拉收藏/历史→拉进度），
    # 不再分发；分发只在点进详情页时针对这部作品做（only_work_id 轮次 3 阶段）。
    _steps = 3 if only_work_id is not None else 2
    _total_steps = len(source_rows) * _steps
    _done_steps = [0]
    _src_state = {str(sid): {"source_id": str(sid), "name": name,
                             "order": _ord,
                             "state": "pending", "stage": None,
                             "stage_label": "",
                             "progress_text": "",
                             "summary": "",
                             "done_steps": 0, "total_steps": _steps,
                             "started_at": None, "finished_at": None,
                             "duration_seconds": None,
                             "error": None}
                  for _ord, (sid, name) in enumerate(source_rows, start=1)}
    _set_sync_state(total_steps=_total_steps, done_steps=0, total_sources=len(source_rows),
                    current_source_order=0, sources=_src_state)

    _state_lock = threading.Lock()
    def _update_src_progress(sid, text: str):
        with _state_lock:
            if str(sid) in _src_state:
                _src_state[str(sid)]["progress_text"] = str(text or "")
            _set_sync_state(current_progress_text=str(text or ""), sources=_src_state)

    def _phase(sid, name, stage, fn):
        with _state_lock:
            _st_rec = _src_state[str(sid)]
            _st_rec.update(state="running", stage=stage,
                           stage_label=_STAGE_LABELS.get(stage, stage),
                           progress_text=_STAGE_LABELS.get(stage, stage),
                           started_at=_st_rec.get("started_at") or fmt_dt(utcnow()))
            _set_sync_state(stage=stage, current_source_id=str(sid),
                            current_source_name=name,
                            current_source_order=_st_rec.get("order") or 0,
                            current_progress_text=_st_rec.get("progress_text") or "",
                            done_steps=_done_steps[0],
                            sources=_src_state)
        try:
            return fn()
        finally:
            with _state_lock:
                _done_steps[0] += 1
                _src_state[str(sid)]["done_steps"] = min(
                    _steps, int(_src_state[str(sid)].get("done_steps") or 0) + 1)
                if _src_state[str(sid)]["done_steps"] < _steps:
                    _src_state[str(sid)]["state"] = "running"
                _set_sync_state(done_steps=_done_steps[0], sources=_src_state)
    def _finish_source(sid, name):
        """该服全部阶段跑完即刻收尾（v2.5.73）：finished_at 写该服完成
        时刻，全量/单服成功同时写 last_success_at 并落库；不再等整轮
        跑完统一盖同一时间。详情单作品轮次不写 last_success_at。"""
        entry = result["sources"].get(str(sid)) or result["sources"].get(name) or {}
        errs = []
        for ph in ("personal_pull", "pull", "push"):
            r = entry.get(ph) or {}
            if r.get("error"):
                errs.append(str(r["error"]))
            elif int(r.get("errors") or 0) > 0:
                _d = (r.get("error_details") or [""])[0]
                errs.append(f"{_STAGE_LABELS.get(ph, ph)} {int(r['errors'])} 条错误"
                            + (f"（{_d}）" if _d else ""))
            if r.get("guard_aborted"):
                errs.append(str(r.get("guard_reason") or "守卫中止"))
        finished = utcnow()
        pp_r = entry.get("personal_pull") or {}
        pl_r = entry.get("pull") or {}
        summary_parts = []
        if pp_r and not pp_r.get("error"):
            summary_parts.append(f"收藏 {int(pp_r.get('favorites_fetched') or 0)}")
            summary_parts.append(f"历史 {int(pp_r.get('history_works_fetched') or 0)}")
            ep_cnt = int(pp_r.get("history_episodes_fetched") or 0)
            if ep_cnt > 0:
                summary_parts.append(f"剧集 {ep_cnt} 集")
            flt_cnt = int(pp_r.get("filtered_no_id") or 0)
            if flt_cnt > 0:
                summary_parts.append(f"过滤 {flt_cnt}")
            cre_cnt = int(pp_r.get("created_works") or 0)
            if cre_cnt > 0:
                summary_parts.append(f"新建 {cre_cnt}")
        if pl_r and not pl_r.get("error"):
            upd = int(pl_r.get("updated") or 0)
            fet = int(pl_r.get("fetched") or 0)
            summary_parts.append(f"进度 {fet} 条" + (f"（更新 {upd}）" if upd > 0 else ""))
        summary_txt = " · ".join(summary_parts) if summary_parts else ("完成" if not errs else "同步失败")
        if only_work_id is None:
            _bad = any((entry.get(ph) or {}).get("error")
                       or int((entry.get(ph) or {}).get("errors") or 0) > 0
                       for ph in ("personal_pull", "pull", "push"))
            if not _bad:
                try:
                    with Session() as s:
                        src = s.get(Source, sid)
                        if src is not None:
                            src.last_success_at = finished
                            s.commit()
                except Exception:
                    pass
        with _state_lock:
            _st_rec = _src_state[str(sid)]
            _st_start = parse_dt(_st_rec.get("started_at")) or finished
            _dur = round(max(0.0, (finished - _st_start).total_seconds()), 1)
            _st_rec.update(
                state="error" if errs else "done", stage="done",
                stage_label="已完成" if not errs else "异常",
                progress_text=summary_txt,
                summary=summary_txt,
                done_steps=_steps,
                started_at=_st_rec.get("started_at") or fmt_dt(_st_start),
                finished_at=fmt_dt(finished),
                duration_seconds=_dur,
                error="；".join(errs)[:300] if errs else None)
            _set_sync_state(done_steps=_done_steps[0], sources=_src_state)
    clients: Dict[str, Optional[_ProgressClient]] = {}
    for sid, _name in source_rows:
        with Session() as s:
            src = s.get(Source, sid)
            clients[str(sid)] = _client_for(src) if src else None
        result["sources"].setdefault(str(sid), {"name": _name, "source_id": str(sid)})
    def _run_personal(sid, name):
        client = clients.get(str(sid))
        entry = result["sources"][str(sid)]
        def _do_personal(sid=sid):
            with Session() as s:
                src = s.get(Source, sid)
                return _pull_personal_source(
                    s, src, client, only_work_id=only_work_id,
                    on_progress=(lambda txt, _sid=sid: _update_src_progress(_sid, txt)),
                )
        try:
            entry["personal_pull"] = _phase(sid, name, "personal_pull", _do_personal)
        except Exception as exc:
            entry["personal_pull"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    def _run_pull(sid, name, apply_lock=None):
        client = clients.get(str(sid))
        entry = result["sources"][str(sid)]
        def _do_pull(sid=sid):
            with Session() as s:
                src = s.get(Source, sid)
                r = _pull_source(
                    s, src, client, ledger,
                    only_work_id=only_work_id, apply_lock=apply_lock,
                    on_progress=(lambda txt, _sid=sid: _update_src_progress(_sid, txt)),
                )
                r.pop("_updated_work_ids", None)
                return r
        try:
            entry["pull"] = _phase(sid, name, "pull", _do_pull)
        except Exception as exc:
            entry["pull"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    if only_work_id is None:
        # 全量/单服：严格逐服一个一个（哥哥定），一台两阶段全跑完、
        # 写完该服完成时间，才轮到下一台，绝不并行。
        for sid, name in source_rows:
            entry = result["sources"][str(sid)]
            if clients.get(str(sid)) is None:
                entry["pull"] = {"error": "未配置凭据/熔断冷却/无用户，已跳过"}
                with _state_lock:
                    _done_steps[0] += 2
                    _src_state[str(sid)]["done_steps"] = 2
                _finish_source(sid, name)
                continue
            _run_personal(sid, name)
            _run_pull(sid, name)
            _finish_source(sid, name)
    else:
        # 详情单作品：收藏/历史逐服串行；提取播放进度可并行多服
        # （哥哥定），网络拉取并行、落库串行防同作品竞态。
        for sid, name in source_rows:
            if clients.get(str(sid)) is None:
                result["sources"][str(sid)]["pull"] = {"error": "未配置凭据/熔断冷却/无用户，已跳过"}
                with _state_lock:
                    _done_steps[0] += 2
                    _src_state[str(sid)]["done_steps"] = 2
            else:
                _run_personal(sid, name)
        _apply_lock = threading.Lock()
        _pull_rows = [(sid, name) for sid, name in source_rows
                      if clients.get(str(sid)) is not None]
        if len(_pull_rows) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(4, len(_pull_rows)),
                                    thread_name_prefix="vl-detail-pull") as _ex:
                list(_ex.map(lambda rn: _run_pull(rn[0], rn[1], _apply_lock),
                             _pull_rows))
        elif _pull_rows:
            _run_pull(_pull_rows[0][0], _pull_rows[0][1], _apply_lock)
        # 分发：仅详情单作品轮次，逐服串行推（全量不分发，哥哥定）
        for sid, name in source_rows:
            client = clients.get(str(sid))
            entry = result["sources"][str(sid)]
            if client is None:
                entry["push"] = {"error": "未配置凭据/熔断冷却/无用户，已跳过"}
                with _state_lock:
                    _done_steps[0] += 1
                _finish_source(sid, name)
                continue
            def _do_push(sid=sid):
                with Session() as s:
                    src = s.get(Source, sid)
                    return _push_source(s, src, client, ledger, only_work_id=only_work_id)
            try:
                entry["push"] = _phase(sid, name, "push", _do_push)
            except Exception as exc:
                entry["push"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
            _finish_source(sid, name)
    # P1-6：任一服失败/守卫中止/条目错误即 partial——不写 finished_at
    # （worker 月度计时只认 finished_at，写了失败也要等 30 天），改记
    # partial_at + 短退避，worker 到期自动重试。
    _partial = False
    for _entry in result["sources"].values():
        for _phase in ("personal_pull", "pull", "push"):
            _r = _entry.get(_phase) or {}
            if _r.get("error") or _r.get("guard_aborted") or int(_r.get("errors") or 0) > 0:
                _partial = True
            if _phase == "personal_pull" and int(_r.get("truncated") or 0) > 0:
                _partial = True  # 收藏/历史没拉全不算月度完成
    if _partial:
        result["ok"] = False
        result["partial"] = True
        result["partial_at"] = fmt_dt(utcnow())
        result["retry_after_seconds"] = _PARTIAL_RETRY_SECONDS
    else:
        result["finished_at"] = fmt_dt(utcnow())
    # v2.5.73：每服 last_success_at/finished_at 已在该服跑完时即刻写入
    # （_finish_source），整轮结束不再批量统一盖时间。
    _set_sync_state(running=False, **_pending_snapshot(), stage="done",
                    current_source_id=None, current_source_name=None,
                    done_steps=_total_steps, finished_at=fmt_dt(utcnow()),
                    ok=bool(result.get("ok")), partial=bool(result.get("partial")),
                    error=("部分失败，详见各服状态" if result.get("partial") else None),
                    sources=_src_state)
    try:
        with Session() as s:
            _save_ledger(s, ledger)
            if only_work_id is None and not _only_src:
                # 月度计时只认全量轮次：详情单作品轮次不得刷新/清掉
                # finished_at 或 partial 退避（P1-6）
                from .app_state import merge_state
                merge_state(s, LAST_RUN_KEY, result)
            s.commit()
    except Exception:
        pass
    return result


def progress_sync_running() -> bool:
    """是否有同步轮次（每日/详情/开启/手动）在跑。"""
    return _SYNC_LOCK.locked()


def trigger_progress_sync_async(trigger: str = "manual",
                                only_source_id=None) -> str:
    """后台跑一轮同步：only_source_id 非空只跑该服（单服按钮，
    v2.5.50），为空跑全部开开关服（标题栏「立即同步」）。
    返回 "started"（已启动）或 "queued"（已有轮次在跑，已排队补跑，
    不丢弃、不叠加并发，v2.5.37）。"""
    if not _acquire_or_queue_full(trigger, only_source_id=only_source_id):
        _set_sync_state(**_pending_snapshot())
        return "queued"

    def _run():
        try:
            from .base_filter import disable_base_filter
            with disable_base_filter():
                _run_rounds(trigger, None, only_source_id=only_source_id)  # 收尾自行释放锁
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
