"""多 Emby 供源池实时解析、30 天持久化缓存、四级失效自愈、防狂扫熔断与代理/302 调度引擎（v2.0.0）。

设计铁律：
1. 职责彻底分离：纯供源池（kind="emby_provider"）绝不向虚拟收藏库写入任何影片，零污染收藏系统。
2. 点进才全服聚合 + 30 天持久化缓存：平时逛库 0 请求；匹配结果无密钥落盘 PG18（有源默认 30 天、无源 7 天），重启不丢并直通列表层。
3. 四级缓存失效自愈闭环（代理与 302 双兼容）：同服换节点 → 跨服秒切 → 缓存全失自动实时重查 → 404 后台静默踢坏线修正。
4. 静默防故障狂扫熔断锁：同片并发去重锁 + 单服 60s/30 次滑动窗口限流 + 连续失败熔断冷却。
5. 真实播放设备动态透传 + 零密钥外露。
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import os
import math
import re
import threading
import time
import urllib.parse
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

import httpx
from sqlalchemy import select

from ..core import config
from ..db.session import get_emby_mode_override, get_provider_settings, get_sync_policy_settings, prefix_emby_url, save_provider_settings, save_sync_policy_settings
from ..models.schema import CollectionItem, Episode, ProviderLineStatus, Source, Tombstone, Work, utcnow
from .base_sources import display_source_name, line_source_name, plain_line_source_name, source_custom_name
from . import provider_stats as _pstats
from . import route_policy as _route

CACHE_TTL_SECONDS = 300
TOKEN_TTL_SECONDS = 7200
PROVIDER_TIMEOUT = 5.5

# 内存热缓存：key=(work_id_hex, season, episode, sig) -> (expires_at, list[dict])
_RESOLVE_CACHE: Dict[Tuple[str, int, int, str], Tuple[float, List[Dict[str, Any]]]] = {}
# 内存 302 / 代理令牌表：stream_key -> (expires_at, direct_url, meta_summary)
_STREAM_URL_REGISTRY: Dict[str, Tuple[float, str, Dict[str, Any]]] = {}
# 故障自动熔断表：source_id -> (cooldown_until_ts, fail_count, last_err)
_PROVIDER_COOLDOWN: Dict[str, Tuple[float, int, str]] = {}
# 线路连通短效健康缓存：stream_key -> (expires_at, is_healthy, status_code)
_STREAM_HEALTH_CACHE: Dict[str, Tuple[float, bool, int]] = {}
# 单服滑动窗口限流表：source_id -> deque[timestamps]
_PROVIDER_REQ_TIMES: Dict[str, Deque[float]] = {}
_RATE_LOCK = threading.Lock()
# 同片并发去重锁
_WORK_LOCKS: Dict[str, threading.Lock] = {}
_WORK_LOCKS_GUARD = threading.Lock()
# 后台缓存自愈去重表：work_id_hex -> last_ts
_HEAL_INFLIGHT: Dict[str, float] = {}
# 按需查询去重表（v2.4.56）：(work_id_hex, season, episode) -> 上次实时询问 ts，5 分钟内连点不重复刷外服
_ON_DEMAND_LAST: Dict[Tuple[str, int, int], float] = {}
ON_DEMAND_DEDUP_SECONDS = 300

COOLDOWN_SECONDS = 180
PREFLIGHT_CACHE_SECONDS = 90
PROVIDER_RATE_WINDOW = 60.0
PROVIDER_RATE_LIMIT = 30

ALL_SCOPE_KEYS: Tuple[str, ...] = ("movie", "tv", "anime", "doc_variety", "midnight", "av")
CATEGORY_TO_SCOPE: Dict[str, str] = {
    "华语电影": "movie",
    "日韩电影": "movie",
    "欧美电影": "movie",
    "动画电影": "movie",
    "其他电影": "movie",
    "国产剧": "tv",
    "日韩剧": "tv",
    "欧美剧": "tv",
    "其他剧集": "tv",
    "国漫": "anime",
    "日漫": "anime",
    "欧美动漫": "anime",
    "综艺": "doc_variety",
    "纪录片": "doc_variety",
    "儿童片": "doc_variety",
    "演唱会": "doc_variety",
    "午夜剧场": "midnight",
    "AV": "av",
}


def _get_work_lock(work_id_hex: str) -> threading.Lock:
    with _WORK_LOCKS_GUARD:
        if len(_WORK_LOCKS) > 512:
            # 仅清理无人持有的旧锁
            for k in list(_WORK_LOCKS.keys())[:200]:
                lk = _WORK_LOCKS.get(k)
                if lk and not lk.locked():
                    _WORK_LOCKS.pop(k, None)
        lk = _WORK_LOCKS.get(work_id_hex)
        if lk is None:
            lk = threading.Lock()
            _WORK_LOCKS[work_id_hex] = lk
        return lk


def _allow_provider_request(source_id: str) -> bool:
    """单服 60s 滑动窗口硬上限（30 次/分），静默防止故障或异常循环狂扫外服。"""
    if not source_id:
        return True
    now = _now_ts()
    with _RATE_LOCK:
        dq = _PROVIDER_REQ_TIMES.setdefault(source_id, deque())
        cut = now - PROVIDER_RATE_WINDOW
        while dq and dq[0] < cut:
            dq.popleft()
        if len(dq) >= PROVIDER_RATE_LIMIT:
            return False
        dq.append(now)
        return True


def parse_emby_client_identity(auth_header: str) -> Dict[str, str]:
    """从播放器请求头 X-Emby-Authorization / Authorization 提取真实设备信息。"""
    raw = (auth_header or "").strip()
    if not raw:
        return {}
    out: Dict[str, str] = {}
    for key in ("Client", "Device", "DeviceId", "Version"):
        m = re.search(rf'{key}="([^"]+)"', raw, re.I)
        if m:
            out[key.lower()] = m.group(1).strip()
    return out


def _build_outbound_auth_header(client_identity: Optional[Dict[str, str]], fallback_device_id: str = "") -> str:
    """动态透传当前真实播放设备标识；Web 探测无请求头时兜底沿用各服保存的 device_id。"""
    ci = client_identity or {}
    client = (ci.get("client") or "Vidora").replace('"', "")
    device = (ci.get("device") or "Apple").replace('"', "")
    dev_id = (ci.get("deviceid") or fallback_device_id or "vl-player-client").replace('"', "")
    ver = (ci.get("version") or "2.0.0").replace('"', "")
    return f'MediaBrowser Client="{client}", Device="{device}", DeviceId="{dev_id}", Version="{ver}"'


def normalize_category_scope(raw_scope: Any) -> List[str]:
    if not raw_scope or not isinstance(raw_scope, list):
        return ["all"]
    vals = [str(x).strip() for x in raw_scope if str(x).strip()]
    if not vals or "all" in vals:
        return ["all"]
    valid = [x for x in vals if x in ALL_SCOPE_KEYS]
    if not valid or len(set(valid)) >= len(ALL_SCOPE_KEYS):
        return ["all"]
    return list(dict.fromkeys(valid))


def work_matches_provider_scope(work: Work, scope: List[str], source_domain: str = "") -> bool:
    norm = normalize_category_scope(scope)
    is_av = str(getattr(work, "classification_state", "") or "") == "av" or str(work.primary_category or "") == "AV"
    if "all" in norm:
        # AV 域专属源默认仅服务 AV；其余影视源默认仅覆盖常规与午夜影视，绝不自动串到 AV 独立域
        if str(source_domain or "").strip().lower() == "av":
            return is_av
        return not is_av
    sc = "av" if is_av else CATEGORY_TO_SCOPE.get(work.primary_category or "", "movie" if work.media_type == "movie" else "tv")
    return sc in norm


def is_provider_in_cooldown(source_id: str) -> bool:
    rec = _PROVIDER_COOLDOWN.get(source_id)
    if not rec:
        return False
    if rec[0] <= _now_ts():
        _PROVIDER_COOLDOWN.pop(source_id, None)
        return False
    return True


def record_provider_failure(source_id: str, err: str) -> None:
    now = _now_ts()
    prev = _PROVIDER_COOLDOWN.get(source_id)
    fails = (prev[1] + 1) if prev else 1
    # 连续失败 3 次（或连接/超时达 2 次）自动熔断冷却 3 分钟
    until = now + COOLDOWN_SECONDS if (fails >= 3 or (fails >= 2 and ("Timeout" in err or "Connect" in err))) else now
    _PROVIDER_COOLDOWN[source_id] = (until, fails, err[:160])


def clear_provider_cooldown(source_id: str) -> None:
    _PROVIDER_COOLDOWN.pop(source_id, None)


def _probe_stream_url_status(
    stream_key: str,
    url: str,
    client_identity: Optional[Dict[str, str]] = None,
    req_host: str = "",
) -> Tuple[bool, int]:
    """播放瞬间轻量健康预检（返回 (is_healthy, http_status)，404/410 用于触发后台剔除坏缓存）。"""
    if not url:
        return False, 0
    eff_url = url
    if "{host}" in eff_url:
        if req_host:
            eff_url = eff_url.replace("{host}", req_host)
        else:
            return True, 200
    now = _now_ts()
    cached = _STREAM_HEALTH_CACHE.get(stream_key)
    if cached and cached[0] > now:
        return cached[1], cached[2]
    ok = False
    code = 0
    headers = {"X-Emby-Authorization": _build_outbound_auth_header(client_identity)}
    try:
        _mode, _rkey = route_mode_for_url(eff_url)
        r, _used = _route.routed_request(
            "HEAD", eff_url, route_mode=_mode, route_key=_rkey,
            timeout=2.8, headers=headers, follow_redirects=False,
            max_body_bytes=1024)
        code = int(r.status_code)
        if code in (200, 206, 301, 302, 303, 307, 308):
            ok = True
        elif code == 405:
            r2, _used = _route.routed_request(
                "GET", eff_url, route_mode=_mode, route_key=_rkey,
                timeout=2.8, headers={**headers, "Range": "bytes=0-0"},
                follow_redirects=False, max_body_bytes=65536)
            code = int(r2.status_code)
            ok = code in (200, 206, 301, 302, 303, 307, 308)
    except Exception:
        ok = False
        code = 0
    _STREAM_HEALTH_CACHE[stream_key] = (now + PREFLIGHT_CACHE_SECONDS, ok, code)
    return ok, code


def _stream_qs(ms_id: str, tok: str, uid: str = "") -> str:
    """上游取流 query：带 UserId（v3.5.9 修复——飞牛 AV/影视上游代理
    要求请求含 Emby User ID，缺失直接 403「播放被拒绝」，Vidora 全线
    502；实测带 UserId 后 206）。"""
    params = {"Static": "true", "MediaSourceId": ms_id, "api_key": tok}
    if uid:
        params["UserId"] = uid
    return urllib.parse.urlencode(params)


def _same_provider_alt_urls(
    session,
    source_id: str,
    remote_item_id: str,
    remote_ms_id: str,
    container: str,
    current_base: str = "",
    for_proxy: bool = False,
) -> List[Tuple[str, str]]:
    """第 1 级自愈：基于该服启用中的其他备用 lines，沿用同一 remote_item_id 生成同服备用取流地址。"""
    if not source_id or source_id == "custom" or not remote_item_id:
        return []
    try:
        src = session.get(Source, uuid.UUID(source_id))
    except Exception:
        return []
    if not src:
        return []
    cfg = src.config_json if isinstance(src.config_json, dict) else {}
    _, tok, _uid_alt, _ = _source_credentials(src)
    if not tok:
        return []
    cur = (current_base or "").strip().rstrip("/")
    ms_id = remote_ms_id or remote_item_id
    qs = _stream_qs(ms_id, tok, _uid_alt)
    out: List[Tuple[str, str]] = []
    for ln in normalize_source_lines(cfg, src.base_url or ""):
        if not ln.get("enabled"):
            continue
        u_base = str(ln.get("url") or "").strip().rstrip("/")
        if not u_base or u_base == cur:
            continue
        out.append((u_base, f"{u_base}/emby/Videos/{remote_item_id}/stream.{container or 'mkv'}?{qs}"))
    return out


def schedule_bg_cache_heal(work_id: uuid.UUID, bad_source_id: str = "", force_full_refresh: bool = False) -> None:
    """第 4 级自愈：播放瞬间发现 404/410 失效线路时，后台静默从 30 天 DB 缓存剔除坏线并异步修正。"""
    wid_hex = work_id.hex
    now = _now_ts()
    if now - _HEAL_INFLIGHT.get(wid_hex, 0.0) < 120.0:
        return
    _HEAL_INFLIGHT[wid_hex] = now

    def _run():
        try:
            from ..db.session import Session as _Session
            with _Session() as s:
                w = s.get(Work, work_id)
                if not w:
                    return
                if bad_source_id:
                    meta = dict(w.meta_json or {})
                    pc = meta.get("provider_streams_cache")
                    if isinstance(pc, dict) and isinstance(pc.get("entries"), list):
                        kept = [e for e in pc["entries"] if str(e.get("source_id") or "") != bad_source_id]
                        if len(kept) != len(pc["entries"]):
                            pc = dict(pc)
                            pc["entries"] = kept
                            meta["provider_streams_cache"] = pc
                            w.meta_json = meta
                            s.commit()
                            clear_resolve_cache(wid_hex)
                if force_full_refresh:
                    resolve_streams_for_work(s, w, episode=None, force_refresh=True)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name="vl-cache-heal").start()


def pick_healthy_stream_url(
    session,
    work: Work,
    preferred_stream_key: str = "",
    episode: Optional[Episode] = None,
    client_identity: Optional[Dict[str, str]] = None,
    req_host: str = "",
) -> Optional[str]:
    """四级缓存失效自愈取流（302 模式）：
    ① 同服换备用节点重试 → ② 跨服秒切健康缓存线 → ③ 缓存全失自动触发一次实时全服重查 → ④ 404 后台静默修缓存。
    """
    if preferred_stream_key:
        u0 = lookup_stream_url(preferred_stream_key)
        if u0:
            ok0, code0 = _probe_stream_url_status(preferred_stream_key, u0, client_identity=client_identity, req_host=req_host)
            if ok0:
                return u0
            meta0 = lookup_stream_meta(preferred_stream_key)
            if code0 in (404, 410) and meta0.get("source_id"):
                schedule_bg_cache_heal(work.work_id, str(meta0["source_id"]), force_full_refresh=True)
            elif meta0.get("source_id") and meta0.get("remote_item_id"):
                # 第 1 级：同服切换其他启用线路重试
                for alt_base, alt_url in _same_provider_alt_urls(
                    session,
                    str(meta0["source_id"]),
                    str(meta0["remote_item_id"]),
                    str(meta0.get("remote_media_source_id") or ""),
                    str(meta0.get("container") or "mkv"),
                    str(meta0.get("provider_base_url") or ""),
                ):
                    ok_alt, _ = _probe_stream_url_status(f"{preferred_stream_key}@{alt_base}", alt_url, client_identity=client_identity, req_host=req_host)
                    if ok_alt:
                        return alt_url

    def _try_streams(streams: List[Dict[str, Any]], allow_heal: bool) -> Optional[str]:
        ordered = sorted(streams, key=lambda st: 0 if st["stream_key"] == preferred_stream_key else 1)
        for st in ordered:
            sk = st["stream_key"]
            u = lookup_stream_url(sk)
            if not u:
                continue
            ok, code = _probe_stream_url_status(sk, u, client_identity=client_identity, req_host=req_host)
            if ok:
                return u
            sid = str(st.get("source_id") or "")
            if code in (404, 410):
                if allow_heal and sid and sid != "custom":
                    schedule_bg_cache_heal(work.work_id, sid, force_full_refresh=False)
            else:
                # 第 1 级：节点超时/5xx 时尝试同服备用线路
                for alt_base, alt_url in _same_provider_alt_urls(
                    session,
                    sid,
                    str(st.get("remote_item_id") or ""),
                    str(st.get("remote_media_source_id") or ""),
                    str(st.get("container") or "mkv"),
                    str(st.get("provider_base_url") or ""),
                ):
                    ok_alt, _ = _probe_stream_url_status(f"{sk}@{alt_base}", alt_url, client_identity=client_identity, req_host=req_host)
                    if ok_alt:
                        return alt_url
                if sid and sid != "custom":
                    record_provider_failure(sid, f"Stream preflight failed ({code})")
        return None

    res = resolve_streams_for_work(session, work, episode=episode, force_refresh=False, client_identity=client_identity)
    streams = list(res.get("streams") or [])
    hit = _try_streams(streams, allow_heal=True)
    if hit:
        return hit

    # 第 3 级：若来自缓存且全部失效，自动触发一次实时全服重查并覆写 30 天缓存
    if res.get("cached"):
        fresh = resolve_streams_for_work(session, work, episode=episode, force_refresh=True, client_identity=client_identity)
        fresh_streams = list(fresh.get("streams") or [])
        hit2 = _try_streams(fresh_streams, allow_heal=False)
        if hit2:
            return hit2
        if fresh_streams:
            return lookup_stream_url(fresh_streams[0]["stream_key"])

    return lookup_stream_url(streams[0]["stream_key"]) if streams else None


def ordered_stream_candidates(
    session,
    work: Work,
    preferred_stream_key: str = "",
    episode: Optional[Episode] = None,
    client_identity: Optional[Dict[str, str]] = None,
    force_refresh: bool = False,
) -> List[Tuple[str, str, Dict[str, Any]]]:
    """代理转发候选链（含第 1 级同服备用节点自动拼接 + 第 2 级跨服顺序故障切换）。
    返回 (stream_key, 服务端取流地址, meta)；不向播放器暴露供源地址与凭据。
    """
    out: List[Tuple[str, str, Dict[str, Any]]] = []
    seen_urls = set()

    def _push(key: str, url: str, meta: Dict[str, Any]) -> None:
        if not url or url in seen_urls:
            return
        seen_urls.add(url)
        out.append((key, url, meta))

    def _add_with_same_server_alts(key: str) -> None:
        if not key:
            return
        meta = lookup_stream_meta(key)
        url = str(meta.get("proxy_url") or lookup_stream_url(key) or "")
        if url:
            _push(key, url, meta)
        # 第 1 级自愈：紧跟主节点追加同服其他启用备用线路
        sid = str(meta.get("source_id") or "")
        if sid and sid != "custom" and meta.get("remote_item_id"):
            for alt_base, alt_url in _same_provider_alt_urls(
                session,
                sid,
                str(meta["remote_item_id"]),
                str(meta.get("remote_media_source_id") or ""),
                str(meta.get("container") or "mkv"),
                str(meta.get("provider_base_url") or ""),
                for_proxy=True,
            ):
                _push(f"{key}@{alt_base}", alt_url, {**meta, "provider_base_url": alt_base})

    if not force_refresh:
        _add_with_same_server_alts(preferred_stream_key)
    try:
        res = resolve_streams_for_work(
            session, work, episode=episode, force_refresh=force_refresh, client_identity=client_identity
        )
        streams = list(res.get("streams") or [])
    except Exception:
        streams = []
    for st in sorted(streams, key=lambda x: 0 if x.get("stream_key") == preferred_stream_key else 1):
        _add_with_same_server_alts(str(st.get("stream_key") or ""))
    return out


def _now_ts() -> float:
    return time.time()


def _prune_caches() -> None:
    now = _now_ts()
    if len(_RESOLVE_CACHE) > 400:
        for k in [k for k, (exp, _) in _RESOLVE_CACHE.items() if exp < now]:
            _RESOLVE_CACHE.pop(k, None)
    if len(_STREAM_URL_REGISTRY) > 2000:
        for k in [k for k, (exp, _, _) in _STREAM_URL_REGISTRY.items() if exp < now]:
            _STREAM_URL_REGISTRY.pop(k, None)
    # HLS 分片代理键会批量产生：硬上限防内存膨胀，超限淘汰队首（命中续期移到队尾，即 LRU 最久未用）
    while len(_STREAM_URL_REGISTRY) > 8000:
        _STREAM_URL_REGISTRY.pop(next(iter(_STREAM_URL_REGISTRY)), None)
    # 按需去重表只增不删会单调增长：清掉超过去重窗口 2 倍的过期项
    if len(_ON_DEMAND_LAST) > 512:
        _cut = now - ON_DEMAND_DEDUP_SECONDS * 2
        for k in [k for k, ts in _ON_DEMAND_LAST.items() if ts < _cut]:
            _ON_DEMAND_LAST.pop(k, None)


def clear_resolve_cache(work_id_hex: str = "") -> None:
    if not work_id_hex:
        _RESOLVE_CACHE.clear()
        clear_route_lookup_cache()
        return
    for k in [k for k in _RESOLVE_CACHE if k[0] == work_id_hex]:
        _RESOLVE_CACHE.pop(k, None)


def _register_stream_url(stream_key: str, direct_url: str, meta: Dict[str, Any]) -> bool:
    """登记代理键（P1-1）：上游为云元数据/链路本地/内嵌账号密码
    一律不登记（返回 False，调用方 lookup 落空自动跳过该候选）；
    meta.proxy_url 是实际取流地址，同样校验。"""
    from .outbound import validate_stream_upstream_url

    try:
        validate_stream_upstream_url(direct_url)
        _proxy_url = str((meta or {}).get("proxy_url") or "")
        if _proxy_url:
            validate_stream_upstream_url(_proxy_url)
    except ValueError:
        _STREAM_URL_REGISTRY.pop(stream_key, None)
        return False
    _prune_caches()
    # v3.5.23 代理键绑定登记时空间：StreamProxy 入口跨空间使用 404，
    # 常规 token 拿到 AV 代理键也不能取流（选线校验空间归属）
    meta = dict(meta or {})
    if not meta.get("vl_mode"):
        try:
            meta["vl_mode"] = get_emby_mode_override() or ""
        except Exception:
            meta["vl_mode"] = ""
    if not meta["vl_mode"]:
        # 后台无空间上下文重登记不得洗掉已绑定空间
        _prev = _STREAM_URL_REGISTRY.get(stream_key)
        if _prev and (_prev[2] or {}).get("vl_mode"):
            meta["vl_mode"] = _prev[2]["vl_mode"]
    # 重登记同一键时移到队尾，配合 _prune_caches 的队首淘汰即 LRU
    _STREAM_URL_REGISTRY.pop(stream_key, None)
    _STREAM_URL_REGISTRY[stream_key] = (_now_ts() + TOKEN_TTL_SECONDS, direct_url, meta)
    return True


def _touch_stream_key(stream_key: str) -> Optional[Tuple[float, str, Dict[str, Any]]]:
    """命中即滑动续期并移到队尾（v2.4.50）。

    HLS 清单一次性注册全部分片键，固定 2 小时过期 + 8000 上限 FIFO 淘汰
    会让长片/暂停续播中途分片 404；正在播的键每次命中都续期并成为
    最近使用，淘汰只落到真正闲置的旧键。过期键照常清除不复活。"""
    rec = _STREAM_URL_REGISTRY.pop(stream_key, None)
    if not rec:
        return None
    exp, url, meta = rec
    now = _now_ts()
    if exp < now:
        return None
    rec = (now + TOKEN_TTL_SECONDS, url, meta)
    _STREAM_URL_REGISTRY[stream_key] = rec
    return rec


def lookup_stream_url(stream_key: str) -> Optional[str]:
    rec = _touch_stream_key(stream_key)
    return rec[1] if rec else None


def lookup_stream_meta(stream_key: str) -> Dict[str, Any]:
    rec = _touch_stream_key(stream_key)
    if not rec:
        return {}
    return dict(rec[2] or {})


def register_proxy_url(upstream_url: str, meta: Optional[Dict[str, Any]] = None, prefix: str = "px") -> str:
    """把供源真实地址（含凭据）登记为不透明代理键，播放器只拿到虚拟服地址。

    P1-1：云元数据/链路本地/内嵌账号密码的上游抛 ValueError 拒绝登记，
    调用方（HLS 改写/302 护栏）须处理，不得回退直连原地址。"""
    from .outbound import validate_stream_upstream_url

    validate_stream_upstream_url(upstream_url)
    key = f"{prefix}_" + uuid.uuid4().hex[:24]
    if not _register_stream_url(key, upstream_url, dict(meta or {})):
        raise ValueError("上游地址指向云元数据/链路本地或内嵌凭据，已拒绝登记")
    return key


def cached_streams_for_work(
    work_id_hex: str,
    season_num: int = -1,
    episode_num: int = -1,
    session=None,
    work: Optional[Work] = None,
) -> List[Dict[str, Any]]:
    """列表接口用：优先读内存热缓存，重启冷态直通 30 天 DB 持久化缓存（0 外服请求秒出）。"""
    now = _now_ts()
    best: List[Dict[str, Any]] = []
    best_exp = 0.0
    for (wid, sn, en, _sig), entry in list(_RESOLVE_CACHE.items()):
        if wid == work_id_hex and sn == season_num and en == episode_num:
            if str(_sig or "").endswith(":all"):
                continue  # C13：列表默认展示遵循纯无码过滤，不串读 include_all_av_versions 缓存
            exp = entry[0]
            streams = entry[1]
            if exp > now and exp > best_exp:
                best, best_exp = list(streams or []), exp
    if best:
        return best
    if session is not None and work is not None and season_num == -1 and episode_num == -1:
        # v3.5.26 列表批量调用早退：无 DB 缓存标记的作品不查
        # provider 设置/源列表（列表 50 条逐部查设置拖慢载荷）
        _meta_pc = work.meta_json if isinstance(work.meta_json, dict) else {}
        if not isinstance(_meta_pc.get("provider_streams_cache"), dict):
            return []
        ps = get_provider_settings(session)
        all_provs = list_provider_sources(session)
        is_av = _is_av_work(work)
        providers = [
            p for p in all_provs
            if p["provider_enabled"] and p["configured"] and work_matches_provider_scope(work, p.get("category_scope") or ["all"], p.get("default_sync_domain", ""))
        ]
        providers_by_id = {p["source_id"]: p for p in providers}
        hydrated = _try_hydrate_from_db_cache(
            session, work, providers_by_id, "", int(ps.get("cache_days") or 30), int(ps.get("missing_cache_days") or 7), None, ignore_sig=True
        )
        if hydrated:
            meta = work.meta_json if isinstance(work.meta_json, dict) else {}
            pref_key = str(meta.get("preferred_stream_key") or "")
            combined = hydrated + _custom_backup_streams(work)
            if is_av:
                av_ctx = _work_av_context(session, work)
                combined = _local_av_base_streams(session, work, av_ctx) + combined
                combined = sort_streams(combined, ps["sort_strategy"], ps.get("sort_chain") or [], pref_key, is_av=True)
                combined, _, _ = _apply_av_pure_filter(combined, is_uncensored_work=av_ctx["is_uncensored_work"], include_all=False)
            else:
                combined = sort_streams(combined, ps["sort_strategy"], ps.get("sort_chain") or [], pref_key)
            _annotate_stream_display(combined, pref_key)
            return combined
    return []


def normalize_source_lines(cfg: Dict[str, Any], base_url: str = "") -> List[Dict[str, Any]]:
    """每台服的多条线路：config_json['lines']=[{id,url,enabled,name,note}]。
    name 为用户自定义线路名（v2.4.39，同步播放器显示）；旧数据只有 note，
    读时 name 回退 note、写时两者同步，兼容存量不改表结构。
    无 lines 时由 base_url + 旧 backup_endpoints 合成（兼容旧数据，不改表结构）。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    raw = cfg.get("lines")
    out: List[Dict[str, Any]] = []
    seen = set()
    if isinstance(raw, list) and raw:
        items = raw
    else:
        items = []
        if base_url:
            items.append({"url": base_url, "enabled": True, "note": "主线路"})
        for bu in (cfg.get("backup_endpoints") or []):
            items.append({"url": bu, "enabled": True, "note": "备用线路"})
    for it in items:
        if isinstance(it, str):
            it = {"url": it}
        if not isinstance(it, dict):
            continue
        url = str(it.get("url") or "").strip().rstrip("/")
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        line_name = str(it.get("name") or it.get("note") or "").strip()[:80]
        out.append({
            "id": str(it.get("id") or hashlib.md5(url.encode("utf-8")).hexdigest()[:10]),
            "url": url,
            "enabled": bool(it.get("enabled", True)),
            "name": line_name,
            "note": line_name,
            "latency_ms": it.get("latency_ms"),
            "test_status": it.get("test_status"),
            "test_error": it.get("test_error"),
            # 每线代理规则（v2.4.69 哥哥定稿）：默认 direct 只直连，
            # 存量无 route_mode 一律 direct；route_used=最近实际路径
            "route_mode": _route.normalize_route_mode(it.get("route_mode")),
            "route_used": str(it.get("route_used") or ""),
        })
    return out


def enabled_line_urls(cfg: Dict[str, Any], base_url: str = "") -> List[str]:
    return [x["url"] for x in normalize_source_lines(cfg, base_url) if x["enabled"]]


def line_mode_for_base(src: Source, base_url: str) -> str:
    cfg = src.config_json if isinstance(src.config_json, dict) else {}
    target = str(base_url or "").rstrip("/")
    for ln in normalize_source_lines(cfg, src.base_url or ""):
        if ln["url"] == target:
            return ln["route_mode"]
    return "direct"


def line_route_key(source_id: str, line_url: str) -> str:
    """恢复切回状态机键：同服同线跨请求共享冷却状态。"""
    return f"{source_id}|{str(line_url or '').rstrip('/')}"


def _overlay_route_state(source_id: str, lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把进程内最新实际路径/冷却状态叠加到线路列表（测速写回的 route_used 为底）。"""
    for ln in lines:
        st = _route.route_state_for(line_route_key(source_id, ln.get("url") or ""),
                                     ln.get("url") or "", ln.get("route_mode") or "direct")
        if st.get("route_used"):
            ln["route_used"] = st["route_used"]
        for k in ("route_current", "route_fail_count", "route_cooldown_until",
                  "route_next_probe_in_seconds"):
            if k in st:
                ln[k] = st[k]
    return lines


_ROUTE_LOOKUP_CACHE: Dict[str, Any] = {"at": 0.0, "rows": []}


def clear_route_lookup_cache() -> None:
    _ROUTE_LOOKUP_CACHE["at"] = 0.0
    _ROUTE_LOOKUP_CACHE["rows"] = []


def route_mode_for_url(url: str, session=None) -> Tuple[str, str]:
    """按线路 URL 前缀匹配该线 route_mode（最长匹配优先），返回 (mode, route_key)。

    播放代理/取流预检只有上游 URL、没有线路上下文时用；匹配不到
    （如 HLS 分片 CDN 域名）按默认 direct（无全局默认代理）。
    """
    target = str(url or "").strip()
    if not target or _route.is_forced_direct(target):
        return "direct", ""
    now = _now_ts()
    if session is None and now - float(_ROUTE_LOOKUP_CACHE["at"] or 0) < 30:
        rows = _ROUTE_LOOKUP_CACHE["rows"]
    else:
        rows = []
        own = session is None
        sess = session
        if own:
            from ..db.session import Session as _Session
            sess = _Session()
        try:
            for r in sess.scalars(select(Source)).all():
                if not _is_emby_kind(r.kind):
                    continue
                cfg = r.config_json if isinstance(r.config_json, dict) else {}
                for ln in normalize_source_lines(cfg, r.base_url or ""):
                    rows.append((ln["url"], ln["route_mode"], str(r.source_id)))
        except Exception:
            rows = []
        finally:
            if own:
                sess.close()
        if session is None:
            _ROUTE_LOOKUP_CACHE["at"] = now
            _ROUTE_LOOKUP_CACHE["rows"] = rows
    best: Optional[Tuple[str, str, str]] = None
    for line_url, mode, sid in rows:
        if target == line_url or target.startswith(line_url + "/"):
            if best is None or len(line_url) > len(best[0]):
                best = (line_url, mode, sid)
    if best is None:
        return "direct", ""
    return best[1], line_route_key(best[2], best[0])



def _source_credentials(src: Source, *, allow_disabled_lines: bool = False) -> Tuple[str, str, str, str]:
    """解析 Emby 源的 (base_url, token, user_id, public_url)，不对外泄露。

    C10 契约：播片选线遵循已启用线路（全部禁用则 base=""）；进度/收藏/历史同步
    传 allow_disabled_lines=True，在播片线路全禁用时回退 src.base_url 或首条配置线。
    """
    cfg = src.config_json if isinstance(src.config_json, dict) else {}
    raw_base = (src.base_url or "").strip().rstrip("/")
    base = raw_base
    _enabled = enabled_line_urls(cfg, base)
    if _enabled:
        # v2.4.74 默认走测速缓存最快线（搜索/同步/直链基址同口径）
        base = _pstats.ranked_line_urls(str(src.source_id), _enabled)[0]
    elif isinstance(cfg.get("lines"), list) and cfg.get("lines"):
        if allow_disabled_lines:
            first_line = next(
                (str(ln.get("url") or "").strip().rstrip("/")
                 for ln in cfg.get("lines") if isinstance(ln, dict) and str(ln.get("url") or "").strip()),
                "",
            )
            base = raw_base or first_line
        else:
            base = ""  # 线路全禁用：该服不参与播片选线
    from .provider_credentials import resolve_access_token
    tok = resolve_access_token(cfg)
    uid = str(cfg.get("user_id") or "").strip()
    if src.secret_ref == "env:EMBY_NEW_APIKEY" or (not tok and src.name == config.SOURCE_NAME):
        if not base:
            base = config.EMBY_NEW_HOST.rstrip("/")
        if not tok:
            tok = config.EMBY_NEW_APIKEY
    pub = str(cfg.get("public_url") or "").strip().rstrip("/") or base
    return base, tok, uid, pub


def _is_emby_kind(kind: str) -> bool:
    return kind in ("emby", "emby_favorites", "emby_provider")


def list_provider_sources(session) -> List[Dict[str, Any]]:
    """列出所有可作为播放线路的 Emby 服务器（按用户设定的线路优先级排好序，不含密钥）。"""
    rows = session.scalars(select(Source)).all()
    emby_rows = [r for r in rows if _is_emby_kind(r.kind)]

    def sort_key(r: Source) -> Tuple[int, int, str]:
        cfg = r.config_json if isinstance(r.config_json, dict) else {}
        prio = cfg.get("provider_priority")
        if prio is None:
            prio = 1 if r.kind == "emby" else (20 if r.kind == "emby_provider" else 50)
        return (int(prio), 0 if r.kind == "emby" else 1, r.name)

    emby_rows.sort(key=sort_key)
    # v2.4.65 异常线路计数：启用线路最近实测非 ok 的条数（供源池行红色徽标）
    _line_states = {}
    try:
        for _r in session.scalars(select(ProviderLineStatus)).all():
            _line_states.setdefault(str(_r.source_id), {})[_r.line_key] = _r.last_category or ""
    except Exception:
        _line_states = {}
    out: List[Dict[str, Any]] = []
    for idx, r in enumerate(emby_rows, start=1):
        cfg = r.config_json if isinstance(r.config_json, dict) else {}
        default_en = r.kind in ("emby", "emby_provider")
        enabled = bool(cfg.get("provider_enabled", default_en))
        base, tok, _, pub = _source_credentials(r)
        role_label = {
            "emby": "全量主源",
            "emby_provider": "纯供源池",
            "emby_favorites": "供源池（旧仅拉收藏）",
        }.get(r.kind, r.kind)
        out.append(
            {
                "source_id": str(r.source_id),
                "name": display_source_name(r),
                "line_name": line_source_name(r),
                "custom_name": source_custom_name(r),
                "kind": r.kind,
                "role": str(getattr(r, "role", "") or ""),
                "default_sync_domain": str(getattr(r, "default_sync_domain", "film") or "film"),
                "role_label": role_label,
                "base_url": base,
                "public_url": str(cfg.get("public_url") or ""),
                "effective_public_url": pub,
                "needs_public_url": ("host.docker.internal" in pub or "127.0.0.1" in pub or "localhost" in pub),
                "configured": bool(base and tok),
                "provider_enabled": enabled,
                "provider_priority": int(cfg.get("provider_priority", idx * 10)),
                "rank": idx,
                "health": "cooldown" if is_provider_in_cooldown(str(r.source_id)) else (r.health_status or "unknown"),
                "in_cooldown": is_provider_in_cooldown(str(r.source_id)),
                "backup_endpoint_count": max(0, len(enabled_line_urls(cfg, r.base_url or "")) - 1),
                "lines": _overlay_route_state(str(r.source_id), normalize_source_lines(cfg, r.base_url or "")),
                "line_count": len(normalize_source_lines(cfg, r.base_url or "")),
                "enabled_line_count": len(enabled_line_urls(cfg, r.base_url or "")),
                "bad_line_count": sum(1 for _ln in normalize_source_lines(cfg, r.base_url or "")
                                      if _ln.get("enabled") and (_c := _line_states.get(str(r.source_id), {}).get(
                                          hashlib.md5(str(_ln.get("url") or "").rstrip("/").encode("utf-8")).hexdigest()[:10], ""))
                                      and _c != "ok"),
                "category_scope": normalize_category_scope(cfg.get("category_scope")),
                "last_latency_ms": cfg.get("last_latency_ms"),
                "last_error": r.last_error or "",
                "username": str(cfg.get("username") or ""),
                "has_saved_password": bool(str(cfg.get("password_enc") or "").strip()),
                "remote_server_name": str(cfg.get("remote_server_name") or ""),
                # v2.5.31 每服播放进度同步开关（与接入列表同口径）
                "progress_sync": bool(cfg["progress_sync"]) if isinstance(cfg.get("progress_sync"), bool) else (r.name == config.SOURCE_NAME),
            }
        )
    return out


def _res_score(height: int) -> int:
    if height >= 2000:
        return 4
    if height >= 1000:
        return 3
    if height >= 700:
        return 2
    return 1 if height > 0 else 0


def _hdr_score(dynamic_range: str, file_name: str) -> int:
    dr = (dynamic_range or "").upper()
    fn = (file_name or "").upper()
    if "DV" in dr or "DOVI" in dr or "DOLBY" in dr or ".DV." in fn or "DOVI" in fn:
        return 3
    if "HDR" in dr or "HDR" in fn:
        return 2
    return 1


def _source_type_score(file_name: str, container: str, height: int = 0) -> int:
    """片源档位（选片定稿）：uhd_remux8 remux7 uhd_bluray6 bluray5 WEB-DL4 WEBRip3 HDTV2 DVD1 未知0。
    Remux/Blu-ray 仅 2160p 算 uhd 档。"""
    fn = (file_name or "").upper()
    ct = (container or "").lower()
    uhd = int(height or 0) >= 2000 or "2160" in fn or "4K" in fn or "UHD" in fn
    if ct == "iso" or "BDMV" in fn or "REMUX" in fn:
        return 8 if uhd else 7
    if "BLURAY" in fn or "BLU-RAY" in fn or "BDRIP" in fn or "BDREMUX" in fn:
        return 6 if uhd else 5
    if "WEB-DL" in fn or "WEBDL" in fn:
        return 4
    if "WEBRIP" in fn or "WEB-RIP" in fn:
        return 3
    if "HDTV" in fn:
        return 2
    if "DVD" in fn:
        return 1
    return 0


def _hq_score(file_name: str) -> int:
    """高码标记：HQ/高码/EDR/60fps/HFR/高帧率统一一个 HQ 档，排 10bit 前（选片定稿）。"""
    fn = (file_name or "").upper()
    return 1 if any(k in fn for k in ("HQ", "高码", "EDR", "60FPS", "60 FPS", "HFR", "高帧率")) else 0


BITRATE_CAP = 100_000_000  # 码率上限 100Mbps：上限内越高越好，超限降级（防超带宽卡顿）


def _bitrate_key(bitrate: int):
    br = int(bitrate or 0)
    return (1 if br > BITRATE_CAP else 0, -min(br, BITRATE_CAP))


def _availability_score(st) -> int:
    """可用性：在线可播+精确集=2，未知（自定义备用/缓存未核）=1，离线/熔断/非精确集=0。
    供源服实时查询只返回精确集且熔断服不返回线路；缓存线路按当前熔断状态降级。"""
    if st.get("exact_episode") is False or st.get("available") is False or st.get("online") is False:
        return 0
    sid = str(st.get("source_id") or "")
    if sid and sid != "custom" and is_provider_in_cooldown(sid):
        return 0
    if st.get("is_custom_backup") or sid == "custom":
        return 1
    return 2


def _subtitle_score(st) -> int:
    s = str(st.get("subtitle_summary") or "")
    if any(k in s for k in ("中文", "简体", "繁体", "Chinese", "CHINESE", "ZHO", "CHI")):
        return 2
    return 1 if s.strip() else 0


def _audio_score(st) -> int:
    s = str(st.get("audio_summary") or "")
    if not s.strip():
        return 0
    return 2 if any(k in s.upper() for k in ("ATMOS", "DTS", "TRUEHD", "7.1", "5.1")) else 1


def _codec_score(st) -> int:
    c = str(st.get("video_codec") or "").upper()
    if c in ("HEVC", "H265", "X265", "AV1"):
        return 2
    if c in ("H264", "X264", "AVC"):
        return 1
    return 0


def _quality_score(height: int, dynamic_range: str, file_name: str, bitrate: int) -> Tuple[int, int, int]:
    """保留兼容的综合画质分。"""
    return (
        _res_score(height) * 100 + _hdr_score(dynamic_range, file_name) * 15 + _source_type_score(file_name, "") * 5,
        int(bitrate or 0),
        int(height or 0),
    )


def _fmt_size(size_bytes: int) -> str:
    if not size_bytes:
        return ""
    if size_bytes >= 1024 ** 3:
        return f"{size_bytes / (1024 ** 3):.1f} GB"
    return f"{size_bytes / (1024 ** 2):.0f} MB"


def _extract_ms_summary(ms: Dict[str, Any]) -> Dict[str, Any]:
    streams = ms.get("MediaStreams") or []
    height = 0
    width = 0
    vcodec = ""
    dr = "SDR"
    audios: List[str] = []
    subs: List[str] = []
    for st in streams:
        if not isinstance(st, dict):
            continue
        stype = str(st.get("Type") or "")
        if stype == "Video" and height == 0:
            height = int(st.get("Height") or 0)
            width = int(st.get("Width") or 0)
            vcodec = str(st.get("Codec") or "").upper()
            vr = str(st.get("VideoRange") or "")
            vrt = str(st.get("VideoRangeType") or "")
            combo = f"{vr} {vrt} {st.get('DisplayTitle') or ''}".upper()
            if "DOVI" in combo or "DOLBY" in combo:
                dr = "DV"
            elif "HDR" in combo:
                dr = "HDR"
        elif stype == "Audio" and len(audios) < 3:
            lang = str(st.get("Language") or st.get("DisplayLanguage") or "").upper()
            codec = str(st.get("Codec") or "").upper()
            ch = str(st.get("ChannelLayout") or "")
            label = " ".join(x for x in (lang, codec, ch) if x)
            if label:
                audios.append(label)
        elif stype == "Subtitle" and len(subs) < 4:
            lang = str(st.get("DisplayLanguage") or st.get("Language") or "").strip()
            if lang and lang not in subs:
                subs.append(lang)
    res_label = f"{height}p" if height > 0 else ""
    if height >= 2000:
        res_label = "2160p"
    elif height >= 1000:
        res_label = "1080p"
    elif height >= 700:
        res_label = "720p"
    def _default_idx(stype: str, raw_key: str) -> int:
        raw = ms.get(raw_key)
        if isinstance(raw, int):
            return raw
        first = -1
        for st in streams:
            if isinstance(st, dict) and str(st.get("Type") or "") == stype:
                idx = int(st.get("Index") or 0)
                if first < 0:
                    first = idx
                if st.get("IsDefault"):
                    return idx
        return first if stype == "Audio" else -1

    _path = str(ms.get("Path") or "")
    fname = str(ms.get("Name") or _path or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    _pl = _path.lower()
    if _pl.endswith(".strm") or _pl.startswith(("http://", "https://")) or any(k in _path for k in ("网盘", "夸克", "阿里云盘")):
        storage_kind = "网盘"
    elif _path.startswith(("/", "\\")) or (len(_path) > 2 and _path[1] == ":"):
        storage_kind = "本地"
    else:
        storage_kind = ""  # 判断不了不标不猜（哥哥定）
    q_parts = [x for x in (res_label, dr if dr != "SDR" else "", vcodec) if x]
    return {
        "media_source_id": str(ms.get("Id") or ""),
        "file_name": fname,
        "container": str(ms.get("Container") or "mkv").lower(),
        "size_bytes": int(ms.get("Size") or 0),
        "bitrate": int(ms.get("Bitrate") or 0),
        "runtime_ticks": int(ms.get("RunTimeTicks") or 0),
        "width": width,
        "height": height,
        "video_codec": vcodec,
        "dynamic_range": dr,
        "quality_label": " ".join(q_parts) or "标清",
        "storage_kind": storage_kind,
        "audio_summary": " / ".join(audios),
        "subtitle_summary": " / ".join(subs),
        "media_streams": streams,
        "supports_transcoding": bool(ms.get("SupportsTranscoding", True)),
        "transcoding_sub_protocol": str(ms.get("TranscodingSubProtocol") or "hls"),
        "transcoding_container": str(ms.get("TranscodingContainer") or "ts"),
        "default_audio_stream_index": _default_idx("Audio", "DefaultAudioStreamIndex"),
        "default_subtitle_stream_index": _default_idx("Subtitle", "DefaultSubtitleStreamIndex"),
    }


_UNCENSORED_AV_CATEGORIES = frozenset({"原生无码", "无码流出", "无码破解"})


def _is_av_work(work: Work) -> bool:
    return (
        str(getattr(work, "classification_state", "") or "") == "av"
        or str(getattr(work, "primary_category", "") or "") == "AV"
    )


def _norm_av_code_cmp(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(code or "").strip().upper())


def _extract_av_codes_from_text(text: str) -> List[str]:
    """从远程 Emby 条目名称或路径提取标准主番号（严格复用 identity 解析规则，绝不模糊匹配）。"""
    from app.domain.av.identity import (
        _CARIB_HEYZO_RE,
        _COMPACT_CODE_RE,
        _FC2_RE,
        _JP_DATE_CODE_RE,
        _NON_CODE_PREFIXES,
        _SINGLE_ALPHA_CODE_RE,
        _STD_CODE_RE,
        normalize_av_code,
    )

    s = str(text or "").strip()
    if not s:
        return []
    found: List[str] = []

    def _add(c: str) -> None:
        cu = str(c or "").strip().upper()
        if cu and cu not in found:
            found.append(cu)

    for m in _FC2_RE.finditer(s):
        _add(f"FC2-PPV-{m.group(1)}")
        _add(f"FC2-{m.group(1)}")
    for m in _CARIB_HEYZO_RE.finditer(s):
        _add(f"{m.group(1).upper().replace('_', '-')}-{m.group(2).upper().replace('_', '-')}")
    for m in _SINGLE_ALPHA_CODE_RE.finditer(s):
        norm_c, aliases = normalize_av_code(m.group(1), m.group(2))
        _add(norm_c)
        for al in aliases:
            _add(al)
    for m in _STD_CODE_RE.finditer(s):
        pref = m.group(1).upper()
        if pref in _NON_CODE_PREFIXES or pref.isdigit():
            continue
        norm_c, aliases = normalize_av_code(pref, m.group(2))
        _add(norm_c)
        for al in aliases:
            _add(al)
    for m in _COMPACT_CODE_RE.finditer(s):
        pref = m.group(1).upper()
        if pref in _NON_CODE_PREFIXES or pref.isdigit():
            continue
        norm_c, aliases = normalize_av_code(pref, m.group(2))
        _add(norm_c)
        for al in aliases:
            _add(al)
    for m in _JP_DATE_CODE_RE.finditer(s):
        _add(f"{m.group(1)}-{m.group(2)}")
    return found


def _av_item_matches_codes(item: Dict[str, Any], target_codes: List[str]) -> bool:
    if not target_codes:
        return False
    target_norm = {_norm_av_code_cmp(c) for c in target_codes if _norm_av_code_cmp(c)}
    if not target_norm:
        return False
    blobs = [
        str(item.get("Name") or ""),
        str(item.get("OriginalTitle") or ""),
        str(item.get("Path") or ""),
    ]
    for ms in (item.get("MediaSources") or []):
        if isinstance(ms, dict):
            blobs.append(str(ms.get("Path") or ""))
            blobs.append(str(ms.get("Name") or ""))
    for b in blobs:
        if not b:
            continue
        for c in _extract_av_codes_from_text(b):
            if _norm_av_code_cmp(c) in target_norm:
                return True
    return False


def _classify_av_stream_attrs(
    text_blob: str,
    *,
    censor_hint: str = "",
    has_zh_hint: bool = False,
    height: int = 0,
    is_native_uncensored_work: bool = False,
) -> Dict[str, Any]:
    """识别 AV 单条播放线路的版本特征（无码破解/LTX/流出/原生/有码/中字/VR/4K）。"""
    from app.domain.av.identity import _VR_TOKEN_RE, detect_version_attributes
    from app.domain.types import CensorEdition, ZhSubType

    blob = str(text_blob or "")
    edition, zh_sub, _ = detect_version_attributes(blob)
    is_ltx = bool(re.search(r"LTX", blob, re.I))
    is_vr = bool(_VR_TOKEN_RE.search(blob))

    if censor_hint in ("uncensored_cracked", "uncensored_leaked", "uncensored_native", "censored"):
        eff_censor = censor_hint
        if edition == CensorEdition.UNCENSORED_CRACKED:
            eff_censor = "uncensored_cracked"
        elif edition == CensorEdition.UNCENSORED_LEAKED and eff_censor != "uncensored_cracked":
            eff_censor = "uncensored_leaked"
    elif edition != CensorEdition.UNKNOWN:
        eff_censor = edition.value
    elif is_native_uncensored_work:
        eff_censor = "uncensored_native"
    else:
        eff_censor = "censored"

    has_zh = bool(has_zh_hint or zh_sub != ZhSubType.NONE)
    is_uncensored = eff_censor in ("uncensored_cracked", "uncensored_leaked", "uncensored_native")

    tags: List[str] = []
    if eff_censor == "uncensored_cracked":
        tags.append("无码破解·LTX" if is_ltx else "无码破解")
    elif eff_censor == "uncensored_leaked":
        tags.append("无码流出")
    elif eff_censor == "uncensored_native":
        tags.append("原生无码")
    else:
        tags.append("有码")
    if has_zh:
        tags.append("中字")
    if is_vr:
        tags.append("VR")
    if int(height or 0) >= 2000 or re.search(r"(?:^|[^0-9A-Z])(?:4K|2160P)(?=$|[^0-9A-Z])", blob, re.I):
        tags.append("4K")

    return {
        "av_censor": eff_censor,
        "av_is_uncensored": is_uncensored,
        "av_has_zh": has_zh,
        "av_is_ltx": is_ltx,
        "av_tags": tags,
    }


def _work_av_context(session, work: Work) -> Dict[str, Any]:
    from app.models.schema import AvWorkIdentifier, AvWorkMeta

    am = session.get(AvWorkMeta, work.work_id)
    primary_cat = str(getattr(am, "primary_av_category", "") or "")
    canonical_code = str(getattr(am, "canonical_code", "") or "").strip().upper()
    codes: List[str] = []

    def _push(val: str) -> None:
        v = str(val or "").strip().upper()
        if not v or v.startswith(("EPISODIC:", "WESTERN:")):
            return
        if v not in codes:
            codes.append(v)

    _push(canonical_code)
    try:
        idents = session.scalars(
            select(AvWorkIdentifier).where(AvWorkIdentifier.work_id == work.work_id)
        ).all()
        for idr in idents:
            if str(idr.id_type or "") in ("strict_code", "av_code", "code", "fc2"):
                _push(idr.id_value)
    except Exception:
        pass
    if canonical_code.startswith("FC2-PPV-"):
        _push("FC2-" + canonical_code[len("FC2-PPV-"):])

    return {
        "primary_av_category": primary_cat,
        "canonical_code": canonical_code,
        "codes": codes,
        "is_uncensored_work": primary_cat in _UNCENSORED_AV_CATEGORIES,
        "is_native_uncensored_work": primary_cat == "原生无码",
    }


def _local_av_base_streams(session, work: Work, av_ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
    """直接读取本地已入库 AV 基本盘（如 🔞Porn）全部 ResourceVersion 作为零延迟线路。"""
    from app.models.schema import ResourceVersion

    rows = session.execute(
        select(ResourceVersion, Source)
        .join(Source, Source.source_id == ResourceVersion.source_id)
        .where(
            ResourceVersion.work_id == work.work_id,
            Source.role == "owned_media",
            Source.enabled.is_(True),
            Source.playback_enabled.is_(True),
        )
    ).all()
    if not rows:
        return []
    out: List[Dict[str, Any]] = []
    for rv, src in rows:
        if str(rv.availability or "") != "current":
            continue
        fn = str(rv.file_name or "")
        sz = int(rv.size_bytes or 0)
        if sz <= 0 and "." not in fn:
            continue
        base, tok, uid, pub = _source_credentials(src)
        if not base or not tok or not rv.emby_item_id:
            continue
        cfg = src.config_json if isinstance(src.config_json, dict) else {}
        prio = int(cfg.get("provider_priority", 1) or 1)
        rid = str(rv.emby_item_id)
        ms_id = str(rv.media_source_id or rid)
        container = str(rv.container or "mp4").lower()
        if container == "strm" or not container:
            container = "mp4"
        qs = _stream_qs(ms_id, tok, uid)
        direct_url = f"{(pub or base).rstrip('/')}/emby/Videos/{rid}/stream.{container}?{qs}"
        proxy_url = f"{base.rstrip('/')}/emby/Videos/{rid}/stream.{container}?{qs}"
        skey = "pvs_" + hashlib.sha256(
            f"{src.source_id}|{rid}|{ms_id}".encode("utf-8")
        ).hexdigest()[:20]
        sname = plain_line_source_name(line_source_name(src))
        _register_stream_url(skey, direct_url, {
            "source_name": sname,
            "file_name": fn,
            "source_id": str(src.source_id),
            "remote_item_id": rid,
            "remote_media_source_id": ms_id,
            "provider_base_url": base,
            "container": container,
            "proxy_url": proxy_url,
        })
        h = int(rv.height or 0)
        if h <= 0:
            if re.search(r"(?:4K|2160P)", fn, re.I):
                h = 2160
            elif re.search(r"1080P", fn, re.I):
                h = 1080
        res_lbl = "2160p" if h >= 2000 else ("1080p" if h >= 1000 else (f"{h}p" if h > 0 else ""))
        vc = str(rv.video_codec or "").upper()
        q_lbl = " ".join(x for x in (res_lbl, vc) if x) or (rv.dynamic_range or "原盘")
        has_zh = str(getattr(rv, "zh_sub_type", "none") or "none") not in ("none", "unknown", "")
        av_attrs = _classify_av_stream_attrs(
            f"{fn} {work.canonical_title or ''}",
            censor_hint=str(getattr(rv, "censor_edition", "") or ""),
            has_zh_hint=has_zh,
            height=h,
            is_native_uncensored_work=bool(av_ctx.get("is_native_uncensored_work")),
        )
        out.append({
            "stream_key": skey,
            "source_id": str(src.source_id),
            "source_name": sname,
            "source_kind": "emby",
            "provider_priority": prio,
            "provider_rank": 0,
            "remote_item_id": rid,
            "matched_av_code": str(av_ctx.get("canonical_code") or ""),
            "remote_media_source_id": ms_id,
            "is_custom_backup": False,
            "line_note": "",
            "line_host": urllib.parse.urlparse(base).netloc,
            "provider_base_url": base,
            "media_source_id": ms_id,
            "file_name": fn,
            "container": container,
            "size_bytes": sz,
            "bitrate": int(rv.bitrate or 0),
            "runtime_ticks": 0,
            "width": int(rv.width or 0),
            "height": h,
            "video_codec": vc,
            "dynamic_range": str(rv.dynamic_range or "SDR"),
            "quality_label": q_lbl,
            "audio_summary": "",
            "subtitle_summary": "中字" if av_attrs["av_has_zh"] else "",
            "media_streams": [],
            "supports_transcoding": True,
            "transcoding_sub_protocol": "hls",
            "transcoding_container": "ts",
            "default_audio_stream_index": -1,
            "default_subtitle_stream_index": -1,
            **av_attrs,
        })
    return out


def _apply_av_pure_filter(
    streams: List[Dict[str, Any]],
    *,
    is_uncensored_work: bool,
    include_all: bool,
) -> Tuple[List[Dict[str, Any]], int, bool]:
    """无码纯净单向过滤：
    - 主分类为无码系（原生无码/无码流出/无码破解）且未点「显示全部」时，仅保留无码线路（+自定义备用）；
    - 仅当全网+本地连 1 条无码线路都找不到时，自动兜底保留可用有码源防断播（fallback=True）；
    - 有码作品默认展示全部线路（保留发现外服破解版的能力）。"""
    if not streams or not is_uncensored_work:
        return list(streams), 0, False
    uncensored = [
        s for s in streams
        if s.get("av_is_uncensored") or s.get("is_custom_backup")
    ]
    hidden_cnt = max(0, len(streams) - len(uncensored))
    if include_all:
        return list(streams), hidden_cnt, False
    if uncensored:
        return uncensored, hidden_cnt, False
    # 兜底：无码全无，回退展示有码可用源
    return list(streams), 0, True


def _query_provider_person_items(src: Source, person_name: str, limit: int = 60) -> List[Dict[str, Any]]:
    """C20 契约：向单个已启用 AV 供源服按标准 Emby /emby/Persons -> PersonIds 拉取女优库外作品。

    优先精确匹配 /emby/Persons?SearchTerm= 返回的 PersonId，再查 /emby[/Users/{uid}]/Items?PersonIds=
    （兼容 Movie,Video）；若该服 Persons 检索未命中，则回退 SearchTerm 关键词搜索。
    """
    kw = str(person_name or "").strip()
    if not kw or src is None:
        return []
    sid = str(src.source_id)
    if is_provider_in_cooldown(sid):
        return []
    _allowed, _why = _pstats.circuit_allows(sid)
    if not _allowed:
        return []
    base_url, token, user_id, _pub = _source_credentials(src, allow_disabled_lines=False)
    if not base_url or not token:
        return []
    mode = line_mode_for_base(src, base_url)
    rkey = line_route_key(sid, base_url)
    headers = {"X-Emby-Token": token, "Accept": "application/json"}
    uid_prefix = f"/Users/{user_id}" if user_id else ""
    cap = max(1, min(int(limit or 60), 100))
    fields = "Path,Overview,ProductionYear,PremiereDate,Studios,CommunityRating,ImageTags,OriginalTitle"

    def _get(path: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            resp, _used = _route.routed_request(
                "GET",
                f"{base_url}/emby{path}",
                route_mode=mode,
                route_key=rkey,
                headers=headers,
                params=params,
                timeout=8.0,
                follow_redirects=True,
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    items: List[Dict[str, Any]] = []
    # 1. 标准 Emby /emby/Persons?SearchTerm= 精确定位女优 Id
    pdata = _get("/Persons", {"SearchTerm": kw, "Limit": 12})
    person_id = ""
    if pdata:
        kw_low = kw.lower()
        p_cands = [x for x in (pdata.get("Items") or []) if isinstance(x, dict)]
        for pc in p_cands:
            pname = str(pc.get("Name") or "").strip().lower()
            if pname == kw_low and pc.get("Id"):
                person_id = str(pc["Id"])
                break
        if not person_id:
            for pc in p_cands:
                pname = str(pc.get("Name") or "").strip().lower()
                if (kw_low in pname or pname in kw_low) and pc.get("Id"):
                    person_id = str(pc["Id"])
                    break
    if person_id:
        idata = _get(
            f"{uid_prefix}/Items",
            {
                "PersonIds": person_id,
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Video",
                "Fields": fields,
                "SortBy": "PremiereDate,ProductionYear,SortName",
                "SortOrder": "Descending",
                "Limit": cap,
            },
        )
        if idata:
            items = [x for x in (idata.get("Items") or []) if isinstance(x, dict)]

    # 2. 若 Persons 未命中，退回 SearchTerm 兜底
    if not items:
        sdata = _get(
            f"{uid_prefix}/Items",
            {
                "SearchTerm": kw,
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Video",
                "Fields": fields,
                "Limit": cap,
            },
        )
        if sdata:
            items = [x for x in (sdata.get("Items") or []) if isinstance(x, dict)]

    out: List[Dict[str, Any]] = []
    for it in items:
        rec = dict(it)
        rec["_provider_source_id"] = sid
        out.append(rec)
    return out


# 兼容旧函数名引用
_query_provider_raw_search_items = _query_provider_person_items


def _query_single_emby_provider(
    provider: Dict[str, Any],
    base_url: str,
    token: str,
    user_id: str,
    public_url: str,
    backup_endpoints: List[Any],
    work_media_type: str,
    tmdb_id: str,
    imdb_id: str,
    title: str,
    year: Optional[int],
    season_num: Optional[int],
    episode_num: Optional[int],
    client_identity: Optional[Dict[str, str]] = None,
    fallback_device_id: str = "",
    av_codes: Optional[List[str]] = None,
    is_av: bool = False,
    is_native_uncensored_work: bool = False,
) -> Tuple[List[Dict[str, Any]], int, str]:
    """对单个 Emby 供源服实时查询可播线路（影视按 TMDB/IMDb 精确匹配；AV 按规范化主番号严格匹配并全量收拢多版本）。"""
    t0 = time.monotonic()
    if not base_url or not token:
        return [], 0, "未配置地址或凭据"
    sid = str(provider.get("source_id") or "")
    if sid and is_provider_in_cooldown(sid):
        return [], 0, "故障熔断冷却中（自动跳过）"
    # v2.4.53 token 失效持久熔断闸门（跨 app/worker）：401 连续 3 次熔断退避，
    # 到期半开单探针；旧逻辑把 401 当无资源吞掉并清冷却，失效 token 被每部作品狂刷。
    if sid:
        _allowed, _why = _pstats.circuit_allows(sid)
        if not _allowed:
            return [], 0, _why

    _lines_meta = provider.get("_lines_meta") or []
    _note_by_url = {str(x.get("url") or "").rstrip("/"): str(x.get("name") or x.get("note") or "") for x in _lines_meta if isinstance(x, dict)}
    _mode_by_url = {str(x.get("url") or "").rstrip("/"): _route.normalize_route_mode(x.get("route_mode")) for x in _lines_meta if isinstance(x, dict)}
    candidate_urls: List[Tuple[str, str, str, str]] = [(
        base_url.rstrip("/"), (public_url or base_url).rstrip("/"),
        _note_by_url.get(base_url.rstrip("/"), ""),
        _mode_by_url.get(base_url.rstrip("/"), "direct"))]
    for bu in (backup_endpoints or []):
        bu_s = str(bu.get("url") if isinstance(bu, dict) else bu or "").strip().rstrip("/")
        bu_note = str(bu.get("name") or bu.get("note") or "") if isinstance(bu, dict) else _note_by_url.get(bu_s, "")
        bu_mode = _route.normalize_route_mode(bu.get("route_mode")) if isinstance(bu, dict) else _mode_by_url.get(bu_s, "direct")
        if bu_s and bu_s.startswith(("http://", "https://")) and all(bu_s != x[0] for x in candidate_urls):
            candidate_urls.append((bu_s, bu_s, bu_note, bu_mode))

    headers = {
        "X-Emby-Token": token,
        "Accept": "application/json",
        "X-Emby-Authorization": _build_outbound_auth_header(client_identity, fallback_device_id=fallback_device_id),
    }
    last_err = ""
    # v2.4.74 测速缓存排名：只走已知最快线，失败才切下一条（最多3条），不逐线查
    _ranked=_pstats.ranked_line_urls(sid,[c[0] for c in candidate_urls]) if sid else [c[0] for c in candidate_urls]
    _by_url={c[0]:c for c in candidate_urls}
    candidate_urls=[_by_url[u] for u in _ranked if u in _by_url]
    for cand_base, cand_pub, cand_note, cand_mode in candidate_urls[:3]:
        api_base = cand_base + "/emby"
        try:
            if True:  # 每请求按该线 route_mode 走 routed_request（v2.4.69）
                _cand_rkey = line_route_key(sid, cand_base)
                item_type = "Movie" if work_media_type == "movie" else "Series"
                uid_prefix = f"/Users/{user_id}" if user_id else ""
                matched_item = None

                # v2.3.77 老板定：源池聚合只认 TMDB ID 精确匹配（无 TMDB 时 IMDb 精确），
                # 标题/年份兜底取消——同名不同年（如 2026《悲惨世界》撞 2012 版）绝不误标有资源。
                prov_tokens: List[str] = []
                if tmdb_id:
                    prov_tokens.append(f"tmdb.{tmdb_id}")
                elif imdb_id:
                    prov_tokens.append(f"imdb.{imdb_id}")

                def _get(url, params, endpoint, _retried=False):
                    # 逐 HTTP 请求限流+记账（v2.4.53）：旧版每部作品只计 1 次，
                    # 备用线/Episodes/PlaybackInfo 全部漏计，狂刷无账可查。
                    nonlocal token, user_id
                    if sid and not _allow_provider_request(sid):
                        raise RuntimeError("触发单服频控保护（限流跳过）")
                    _t = time.monotonic()
                    try:
                        _r, _route_used = _route.routed_request(
                            "GET", url, route_mode=cand_mode, route_key=_cand_rkey,
                            timeout=PROVIDER_TIMEOUT, headers=dict(headers),
                            params=params, follow_redirects=True)
                    except Exception as _exc:
                        _pstats.record_request(sid, endpoint, None,
                                               int((time.monotonic() - _t) * 1000),
                                               f"{type(_exc).__name__}", line_url=cand_base, line_name=cand_note)
                        raise
                    _pstats.record_request(sid, endpoint, int(_r.status_code),
                                           int((time.monotonic() - _t) * 1000),
                                           "" if _r.status_code < 400 else f"HTTP {_r.status_code}",
                                           line_url=cand_base, line_name=cand_note)
                    # v2.4.54：401 用已存密码自动重新登录换 token 一次，成功重试原请求；
                    # 失败/无存密码走原熔断告警，不逐线放大。
                    if _r.status_code in (401, 403) and sid and not _retried:
                        from .provider_credentials import auto_relogin_on_auth

                        _res = auto_relogin_on_auth(sid, failed_token=token)
                        if _res and _res.get("token"):
                            _old_uid = user_id
                            token = str(_res["token"])
                            user_id = str(_res.get("user_id") or user_id)
                            headers["X-Emby-Token"] = token
                            _url2 = url
                            if _old_uid and user_id and _old_uid != user_id:
                                _url2 = url.replace(f"/Users/{_old_uid}/", f"/Users/{user_id}/")
                            _params2 = dict(params) if isinstance(params, dict) else params
                            if isinstance(_params2, dict) and _params2.get("UserId"):
                                _params2["UserId"] = user_id
                            return _get(_url2, _params2, endpoint, _retried=True)
                    return _r

                if is_av:
                    av_list = [str(x).strip() for x in (av_codes or []) if str(x).strip()]
                    if not av_list:
                        return [], int((time.monotonic() - t0) * 1000), ""
                    matched_items: List[Dict[str, Any]] = []
                    seen_item_ids: set = set()
                    for q_code in av_list[:2]:
                        r = _get(
                            f"{api_base}{uid_prefix}/Items",
                            {
                                "Recursive": "true",
                                "IncludeItemTypes": "Movie,Video",
                                "SearchTerm": q_code,
                                "Fields": "MediaSources,ProviderIds,Path,OriginalTitle,ProductionYear",
                                "Limit": 25,
                            },
                            "items",
                        )
                        if r.status_code in (401, 403):
                            return [], int((time.monotonic() - t0) * 1000), f"HTTP {r.status_code} 供源授权失效（token 无效，已记账熔断）"
                        if r.status_code == 200:
                            for c in (r.json().get("Items") or []):
                                cid = str(c.get("Id") or "")
                                if cid and cid not in seen_item_ids and _av_item_matches_codes(c, av_list):
                                    seen_item_ids.add(cid)
                                    matched_items.append(c)
                        elif r.status_code >= 500:
                            raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                        elif r.status_code >= 400:
                            return [], int((time.monotonic() - t0) * 1000), f"HTTP {r.status_code} 供源请求被拒"
                        if matched_items:
                            break
                    if sid:
                        clear_provider_cooldown(sid)
                    if not matched_items:
                        return [], int((time.monotonic() - t0) * 1000), ""
                    out: List[Dict[str, Any]] = []
                    pub_api_base = cand_pub + "/emby"
                    for target_item in matched_items[:12]:
                        remote_item_id = str(target_item.get("Id") or "")
                        media_sources = list(target_item.get("MediaSources") or [])
                        if not media_sources and remote_item_id:
                            pbr = _get(
                                f"{api_base}/Items/{remote_item_id}/PlaybackInfo",
                                {"UserId": user_id} if user_id else None,
                                "playback_info",
                            )
                            if pbr.status_code == 200:
                                media_sources = list(pbr.json().get("MediaSources") or [])
                        item_blob = f"{target_item.get('Name') or ''} {target_item.get('OriginalTitle') or ''} {target_item.get('Path') or ''}"
                        for ms in media_sources:
                            if not isinstance(ms, dict):
                                continue
                            summary = _extract_ms_summary(ms)
                            ms_id = summary["media_source_id"] or remote_item_id
                            container = summary["container"] or "mp4"
                            qs = _stream_qs(ms_id, token, user_id)
                            direct_url = f"{pub_api_base}/Videos/{remote_item_id}/stream.{container}?{qs}"
                            proxy_url = f"{api_base}/Videos/{remote_item_id}/stream.{container}?{qs}"
                            stream_key = "pvs_" + hashlib.sha256(
                                f"{provider['source_id']}|{remote_item_id}|{ms_id}".encode("utf-8")
                            ).hexdigest()[:20]
                            av_attrs = _classify_av_stream_attrs(
                                f"{ms.get('Path') or ''} {ms.get('Name') or ''} {summary['file_name']} {item_blob}",
                                height=int(summary.get("height") or 0),
                                is_native_uncensored_work=is_native_uncensored_work,
                            )
                            rec = {
                                "stream_key": stream_key,
                                "source_id": provider["source_id"],
                                "source_name": provider.get("line_name") or provider["name"],
                                "source_kind": provider["kind"],
                                "provider_priority": provider["provider_priority"],
                                "provider_rank": provider["rank"],
                                "remote_item_id": remote_item_id,
                                "matched_tmdb_id": "",
                                "matched_av_code": av_list[0],
                                "remote_media_source_id": ms_id,
                                "is_custom_backup": False,
                                "line_note": cand_note,
                                "line_host": urllib.parse.urlparse(cand_base).netloc,
                                "provider_base_url": cand_base,
                                **summary,
                                **av_attrs,
                            }
                            _register_stream_url(stream_key, direct_url, {
                                "source_name": provider.get("line_name") or provider["name"],
                                "file_name": summary["file_name"],
                                "source_id": provider["source_id"],
                                "remote_item_id": remote_item_id,
                                "remote_media_source_id": ms_id,
                                "provider_base_url": cand_base,
                                "container": container,
                                "proxy_url": proxy_url,
                            })
                            out.append(rec)
                            if len(out) >= 16:
                                break
                        if len(out) >= 16:
                            break
                    return out, int((time.monotonic() - t0) * 1000), ""

                if prov_tokens:
                    r = _get(
                        f"{api_base}{uid_prefix}/Items",
                        {
                            "Recursive": "true",
                            "IncludeItemTypes": item_type,
                            "AnyProviderIdEquals": ",".join(prov_tokens),
                            "Fields": "MediaSources,ProviderIds,Path,ProductionYear",
                            "Limit": 5,
                        },
                        "items",
                    )
                    if r.status_code in (401, 403):
                        # token 对所有线路同等失效：立即停，不试备用线、不清冷却
                        return [], int((time.monotonic() - t0) * 1000), f"HTTP {r.status_code} 供源授权失效（token 无效，已记账熔断）"
                    if r.status_code == 200:
                        for c in (r.json().get("Items") or []):
                            pids = c.get("ProviderIds") or {}
                            if tmdb_id:
                                if str(pids.get("Tmdb") or "").strip() == str(tmdb_id).strip():
                                    matched_item = c
                                    break
                            elif str(pids.get("Imdb") or "").strip().lower() == str(imdb_id).strip().lower():
                                matched_item = c
                                break
                    elif r.status_code >= 500:
                        raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                    elif r.status_code >= 400:
                        return [], int((time.monotonic() - t0) * 1000), f"HTTP {r.status_code} 供源请求被拒"
                    if sid:
                        clear_provider_cooldown(sid)

                if not matched_item:
                    return [], int((time.monotonic() - t0) * 1000), ""

                target_item = matched_item
                if work_media_type == "tv":
                    series_id = str(matched_item.get("Id") or "")
                    if season_num is not None and episode_num is not None:
                        er = _get(
                            f"{api_base}/Shows/{series_id}/Episodes",
                            {
                                "UserId": user_id or None,
                                "Season": season_num,
                                "Fields": "MediaSources,Path",
                                "Limit": 300,
                            },
                            "episodes",
                        )
                        if er.status_code != 200:
                            _e = f"HTTP {er.status_code} 供源授权失效（token 无效，已记账熔断）" if er.status_code in (401, 403) else ""
                            return [], int((time.monotonic() - t0) * 1000), _e
                        ep_match = None
                        for ep in (er.json().get("Items") or []):
                            if int(ep.get("ParentIndexNumber") or -1) == int(season_num) and int(ep.get("IndexNumber") or -1) == int(episode_num):
                                ep_match = ep
                                break
                        if not ep_match:
                            return [], int((time.monotonic() - t0) * 1000), ""
                        target_item = ep_match
                    else:
                        # 剧集整部探测：取首集样本核验实体视频流与画质，避免 Series 无 MediaSources 误判缺源
                        er = _get(
                            f"{api_base}/Shows/{series_id}/Episodes",
                            {
                                "UserId": user_id or None,
                                "Fields": "MediaSources,Path",
                                "Limit": 1,
                            },
                            "episodes",
                        )
                        if er.status_code != 200:
                            _e = f"HTTP {er.status_code} 供源授权失效（token 无效，已记账熔断）" if er.status_code in (401, 403) else ""
                            return [], int((time.monotonic() - t0) * 1000), _e
                        ep_items = er.json().get("Items") or []
                        if not ep_items:
                            return [], int((time.monotonic() - t0) * 1000), ""
                        target_item = ep_items[0]

                remote_item_id = str(target_item.get("Id") or "")
                media_sources = list(target_item.get("MediaSources") or [])
                if not media_sources and remote_item_id:
                    pbr = _get(
                        f"{api_base}/Items/{remote_item_id}/PlaybackInfo",
                        {"UserId": user_id} if user_id else None,
                        "playback_info",
                    )
                    if pbr.status_code == 200:
                        media_sources = list(pbr.json().get("MediaSources") or [])

                out: List[Dict[str, Any]] = []
                pub_api_base = cand_pub + "/emby"
                for ms in media_sources:
                    if not isinstance(ms, dict):
                        continue
                    summary = _extract_ms_summary(ms)
                    ms_id = summary["media_source_id"] or remote_item_id
                    container = summary["container"] or "mkv"
                    qs = _stream_qs(ms_id, token, user_id)
                    direct_url = f"{pub_api_base}/Videos/{remote_item_id}/stream.{container}?{qs}"
                    # 代理取流走查询时实际连通的线路地址（本地服即局域网/host.docker.internal），
                    # 播放器只连虚拟服，供源地址与凭据不外露（本地 302 同样被代理吞掉）。
                    proxy_url = f"{api_base}/Videos/{remote_item_id}/stream.{container}?{qs}"
                    stream_key = "pvs_" + hashlib.sha256(
                        f"{provider['source_id']}|{remote_item_id}|{ms_id}".encode("utf-8")
                    ).hexdigest()[:20]

                    rec = {
                        "stream_key": stream_key,
                        "source_id": provider["source_id"],
                        "source_name": provider.get("line_name") or provider["name"],
                        "source_kind": provider["kind"],
                        "provider_priority": provider["provider_priority"],
                        "provider_rank": provider["rank"],
                        "remote_item_id": remote_item_id,
                        "matched_tmdb_id": str(tmdb_id or ""),
                        "remote_media_source_id": ms_id,
                        "is_custom_backup": False,
                        "line_note": cand_note,
                        "line_host": urllib.parse.urlparse(cand_base).netloc,
                        "provider_base_url": cand_base,
                        **summary,
                    }
                    _register_stream_url(stream_key, direct_url, {
                        "source_name": provider.get("line_name") or provider["name"], "file_name": summary["file_name"],
                        "source_id": provider["source_id"], "remote_item_id": remote_item_id,
                        "remote_media_source_id": ms_id, "provider_base_url": cand_base,
                        "container": container, "proxy_url": proxy_url,
                    })
                    out.append(rec)

                return out, int((time.monotonic() - t0) * 1000), ""
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            continue

    if sid and last_err:
        record_provider_failure(sid, last_err)
    return [], int((time.monotonic() - t0) * 1000), last_err


def _custom_backup_streams(work: Work) -> List[Dict[str, Any]]:
    """读取用户手动给该作品添加的自定义备用线路（保存在 Work.meta_json['custom_backups']）。"""
    meta = work.meta_json if isinstance(work.meta_json, dict) else {}
    raw_list = meta.get("custom_backups") or []
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_list):
        if not isinstance(item, dict) or not item.get("url"):
            continue
        url = str(item["url"]).strip()
        label = str(item.get("label") or f"自定义备用线路 {idx + 1}").strip()
        quality = str(item.get("quality") or "自定义直链").strip()
        bid = str(item.get("id") or hashlib.md5(url.encode("utf-8")).hexdigest()[:12])
        skey = f"pvs_cb_{bid}"
        _register_stream_url(skey, url, {"source_name": label, "file_name": label})
        out.append(
            {
                "stream_key": skey,
                "backup_id": bid,
                "source_id": "custom",
                "source_name": label,
                "source_kind": "custom_backup",
                "provider_priority": 900 + idx,
                "provider_rank": 99,
                "remote_item_id": "",
                "remote_media_source_id": bid,
                "is_custom_backup": True,
                "media_source_id": skey,
                "file_name": label,
                "container": "mkv",
                "size_bytes": 0,
                "bitrate": 0,
                "runtime_ticks": int(meta.get("runtime_ticks") or 0),
                "width": 0,
                "height": 2160 if "4K" in quality.upper() or "2160" in quality else (1080 if "1080" in quality else 0),
                "video_codec": "",
                "dynamic_range": "DV" if "DV" in quality.upper() else ("HDR" if "HDR" in quality.upper() else "SDR"),
                "quality_label": quality,
                "audio_summary": "",
                "subtitle_summary": "",
                "media_streams": [],
                "supports_transcoding": False,
                "transcoding_sub_protocol": "hls",
                "transcoding_container": "ts",
                "default_audio_stream_index": -1,
                "default_subtitle_stream_index": -1,
                "provider_base_url": "",
            }
        )
    return out


def is_work_missing_source(work: Work) -> bool:
    """源池全无资源（v2.3.77 老板定）：聚合源池任一服有 TMDB 精确资源即算有资源，
    不再区分主库/外服；橙点只标已探测确认源池全无（missing）的作品。"""
    if str(getattr(work, "asset_status", "") or "") == "owned":
        return False
    meta = work.meta_json if isinstance(work.meta_json, dict) else {}
    return str(meta.get("provider_availability") or "") == "missing"


def is_work_not_in_library(work: Work) -> bool:
    """未入库口径（老板 2026-12-15 定）：主库没有即未入库（asset_status != owned），
    与源池是否有资源无关。源池有资源可播仍标未入库、但不标橙点；
    橙点只归 is_work_missing_source（源池全无缺源）。"""
    return str(getattr(work, "asset_status", "") or "") != "owned"


def work_source_label(work: Work) -> str:
    """统一显示文案（老板 2026-12-15 定）：只显示已入库 / 未入库，
    不再加可播/缺源后缀；源池全无靠右上角橘黄点区分。"""
    return "未入库" if is_work_not_in_library(work) else "已入库"


def _bitrate_bucket(bitrate: int) -> int:
    """码率分档（每档约 1.5 倍）：档内视为同档资源，先比服优先级，再比精确码率。"""
    br = int(bitrate or 0)
    return int(math.floor(math.log(br) / math.log(1.5))) if br > 0 else 0


def dedupe_streams(streams):
    """聚合去重（v2.4.74）：只删完全重复（同服同条目同MediaSource同线路）。

    同服网盘与本地两份不同来源保留，展示名不再标注本地/网盘（哥哥 2026-12-19 定）。
    """
    seen=set(); out=[]
    for st in streams or []:
        if st.get("is_custom_backup"):
            out.append(st); continue
        k=(str(st.get("source_id") or ""), str(st.get("remote_item_id") or ""),
           str(st.get("remote_media_source_id") or ""), str(st.get("line_host") or ""))
        if k in seen and k[2]:
            continue
        seen.add(k); out.append(st)
    return out


def sort_streams(streams, strategy: str, sort_chain, pref_key: str = "", *, is_av: bool = False):
    """线路排序（v2.3.60 影视默认链；V3.5.49 AV 方案 A：基本盘优先 + 无码/破解 > 中字 > 分辨率 > 码率）。"""
    if is_av:
        _censor_rank_map = {
            "uncensored_cracked": 0,
            "uncensored_leaked": 1,
            "uncensored_native": 2,
            "censored": 3,
        }

        def _av_key(st):
            pref = 0 if (pref_key and st.get("stream_key") == pref_key) else 1
            avail = -_availability_score(st)
            is_base = 0 if st.get("source_kind") == "emby" else 1
            c_rank = _censor_rank_map.get(str(st.get("av_censor") or "censored"), 3)
            ltx_rank = 0 if st.get("av_is_ltx") else 1
            zh_rank = 0 if (st.get("av_has_zh") or _subtitle_score(st) > 0) else 1
            res_rank = -_res_score(int(st.get("height") or 0))
            srv_rank = int(st.get("provider_priority", 500))
            sz_rank = -int(st.get("size_bytes") or 0)
            return (pref, avail, is_base, c_rank, ltx_rank, zh_rank, res_rank, srv_rank, sz_rank)

        return dedupe_streams(sorted(streams, key=_av_key))

    def dims(st):
        br = int(st.get("bitrate") or 0)
        return {
            "availability": -_availability_score(st),
            "server": int(st.get("provider_priority", 500)),
            "resolution": -_res_score(int(st.get("height") or 0)),
            "hdr": -_hdr_score(str(st.get("dynamic_range") or ""), str(st.get("file_name") or "")),
            "source_type": -_source_type_score(str(st.get("file_name") or ""), str(st.get("container") or ""), int(st.get("height") or 0)),
            "hq": -_hq_score(str(st.get("file_name") or "")),
            "bitrate": _bitrate_key(br or int(st.get("size_bytes") or 0)),
            "bucket": -_bitrate_bucket(min(br, BITRATE_CAP) if br else int(st.get("size_bytes") or 0)),
            "subtitle": -_subtitle_score(st),
            "audio": -_audio_score(st),
            "codec": -_codec_score(st),
            "size": -int(st.get("size_bytes") or 0),
        }
    def key(st):
        d = dims(st)
        pref = 0 if (pref_key and st.get("stream_key") == pref_key) else 1
        if strategy == "server_first":
            order = ["server", "source_type", "hdr", "resolution", "hq", "bitrate"]
        elif strategy == "quality_first":
            order = ["source_type", "hdr", "resolution", "hq", "bitrate", "server"]
        elif strategy == "hybrid":
            order = ["source_type", "hdr", "resolution", "hq", "bucket", "server", "bitrate"]
        else:
            order = [k for k in (sort_chain or []) if k != "availability"] + ["server", "bitrate"]
        flat = []
        for k in order:
            v = d.get(k, 0)
            flat.extend(v if isinstance(v, tuple) else (v,))
        return (pref, d["availability"], *flat, d["subtitle"], d["audio"], d["codec"], d["size"])
    return dedupe_streams(sorted(streams, key=key))


def _annotate_stream_display(all_streams: List[Dict[str, Any]], pref_key: str) -> None:
    """统一生成线路展示名（遵循 v1.9.24 定稿：不标「推荐1-5」，保留 ★首选 与自备/备用标注）。"""
    for idx, st in enumerate(all_streams, start=1):
        st["final_rank"] = idx
        st["is_preferred"] = bool(pref_key and st["stream_key"] == pref_key)
        st["size_label"] = _fmt_size(int(st.get("size_bytes") or 0))
        st["is_recommended"] = idx <= 5
        if st["is_preferred"]:
            role_tag = "★ 首选"
        elif idx <= 5:
            role_tag = ""
        elif st.get("is_custom_backup"):
            role_tag = f"自备 #{idx}"
        else:
            role_tag = f"备用 #{idx}"
        st["line_role"] = role_tag
        br = int(st.get("bitrate") or 0)
        st["bitrate_label"] = f"{br / 1_000_000:.1f}Mbps" if br >= 1_000_000 else (f"{br // 1000}Kbps" if br else "")
        st["source_name"] = plain_line_source_name(str(st.get("source_name") or ""))
        note = str(st.get("line_note") or "").strip()
        if note in ("主线路", role_tag, str(st.get("source_name") or "")):
            note = ""
        av_badge = " · ".join(st.get("av_tags") or []) if st.get("av_tags") else ""
        line_tag = " · ".join(x for x in (role_tag, st["source_name"], note) if x)
        parts = [line_tag, av_badge, st.get("quality_label") or "", st["size_label"], st["bitrate_label"]]  # v2.5.14 哥哥定：聚合线路不再标注本地/网盘
        st["display_name"] = " · ".join(x for x in parts if x)
        if st.get("file_name"):
            st["display_name"] += f" | {st['file_name']}"


def summarize_quality_comparison(streams: List[Dict[str, Any]]) -> str:
    """一句话报源池最高画质（聚合口径，不分主服/外服），仅作判断依据。"""
    if not streams:
        return ""
    main_list = [s for s in streams if s.get("source_kind") == "emby"]
    ext_list = [s for s in streams if s.get("source_kind") != "emby" and not s.get("is_custom_backup")]

    def _best(lst: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not lst:
            return None
        return max(
            lst,
            key=lambda s: _quality_score(
                int(s.get("height") or 0),
                str(s.get("dynamic_range") or ""),
                str(s.get("file_name") or ""),
                int(s.get("bitrate") or 0),
            ),
        )

    bm, be = _best(main_list), _best(ext_list)
    if bm and be:
        sm = _quality_score(int(bm.get("height") or 0), str(bm.get("dynamic_range") or ""), str(bm.get("file_name") or ""), int(bm.get("bitrate") or 0))
        se = _quality_score(int(be.get("height") or 0), str(be.get("dynamic_range") or ""), str(be.get("file_name") or ""), int(be.get("bitrate") or 0))
        qm = bm.get("quality_label") or "未知"
        qe = be.get("quality_label") or "未知"
        if se > sm:
            return f"源池最高画质 {qe}（{be.get('source_name')}）"
        return f"源池最高画质 {qm}（已达当前最高）"
    if be and not bm:
        return f"源池有资源 · 最高 {be.get('quality_label') or '可用'}（{be.get('source_name')}）"
    if bm:
        return f"源池有资源 · 最高 {bm.get('quality_label') or '可用'}"
    return ""


def _try_hydrate_from_db_cache(
    session,
    work: Work,
    providers_by_id: Dict[str, Dict[str, Any]],
    eligible_sig: str,
    cache_days: int,
    missing_cache_days: int,
    max_age_override_days: Optional[int] = None,
    ignore_sig: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    """从 Work.meta_json['provider_streams_cache'] 还原 30 天持久化缓存（无密钥落盘，实时动态拼装最新 lines 与 token）。"""
    meta = work.meta_json if isinstance(work.meta_json, dict) else {}
    pc = meta.get("provider_streams_cache")
    if not isinstance(pc, dict):
        return None
    if not ignore_sig and eligible_sig and str(pc.get("eligible_sig") or "") != eligible_sig:
        return None
    checked_s = str(pc.get("checked_at") or "")
    if not checked_s:
        return None
    try:
        checked_dt = datetime.fromisoformat(checked_s.replace("Z", "+00:00"))
        if checked_dt.tzinfo is None:
            checked_dt = checked_dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None
    avail = str(pc.get("availability") or "")
    ttl_days = max_age_override_days if max_age_override_days is not None else (cache_days if avail == "available" else missing_cache_days)
    if utcnow() - checked_dt > timedelta(days=max(1, int(ttl_days))):
        return None

    entries = pc.get("entries") or []
    if not isinstance(entries, list):
        return None
    # v2.3.77：旧缓存可能含标题兜底误配（如 2026《悲惨世界》缓存 2012 版线路），
    # 无 TMDB 精确匹配凭证的缓存一律失效，强制按新口径重探。
    if entries and work.tmdb_id and not _is_av_work(work):
        if any(str(e.get("matched_tmdb_id") or "") != str(work.tmdb_id) for e in entries if isinstance(e, dict)):
            return None
    if _is_av_work(work) and providers_by_id:
        # V3.5.49：此前 AV 旧缓存无 matched_av_code（或因旧无 TMDB 逻辑写成了空 available/missing），失效重探一次
        if not pc.get("av_code_probed"):
            return None
    cred_cache: Dict[str, Tuple[str, str, str, str, str]] = {}
    hydrated: List[Dict[str, Any]] = []
    for ent in entries:
        if not isinstance(ent, dict):
            continue
        sid = str(ent.get("source_id") or "")
        p = providers_by_id.get(sid)
        if not p:
            continue
        if sid not in cred_cache:
            try:
                src = session.get(Source, uuid.UUID(sid))
            except Exception:
                src = None
            if not src:
                continue
            base, tok, uid, pub = _source_credentials(src)
            lines = [x for x in normalize_source_lines(src.config_json or {}, src.base_url or "") if x["enabled"]]
            note0 = str(lines[0].get("name") or "") if lines else ""
            notes_by_url = {str(x.get("url") or "").rstrip("/"): str(x.get("name") or "") for x in lines}
            cred_cache[sid] = (base, tok, uid, pub, note0, notes_by_url)
        base, tok, _uid, pub, note0, notes_by_url = cred_cache[sid]
        if not base or not tok:
            continue
        rid = str(ent.get("remote_item_id") or "")
        ms_id = str(ent.get("remote_media_source_id") or rid)
        container = str(ent.get("container") or "mkv")
        if not rid:
            continue
        qs = _stream_qs(ms_id, tok, _uid)
        direct_url = f"{(pub or base).rstrip('/')}/emby/Videos/{rid}/stream.{container}?{qs}"
        proxy_url = f"{base.rstrip('/')}/emby/Videos/{rid}/stream.{container}?{qs}"
        skey = "pvs_" + hashlib.sha256(f"{sid}|{rid}|{ms_id}".encode("utf-8")).hexdigest()[:20]
        _register_stream_url(skey, direct_url, {
            "source_name": p.get("line_name") or p["name"], "file_name": ent.get("file_name") or "",
            "source_id": sid, "remote_item_id": rid,
            "remote_media_source_id": ms_id, "provider_base_url": base,
            "container": container, "proxy_url": proxy_url,
        })
        _av_extra = {}
        if _is_av_work(work) or ent.get("av_censor") or ent.get("matched_av_code"):
            _is_native_unc = False
            try:
                _is_native_unc = bool(_work_av_context(session, work).get("is_native_uncensored_work"))
            except Exception:
                _is_native_unc = False
            _av_extra = _classify_av_stream_attrs(
                f"{ent.get('file_name') or ''} {work.canonical_title or ''}",
                censor_hint=str(ent.get("av_censor") or ""),
                has_zh_hint=bool(ent.get("av_has_zh")),
                height=int(ent.get("height") or 0),
                is_native_uncensored_work=_is_native_unc,
            )
        hydrated.append({
            "stream_key": skey,
            "source_id": sid,
            "source_name": p.get("line_name") or p["name"],
            "source_kind": p["kind"],
            "provider_priority": p["provider_priority"],
            "provider_rank": p["rank"],
            "remote_item_id": rid,
            "remote_media_source_id": ms_id,
            "matched_av_code": str(ent.get("matched_av_code") or ""),
            "is_custom_backup": False,
            # 线路名以当前配置为准（v2.4.39 改名即同步，不等 30 天缓存过期）
            "line_note": notes_by_url.get(str(ent.get("line_url") or "").rstrip("/"), note0 or str(ent.get("line_note") or "")),
            "line_host": urllib.parse.urlparse(base).netloc,
            "provider_base_url": base,
            "media_source_id": str(ent.get("media_source_id") or ms_id),
            "file_name": str(ent.get("file_name") or ""),
            "container": container,
            "size_bytes": int(ent.get("size_bytes") or 0),
            "bitrate": int(ent.get("bitrate") or 0),
            "runtime_ticks": int(ent.get("runtime_ticks") or 0),
            "width": int(ent.get("width") or 0),
            "height": int(ent.get("height") or 0),
            "video_codec": str(ent.get("video_codec") or ""),
            "dynamic_range": str(ent.get("dynamic_range") or "SDR"),
            "quality_label": str(ent.get("quality_label") or ""),
            "audio_summary": str(ent.get("audio_summary") or ""),
            "subtitle_summary": str(ent.get("subtitle_summary") or ""),
            "media_streams": [],
            "supports_transcoding": bool(ent.get("supports_transcoding", True)),
            "transcoding_sub_protocol": str(ent.get("transcoding_sub_protocol") or "hls"),
            "transcoding_container": str(ent.get("transcoding_container") or "ts"),
            "default_audio_stream_index": int(ent.get("default_audio_stream_index", -1)),
            "default_subtitle_stream_index": int(ent.get("default_subtitle_stream_index", -1)),
            **_av_extra,
        })
    return hydrated


def resolve_streams_for_work(
    session,
    work: Work,
    episode: Optional[Episode] = None,
    force_refresh: bool = False,
    client_identity: Optional[Dict[str, str]] = None,
    max_age_override_days: Optional[int] = None,
    on_demand: bool = False,
    include_all_av_versions: bool = False,
) -> Dict[str, Any]:
    """点进全服聚合：读取内存热缓存 → 30 天 PostgreSQL 持久化缓存 → 实时并发探测（按适用范围过滤 + 并发去重锁）。"""
    ps = get_provider_settings(session)
    strategy = ps["sort_strategy"]
    sort_chain = list(ps.get("sort_chain") or ["source_type", "hdr", "resolution", "hq", "bitrate", "server"])
    cache_days = int(ps.get("cache_days") or 30)
    missing_cache_days = int(ps.get("missing_cache_days") or 7)
    is_av = _is_av_work(work)
    av_ctx = _work_av_context(session, work) if is_av else {
        "primary_av_category": "",
        "canonical_code": "",
        "codes": [],
        "is_uncensored_work": False,
        "is_native_uncensored_work": False,
    }
    local_av_streams = _local_av_base_streams(session, work, av_ctx) if is_av else []
    local_base_sids = {str(st.get("source_id") or "") for st in local_av_streams}
    providers = [
        p for p in list_provider_sources(session)
        if p["provider_enabled"]
        and p["configured"]
        and work_matches_provider_scope(work, p.get("category_scope") or ["all"], p.get("default_sync_domain", ""))
        and not (is_av and p["source_id"] in local_base_sids)
    ]
    providers_by_id = {p["source_id"]: p for p in providers}

    season_num = episode.season_number if episode else -1
    episode_num = episode.episode_number if episode else -1
    meta = work.meta_json if isinstance(work.meta_json, dict) else {}
    pref_key = str(meta.get("preferred_stream_key") or "")
    custom_sig = str(len(meta.get("custom_backups") or []))
    av_sig = f"av:{int(include_all_av_versions)}:{int(av_ctx['is_uncensored_work'])}:{len(local_av_streams)}" if is_av else "film"
    eligible_sig = hashlib.md5(",".join(sorted(p["source_id"] for p in providers)).encode("utf-8")).hexdigest()[:12]
    prov_sig = hashlib.md5(
        (
            f"{strategy}|{'-'.join(sort_chain)}|{pref_key}|{custom_sig}|{av_sig}|"
            + ",".join(f"{p['source_id']}:{p['provider_priority']}" for p in providers)
        ).encode("utf-8")
    ).hexdigest()[:12] + (":all" if include_all_av_versions else "")
    cache_key = (work.work_id.hex, season_num, episode_num, prov_sig)

    if not force_refresh and max_age_override_days is None:
        cached = _RESOLVE_CACHE.get(cache_key)
        if cached and cached[0] > _now_ts():
            streams = cached[1]
            c_hidden = int(cached[2]) if len(cached) > 2 else 0
            c_fallback = bool(cached[3]) if len(cached) > 3 else False
            return {
                "work_id": str(work.work_id),
                "title": work.canonical_title,
                "strategy": strategy,
                "sort_chain": sort_chain,
                "preferred_stream_key": pref_key,
                "cached": True,
                "cache_source": "memory",
                "is_av": is_av,
                "is_uncensored_work": av_ctx["is_uncensored_work"],
                "av_hidden_censored_count": c_hidden,
                "av_showing_all_versions": bool(include_all_av_versions),
                "av_fallback_censored": c_fallback,
                "quality_comparison": summarize_quality_comparison(streams),
                "streams": streams,
                "provider_count": len(providers) + len(local_base_sids),
            }

    wlock = _get_work_lock(work.work_id.hex)
    with wlock:
        if not force_refresh and max_age_override_days is None:
            cached = _RESOLVE_CACHE.get(cache_key)
            if cached and cached[0] > _now_ts():
                streams = cached[1]
                c_hidden = int(cached[2]) if len(cached) > 2 else 0
                c_fallback = bool(cached[3]) if len(cached) > 3 else False
                return {
                    "work_id": str(work.work_id),
                    "title": work.canonical_title,
                    "strategy": strategy,
                    "sort_chain": sort_chain,
                    "preferred_stream_key": pref_key,
                    "cached": True,
                    "cache_source": "memory",
                    "is_av": is_av,
                    "is_uncensored_work": av_ctx["is_uncensored_work"],
                    "av_hidden_censored_count": c_hidden,
                    "av_showing_all_versions": bool(include_all_av_versions),
                    "av_fallback_censored": c_fallback,
                    "quality_comparison": summarize_quality_comparison(streams),
                    "streams": streams,
                    "provider_count": len(providers) + len(local_base_sids),
                }

        # 30 天 PostgreSQL 持久化缓存（整部级别，重启不丢、0 外服请求）
        if episode is None and not force_refresh:
            db_hydrated = _try_hydrate_from_db_cache(
                session, work, providers_by_id, eligible_sig, cache_days, missing_cache_days, max_age_override_days
            )
            # v2.4.56 按需查询（哥哥定）：点开详情/播放时缺源缓存不再挡住单独询问各启用源；
            # 有源缓存（30 天）照常命中不刷外服；5 分钟内刚实时问过则用缓存防连点狂刷；
            # 熔断/限流/401 自动重登在单源查询内照常。开关关闭走旧缓存策略。
            if (db_hydrated is not None and not db_hydrated and on_demand
                    and max_age_override_days is None
                    and providers
                    and _now_ts() - _ON_DEMAND_LAST.get((work.work_id.hex, season_num, episode_num), 0) >= ON_DEMAND_DEDUP_SECONDS):
                try:
                    _od_enabled = bool(get_sync_policy_settings(session).get("on_demand_query_enabled", True))
                except Exception:
                    _od_enabled = True
                if _od_enabled:
                    db_hydrated = None
            if db_hydrated is not None or (is_av and not providers):
                combined = list(local_av_streams) + list(db_hydrated or []) + _custom_backup_streams(work)
                combined = sort_streams(combined, strategy, sort_chain, pref_key, is_av=is_av)
                hidden_cnt = 0
                fallback_censored = False
                if is_av:
                    combined, hidden_cnt, fallback_censored = _apply_av_pure_filter(
                        combined,
                        is_uncensored_work=av_ctx["is_uncensored_work"],
                        include_all=include_all_av_versions,
                    )
                _annotate_stream_display(combined, pref_key)
                _prune_caches()
                _RESOLVE_CACHE[cache_key] = (_now_ts() + CACHE_TTL_SECONDS, combined, hidden_cnt, fallback_censored)
                return {
                    "work_id": str(work.work_id),
                    "title": work.canonical_title,
                    "strategy": strategy,
                    "sort_chain": sort_chain,
                    "preferred_stream_key": pref_key,
                    "cached": True,
                    "cache_source": "local_base" if (is_av and not providers) else "db_30d",
                    "is_av": is_av,
                    "is_uncensored_work": av_ctx["is_uncensored_work"],
                    "av_hidden_censored_count": hidden_cnt,
                    "av_showing_all_versions": bool(include_all_av_versions),
                    "av_fallback_censored": fallback_censored,
                    "quality_comparison": summarize_quality_comparison(combined),
                    "streams": combined,
                    "provider_count": len(providers) + len(local_base_sids),
                }

        # 读取凭证并在并发线程池中按单部查询（带设备透传 + 同服启用备用线路列表）
        jobs: List[Tuple[Dict[str, Any], str, str, str, str, List[Any], str]] = []
        for p in providers:
            try:
                src = session.get(Source, uuid.UUID(p["source_id"]))
            except Exception:
                src = None
            if not src:
                continue
            cfg = src.config_json if isinstance(src.config_json, dict) else {}
            base, tok, uid, pub = _source_credentials(src)
            dev_id = str(cfg.get("device_id") or "").strip()
            _all_lines = [x for x in normalize_source_lines(cfg, src.base_url or "") if x["enabled"]]
            p["_lines_meta"] = _all_lines
            bks = [x for x in _all_lines if x["url"] != base]
            if base and tok:
                jobs.append((p, base, tok, uid, pub, bks, dev_id))

        remote_streams: List[Dict[str, Any]] = []
        provider_status: List[Dict[str, Any]] = []
        if jobs:
            # C22 短事务：提前读取 ORM 标量并结束只读事务，避免并发探源线程池阻塞期间占着 PG 事务
            _w_mt = work.media_type
            _w_tmdb = work.tmdb_id or ""
            _w_imdb = work.imdb_id or ""
            _w_title = work.canonical_title or ""
            _w_year = work.year
            _ep_s = episode.season_number if episode else None
            _ep_n = episode.episode_number if episode else None
            if session is not None and not session.new and not session.dirty and not session.deleted:
                try:
                    session.rollback()
                except Exception:
                    pass
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(jobs))) as ex:
                futs = {
                    ex.submit(
                        _query_single_emby_provider,
                        p,
                        base,
                        tok,
                        uid,
                        pub,
                        bks,
                        _w_mt,
                        _w_tmdb,
                        _w_imdb,
                        _w_title,
                        _w_year,
                        _ep_s,
                        _ep_n,
                        client_identity,
                        dev_id,
                        av_ctx["codes"] if is_av else None,
                        is_av,
                        bool(av_ctx.get("is_native_uncensored_work")),
                    ): p
                    for p, base, tok, uid, pub, bks, dev_id in jobs
                }
                for fut in concurrent.futures.as_completed(futs):
                    p = futs[fut]
                    try:
                        st_list, lat_ms, err = fut.result()
                    except Exception as exc:
                        st_list, lat_ms, err = [], 0, str(exc)
                    remote_streams.extend(st_list)
                    provider_status.append(
                        {
                            "source_id": p["source_id"],
                            "source_name": p.get("line_name") or p["name"],
                            "found": len(st_list),
                            "latency_ms": lat_ms,
                            "error": err,
                        }
                    )
                    try:
                        src_obj = session.get(Source, uuid.UUID(p["source_id"]))
                    except Exception:
                        src_obj = None
                    if src_obj and "熔断" not in err and "限流" not in err:
                        # SYNC-13：回写前刷新行，防旧 config_json 覆盖新 token
                        try:
                            session.expire(src_obj)
                        except Exception:
                            pass
                        cfg = dict(src_obj.config_json or {})
                        if lat_ms > 0:
                            cfg["last_latency_ms"] = lat_ms
                        src_obj.config_json = cfg
                        if not err:
                            src_obj.health_status = "ok"
                            src_obj.last_error = ""
                        else:
                            src_obj.health_status = "degraded"
                            src_obj.last_error = err[:240]
            try:
                session.commit()
            except Exception:
                session.rollback()

        all_streams_full = list(local_av_streams) + list(remote_streams) + _custom_backup_streams(work)
        all_streams_full = sort_streams(all_streams_full, strategy, sort_chain, pref_key, is_av=is_av)
        hidden_cnt = 0
        fallback_censored = False
        if is_av:
            all_streams, hidden_cnt, fallback_censored = _apply_av_pure_filter(
                all_streams_full,
                is_uncensored_work=av_ctx["is_uncensored_work"],
                include_all=include_all_av_versions,
            )
        else:
            all_streams = all_streams_full
        _annotate_stream_display(all_streams, pref_key)

        _prune_caches()
        _RESOLVE_CACHE[cache_key] = (_now_ts() + CACHE_TTL_SECONDS, all_streams, hidden_cnt, fallback_censored)
        if on_demand:
            _ON_DEMAND_LAST[(work.work_id.hex, season_num, episode_num)] = _now_ts()

        # 写入 30 天 PostgreSQL 持久化缓存（无密钥、无冗长 media_streams）+ 更新橙点可用性
        # v2.4.53：任一供源 401/熔断且无线路时不写「缺源」缓存——token 失效不是真缺源，
        # 旧逻辑误标橙点且 7 天内不再重探，换好 token 也看不到资源。
        _auth_blocked = (not all_streams_full) and any(
            ("授权失效" in str(x.get("error") or "")) or ("熔断" in str(x.get("error") or ""))
            for x in provider_status
        )
        # SYNC-11（v2.5.21）：任一供源失败/未参与查询时结果不完整，
        # 不写 7 天缺源缓存、也不写残缺的可用缓存，避免全池误判。
        _partial = bool(_auth_blocked) or len(jobs) < len(providers) or any(
            str(x.get("error") or "").strip() for x in provider_status)
        if episode is None and not _partial:
            try:
                w_db = session.get(Work, work.work_id)
                if w_db:
                    m_new = dict(w_db.meta_json or {})
                    avail_val = "available" if len(all_streams_full) > 0 else "missing"
                    persist_entries = [
                        {
                            "source_id": st["source_id"],
                            "remote_item_id": st.get("remote_item_id") or "",
                            "matched_tmdb_id": st.get("matched_tmdb_id") or "",
                            "matched_av_code": st.get("matched_av_code") or "",
                            "av_censor": st.get("av_censor") or "",
                            "av_has_zh": bool(st.get("av_has_zh")),
                            "remote_media_source_id": st.get("remote_media_source_id") or "",
                            "line_note": st.get("line_note") or "",
                            "line_url": st.get("provider_base_url") or "",
                            "media_source_id": st.get("media_source_id") or "",
                            "file_name": st.get("file_name") or "",
                            "container": st.get("container") or "mkv",
                            "size_bytes": int(st.get("size_bytes") or 0),
                            "bitrate": int(st.get("bitrate") or 0),
                            "runtime_ticks": int(st.get("runtime_ticks") or 0),
                            "width": int(st.get("width") or 0),
                            "height": int(st.get("height") or 0),
                            "video_codec": st.get("video_codec") or "",
                            "dynamic_range": st.get("dynamic_range") or "SDR",
                            "quality_label": st.get("quality_label") or "",
                            "audio_summary": st.get("audio_summary") or "",
                            "subtitle_summary": st.get("subtitle_summary") or "",
                            "supports_transcoding": bool(st.get("supports_transcoding", True)),
                            "transcoding_sub_protocol": str(st.get("transcoding_sub_protocol") or "hls"),
                            "transcoding_container": str(st.get("transcoding_container") or "ts"),
                            "default_audio_stream_index": int(st.get("default_audio_stream_index", -1)),
                            "default_subtitle_stream_index": int(st.get("default_subtitle_stream_index", -1)),
                        }
                        for st in remote_streams
                    ]
                    now_iso = utcnow().isoformat()
                    prev_avail = m_new.get("provider_availability")
                    m_new["provider_availability"] = avail_val
                    m_new["provider_line_count"] = len(all_streams_full)
                    m_new["provider_checked_at"] = now_iso
                    m_new["provider_best_quality"] = all_streams_full[0].get("quality_label") if all_streams_full else ""
                    m_new["provider_streams_cache"] = {
                        "eligible_sig": eligible_sig,
                        "checked_at": now_iso,
                        "availability": avail_val,
                        "av_code_probed": bool(is_av),
                        "entries": persist_entries,
                    }
                    w_db.meta_json = m_new
                    session.commit()
                    if prev_avail != avail_val:
                        try:
                            # 单部供源可用性变化：补丁快照 meta + 轻量键，
                            # 不整库失效（v2.4.30 分级失效）
                            from .perf_cache import (invalidate_light_caches,
                                                     invalidate_response_keys)
                            invalidate_light_caches(w_db.work_id, {"meta_json": m_new})
                            invalidate_response_keys("missing-center:")
                        except Exception:
                            pass
            except Exception:
                session.rollback()

        return {
            "work_id": str(work.work_id),
            "title": work.canonical_title,
            "strategy": strategy,
            "sort_chain": sort_chain,
            "preferred_stream_key": pref_key,
            "cached": False,
            "cache_source": "live",
            "is_av": is_av,
            "is_uncensored_work": av_ctx["is_uncensored_work"],
            "av_hidden_censored_count": hidden_cnt,
            "av_showing_all_versions": bool(include_all_av_versions),
            "av_fallback_censored": fallback_censored,
            "quality_comparison": summarize_quality_comparison(all_streams),
            "streams": all_streams,
            "provider_status": provider_status,
            "provider_count": len(providers) + len(local_base_sids),
        }


def search_provider_items(session, source_id: str, query: str, media_type: str = "movie") -> List[Dict[str, Any]]:
    """按片名在指定外部 Emby 供源服搜索（用于手动绑定备用线路），返回脱敏条目列表。"""
    try:
        src = session.get(Source, uuid.UUID(source_id))
    except Exception:
        return []
    if not src:
        return []
    base, tok, uid, _ = _source_credentials(src)
    if not base or not tok or not query.strip():
        return []
    _allowed, _why = _pstats.circuit_allows(str(src.source_id))
    if not _allowed:
        return []
    api_base = base.rstrip("/") + "/emby"
    headers = {"X-Emby-Token": tok, "Accept": "application/json"}
    uid_prefix = f"/Users/{uid}" if uid else ""
    itype = "Movie" if media_type == "movie" else "Series"
    out: List[Dict[str, Any]] = []
    _mode = line_mode_for_base(src, base)
    _rkey = line_route_key(str(src.source_id), base)
    try:
        if True:
            def _search_once(_uid_prefix):
                _t0 = time.monotonic()  # v2.4.71 单次请求计时，不累计重登耗时
                try:
                    _r, _used = _route.routed_request(
                        "GET", f"{api_base}{_uid_prefix}/Items",
                        route_mode=_mode, route_key=_rkey,
                        timeout=8.0, headers=dict(headers),
                        params={
                            "Recursive": "true",
                            "IncludeItemTypes": itype,
                            "SearchTerm": query.strip(),
                            "Fields": "MediaSources,ProviderIds,ProductionYear",
                            "Limit": 12,
                        },
                    )
                except Exception as _exc:
                    _pstats.record_request(str(src.source_id), "search", None,
                                           int((time.monotonic() - _t0) * 1000),
                                           type(_exc).__name__, line_url=base)
                    raise
                _pstats.record_request(str(src.source_id), "search", int(_r.status_code),
                                       int((time.monotonic() - _t0) * 1000),
                                       "" if _r.status_code < 400 else f"HTTP {_r.status_code}", line_url=base)
                return _r

            r = _search_once(uid_prefix)
            if r.status_code in (401, 403):
                from .provider_credentials import auto_relogin_on_auth

                _res = auto_relogin_on_auth(str(src.source_id), failed_token=tok)
                if _res and _res.get("token"):
                    headers["X-Emby-Token"] = str(_res["token"])
                    _uid2 = str(_res.get("user_id") or uid)
                    r = _search_once(f"/Users/{_uid2}" if _uid2 else "")
            r.raise_for_status()
            for it in (r.json().get("Items") or []):
                rid = str(it.get("Id") or "")
                mss = list(it.get("MediaSources") or [])
                ms0 = _extract_ms_summary(mss[0]) if mss and isinstance(mss[0], dict) else {}
                out.append(
                    {
                        "source_id": str(src.source_id),
                        "source_name": line_source_name(src),
                        "remote_item_id": rid,
                        "remote_media_source_id": ms0.get("media_source_id") or rid,
                        "title": str(it.get("Name") or ""),
                        "year": it.get("ProductionYear"),
                        "quality_label": ms0.get("quality_label") or "",
                        "size_label": _fmt_size(int(ms0.get("size_bytes") or 0)),
                        "container": ms0.get("container") or "mkv",
                    }
                )
    except Exception:
        # search 请求已在 _search_once 内逐次记账（含网络异常），此处不重复记
        return []
    return out


def build_remote_direct_url(session, source_id: str, remote_item_id: str, remote_ms_id: str = "", container: str = "mkv") -> Optional[str]:
    try:
        src = session.get(Source, uuid.UUID(source_id))
    except Exception:
        return None
    if not src:
        return None
    base, tok, _uid_rd, pub = _source_credentials(src)
    if not base or not tok or not remote_item_id:
        return None
    ms_id = remote_ms_id or remote_item_id
    qs = _stream_qs(ms_id, tok, _uid_rd)
    return f"{(pub or base).rstrip('/')}/emby/Videos/{remote_item_id}/stream.{container or 'mkv'}?{qs}"


def probe_missing_works_batch(session, limit: int = 120, force: bool = False) -> Dict[str, Any]:
    """批量探测非主库自有（intent/suspected_missing）或已标缺源作品在全服供源池中的可用性。
    绝不扫描主服已有的上千部正常作品，礼貌按单部 TMDB/IMDb ID 查询并标记橙点。
    """
    all_works = session.scalars(select(Work).where(Work.merged_into_work_id.is_(None))).all()
    targets: List[Work] = []
    for w in all_works:
        meta = w.meta_json if isinstance(w.meta_json, dict) else {}
        pa = str(meta.get("provider_availability") or "")
        need = (w.asset_status != "owned") or (pa == "missing")
        if not need:
            continue
        if not force and pa in ("available", "missing"):
            continue
        targets.append(w)
    targets = targets[: max(1, min(limit, 300))]
    available_cnt = 0
    missing_cnt = 0
    missing_titles: List[str] = []
    for w in targets:
        res = resolve_streams_for_work(session, w, episode=None, force_refresh=force)
        if len(res.get("streams") or []) > 0:
            available_cnt += 1
        else:
            missing_cnt += 1
            missing_titles.append(w.canonical_title)
    return {
        "checked": len(targets),
        "available": available_cnt,
        "missing": missing_cnt,
        "missing_titles": missing_titles[:30],
    }


def run_targeted_watch_probe(session, max_items: int = 80, force: bool = False) -> Dict[str, Any]:
    """定向「活跃盯源」轻巡检：温和巡检待观看 / 观看中 / 订阅未入库 / 缺源橙点 / 勾选片单，发现新源自动消橙点并刷新队列缓存。"""
    ps = get_provider_settings(session)
    scopes = set(ps.get("watch_scopes") or [])
    col_ids_raw = list(ps.get("watch_collection_ids") or [])

    dead = set(
        session.scalars(
            select(Tombstone.work_id).where(
                Tombstone.active.is_(True), Tombstone.scope == "work", Tombstone.work_id.is_not(None)
            )
        ).all()
    )
    target_map: Dict[uuid.UUID, Work] = {}

    # 对接 v1.9.28 集级待观看/观看中派生大脑
    wq_infos: Dict[uuid.UUID, Dict[str, Any]] = {}
    try:
        from .watch_queue import compute_watch_queue
        wq_infos = compute_watch_queue(session)
    except Exception:
        wq_infos = {}

    all_works = session.scalars(select(Work).where(Work.merged_into_work_id.is_(None))).all()
    recent_cut = utcnow() - timedelta(days=14)
    for w in all_works:
        if w.work_id in dead:
            continue
        meta = w.meta_json if isinstance(w.meta_json, dict) else {}
        qi = wq_infos.get(w.work_id) or {}
        bkt = qi.get("bucket") or ""
        if "watchlist" in scopes and bkt == "queued":
            target_map[w.work_id] = w
        elif "watching" in scopes and bkt in ("watching", "caught_up"):
            target_map[w.work_id] = w
        elif "subs_missing" in scopes and "subscription" in (qi.get("sources") or []) and not qi.get("in_library"):
            target_map[w.work_id] = w
        elif "missing" in scopes and str(meta.get("provider_availability") or "") == "missing":
            target_map[w.work_id] = w
        elif "recent" in scopes:
            fs = w.first_seen_at
            if fs and fs.tzinfo is None:
                fs = fs.replace(tzinfo=timezone.utc)
            if fs and fs >= recent_cut:
                target_map[w.work_id] = w

    for raw_cid in col_ids_raw:
        try:
            cid = uuid.UUID(raw_cid)
        except ValueError:
            continue
        wids = session.scalars(select(CollectionItem.work_id).where(CollectionItem.collection_id == cid)).all()
        for wid in wids:
            if wid in dead or wid in target_map:
                continue
            w = session.get(Work, wid)
            if w and w.merged_into_work_id is None:
                target_map[wid] = w

    targets = list(target_map.values())
    targets.sort(key=lambda w: (0 if is_work_missing_source(w) else (1 if (wq_infos.get(w.work_id) or {}).get("bucket") == "queued" else 2)))

    checked = 0
    newly_available = 0
    still_missing = 0
    skipped_fresh = 0
    for w in targets:
        if checked >= max_items:
            break
        was_missing = is_work_missing_source(w)
        override_days = 1 if was_missing else 7
        res = resolve_streams_for_work(
            session,
            w,
            episode=None,
            force_refresh=force,
            max_age_override_days=None if force else override_days,
        )
        if res.get("cached"):
            skipped_fresh += 1
            continue
        checked += 1
        has_src = len(res.get("streams") or []) > 0
        if has_src and was_missing:
            newly_available += 1
        elif not has_src:
            still_missing += 1
        time.sleep(1.2)

    auto_subscribed = 0
    if bool(ps.get("auto_mp_subscribe", False)) and still_missing > 0:
        max_push = max(1, min(20, int(ps.get("auto_mp_subscribe_max_per_run", 3) or 3)))
        inc_mid = bool(ps.get("auto_mp_subscribe_include_midnight", False))
        try:
            from .mp_sync import push_work_to_mp_subscribe
            for w in targets:
                if auto_subscribed >= max_push:
                    break
                if not is_work_missing_source(w):
                    continue
                if not inc_mid and w.primary_category == "午夜剧场":
                    continue
                if not (w.tmdb_id and str(w.tmdb_id).strip().isdigit()):
                    continue
                try:
                    pr = push_work_to_mp_subscribe(session, w, actor="auto_watch_probe")
                    if pr.get("ok") and not pr.get("already_subscribed"):
                        auto_subscribed += 1
                except Exception:
                    continue
        except Exception:
            pass

    if newly_available > 0 or checked > 0 or auto_subscribed > 0:
        try:
            # 批量盯源改多部可用性，属结构性变更：显式级联快照失效
            from .watch_queue import invalidate_watch_queue_cache
            invalidate_watch_queue_cache(cascade_snapshot=True)
        except Exception:
            pass

    summary = {
        "total_watched": len(targets),
        "checked": checked,
        "skipped_fresh": skipped_fresh,
        "newly_available": newly_available,
        "still_missing": still_missing,
        "auto_subscribed": auto_subscribed,
    }
    save_provider_settings(session, {"last_watch_probe_at": utcnow().isoformat(), "last_watch_summary": summary})
    return summary


def run_today_airing_probe(session, max_items: int = 30, fresh_skip_hours: float = 4.0) -> Dict[str, Any]:
    """今日播出优先巡检（v2.4.57 定稿）：默认每 6 小时一轮（一天 4 次），只查今日播出集所属
    作品查新集（每天 1–5 部量级）；force_refresh 不受有源 30 天/缺源 7 天缓存挡（查新集例外），
    仅 fresh_skip_hours 内刚实时核查过的跳过防重复刷；其余（含追看）每周巡检 + 点开按需。单部间隔 1.2s。"""
    today_s = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    wids = []
    seen = set()
    for e in session.scalars(select(Episode)).all():
        if str((e.meta_json or {}).get("premiere_date") or "")[:10] == today_s and e.work_id not in seen:
            seen.add(e.work_id)
            wids.append(e.work_id)
    dead = set(session.scalars(select(Tombstone.work_id).where(
        Tombstone.active.is_(True), Tombstone.scope == "work", Tombstone.work_id.is_not(None))).all())
    checked = newly_available = still_missing = skipped_fresh = 0
    for wid in wids:
        if checked >= max_items:
            break
        if wid in dead:
            continue
        w = session.get(Work, wid)
        if not w or w.merged_into_work_id is not None:
            continue
        meta = w.meta_json if isinstance(w.meta_json, dict) else {}
        pc = meta.get("provider_streams_cache") if isinstance(meta.get("provider_streams_cache"), dict) else {}
        checked_s = str(pc.get("checked_at") or "")
        if checked_s:
            try:
                cdt = datetime.fromisoformat(checked_s.replace("Z", "+00:00"))
                if cdt.tzinfo is None:
                    cdt = cdt.replace(tzinfo=timezone.utc)
                if utcnow() - cdt < timedelta(hours=max(0.1, float(fresh_skip_hours))):
                    skipped_fresh += 1
                    continue
            except Exception:
                pass
        was_missing = is_work_missing_source(w)
        res = resolve_streams_for_work(session, w, episode=None, force_refresh=True)
        checked += 1
        if len(res.get("streams") or []) > 0:
            if was_missing:
                newly_available += 1
        else:
            still_missing += 1
        time.sleep(1.2)
    summary = {"date": today_s, "total_today": len(wids), "checked": checked,
               "skipped_fresh": skipped_fresh, "newly_available": newly_available,
               "still_missing": still_missing}
    save_sync_policy_settings(session, {"last_today_watch_probe_at": utcnow().isoformat(),
                                        "last_today_watch_summary": summary})
    return summary


def test_all_providers_latency(session, only_source_id=None) -> Dict[str, Any]:
    """全服一键测速（v2.4.53 改鉴权探测）：逐服并发、服内逐线串行。

    旧版打 /System/Info/Public，token 失效也 200，测速永远报连通正常；
    现打鉴权 Items?Limit=1 真验 token，401 立即停该服剩余线路并记账熔断，
    成功则关闭熔断（手动恢复探测路径）。"""
    rows = [r for r in session.scalars(select(Source)).all() if _is_emby_kind(r.kind) and (only_source_id is None or str(r.source_id)==str(only_source_id))]
    jobs: List[Tuple[str, str, str, List[Tuple[str, str, str, str]]]] = []  # sid, token, uid, [(line_id,url,name,route_mode)]
    for r in rows:
        cfg = r.config_json if isinstance(r.config_json, dict) else {}
        _, tok, uid, _ = _source_credentials(r)
        if not tok:
            continue
        lines = [(ln["id"], ln["url"], ln.get("name") or "", ln.get("route_mode") or "direct") for ln in normalize_source_lines(cfg, r.base_url or "") if ln.get("enabled")]
        if lines:
            jobs.append((str(r.source_id), tok, uid or "", lines))

    def _probe_once(url: str, lmode: str, _rkey: str, tok: str, uid: str):
        # v2.5.47 P0：无 uid = API Key 型凭据（基本盘 TheOne(New)），
        # API Key 不是用户 token，打 /Users/Me 必 401 误判 degraded；
        # 改打 /System/Info（API Key 可用且 token 失效仍 401，真验凭据）。
        if uid:
            return _route.routed_request(
                "GET", url.rstrip("/") + f"/emby/Users/{uid}/Items",
                route_mode=lmode, route_key=_rkey,
                params={"Recursive": "true", "IncludeItemTypes": "Movie", "Limit": 1, "Fields": "ProviderIds"},
                headers={"X-Emby-Token": tok, "Accept": "application/json"}, timeout=5.5,
            )
        return _route.routed_request(
            "GET", url.rstrip("/") + "/emby/System/Info",
            route_mode=lmode, route_key=_rkey,
            headers={"X-Emby-Token": tok, "Accept": "application/json"}, timeout=5.5)

    def _probe_source(sid: str, tok: str, uid: str, lines: List[Tuple[str, str, str, str]]):
        out: Dict[str, Tuple[bool, int, str, str]] = {}
        for lid, url, lname, lmode in lines:
            t0 = time.monotonic()
            _rkey = line_route_key(sid, url)
            _used = ""
            try:
                resp, _used = _probe_once(url, lmode, _rkey, tok, uid)
                lat = int((time.monotonic() - t0) * 1000)
                _pstats.record_request(sid, "test", int(resp.status_code), lat,
                                       "" if resp.status_code < 400 else f"HTTP {resp.status_code}",
                                       line_url=url, line_name=lname)
                if resp.status_code in (401, 403):
                    # v2.4.54 先用已存密码自动重登一次，成功换新 token 重测本线
                    from .provider_credentials import auto_relogin_on_auth

                    _res = auto_relogin_on_auth(sid, failed_token=tok)
                    if _res and _res.get("token"):
                        tok = str(_res["token"])
                        uid = str(_res.get("user_id") or uid)
                        t0 = time.monotonic()  # v2.4.71 重测单次计时，不累计首次+重登
                        resp, _used = _probe_once(url, lmode, _rkey, tok, uid)
                        lat = int((time.monotonic() - t0) * 1000)
                        _pstats.record_request(sid, "test", int(resp.status_code), lat,
                                               "" if resp.status_code < 400 else f"HTTP {resp.status_code}",
                                               line_url=url, line_name=lname)
                    if resp.status_code in (401, 403):
                        out[lid] = (False, lat, f"HTTP {resp.status_code} 供源授权失效（token 无效）", _used)
                        break  # token 对全线同等失效，不逐线再打
                resp.raise_for_status()
                out[lid] = (True, lat, "", _used)
            except Exception as exc:
                lat = int((time.monotonic() - t0) * 1000)
                if not isinstance(exc, httpx.HTTPStatusError):
                    _pstats.record_request(sid, "test", None, lat, type(exc).__name__, line_url=url, line_name=lname)
                out[lid] = (False, lat, f"{type(exc).__name__}: {exc}"[:140],
                            str(getattr(exc, "route_used", "") or _used))
        return sid, out

    res_map: Dict[Tuple[str, str], Tuple[bool, int, str, str]] = {}
    if jobs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(jobs))) as ex:
            futs = [ex.submit(_probe_source, *j) for j in jobs]
            for fut in concurrent.futures.as_completed(futs):
                sid, out = fut.result()
                for lid, st in out.items():
                    res_map[(sid, lid)] = st

    ok_servers = 0
    for r in rows:
        sid = str(r.source_id)
        try:  # SYNC-13：测速耗时期间 token 可能已刷新，回写前重读
            session.expire(r)
        except Exception:
            pass
        cfg = dict(r.config_json or {})
        lines = normalize_source_lines(cfg, r.base_url or "")
        best_lat = None
        any_ok = False
        last_err = ""
        for ln in lines:
            st = res_map.get((sid, ln["id"]))
            if not st:
                continue
            ok, lat, err, used = st
            if used:
                ln["route_used"] = used
            ln["latency_ms"] = lat if ok else None
            ln["test_status"] = "ok" if ok else "error"
            _e = err or "连接异常"
            _m = __import__("re").search(r"\b(4\d\d|5\d\d)\b", _e)
            ln["test_error"] = "" if ok else (f"HTTP {_m.group(1)}" if _m else ("超时" if "Timeout" in _e else _e.split(":")[0][:30]))
            if ok:
                any_ok = True
                if best_lat is None or lat < best_lat:
                    best_lat = lat
            else:
                last_err = err
        cfg["lines"] = lines
        if best_lat is not None:
            cfg["last_latency_ms"] = best_lat
        r.config_json = cfg
        if any_ok:
            clear_provider_cooldown(sid)
            r.health_status = "ok"
            r.last_error = ""
            ok_servers += 1
        elif lines:
            r.health_status = "degraded"
            r.last_error = last_err or "全部启用线路不可达"
    session.commit()
    return {"ok": True, "total_servers": len(rows), "ok_servers": ok_servers, "providers": list_provider_sources(session)}


def media_source_display_path(display_name: str, container: str = "mkv") -> str:
    """Vidora 按 Path 文件名显示媒体资源，Path 必须带服名/画质/资源名，不能是哈希名。"""
    name = urllib.parse.unquote(str(display_name or "")).strip()
    name = re.sub(r"[/\\\x00-\x1f]+", " ", name).strip(" .") or "Virtual Library"
    ext = (container or "mkv").strip().lstrip(".") or "mkv"
    if not name.lower().endswith("." + ext.lower()):
        name = f"{name}.{ext}"
    return f"/virtual/{name[:220]}"


def filter_exposed_resources(rvs):
    """v2.6.5 线路暴露口径：只暴露 availability=current；无 current 兜底最近一条
    （last_seen_at 最新）；再同大小同码率去重（两者均>0才判同文件）。
    台账记账保留不动，仅过滤暴露。输入 ResourceVersion 列表，返回过滤后列表。"""
    rows=list(rvs or [])
    if not rows:
        return []
    current=[r for r in rows if getattr(r,"availability","")=="current"]
    if current:
        rows=current
    else:
        rows=[max(rows,key=lambda r:(getattr(r,"last_seen_at",None) is not None, getattr(r,"last_seen_at",None)))]
    seen=set(); out=[]
    for r in rows:
        size=int(getattr(r,"size_bytes",0) or 0); br=int(getattr(r,"bitrate",0) or 0)
        if size>0 and br>0:
            key=(size,br)
            if key in seen: continue
            seen.add(key)
        out.append(r)
    return out

def local_resource_display_name(source_name: str, rv) -> str:
    """本地归档资源展示名：服名 · 画质 · 体积 · 码率 | 资源文件名（v2.4.49 去方括号与基本盘描述）。"""
    fname = urllib.parse.unquote(str(getattr(rv, "file_name", "") or "")).strip()
    h = int(getattr(rv, "height", 0) or 0)
    if not h:
        m = re.search(r"(2160|1440|1080|720|576|480)p", fname, re.I)
        h = int(m.group(1)) if m else 0
    quality = f"{h}p" if h else ""
    dr = str(getattr(rv, "dynamic_range", "") or "").strip()
    if dr and dr.upper() != "SDR":
        quality = f"{quality} {dr}".strip()
    # 片源/动态/编码从字段与文件名共同提取，展示段自成一体（不靠读文件名）
    tokens = []
    st = str(getattr(rv, "source_type", "") or "").strip()
    if st:
        tokens.append(st)
    for pat, label in [(r"WEB[- ]?DL", "WEB-DL"), (r"WEBRip", "WEBRip"), (r"BluRay|BDRip", "BluRay"),
                       (r"Remux", "Remux"), (r"HDTV", "HDTV"), (r"\bDV\b|Dolby[ .]?Vision|DoVi", "DV"),
                       (r"HDR10\+", "HDR10+"), (r"\bHDR\b", "HDR"), (r"\bHQ\b|高码", "HQ")]:
        if re.search(pat, fname, re.I) and label.lower() not in quality.lower():
            tokens.append(label)
    codec = str(getattr(rv, "video_codec", "") or "").strip().upper()
    if codec:
        tokens.append(codec)
    for extra in tokens:
        if extra.lower() not in quality.lower():
            quality = f"{quality} {extra}".strip()
    size = int(getattr(rv, "size_bytes", 0) or 0)
    size_label = _fmt_size(size) if size else ""
    br = int(getattr(rv, "bitrate", 0) or 0)
    br_label = f"{br / 1_000_000:.1f}Mbps" if br >= 1_000_000 else (f"{br // 1000}Kbps" if br else "")
    parts = [plain_line_source_name(source_name) or "本地归档", quality, size_label, br_label]
    display = " · ".join(x for x in parts if x)
    if fname:
        display += f" | {fname}"
    return display


def sanitize_media_streams(raw_streams: List[Dict[str, Any]], provider_base_url: str = "") -> List[Dict[str, Any]]:
    """清洗供源 MediaStreams：去掉供源文件 Path；外挂字幕 DeliveryUrl 改写为
    虚拟服不透明代理地址（供源地址/凭据不外露，Infuse 外挂字幕可直接取）。"""
    out: List[Dict[str, Any]] = []
    for st in raw_streams or []:
        if not isinstance(st, dict):
            continue
        item = {k: v for k, v in st.items() if k not in ("Path",)}
        delivery = str(item.get("DeliveryUrl") or "").strip()
        if "/emby/StreamProxy/" in delivery:
            # 已是虚拟服代理地址（缓存回放）：只按当前模式重拼前缀，不再当供源地址登记。
            item["DeliveryUrl"] = prefix_emby_url(
                "/emby/StreamProxy/" + delivery.split("/emby/StreamProxy/", 1)[1])
            out.append(item)
            continue
        if delivery:
            upstream = delivery
            if upstream.startswith("/") and provider_base_url:
                upstream = provider_base_url.rstrip("/") + upstream
            elif not upstream.startswith(("http://", "https://")) and provider_base_url:
                upstream = provider_base_url.rstrip("/") + "/emby/" + upstream.lstrip("/")
            if upstream.startswith(("http://", "https://")):
                ext = str(item.get("Codec") or "srt").lower()
                try:
                    key = register_proxy_url(upstream, {"kind": "subtitle"}, prefix="sub")
                except ValueError:
                    item.pop("DeliveryUrl", None)  # P1-1 拒绝登记且不外露原地址
                else:
                    item["DeliveryUrl"] = prefix_emby_url(f"/emby/StreamProxy/{key}/subtitle.{ext}")
                    item["DeliveryMethod"] = item.get("DeliveryMethod") or "External"
                    item["IsExternal"] = True
            else:
                item.pop("DeliveryUrl", None)
        out.append(item)
    return out


def _default_stream_indexes(streams: List[Dict[str, Any]]) -> Tuple[int, int]:
    audio = subtitle = -1
    for st in streams:
        if not isinstance(st, dict):
            continue
        if st.get("Type") == "Audio" and (audio < 0 or st.get("IsDefault")):
            audio = int(st.get("Index") or 0)
            if st.get("IsDefault"):
                pass
        if st.get("Type") == "Subtitle" and st.get("IsDefault") and subtitle < 0:
            subtitle = int(st.get("Index") or 0)
    return audio, subtitle



def build_emby_media_sources(item_id: str, resolved_streams: List[Dict[str, Any]], limit: int = 5) -> List[Dict[str, Any]]:
    """把排序后的多服供源线路封装为标准 Emby MediaSources（推荐 5 条聚合，
    v2.5.30 删除按服资源卡：Vidora 聚合后用不到）。
    DirectStreamUrl 指向虚拟服代理（不再 302 暴露供源）；转码能力按供源真实字段，
    TranscodingUrl 在 PlaybackInfo 阶段透传供源后补齐。"""
    selected = list(resolved_streams or [])[: max(1, limit) if limit else None]
    out: List[Dict[str, Any]] = []
    for st in selected:
        skey = st["stream_key"]
        container = st.get("container") or "mkv"
        raw_streams = sanitize_media_streams(
            list(st.get("media_streams") or []), str(st.get("provider_base_url") or ""))
        if not raw_streams:
            # v3.5.26 去造假：上游无流信息时只下发已知字段，绝不编
            # 4K/hevc/aac。宽高/编码有实测或文件名证据才组视频轨，
            # 全无证据 MediaStreams 宁缺勿造为空。
            _vw, _vh = int(st.get("width") or 0), int(st.get("height") or 0)
            _vc = str(st.get("video_codec") or "").strip().lower()
            if _vw or _vh or _vc:
                _vstream: Dict[str, Any] = {"Type": "Video", "Index": 0,
                                            "IsDefault": True, "IsExternal": False}
                if _vc:
                    _vstream["Codec"] = _vc
                if _vw:
                    _vstream["Width"] = _vw
                if _vh:
                    _vstream["Height"] = _vh
                _dr = str(st.get("dynamic_range") or "").strip()
                if _dr and _dr.upper() != "SDR":
                    _vstream["VideoRange"] = "DOVI" if _dr.upper() in ("DV", "DOVI") else "HDR10"
                raw_streams = [_vstream]
            else:
                raw_streams = []
        d_audio, d_sub = _default_stream_indexes(raw_streams)
        if isinstance(st.get("default_audio_stream_index"), int) and st["default_audio_stream_index"] >= 0:
            d_audio = int(st["default_audio_stream_index"])
        if isinstance(st.get("default_subtitle_stream_index"), int):
            d_sub = int(st["default_subtitle_stream_index"])
        supports_tc = bool(st.get("supports_transcoding", True)) and st.get("source_id") != "custom"
        ms: Dict[str, Any] = {
            "Protocol": "File",
            "Id": skey,
            "Path": media_source_display_path(
                (st.get("display_name") or st.get("source_name") or "线路"), container),
            "Type": "Default",
            "Container": container,
            "Size": int(st.get("size_bytes") or 0),
            "Name": (st.get("display_name") or st.get("source_name") or "线路"),
            "IsRemote": False,
            "IsInfiniteStream": False,
            "RequiresOpening": False,
            "RequiresClosing": False,
            "ReadAtNativeFramerate": False,
            "RunTimeTicks": int(st.get("runtime_ticks") or 0),
            "SupportsTranscoding": supports_tc,
            "SupportsDirectStream": True,
            "SupportsDirectPlay": True,
            "DirectStreamUrl": prefix_emby_url(f"/emby/Videos/{item_id}/stream.{container}?Static=true&MediaSourceId={skey}"),
            "Bitrate": int(st.get("bitrate") or 0),
            "Width": int(st.get("width") or 0),
            "Height": int(st.get("height") or 0),
            "MediaStreams": raw_streams,
            "DefaultAudioStreamIndex": d_audio,
            "DefaultSubtitleStreamIndex": d_sub,
        }
        if supports_tc:
            ms["TranscodingSubProtocol"] = str(st.get("transcoding_sub_protocol") or "hls")
            ms["TranscodingContainer"] = str(st.get("transcoding_container") or "ts")
        out.append(ms)
    return out


# ---------------- 转码透传供源 Emby ----------------

def prepare_transcode_job(session, stream_rec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """在主线程备齐供源凭据（Session 非线程安全），供并行 PlaybackInfo 透传。"""
    source_id = str(stream_rec.get("source_id") or "")
    remote_item_id = str(stream_rec.get("remote_item_id") or "")
    if not source_id or source_id == "custom" or not remote_item_id:
        return None
    try:
        src = session.get(Source, uuid.UUID(source_id))
    except Exception:
        return None
    if not src:
        return None
    base, tok, uid, _pub = _source_credentials(src)
    base = str(stream_rec.get("provider_base_url") or base or "").rstrip("/")
    if not base or not tok:
        return None
    return {
        "base_url": base, "token": tok, "user_id": uid,
        "remote_item_id": remote_item_id,
        "remote_media_source_id": str(stream_rec.get("remote_media_source_id") or remote_item_id),
        "route_mode": line_mode_for_base(src, base),
        "route_key": line_route_key(source_id, base),
    }


def prepare_local_transcode_job(session, source_id: str, remote_item_id: str,
                                remote_media_source_id: str = "") -> Optional[Dict[str, Any]]:
    return prepare_transcode_job(session, {
        "source_id": source_id, "remote_item_id": remote_item_id,
        "remote_media_source_id": remote_media_source_id or remote_item_id,
    })


def build_local_upstream_url(session, source_id: str, remote_item_id: str,
                             remote_media_source_id: str = "", container: str = "mkv") -> Optional[str]:
    """本地归档资源服务端取流地址（走线路地址而非 public 地址，代理转发用）。"""
    job = prepare_local_transcode_job(session, source_id, remote_item_id, remote_media_source_id)
    if not job:
        return None
    qs = _stream_qs(job["remote_media_source_id"], job["token"], job.get("user_id") or "")
    return f"{job['base_url']}/emby/Videos/{remote_item_id}/stream.{container or 'mkv'}?{qs}"


def provider_credentials_for_stream(session, stream_key: str) -> Optional[Dict[str, Any]]:
    """字幕等子资源代理用：由 stream_key 反查供源凭据（仅服务端使用）。"""
    meta = lookup_stream_meta(stream_key)
    if not meta.get("source_id") or not meta.get("remote_item_id"):
        return None
    return prepare_transcode_job(session, {
        "source_id": meta.get("source_id"), "remote_item_id": meta.get("remote_item_id"),
        "remote_media_source_id": meta.get("remote_media_source_id"),
        "provider_base_url": meta.get("provider_base_url"),
    })


def _absolutize_provider_url(base_url: str, raw: str) -> str:
    raw = str(raw or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw
    if raw.startswith("/"):
        parts = urllib.parse.urlparse(base_url)
        return f"{parts.scheme}://{parts.netloc}{raw}"
    return base_url.rstrip("/") + "/emby/" + raw.lstrip("/")


def _default_device_profile() -> Dict[str, Any]:
    return {
        "Name": "Virtual Library Proxy",
        "MaxStreamingBitrate": 120000000,
        "MaxStaticBitrate": 120000000,
        "MusicStreamingTranscodingBitrate": 384000,
        "DirectPlayProfiles": [
            {"Container": "mkv,mp4,m4v,mov,avi,ts,m2ts,webm", "Type": "Video",
             "VideoCodec": "h264,hevc,mpeg4,vp9,av1", "AudioCodec": "aac,mp3,ac3,eac3,dts,flac,opus"},
        ],
        "TranscodingProfiles": [
            {"Container": "ts", "Type": "Video", "VideoCodec": "h264", "AudioCodec": "aac",
             "Protocol": "hls", "MaxAudioChannels": "2", "MinSegments": "1", "BreakOnNonKeyFrames": True,
             "CopyTimestamps": False, "EnableSubtitlesInManifest": True},
        ],
        "ContainerProfiles": [],
        "CodecProfiles": [],
        "ResponseProfiles": [],
        "SubtitleProfiles": [
            {"Format": "srt", "Method": "External"}, {"Format": "ass", "Method": "External"},
            {"Format": "vtt", "Method": "External"},
        ],
    }


def _normalize_device_profile(profile: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """补齐 DeviceProfile 必填字段：字段不全时部分供源 Emby PlaybackInfo 直接 500。"""
    base = _default_device_profile()
    if isinstance(profile, dict) and profile:
        merged = dict(base)
        merged.update({k: v for k, v in profile.items() if v is not None})
        profile = merged
    else:
        profile = base
    for key in ("DirectPlayProfiles", "TranscodingProfiles", "ContainerProfiles",
                "CodecProfiles", "ResponseProfiles", "SubtitleProfiles"):
        if not isinstance(profile.get(key), list):
            profile[key] = base[key]
    if not profile.get("TranscodingProfiles"):
        profile["TranscodingProfiles"] = base["TranscodingProfiles"]
    return profile


_PROVIDER_UID_CACHE: Dict[str, str] = {}


def _resolve_provider_user_id(base_url: str, token: str, headers: Dict[str, str],
                              route_mode: str = "direct", route_key: str = "") -> str:
    """供源未配 user_id 时用凭据查用户列表补齐（缺 UserId 时供源转码判定会 500）。"""
    cache_key = hashlib.sha256(f"{base_url}|{token}".encode("utf-8")).hexdigest()
    if cache_key in _PROVIDER_UID_CACHE:
        return _PROVIDER_UID_CACHE[cache_key]
    uid = ""
    try:
        r, _used = _route.routed_request(
            "GET", base_url.rstrip("/") + "/emby/Users",
            route_mode=route_mode, route_key=route_key,
            timeout=8.0, headers=dict(headers), follow_redirects=True)
        if r.status_code == 200:
            users = r.json()
            if isinstance(users, list) and users and isinstance(users[0], dict):
                uid = str(users[0].get("Id") or "")
    except Exception:
        uid = ""
    if uid:
        _PROVIDER_UID_CACHE[cache_key] = uid
    return uid


def fetch_transcoding_info(
    job: Dict[str, Any],
    device_profile: Optional[Dict[str, Any]] = None,
    play_session_id: str = "",
    max_streaming_bitrate: Optional[int] = None,
    audio_stream_index: Optional[int] = None,
    subtitle_stream_index: Optional[int] = None,
    start_time_ticks: Optional[int] = None,
    client_identity: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """转发播放器 DeviceProfile 到供源 PlaybackInfo，拿真实转码能力与 HLS 地址。
    先忠实透传；供源因可直放未给 TranscodingUrl 时，再以禁直放探一次拿到可用
    HLS（只取地址，不启动转码流）。返回 None=供源不可达（不误判为不支持）。"""
    base, tok, uid = job["base_url"], job["token"], job.get("user_id") or ""
    remote_item_id, remote_ms_id = job["remote_item_id"], job["remote_media_source_id"]
    profile = _normalize_device_profile(device_profile)
    headers = {
        "X-Emby-Token": tok, "Accept": "application/json", "Content-Type": "application/json",
        "X-Emby-Authorization": _build_outbound_auth_header(client_identity),
    }
    url = f"{base}/emby/Items/{remote_item_id}/PlaybackInfo"
    _mode = _route.normalize_route_mode(job.get("route_mode"))
    _rkey = str(job.get("route_key") or "")
    if not uid:
        uid = _resolve_provider_user_id(base, tok, headers, _mode, _rkey)

    def _call(enable_direct: bool, use_profile: Optional[Dict[str, Any]] = None,
              use_max_bitrate: Optional[int] = None) -> Optional[Dict[str, Any]]:
        body: Dict[str, Any] = {
            "UserId": uid, "DeviceProfile": use_profile or profile,
            "MediaSourceId": remote_ms_id,
            "EnableDirectPlay": enable_direct, "EnableDirectStream": enable_direct,
            "EnableTranscoding": True, "AllowVideoStreamCopy": True, "AllowAudioStreamCopy": True,
            "AutoOpenLiveStream": False,
        }
        if play_session_id:
            body["PlaySessionId"] = play_session_id
        effective_max = use_max_bitrate if use_max_bitrate is not None else max_streaming_bitrate
        if effective_max:
            body["MaxStreamingBitrate"] = int(effective_max)
        if audio_stream_index is not None:
            body["AudioStreamIndex"] = int(audio_stream_index)
        if subtitle_stream_index is not None:
            body["SubtitleStreamIndex"] = int(subtitle_stream_index)
        if start_time_ticks:
            body["StartTimeTicks"] = int(start_time_ticks)
        try:
            r, _used = _route.routed_request(
                "POST", url, route_mode=_mode, route_key=_rkey,
                timeout=9.0, headers=dict(headers), follow_redirects=True,
                json=body, params={"UserId": uid} if uid else None)
            if r.status_code != 200:
                return None
            data = r.json()
        except Exception:
            return None
        sources = [m for m in (data.get("MediaSources") or []) if isinstance(m, dict)]
        if not sources:
            return {"supports_transcoding": False}
        chosen = next((m for m in sources if str(m.get("Id") or "") == str(remote_ms_id)), sources[0])
        tc_url = _absolutize_provider_url(base, str(chosen.get("TranscodingUrl") or ""))
        return {
            "supports_transcoding": bool(chosen.get("SupportsTranscoding")) or bool(tc_url),
            "transcoding_url": tc_url,
            "transcoding_sub_protocol": str(chosen.get("TranscodingSubProtocol") or "hls"),
            "transcoding_container": str(chosen.get("TranscodingContainer") or "ts"),
            "default_audio_stream_index": chosen.get("DefaultAudioStreamIndex"),
            "default_subtitle_stream_index": chosen.get("DefaultSubtitleStreamIndex"),
            "media_streams": sanitize_media_streams(list(chosen.get("MediaStreams") or []), base),
            "play_session_id": str(data.get("PlaySessionId") or ""),
        }

    first = _call(True)
    if first is None:
        return None
    if first.get("transcoding_url"):
        return first
    # 可直放时供源不给 HLS：以空 DirectPlayProfiles 禁直放探一次（码率保持高档，
    # 不用低码率硬逼），确保 SenPlayer/Infuse 需要转码时有可用 HLS 地址。
    probe_profile = dict(profile)
    probe_profile["DirectPlayProfiles"] = []
    probe_max = min(int(max_streaming_bitrate), 40000000) if max_streaming_bitrate else 40000000
    probe_profile["MaxStreamingBitrate"] = probe_max
    probe = _call(False, use_profile=probe_profile, use_max_bitrate=probe_max)
    if probe and probe.get("transcoding_url"):
        probe["supports_transcoding"] = True
        # 默认音轨/字幕以忠实透传那次为准
        for k in ("default_audio_stream_index", "default_subtitle_stream_index"):
            if first.get(k) is not None:
                probe[k] = first[k]
        return probe
    if probe is not None:
        first["supports_transcoding"] = bool(first.get("supports_transcoding")) and bool(probe.get("supports_transcoding"))
    return first
