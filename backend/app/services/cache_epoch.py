"""双进程缓存一致性 epoch（v2.5.48 阶段 2，不上 Redis）。

vl-worker 写库（同步/盯源/进度）后递增 AppState cache_epoch；
vl-app 请求前节流比对 epoch，变化才清本进程读缓存并后台预热。
app 自身写操作已就地失效，不递增，避免自触发全清。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

EPOCH_KEY = "cache_epoch"


def current_epoch(session=None) -> int:
    from ..db.session import Session
    from .app_state import read_state

    if session is not None:
        data, _ = read_state(session, EPOCH_KEY)
        return int(data.get("epoch") or 0)
    with Session() as s:
        data, _ = read_state(s, EPOCH_KEY)
        return int(data.get("epoch") or 0)


def bump_cache_epoch(session=None) -> int:
    """递增 epoch。传 session 时跟随调用方事务（不 commit）；
    不传则自开 session 并 commit。"""
    from ..db.session import Session
    from .app_state import merge_state, read_state

    if session is not None:
        data, _ = read_state(session, EPOCH_KEY)
        epoch = int(data.get("epoch") or 0) + 1
        merge_state(session, EPOCH_KEY,
                    {"epoch": epoch, "at": datetime.now(timezone.utc).isoformat()})
        return epoch
    with Session() as s:
        epoch = bump_cache_epoch(s)
        s.commit()
        return epoch


class EpochWatcher:
    """app 进程侧观察者：节流读 epoch，变化触发一次失效回调。"""

    def __init__(self, interval: float = 2.0) -> None:
        self._interval = float(interval)
        self._last_epoch: Optional[int] = None
        self._last_check = 0.0
        self._lock = threading.Lock()

    def check(self, on_change: Callable[[int], None]) -> bool:
        now = time.time()
        with self._lock:
            if now - self._last_check < self._interval:
                return False
            self._last_check = now
            try:
                epoch = current_epoch()
            except Exception:
                return False
            if self._last_epoch is None:
                self._last_epoch = epoch  # 首查只记基线，启动缓存本就冷/预热中
                return False
            if epoch == self._last_epoch:
                return False
            self._last_epoch = epoch
        on_change(epoch)
        return True
