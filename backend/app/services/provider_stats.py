"""供源 Emby 请求统计 + token 失效熔断（v2.4.53）。

背景：外部供源服 token 失效后，聚合探测每部作品都打一发 401，旧逻辑把 401 当
「无资源」吞掉并清冷却，health 恒 ok、无任何出站计数，服主投诉才发现狂刷。

口径：
- 统计对象 = 供源 API 请求（聚合 items/episodes/playback_info、手动 search、
  测速 test、重新登录 relogin），不含播放取流数据面与取流预检
  （Range 分片量大且非 401 源，预检不计入供源 API 统计）。
- 小时桶持久化（UTC 整点），看板/接口按 Asia/Shanghai 展示峰值时段。
- v2.4.71 对账口径：窗口按整小时桶对齐（24h 恰 24 桶、7/30 天按日桶），
  total = 趋势和 = 日桶和 = 端点和；逐线计数同为所选窗口内
  （ProviderLineHourly），逐线和 + 未归线（历史数据/无线路请求）= total。
- 熔断：连续 401/403 ≥3 次立即熔断，退避 30 分钟→2 小时→6 小时→24 小时封顶；
  到期半开只放 1 个探针，成功关闭并清零，仍 401 按下一档退避。
  连续非授权失败 ≥10 次熔断 15 分钟。手动测速/重置可提前恢复探测。
- 绝不记录 URL 查询串与任何凭据；last_error 只存状态码/异常类型短句。
"""
from __future__ import annotations

import copy
import hashlib
import threading
from urllib.parse import urlparse
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import delete, func, select

from ..models.schema import (ProviderCircuitState, ProviderLineHourly, ProviderLineStatus,
                              ProviderRequestHourly, Source, utcnow)

AUTH_FAIL_THRESHOLD = 3
FAIL_THRESHOLD = 10
AUTH_BACKOFF_MINUTES = (30, 120, 360, 1440)
FAIL_BACKOFF_MINUTES = 15
HALF_OPEN_PROBE_TTL_SECONDS = 120
RETENTION_DAYS = 90
FLUSH_INTERVAL_SECONDS = 10.0
FLUSH_BATCH = 100

_LOCK = threading.Lock()
# (source_id, bucket_hour_iso, endpoint) -> counters dict
_BUFFER: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
_BUFFER_COUNT = 0
_LAST_FLUSH = 0.0
_LAST_PRUNE = 0.0


def _session():
    from ..db.session import Session

    return Session()


def classify(status_code: Optional[int], error: str = "") -> str:
    if status_code is not None:
        if 200 <= status_code < 400:
            return "ok"
        if status_code in (401, 403):
            return "auth_error"
        if 400 <= status_code < 500:
            return "client_error"
        return "server_error"
    low = (error or "").lower()
    if "timeout" in low or "timed out" in low:
        return "timeout_error"
    return "network_error"


def _bucket_hour(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def mask_line_label(url: str = "", name: str = "") -> str:
    """线路名脱敏：有自定义名用名，否则域名打码（首段保留、中间星号、保留端口）。"""
    if name and str(name).strip():
        return str(name).strip()[:80]
    try:
        u = urlparse(str(url or ""))
        host = u.hostname or ""
        if not host:
            return "线路"
        parts = host.split(".")
        if len(parts) >= 3:
            masked = parts[0] + ".***." + parts[-1]
        elif len(parts) == 2:
            masked = parts[0][:2] + "***." + parts[-1]
        else:
            masked = host[:2] + "***"
        return masked + (f":{u.port}" if u.port else "")
    except Exception:
        return "线路"


def line_key_of(url: str) -> str:
    return hashlib.md5(str(url or "").rstrip("/").encode("utf-8")).hexdigest()[:10]


def ranked_line_urls(source_id, urls):
    """测速缓存排名（v2.4.74）：查询只走已知最快线，不逐线查。

    排序：最近正常线按延迟升序 → 未测/过期(>7天)线保持配置序 → 最近异常线垫后。
    全线测速只在手动刷新统计/一周巡检时发生；查询失败切下一条，
    record_request 会更新该线状态，下次排名自动调整。
    """
    urls=[str(u or "").rstrip("/") for u in (urls or []) if str(u or "").strip()]
    if len(urls)<=1:
        return urls
    import uuid as _uuid
    from datetime import datetime, timezone, timedelta
    try:
        suid=_uuid.UUID(str(source_id))
    except Exception:
        return urls
    states={}
    try:
        with _session() as sess:
            for r in sess.query(ProviderLineStatus).filter(ProviderLineStatus.source_id==suid).all():
                states[r.line_key]=r
    except Exception:
        return urls
    now=datetime.now(timezone.utc)
    def key(idx_url):
        idx,url=idx_url
        st=states.get(line_key_of(url))
        if st is None or not st.last_at:
            return (1,0,idx)
        last=st.last_at
        if last.tzinfo is None:
            last=last.replace(tzinfo=timezone.utc)
        if now-last>timedelta(days=7):
            return (1,0,idx)
        if st.last_category=="ok":
            return (0,int(st.last_latency_ms or 999999) or 999999,idx)
        return (2,0,idx)
    return [u for _,u in sorted(enumerate(urls),key=key)]


def _record_line(source_id, line_url, line_name, cat, status_code, latency_ms, error, now, bucket=None):
    if not line_url:
        return
    import uuid as _uuid
    try:
        suid = _uuid.UUID(str(source_id))
    except Exception:
        return
    key = line_key_of(line_url)
    with _session() as s:
        if s.get(Source, suid) is None:
            return
        row = s.get(ProviderLineStatus, (suid, key))
        if row is None:
            row = ProviderLineStatus(source_id=suid, line_key=key)
            s.add(row)
        row.label = mask_line_label(line_url, line_name)
        row.last_status = int(status_code or 0)
        row.last_category = cat
        row.last_error = "" if cat == "ok" else (error or (f"HTTP {status_code}" if status_code else cat))[:240]
        row.last_latency_ms = max(0, int(latency_ms or 0))
        row.total = int(row.total or 0) + 1
        if cat == "ok":
            row.ok = int(row.ok or 0) + 1
            row.last_success_at = now
        else:
            row.errors = int(row.errors or 0) + 1
        row.last_at = now
        row.updated_at = now
        # v2.4.71 逐线小时计数：与端点小时桶同 bucket，窗口内对账
        bkt = bucket or _bucket_hour(now)
        hrow = s.get(ProviderLineHourly, (suid, bkt, key))
        if hrow is None:
            hrow = ProviderLineHourly(source_id=suid, bucket_hour=bkt, line_key=key,
                                      label=row.label, total=0, ok=0, errors=0,
                                      auth_error=0, server_error=0, latency_sum_ms=0)
            s.add(hrow)
            s.flush()
        hrow.label = row.label
        hrow.total = int(hrow.total or 0) + 1
        if cat == "ok":
            hrow.ok = int(hrow.ok or 0) + 1
        else:
            hrow.errors = int(hrow.errors or 0) + 1
            if cat == "auth_error":
                hrow.auth_error = int(hrow.auth_error or 0) + 1
            elif cat == "server_error":
                hrow.server_error = int(hrow.server_error or 0) + 1
        hrow.latency_sum_ms = int(hrow.latency_sum_ms or 0) + max(0, int(latency_ms or 0))
        hrow.updated_at = now
        s.commit()


def record_request(
    source_id: str,
    endpoint: str,
    status_code: Optional[int] = None,
    latency_ms: int = 0,
    error: str = "",
    line_url: str = "",
    line_name: str = "",
) -> str:
    """记录一次供源 API 请求；返回分类。授权失败/成功恢复即时落熔断状态。"""
    if not source_id or source_id == "custom":
        return classify(status_code, error)
    cat = classify(status_code, error)
    now = utcnow()
    bucket = _bucket_hour(now)
    key = (str(source_id), bucket.isoformat(), str(endpoint or "items")[:32])
    global _BUFFER_COUNT
    with _LOCK:
        row = _BUFFER.setdefault(
            key,
            {
                "total": 0, "ok": 0, "auth_error": 0, "client_error": 0,
                "server_error": 0, "network_error": 0, "timeout_error": 0,
                "latency_sum_ms": 0, "latency_max_ms": 0,
                "last_status": 0, "last_error": "",
            },
        )
        row["total"] += 1
        row[cat] += 1
        row["latency_sum_ms"] += max(0, int(latency_ms or 0))
        row["latency_max_ms"] = max(row["latency_max_ms"], int(latency_ms or 0))
        if status_code is not None:
            row["last_status"] = int(status_code)
        if cat != "ok":
            row["last_error"] = (error or (f"HTTP {status_code}" if status_code else cat))[:240]
        _BUFFER_COUNT += 1
        due = _BUFFER_COUNT >= FLUSH_BATCH or (time.monotonic() - _LAST_FLUSH) >= FLUSH_INTERVAL_SECONDS
    # 熔断状态即时更新（授权失败必须立刻止血，不能等批量刷盘）
    try:
        _update_circuit(str(source_id), cat, status_code, error, now)
    except Exception:
        pass
    try:
        _record_line(str(source_id), line_url, line_name, cat, status_code, latency_ms, error, now, bucket=bucket)
    except Exception:
        pass
    if due or cat == "auth_error":
        flush_stats()
    return cat


def flush_stats() -> None:
    global _BUFFER_COUNT, _LAST_FLUSH, _LAST_PRUNE
    with _LOCK:
        if not _BUFFER:
            _LAST_FLUSH = time.monotonic()
            return
        pending = _BUFFER.copy()
        _BUFFER.clear()
        _BUFFER_COUNT = 0
        _LAST_FLUSH = time.monotonic()
    try:
        with _session() as s:
            for (sid, bucket_iso, endpoint), c in pending.items():
                try:
                    suid = uuid.UUID(sid)
                except ValueError:
                    continue
                bucket = datetime.fromisoformat(bucket_iso)
                row = s.get(ProviderRequestHourly, (suid, bucket, endpoint))
                if row is None:
                    row = ProviderRequestHourly(
                        source_id=suid, bucket_hour=bucket, endpoint=endpoint,
                        total=0, ok=0, auth_error=0, client_error=0, server_error=0,
                        network_error=0, timeout_error=0, latency_sum_ms=0,
                        latency_max_ms=0, last_status=0, last_error="",
                    )
                    s.add(row)
                    s.flush()
                for field in ("total", "ok", "auth_error", "client_error", "server_error",
                              "network_error", "timeout_error", "latency_sum_ms"):
                    setattr(row, field, int(getattr(row, field) or 0) + int(c[field]))
                row.latency_max_ms = max(int(row.latency_max_ms or 0), int(c["latency_max_ms"]))
                if c["last_status"]:
                    row.last_status = int(c["last_status"])
                if c["last_error"]:
                    row.last_error = str(c["last_error"])[:240]
                row.updated_at = utcnow()
            if time.monotonic() - _LAST_PRUNE > 86400:
                _LAST_PRUNE = time.monotonic()
                _cut = utcnow() - timedelta(days=RETENTION_DAYS)
                s.execute(delete(ProviderRequestHourly).where(
                    ProviderRequestHourly.bucket_hour < _cut))
                s.execute(delete(ProviderLineHourly).where(
                    ProviderLineHourly.bucket_hour < _cut))
            s.commit()
    except Exception:
        # 刷盘失败把计数放回缓冲，下轮重试，统计不丢
        with _LOCK:
            for key, c in pending.items():
                row = _BUFFER.setdefault(key, {k: 0 for k in c})
                for field in ("total", "ok", "auth_error", "client_error", "server_error",
                              "network_error", "timeout_error", "latency_sum_ms"):
                    row[field] = int(row.get(field) or 0) + int(c[field])
                row["latency_max_ms"] = max(int(row.get("latency_max_ms") or 0), int(c["latency_max_ms"]))
                if c["last_status"]:
                    row["last_status"] = c["last_status"]
                if c["last_error"]:
                    row["last_error"] = c["last_error"]


def _get_or_create_circuit(s, suid: uuid.UUID) -> ProviderCircuitState:
    row = s.get(ProviderCircuitState, suid)
    if row is None:
        row = ProviderCircuitState(source_id=suid, state="closed")
        s.add(row)
        s.flush()
    return row


def _update_circuit(source_id: str, cat: str, status_code: Optional[int], error: str, now: datetime) -> None:
    try:
        suid = uuid.UUID(source_id)
    except ValueError:
        return
    with _session() as s:
        if s.get(Source, suid) is None:
            return
        row = _get_or_create_circuit(s, suid)
        if cat == "ok":
            row.consecutive_auth_failures = 0
            row.consecutive_failures = 0
            row.state = "closed"
            row.reason = ""
            row.open_count = 0
            row.open_until = None
            row.probe_started_at = None
            row.last_success_at = now
            row.last_error = ""
        elif cat == "auth_error":
            row.consecutive_auth_failures = int(row.consecutive_auth_failures or 0) + 1
            row.consecutive_failures = int(row.consecutive_failures or 0) + 1
            row.last_auth_error_at = now
            row.last_error = f"HTTP {status_code} 供源授权失效（token 无效）"[:240]
            if row.consecutive_auth_failures >= AUTH_FAIL_THRESHOLD:
                # 已在熔断中又收到 401（半开探针失败/手动测速）→ 升一档退避
                if row.state in ("open", "half_open"):
                    row.open_count = int(row.open_count or 0) + 1
                else:
                    row.open_count = max(1, int(row.open_count or 0) + 1)
                minutes = AUTH_BACKOFF_MINUTES[min(row.open_count - 1, len(AUTH_BACKOFF_MINUTES) - 1)]
                row.state = "open"
                row.reason = "auth"
                row.open_until = now + timedelta(minutes=minutes)
                row.probe_started_at = None
        else:
            row.consecutive_failures = int(row.consecutive_failures or 0) + 1
            row.last_error = (error or (f"HTTP {status_code}" if status_code else cat))[:240]
            if row.consecutive_failures >= FAIL_THRESHOLD and row.state == "closed":
                row.state = "open"
                row.reason = "server" if cat == "server_error" else "network"
                row.open_count = int(row.open_count or 0) + 1
                row.open_until = now + timedelta(minutes=FAIL_BACKOFF_MINUTES)
                row.probe_started_at = None
            elif row.state == "half_open":
                # 半开探针非授权失败：继续熔断 15 分钟再探
                row.state = "open"
                row.open_until = now + timedelta(minutes=FAIL_BACKOFF_MINUTES)
                row.probe_started_at = None
        row.updated_at = now
        s.commit()


def circuit_allows(source_id: str) -> Tuple[bool, str]:
    """熔断闸门：closed 放行；open 未到期拦截；到期半开只放 1 个探针。"""
    if not source_id or source_id == "custom":
        return True, ""
    try:
        suid = uuid.UUID(str(source_id))
    except ValueError:
        return True, ""
    now = utcnow()
    try:
        with _session() as s:
            row = s.get(ProviderCircuitState, suid)
            if row is None or row.state == "closed":
                return True, ""
            if row.state == "open":
                until = row.open_until
                if until is not None and until.tzinfo is None:
                    until = until.replace(tzinfo=timezone.utc)
                if until is not None and until > now:
                    mins = max(1, int((until - now).total_seconds() // 60) + 1)
                    why = "token 失效" if row.reason == "auth" else "连续失败"
                    return False, f"供源熔断冷却中（{why}，约 {mins} 分钟后自动探测恢复）"
                row.state = "half_open"
                row.probe_started_at = now
                row.updated_at = now
                s.commit()
                return True, ""
            if row.state == "half_open":
                started = row.probe_started_at
                if started is not None and started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
                if started is None or (now - started).total_seconds() > HALF_OPEN_PROBE_TTL_SECONDS:
                    row.probe_started_at = now
                    row.updated_at = now
                    s.commit()
                    return True, ""
                return False, "供源熔断半开探测中（仅放行单个探针）"
    except Exception:
        return True, ""
    return True, ""


def reset_circuit(source_id: str) -> bool:
    """手动重置熔断（哥哥换好 token 后立即恢复探测）。"""
    try:
        suid = uuid.UUID(str(source_id))
    except ValueError:
        return False
    with _session() as s:
        if s.get(Source, suid) is None:
            return False
        row = _get_or_create_circuit(s, suid)
        row.state = "closed"
        row.reason = ""
        row.consecutive_auth_failures = 0
        row.consecutive_failures = 0
        row.open_count = 0
        row.open_until = None
        row.probe_started_at = None
        row.updated_at = utcnow()
        s.commit()
    invalidate_overview_cache()
    return True


def _cst(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone(timedelta(hours=8)))


def _window_start(hours: int, now: datetime) -> datetime:
    """v2.4.71 窗口整桶对齐：≤24h 取最近 hours 个整小时桶（含当前桶，
    24h 恰 24 桶）；>24h 按 Asia/Shanghai 自然日取最近 N 天（含今天，
    7/30 天恰 7/30 个日桶）。旧逻辑 bucket+1h>since 会多含一个部分小时桶，
    24h 实际含 25 桶、与趋势 24 桶对不上。"""
    if hours <= 24:
        return _bucket_hour(now) - timedelta(hours=max(1, hours) - 1)
    days = max(1, round(hours / 24))
    start_cst = (_cst(now) - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return start_cst.astimezone(timezone.utc)


def _zero_filled(series: Dict[str, Any], window_start: datetime, now: datetime, hourly: bool) -> List[Dict[str, Any]]:
    """趋势补零且与窗口同界：小时桶从 window_start 到当前桶逐桶列满，
    日桶从 window_start 的上海日期到今天逐日列满——趋势和恒等于窗口 total
    （24h 跨午夜时日桶为 2 个、7 天时小时桶为 6*24+当前时+1 个，均闭合）。"""
    out = []
    if hourly:
        keys = []
        b = window_start
        cur = _bucket_hour(now)
        while b <= cur:
            keys.append(_cst(b).strftime("%m-%d %H:00"))
            b += timedelta(hours=1)
    else:
        keys = []
        d = _cst(window_start).date()
        today = _cst(now).date()
        while d <= today:
            keys.append(d.strftime("%m-%d"))
            d += timedelta(days=1)
    for k in keys:
        v = series.get(k) or {}
        total = int(v.get("total") or 0); ok = int(v.get("ok") or 0)
        out.append({"label": k, "total": total, "ok": ok,
                    "auth_error": int(v.get("auth_error") or 0), "errors": total - ok})
    return out

# v2.4.68 服务端预计算缓存：看板进页零等待，手动刷新 fresh=1 绕过
_OVERVIEW_CACHE: Dict[int, Tuple[float, Dict[str, Any]]] = {}
_OVERVIEW_LOCK = threading.Lock()
OVERVIEW_CACHE_TTL_SECONDS = 60.0


def invalidate_overview_cache() -> None:
    with _OVERVIEW_LOCK:
        _OVERVIEW_CACHE.clear()


def provider_stats_overview_cached(hours: int = 24, fresh: bool = False) -> Dict[str, Any]:
    key = max(1, min(int(hours or 24), 24 * 30))
    if not fresh:
        with _OVERVIEW_LOCK:
            hit = _OVERVIEW_CACHE.get(key)
            if hit and time.monotonic() - hit[0] < OVERVIEW_CACHE_TTL_SECONDS:
                return copy.deepcopy(hit[1])
    data = provider_stats_overview(hours=key)
    with _OVERVIEW_LOCK:
        _OVERVIEW_CACHE[key] = (time.monotonic(), copy.deepcopy(data))
    return data


def provider_stats_overview(hours: int = 24) -> Dict[str, Any]:
    """看板聚合：每源请求/成功/401/错误/错误率/峰值时段/趋势/熔断/告警。"""
    flush_stats()
    hours = max(1, min(int(hours or 24), 24 * 30))
    now = utcnow()
    # v2.4.71 整桶对齐窗口（last_24h 同口径：最近 24 个整小时桶）
    since = _window_start(hours, now)
    since_24h = _window_start(24, now)
    cur_bucket = _bucket_hour(now)
    query_from = min(since, since_24h)
    with _session() as s:
        sources = [r for r in s.scalars(select(Source)).all()
                   if r.kind in ("emby_provider", "emby_favorites", "emby", "mp")]
        rows = s.scalars(
            select(ProviderRequestHourly).where(
                ProviderRequestHourly.bucket_hour >= query_from,
                ProviderRequestHourly.bucket_hour <= cur_bucket)
        ).all()
        line_rows = s.scalars(
            select(ProviderLineHourly).where(
                ProviderLineHourly.bucket_hour >= since,
                ProviderLineHourly.bucket_hour <= cur_bucket)
        ).all()
        data_since_bucket = s.scalar(select(func.min(ProviderRequestHourly.bucket_hour)))
        circuits = {str(r.source_id): r for r in s.scalars(select(ProviderCircuitState)).all()}
        line_states = {}
        for r in s.scalars(select(ProviderLineStatus)).all():
            line_states.setdefault(str(r.source_id), {})[r.line_key] = r
    # 逐线窗口计数：source_id -> line_key -> counters
    line_window: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for r in line_rows:
        agg_l = line_window.setdefault(str(r.source_id), {}).setdefault(
            r.line_key, {"total": 0, "ok": 0, "errors": 0, "auth_error": 0,
                         "server_error": 0, "latency_sum_ms": 0, "label": r.label or ""})
        agg_l["total"] += int(r.total or 0)
        agg_l["ok"] += int(r.ok or 0)
        agg_l["errors"] += int(r.errors or 0)
        agg_l["auth_error"] += int(r.auth_error or 0)
        agg_l["server_error"] += int(r.server_error or 0)
        agg_l["latency_sum_ms"] += int(r.latency_sum_ms or 0)
        if r.label:
            agg_l["label"] = r.label

    def blank() -> Dict[str, int]:
        return {"total": 0, "ok": 0, "auth_error": 0, "client_error": 0, "server_error": 0,
                "network_error": 0, "timeout_error": 0, "latency_sum_ms": 0, "latency_max_ms": 0}

    per: Dict[str, Dict[str, Any]] = {}
    for src in sources:
        cfg = src.config_json if isinstance(src.config_json, dict) else {}
        per[str(src.source_id)] = {
            "source_id": str(src.source_id),
            "name": src.name,
            "kind": src.kind,
            "provider_enabled": bool(cfg.get("provider_enabled")) if src.kind == "emby_provider" else bool(src.enabled),
            # v2.4.58 排序口径：MP订阅中心置顶、基本盘次之、其余按设置优先级
            "sort_group": 0 if src.kind == "mp" else (1 if src.kind == "emby" else 2),
            # v2.4.54 统计卡按 Emby 服设置优先级排序（与供源池列表同口径）
            "provider_priority": int(cfg.get("provider_priority") or (1 if src.kind == "emby" else (20 if src.kind == "emby_provider" else 50))),
            "health_status": src.health_status or "unknown",
            "_cfg": cfg, "_base_url": src.base_url or "",
            "window": blank(), "last_24h": blank(),
            "hourly": {}, "daily": {}, "endpoints": {},
            "last_status": 0, "last_error": src.last_error or "",
            "last_bucket": None,
        }
    for r in rows:
        sid = str(r.source_id)
        if sid not in per:
            continue
        bucket = r.bucket_hour if r.bucket_hour.tzinfo else r.bucket_hour.replace(tzinfo=timezone.utc)
        agg = per[sid]
        for scope, cutoff in (("window", since), ("last_24h", since_24h)):
            if cutoff <= bucket <= cur_bucket:
                for f in ("total", "ok", "auth_error", "client_error", "server_error",
                          "network_error", "timeout_error", "latency_sum_ms"):
                    agg[scope][f] += int(getattr(r, f) or 0)
                agg[scope]["latency_max_ms"] = max(agg[scope]["latency_max_ms"], int(r.latency_max_ms or 0))
        if since <= bucket <= cur_bucket:
            hkey = _cst(bucket).strftime("%m-%d %H:00")
            h = agg["hourly"].setdefault(hkey, blank())
            dkey = _cst(bucket).strftime("%m-%d")
            d = agg["daily"].setdefault(dkey, blank())
            ep = agg["endpoints"].setdefault(r.endpoint, blank())
            for target in (h, d, ep):
                for f in ("total", "ok", "auth_error", "client_error", "server_error",
                          "network_error", "timeout_error", "latency_sum_ms"):
                    target[f] += int(getattr(r, f) or 0)
                target["latency_max_ms"] = max(target["latency_max_ms"], int(r.latency_max_ms or 0))
            if agg["last_bucket"] is None or bucket >= agg["last_bucket"]:
                agg["last_bucket"] = bucket
                if r.last_status:
                    agg["last_status"] = int(r.last_status)
                if r.last_error:
                    agg["last_error"] = str(r.last_error)

    out_sources: List[Dict[str, Any]] = []
    alerts: List[Dict[str, Any]] = []
    for sid, agg in per.items():
        w = agg["window"]
        total = w["total"]
        errors = total - w["ok"]
        hourly_sorted = sorted(agg["hourly"].items())
        peak_label, peak_total = "", 0
        for label, h in hourly_sorted:
            if h["total"] > peak_total:
                peak_label, peak_total = label, h["total"]
        circ = circuits.get(sid)
        circuit = {
            "state": circ.state if circ else "closed",
            "reason": circ.reason if circ else "",
            "consecutive_auth_failures": int(circ.consecutive_auth_failures or 0) if circ else 0,
            "consecutive_failures": int(circ.consecutive_failures or 0) if circ else 0,
            "open_count": int(circ.open_count or 0) if circ else 0,
            "open_until": _cst(circ.open_until).isoformat() if circ and circ.open_until else None,
            "last_auth_error_at": _cst(circ.last_auth_error_at).isoformat() if circ and circ.last_auth_error_at else None,
            "last_success_at": _cst(circ.last_success_at).isoformat() if circ and circ.last_success_at else None,
            "last_error": (circ.last_error if circ else "") or agg["last_error"],
        }

        # v2.4.63 线路级状态：配置线路 × 最近实测结果，问题线路单独标出
        _cfg = agg.get("_cfg") or {}
        _raw_lines = _cfg.get("lines") if isinstance(_cfg.get("lines"), list) and _cfg.get("lines") else None
        _cfg_lines = []
        if _raw_lines:
            for _it in _raw_lines:
                if isinstance(_it, str):
                    _it = {"url": _it}
                if isinstance(_it, dict) and str(_it.get("url") or "").startswith(("http://", "https://")):
                    _cfg_lines.append((_it.get("url"), _it.get("name") or _it.get("note") or "", bool(_it.get("enabled", True))))
        elif agg.get("_base_url"):
            _cfg_lines.append((agg["_base_url"], "主线路", True))
            for _bu in (_cfg.get("backup_endpoints") or []):
                _u = _bu.get("url") if isinstance(_bu, dict) else _bu
                if _u:
                    _cfg_lines.append((_u, (_bu.get("name") or _bu.get("note") or "备用线路") if isinstance(_bu, dict) else "备用线路", True))
        _states = line_states.get(sid, {})
        _cat_txt = {"ok": "正常", "auth_error": "401 授权失效", "server_error": "5xx 服务端错误",
                    "timeout_error": "超时", "network_error": "网络错误", "client_error": "4xx 错误"}
        # v2.4.71 逐线 total/ok/errors 改为所选窗口内计数（旧为累计值、与
        # 窗口 total 对不上）；累计值保留在 cumulative_*。已删除线路的窗口
        # 历史计数汇总为「已移除线路」一行；剩余差额为未归线（历史数据/
        # 无线路请求，如逐线记账上线前请求、旧版重登汇总记录），使
        # 逐线和 + 未归线 = total 恒闭合。
        _win = line_window.get(sid, {})
        lines_out = []
        _seen_keys = set()
        for _url, _name, _en in _cfg_lines:
            _key = line_key_of(_url)
            if _key in _seen_keys:
                continue  # 同 URL 重复配置只计一次，防逐线和翻倍
            _seen_keys.add(_key)
            _st = _states.get(_key)
            _cat = _st.last_category if _st else ""
            _wc = _win.get(_key) or {}
            lines_out.append({
                "label": mask_line_label(_url, _name), "enabled": _en,
                "state": ("disabled" if not _en else (_cat or "unknown")),
                "state_text": ("已禁用" if not _en else (_cat_txt.get(_cat, "未实测") if _cat else "未实测")),
                "bad": bool(_en and _cat and _cat != "ok"),
                "last_status": int(_st.last_status or 0) if _st else 0,
                "last_error": (_st.last_error or "") if _st else "",
                "latency_ms": int(_st.last_latency_ms or 0) if _st else 0,
                "total": int(_wc.get("total") or 0),
                "ok": int(_wc.get("ok") or 0),
                "errors": int(_wc.get("errors") or 0),
                "auth_error": int(_wc.get("auth_error") or 0),
                "server_error": int(_wc.get("server_error") or 0),
                "cumulative_total": int(_st.total or 0) if _st else 0,
                "cumulative_ok": int(_st.ok or 0) if _st else 0,
                "cumulative_errors": int(_st.errors or 0) if _st else 0,
                "removed": False,
                "last_at": _cst(_st.last_at).strftime("%m-%d %H:%M") if _st and _st.last_at else "",
                "last_success_at": _cst(_st.last_success_at).strftime("%m-%d %H:%M") if _st and _st.last_success_at else "",
            })
        _removed = [(_k, _v) for _k, _v in _win.items() if _k not in _seen_keys]
        if _removed:
            _rc = {"total": 0, "ok": 0, "errors": 0, "auth_error": 0, "server_error": 0}
            _cum = {"total": 0, "ok": 0, "errors": 0}
            for _k, _v in _removed:
                for _f in _rc:
                    _rc[_f] += int(_v.get(_f) or 0)
                _st = _states.get(_k)
                if _st:
                    _cum["total"] += int(_st.total or 0)
                    _cum["ok"] += int(_st.ok or 0)
                    _cum["errors"] += int(_st.errors or 0)
            if _rc["total"] > 0:
                lines_out.append({
                    "label": "已移除线路", "enabled": False,
                    "state": "removed", "state_text": "历史计数",
                    "bad": False, "last_status": 0, "last_error": "",
                    "latency_ms": 0,
                    "total": _rc["total"], "ok": _rc["ok"], "errors": _rc["errors"],
                    "auth_error": _rc["auth_error"], "server_error": _rc["server_error"],
                    "cumulative_total": _cum["total"], "cumulative_ok": _cum["ok"],
                    "cumulative_errors": _cum["errors"],
                    "removed": True, "last_at": "", "last_success_at": "",
                })
        lines_window_total = sum(x["total"] for x in lines_out)
        lines_window_ok = sum(x["ok"] for x in lines_out)
        lines_window_errors = sum(x["errors"] for x in lines_out)
        unassigned_total = max(0, total - lines_window_total)
        unassigned_ok = w["ok"] - lines_window_ok
        unassigned_errors = errors - lines_window_errors
        bad_lines = [x for x in lines_out if x["bad"]]
        item = {
            "source_id": sid, "name": agg["name"], "kind": agg["kind"],
            "provider_enabled": agg["provider_enabled"],
            "provider_priority": agg["provider_priority"], "sort_group": agg["sort_group"],
            "health_status": agg["health_status"],
            "total": total, "ok": w["ok"], "errors": errors,
            "auth_error": w["auth_error"], "client_error": w["client_error"],
            "server_error": w["server_error"], "network_error": w["network_error"],
            "timeout_error": w["timeout_error"],
            "error_rate": round(errors * 100.0 / total, 1) if total else 0.0,
            "auth_rate": round(w["auth_error"] * 100.0 / total, 1) if total else 0.0,
            "avg_latency_ms": int(w["latency_sum_ms"] / total) if total else 0,
            "max_latency_ms": w["latency_max_ms"],
            "last_24h": {**agg["last_24h"],
                         "error_rate": round((agg["last_24h"]["total"] - agg["last_24h"]["ok"]) * 100.0 / agg["last_24h"]["total"], 1) if agg["last_24h"]["total"] else 0.0},
            "peak_hour": peak_label, "peak_hour_total": peak_total,
            "hourly": _zero_filled(agg["hourly"], since, now, hourly=True),
            "daily": _zero_filled(agg["daily"], since, now, hourly=False),
            "endpoints": agg["endpoints"],
            "last_status": agg["last_status"],
            "lines": lines_out, "bad_line_count": len(bad_lines),
            "lines_window_total": lines_window_total,
            "unassigned_total": unassigned_total,
            "unassigned_ok": unassigned_ok,
            "unassigned_errors": unassigned_errors,
            "last_error": circuit["last_error"],
            "circuit": circuit,
        }
        out_sources.append(item)
        if circuit["state"] in ("open", "half_open") and circuit["reason"] == "auth":
            alerts.append({"level": "critical", "source_id": sid, "name": agg["name"],
                           "message": f"token 失效已熔断（连续 401 {circuit['consecutive_auth_failures']} 次），"
                                      f"预计 {_cst(circ.open_until).strftime('%m-%d %H:%M') if circ and circ.open_until else '-'} 后自动探测；换好 token 后可在看板手动重置"})
        elif (agg["last_24h"]["auth_error"] >= AUTH_FAIL_THRESHOLD
              and circuit["consecutive_auth_failures"] > 0
              and not (circ and circ.last_success_at and circ.last_auth_error_at
                       and circ.last_success_at > circ.last_auth_error_at)):
            alerts.append({"level": "warning", "source_id": sid, "name": agg["name"],
                           "message": f"近 24 小时 401/403 共 {agg['last_24h']['auth_error']} 次，token 可能已失效"})
        if bad_lines and not (circuit["state"] in ("open", "half_open") and circuit["reason"] == "auth"):
            alerts.append({"level": "warning", "source_id": sid, "name": agg["name"],
                           "message": "问题线路：" + "；".join(
                               f"{x['label']} {x['state_text']}" + (f"（最近成功 {x['last_success_at']}）" if x["last_success_at"] else "（无成功记录）")
                               for x in bad_lines[:4])})
        _recovered = bool(circ and circ.last_success_at and circ.last_auth_error_at
                          and circ.last_success_at > circ.last_auth_error_at)
        if (agg["last_24h"]["total"] >= 20 and item["last_24h"]["error_rate"] > 50
                and not _recovered and agg["health_status"] != "ok"):
            alerts.append({"level": "warning", "source_id": sid, "name": agg["name"],
                           "message": f"近 24 小时错误率 {item['last_24h']['error_rate']}%（{agg['last_24h']['total']} 次请求）"})

    # 哥哥定：统计卡内各服按设置的优先级排序（熔断靠告警横幅提示，不打乱顺序）
    out_sources.sort(key=lambda x: (x["sort_group"], x["provider_priority"], x["name"]))
    totals = {
        "total": sum(x["total"] for x in out_sources),
        "ok": sum(x["ok"] for x in out_sources),
        "auth_error": sum(x["auth_error"] for x in out_sources),
        "errors": sum(x["errors"] for x in out_sources),
    }
    totals["error_rate"] = round(totals["errors"] * 100.0 / totals["total"], 1) if totals["total"] else 0.0
    _ds = data_since_bucket
    if _ds is not None and _ds.tzinfo is None:
        _ds = _ds.replace(tzinfo=timezone.utc)
    return {
        "hours": hours,
        "window_label": "近 24 小时" if hours <= 24 else ("近 7 天" if hours <= 168 else "近 30 天"),
        "window_start": _cst(since).isoformat(),
        "data_since": _cst(_ds).isoformat() if _ds else None,
        "generated_at": _cst(now).isoformat(),
        "timezone": "Asia/Shanghai",
        "scope_note": "供源 API 请求（聚合/搜索/测速/重登），不含播放取流与取流预检；窗口按整小时桶对齐（24h=24桶、7/30天按日桶），逐线为本时段计数，未归线为历史数据/无线路请求；小时桶持久化，保留 90 天",
        "circuit_policy": {
            "auth_fail_threshold": AUTH_FAIL_THRESHOLD,
            "auth_backoff_minutes": list(AUTH_BACKOFF_MINUTES),
            "fail_threshold": FAIL_THRESHOLD,
            "fail_backoff_minutes": FAIL_BACKOFF_MINUTES,
        },
        "totals": totals,
        "alerts": alerts,
        "sources": out_sources,
    }
