"""进程内 TTL 缓存工具（v2.5.47 审查清单第 2 项）。

新缓存一律走本工具：get/set/invalidate + 锁 + TTL，不再各写一份
``{key: (at, value)}`` 手工过期判断。存量缓存逐步迁入；v2.5.48 起支持 SWR：ttl 为新鲜期、stale_ttl 为过期后仍可回旧值的
窗口（get_entry 区分 fresh/stale/miss），_root_boxsets_cache 已迁入；
代际防旧写回仍由调用方 generation 守卫。

语义约定：
- get 过期即删并返回 default；存入的 None 与未命中同为 None，
  需要区分负缓存时传哨兵 default。
- peek 返回过期旧值（失败兜底用，如模式读取异常时保留上次模式）。
- invalidate() 无参清全部，带 key 只清一条；clear 为其别名。
- maxsize 超限时整表清空（简单粗暴但有界，防无界增长）。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, Hashable, Optional, Tuple


class TtlCache:
    def __init__(self, ttl: float = 60.0, maxsize: int = 512,
                 stale_ttl: float = 0.0) -> None:
        self._ttl = float(ttl)
        self._stale_ttl = max(0.0, float(stale_ttl))
        self._maxsize = max(1, int(maxsize))
        self._lock = threading.RLock()
        # key -> (fresh_expires_at, value, stored_at)
        self._data: Dict[Hashable, Tuple[float, Any, float]] = {}

    def get(self, key: Hashable, default: Any = None) -> Any:
        now = time.time()
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return default
            if now >= hit[0]:
                if not self._stale_ttl or now - hit[2] >= self._stale_ttl:
                    self._data.pop(key, None)
                return default
            return hit[1]

    def peek(self, key: Hashable, default: Any = None) -> Any:
        """取旧值不看过期（兜底）；从未存过返回 default。"""
        with self._lock:
            hit = self._data.get(key)
            return hit[1] if hit is not None else default

    def get_entry(self, key: Hashable) -> Tuple[Any, str]:
        """SWR 读取：返回 (value, fresh|stale|miss)。stale 窗内回旧值，
        超窗删除并 miss。无 stale_ttl 时过期即 miss。"""
        now = time.time()
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return None, "miss"
            if now < hit[0]:
                return hit[1], "fresh"
            if self._stale_ttl and now - hit[2] < self._stale_ttl:
                return hit[1], "stale"
            self._data.pop(key, None)
            return None, "miss"

    def set_aged(self, key: Hashable, value: Any, age: float) -> Any:
        """以指定年龄写入（测试注入 stale 条目用）。"""
        stored = time.time() - float(age)
        with self._lock:
            self._data[key] = (stored + self._ttl, value, stored)
        return value

    def set(self, key: Hashable, value: Any, ttl: Optional[float] = None) -> Any:
        with self._lock:
            if len(self._data) >= self._maxsize and key not in self._data:
                self._data.clear()
            now = time.time()
            self._data[key] = (now + (self._ttl if ttl is None else float(ttl)), value, now)
        return value

    def invalidate(self, key: Optional[Hashable] = None) -> None:
        with self._lock:
            if key is None:
                self._data.clear()
            else:
                self._data.pop(key, None)

    clear = invalidate

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)
