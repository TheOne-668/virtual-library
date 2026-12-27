"""高性能进程内读快照缓存层（v2.2.0）。

核心目标：
1. 消除仪表盘、评分中心、智能片单、人物收藏、缺源中心、观看历史、片单排序等
   页面反复全表扫描 `works`（单次 ORM 反序列化 ~360ms）造成的卡顿。
2. 采用 60 秒 SWR（Stale-While-Revalidate）单飞后台刷新策略：热路径 <1ms，
   过期后仍瞬时返回旧快照并在后台单线程刷新；失效分级（v2.4.30）：收藏/评分/
   标签/已看等轻操作只补丁快照单部字段并失效 dashboard/works/watch_queue
   轻量键，绝不连带整库快照与观看历史；仅 WatchEvent 写入失效历史，结构性
   变更（入库/删库/同步/恢复）才整库失效。
3. Work 模型无懒加载外键关系，expunge_all() 后为纯内存只读对象，跨线程读取安全。
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from sqlalchemy import select

from ..models.schema import Tombstone, Work

# v2.5.48 阶段 2：逆向依赖斩断——perf_cache 不再反向 import
# 上层 routes/router；上层模块 import 时注册回调，
# 本模块只调注册表。worker 进程未注册时为 no-op（app 侧靠
# cache_epoch 感知 worker 写入后清缓存）。
_cache_invalidators: Dict[str, Callable[[], None]] = {}
_warm_hooks: Dict[str, Callable[[], None]] = {}


def register_cache_invalidator(name: str, fn: Callable[[], None]) -> None:
    _cache_invalidators[name] = fn


def register_warm_hook(name: str, fn: Callable[[], None]) -> None:
    _warm_hooks[name] = fn


def _run_invalidator(name: str) -> None:
    fn = _cache_invalidators.get(name)
    if fn is not None:
        try:
            fn()
        except Exception:
            pass

SNAPSHOT_TTL_SECONDS = 60.0

_works_lock = threading.RLock()  # 冷载持锁内会调 _personalize_snapshot 再取锁，须可重入（普通用户首访防死锁）
_works_cache: Dict[str, Any] = {
    "at": 0.0,
    "alive": None,      # List[Work] (expunged, read-only)
    "by_id": None,      # Dict[uuid.UUID, Work]
    "dead": None,       # Set[uuid.UUID]
    "refreshing": False,
    "generation": 0,    # 失效代际：后台刷新跨失效完成时不得覆盖新快照
    "version": 0,       # 快照版本：个性化副本缓存随之失效
}
_personalized_cache: Dict[Any, Any] = {}

_history_lock = threading.Lock()
_history_cache: Dict[str, Dict[str, Any]] = {}  # 多用户：按用户前缀分桶，历史不串
_history_generation = 0


def _load_works_snapshot_fresh() -> Tuple[List[Work], Dict[uuid.UUID, Work], Set[uuid.UUID]]:
    from ..db.session import Session

    with Session() as s:
        dead: Set[uuid.UUID] = set(
            s.scalars(
                select(Tombstone.work_id).where(
                    Tombstone.active.is_(True),
                    Tombstone.scope == "work",
                    Tombstone.work_id.is_not(None),
                )
            ).all()
        )
        rows = list(s.scalars(select(Work).where(Work.merged_into_work_id.is_(None))).all())
        s.expunge_all()
    alive = [w for w in rows if w.work_id not in dead] if dead else rows
    by_id = {w.work_id: w for w in alive}
    return alive, by_id, dead


def _refresh_works_snapshot_bg(generation: int) -> None:
    try:
        alive, by_id, dead = _load_works_snapshot_fresh()
        with _works_lock:
            if (_works_cache["alive"] is not None
                    and _works_cache["generation"] == generation):
                _works_cache.update(at=time.time(), alive=alive, by_id=by_id, dead=dead)
                _works_cache["version"] += 1
                _personalized_cache.clear()
                expire_response_keys("dashboard:", "works:")
    except Exception:
        pass
    finally:
        with _works_lock:
            if _works_cache["generation"] == generation:
                _works_cache["refreshing"] = False


def _personalize_snapshot(alive, by_id, dead):
    """多用户：普通用户拿到 overlay 个人字段的作品副本，共享快照不被污染。"""
    from .users import current_user, personalize_works

    u = current_user()
    if u is None or u.get("role") == "super_admin":
        return alive, by_id, dead
    # 个性化副本按快照版本+用户缓存：同一版本内反复取快照不再逐部复制 2000+ 部
    cache_key = (_works_cache["version"], str(u.get("user_id") or ""))
    hit = _personalized_cache.get(cache_key)
    if hit is not None:
        return hit[0], hit[1], dead
    from ..db.session import Session

    with Session() as s:
        rows = personalize_works(s, alive)
    result = (rows, {w.work_id: w for w in rows})
    with _works_lock:
        if _works_cache["version"] == cache_key[0]:
            if len(_personalized_cache) > 64:
                _personalized_cache.clear()
            _personalized_cache[cache_key] = result
    return result[0], result[1], dead


def get_alive_works_snapshot(
    _session: Any = None,
) -> Tuple[List[Work], Dict[uuid.UUID, Work], Set[uuid.UUID]]:
    """返回全库有效作品只读快照 `(alive_list, by_id_map, dead_ids)`，60s SWR 缓存。"""
    now = time.time()
    alive = _works_cache["alive"]
    if alive is not None:
        if now - _works_cache["at"] >= SNAPSHOT_TTL_SECONDS:
            with _works_lock:
                if (
                    not _works_cache["refreshing"]
                    and _works_cache["alive"] is not None
                    and time.time() - _works_cache["at"] >= SNAPSHOT_TTL_SECONDS
                ):
                    _works_cache["refreshing"] = True
                    threading.Thread(target=_refresh_works_snapshot_bg,
                                     args=(_works_cache["generation"],), daemon=True).start()
        return _personalize_snapshot(alive, _works_cache["by_id"], _works_cache["dead"])

    with _works_lock:
        if _works_cache["alive"] is not None:
            return _personalize_snapshot(
                _works_cache["alive"], _works_cache["by_id"], _works_cache["dead"])
        alive, by_id, dead = _load_works_snapshot_fresh()
        _works_cache.update(at=time.time(), alive=alive, by_id=by_id, dead=dead)
        _works_cache["version"] += 1
        _personalized_cache.clear()
        return _personalize_snapshot(alive, by_id, dead)


_response_lock = threading.Lock()
_response_cache: Dict[str, Tuple[float, Any]] = {}
_response_refreshing: Set[str] = set()
_response_key_locks: Dict[str, threading.Lock] = {}
_response_generation = 0


def _response_key_lock(key: str) -> threading.Lock:
    with _response_lock:
        lock = _response_key_locks.get(key)
        if lock is None:
            if len(_response_key_locks) > 512:
                _response_key_locks.clear()
            lock = threading.Lock()
            _response_key_locks[key] = lock
        return lock


def _refresh_response_bg(key: str, builder_fn: Callable[[], Any],
                         generation: int, user_ctx: Any, has_user_ctx: bool = True) -> None:
    try:
        from .users import set_current_user

        if has_user_ctx:
            set_current_user(user_ctx)
        fresh = builder_fn()
        with _response_lock:
            # 构建期间发生写失效：旧结果不得回填覆盖失效状态
            if generation == _response_generation and key in _response_cache:
                _response_cache[key] = (time.time(), fresh)
    except Exception:
        pass
    finally:
        with _response_lock:
            _response_refreshing.discard(key)


def get_cached_response(key: str, builder_fn: Callable[[], Any], ttl: float = 30.0) -> Any:
    """重接口响应缓存：30s TTL + 过期 SWR 单飞后台刷新。

    写操作经 invalidate_* 立即清空，零陈旧；无写时过期先回旧值、后台单线程
    重算，避免仪表盘/模板等重接口每 30s 并发重复重算造成尖峰。冷启动同 key
    单飞，不同 key 可并行。"""
    from .users import _current_user, _NO_CONTEXT, user_cache_prefix

    raw_user_ctx = _current_user.get()
    has_user_ctx = raw_user_ctx is not _NO_CONTEXT
    user_ctx = raw_user_ctx if has_user_ctx else None
    key = user_cache_prefix() + key
    now = time.time()
    with _response_lock:
        hit = _response_cache.get(key)
        generation = _response_generation
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
        if hit is not None:
            if key not in _response_refreshing:
                _response_refreshing.add(key)
                # v3.5.40 / v3.5.50 / C6：后台刷新线程完整继承 contextvars 且区分 _NO_CONTEXT，
                # 防止把后台/超管上下文退化为匿名 None。
                import contextvars as _ctxvars
                _ctx = _ctxvars.copy_context()
                threading.Thread(
                    target=lambda _u=user_ctx, _h=has_user_ctx: _ctx.run(
                        _refresh_response_bg, key, builder_fn,
                        generation, _u, _h),
                    daemon=True).start()
            return hit[1]
    # 冷启动单飞：同 key 只算一次，其余等待后命中
    with _response_key_lock(key):
        with _response_lock:
            hit = _response_cache.get(key)
            if hit is not None and time.time() - hit[0] < ttl:
                return hit[1]
            generation = _response_generation
        fresh = builder_fn()
        with _response_lock:
            if generation == _response_generation:
                _response_cache[key] = (time.time(), fresh)
        return fresh


def get_cached_json_response(key: str, builder_fn: Callable[[], Any], ttl: float = 30.0):
    """同 get_cached_response，但缓存预渲染 JSON 字节，省每次 jsonable 编码
    （缺源中心 34KB 响应编码占大头）。返回 Starlette Response。"""
    import json as _json
    from starlette.responses import Response as _Response

    def _build_bytes() -> bytes:
        return _json.dumps(builder_fn(), ensure_ascii=False, default=str).encode("utf-8")

    body = get_cached_response("json:" + key, _build_bytes, ttl=ttl)
    return _Response(content=body, media_type="application/json")


def prime_cached_json_response(key: str, payload: Any) -> None:
    """写操作已算出最新 payload 时直接预热 JSON 响应缓存，避免下一次读冷重算。"""
    import json as _json
    body = _json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    from .users import user_cache_prefix

    with _response_lock:
        _response_cache[user_cache_prefix() + "json:" + key] = (time.time(), body)


def invalidate_response_cache() -> None:
    global _response_generation
    with _response_lock:
        _response_generation += 1
        _response_cache.clear()
        _response_refreshing.clear()


def invalidate_response_keys(*fragments: str) -> int:
    """只失效键名含任一片段的响应缓存（分级失效），其余热键保留。

    代际递增防止失效前已在后台重算的旧结果回填；被移除键下一次访问
    单飞重算，未被移除键仍命中。返回移除条数。"""
    global _response_generation
    frags = tuple(f for f in fragments if f)
    if not frags:
        return 0
    with _response_lock:
        _response_generation += 1
        doomed = [k for k in _response_cache if any(f in k for f in frags)]
        for k in doomed:
            _response_cache.pop(k, None)
            _response_refreshing.discard(k)
        return len(doomed)


def expire_response_keys(*fragments: str) -> int:
    """把匹配响应键标记过期但保留旧值：下一次访问 SWR 先回旧值、
    后台单飞刷新（用于子缓存后台刷新完成后的连带更新，不阻塞首访）。"""
    global _response_generation
    frags = tuple(f for f in fragments if f)
    if not frags:
        return 0
    with _response_lock:
        _response_generation += 1
        n = 0
        for k in list(_response_cache):
            if any(f in k for f in frags):
                _response_cache[k] = (0.0, _response_cache[k][1])
                _response_refreshing.discard(k)
                n += 1
        return n


def patch_work_snapshot(work_id: Any, fields: Dict[str, Any]) -> bool:
    """轻操作后就地补丁共享快照里单部作品字段，避免整库快照失效重载。

    普通用户个性化副本随后清掉重 overlay（个人字段默认值覆盖，不串
    超级管理员存量）；快照未加载时无需补丁，下次冷载即最新。"""
    if not fields:
        return False
    with _works_lock:
        by_id = _works_cache.get("by_id") or {}
        w = by_id.get(work_id)
        if w is None:
            # 兼容 str 形式 work_id
            try:
                w = by_id.get(uuid.UUID(str(work_id)))
            except Exception:
                w = None
        if w is None:
            return False
        for k, v in fields.items():
            if hasattr(w, k):
                setattr(w, k, list(v) if isinstance(v, list) else
                        dict(v) if isinstance(v, dict) else v)
        _works_cache["version"] += 1
        _personalized_cache.clear()
        return True


# 轻操作只动这些轻量响应键：dashboard 计数/看板、works 列表、MP 订阅
# 追看角标。历史、整库快照、emby-views/mapping/collections/smart 等重键
# 不连带（30s SWR 后台刷新），杜绝一次收藏打穿全站缓存雪崩。
LIGHT_RESPONSE_FRAGMENTS = ("dashboard:", "works:", "mp-subs:")


def invalidate_light_caches(work_id: Any = None,
                            fields: Optional[Dict[str, Any]] = None,
                            watch_queue: bool = True,
                            history: bool = False) -> None:
    """收藏/评分/标签/已看/进度等轻操作的分级失效入口。

    fields 为该作品已落库的最新字段（补丁快照）；history 仅当本次操作
    真正写入/删除 WatchEvent 时才传 True。"""
    if work_id is not None and fields:
        patch_work_snapshot(work_id, fields)
    # 普通用户个人字段在 overlay：清个性化副本，下次读重新 overlay 最新值
    with _works_lock:
        _personalized_cache.clear()
    if watch_queue:
        try:
            from .watch_queue import invalidate_watch_queue_cache
            invalidate_watch_queue_cache(cascade_snapshot=False)
        except Exception:
            pass
    invalidate_response_keys(*LIGHT_RESPONSE_FRAGMENTS)
    if history:
        invalidate_history_cache()


def invalidate_works_snapshot(history: bool = False) -> None:
    """结构性变更（入库/删库/墓碑/同步/恢复）后失效整库作品快照。

    v2.4.30 分级：默认不再连带观看历史——仅 WatchEvent 写入/删除的
    路径显式传 history=True；响应缓存全清（结构变了各页计数都可能变）。"""
    with _works_lock:
        _works_cache.update(at=0.0, alive=None, by_id=None, dead=None, refreshing=False)
        _works_cache["generation"] += 1
        _works_cache["version"] += 1
        _personalized_cache.clear()
    if history:
        invalidate_history_cache()
    invalidate_response_cache()


def invalidate_history_cache(hard: bool = False) -> None:
    """失效观看历史缓存。默认 SWR 过期保留旧条目（WatchEvent 写入后
    dashboard/历史页先回旧值、后台重建 ~4s 不阻塞首访）；hard=True
    整桶清空（删用户等必须立即消失的场景）。"""
    global _history_generation
    with _history_lock:
        _history_generation += 1
        if hard:
            _history_cache.clear()
        else:
            for bucket in _history_cache.values():
                bucket["at"] = 0.0
                bucket["refreshing"] = False


def get_history_entries_cached(builder_fn: Callable[[], List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """观看历史全量归并明细缓存（60s SWR + 写操作即时失效；多用户分桶）。"""
    import contextvars as _ctxvars
    from .users import _current_user, _NO_CONTEXT, set_current_user, user_cache_prefix

    bucket_key = user_cache_prefix()
    raw_user_ctx = _current_user.get()
    has_user_ctx = raw_user_ctx is not _NO_CONTEXT
    user_ctx = raw_user_ctx if has_user_ctx else None
    now = time.time()
    with _history_lock:
        bucket = _history_cache.setdefault(
            bucket_key, {"at": 0.0, "entries": None, "refreshing": False})
    entries = bucket["entries"]
    if entries is not None:
        if now - bucket["at"] >= SNAPSHOT_TTL_SECONDS:
            with _history_lock:
                if (not bucket["refreshing"] and bucket["entries"] is not None
                        and time.time() - bucket["at"] >= SNAPSHOT_TTL_SECONDS):
                    bucket["refreshing"] = True

                    generation = _history_generation
                    _ctx = _ctxvars.copy_context()

                    def _bg() -> None:
                        if has_user_ctx:
                            set_current_user(user_ctx)
                        try:
                            fresh = builder_fn()
                            with _history_lock:
                                if (bucket["entries"] is not None
                                        and generation == _history_generation):
                                    bucket.update(at=time.time(), entries=fresh)
                                    expire_response_keys("dashboard:")
                        except Exception:
                            pass
                        finally:
                            with _history_lock:
                                if generation == _history_generation:
                                    bucket["refreshing"] = False

                    threading.Thread(target=lambda: _ctx.run(_bg), daemon=True).start()
        return entries
    with _history_lock:
        if bucket["entries"] is not None:
            return bucket["entries"]
        fresh = builder_fn()
        bucket.update(at=time.time(), entries=fresh)
        return fresh


def invalidate_all_read_caches(include_watch_queue: bool = True, include_boxsets: bool = True,
                               history: bool = False) -> None:
    """结构性变更统一失效作品快照、追看队列与 Emby 子片单缓存。

    history 默认 False：仅 WatchEvent 写入/删除（删用户、Trakt 历史导入等）
    才显式 True，轻操作禁止走本函数（改走 invalidate_light_caches）。"""
    invalidate_works_snapshot(history=history)
    if include_watch_queue:
        try:
            from .watch_queue import invalidate_watch_queue_cache
            invalidate_watch_queue_cache(cascade_snapshot=False, hard=True)
        except Exception:
            pass
    if include_boxsets:
        _run_invalidator("root_boxsets")


class _WarmRequest:
    """预热 dashboard 用的最小请求替身：内网可信标记与真实内网首访一致。"""
    client = type("_C", (), {"host": "127.0.0.1"})()
    headers: Dict[str, str] = {}
    query_params: Dict[str, str] = {}


_warm_lock = threading.Lock()
_warm_running = False
_warm_pending = False


def warm_startup_caches() -> None:
    """异步预热核心只读缓存（启动/结构性同步后），首访即享热缓存。

    单飞合并：预热进行中再次触发只记 pending，当前轮结束补跑一轮，
    避免同步事件连发时多线程重复重算同一批重键。"""
    global _warm_running, _warm_pending
    with _warm_lock:
        if _warm_running:
            _warm_pending = True
            return
        _warm_running = True

    def _warm() -> None:
        global _warm_running, _warm_pending
        try:
            # 以超级管理员身份预热：响应/历史/追看缓存按 user 前缀分桶，
            # 无上下文预热会落 u:admin 桶、真实首访（超级管理员 uid）命不中。
            try:
                from ..db.session import Session as _S
                from .users import admin_user_dict, set_current_user
                with _S() as _s:
                    set_current_user(admin_user_dict(_s))
                    _s.commit()
            except Exception:
                pass
            get_alive_works_snapshot()
            from ..db.session import Session
            from .watch_queue import compute_watch_queue

            with Session() as s:
                compute_watch_queue(s, adult_mode="all")
            from .mp_sync import get_mp_subscriptions
            get_mp_subscriptions()
            # v2.5.48：history/dashboard/emby-views/mapping/mp-subs 与
            # 播放器 Views/Counts 预热改由 routes/router 注册的 warm hook
            # 执行，本模块不再反向 import 上层。
            for _hook in list(_warm_hooks.values()):
                try:
                    _hook()
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            with _warm_lock:
                _warm_running = False
                again = _warm_pending
                _warm_pending = False
            if again:
                warm_startup_caches()

    threading.Thread(target=_warm, daemon=True, name="vl-cache-warmup").start()
