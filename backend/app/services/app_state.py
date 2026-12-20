"""AppState 版本信封 + 配置 CAS（P2/P3，v2.5.23）。

信封形态（与存量读者兼容）：value 仍是原 dict，仅多两个保留键
``_vl_envelope=1`` 与 ``_rev=<int>``；已知字段读者忽略保留键，
旧版代码回滚读新数据也不会崩（多余键被各 normalize 过滤）。

CAS：写入走 merge_state()——PG 用 advisory xact lock 串行化同 key
读-改-写（app/worker 两进程都覆盖），_rev 单调递增；调用方传
expected_rev 时不一致抛 StateConflict（HTTP 层转 409），防两个
页面/进程互相覆盖新配置（如 token 被旧表单回滚）。
sqlite（测试）无 advisory lock，退化为进程内锁 + rev 校验。
"""
from __future__ import annotations

import threading
from typing import Any, Dict, Optional, Tuple

ENVELOPE_KEY = "_vl_envelope"
REV_KEY = "_rev"
ENVELOPE_VERSION = 1

_local_locks: Dict[str, threading.Lock] = {}
_local_guard = threading.Lock()


class StateConflict(Exception):
    """expected_rev 与当前 rev 不一致：配置已被别处更新。"""

    def __init__(self, key: str, expected: int, actual: int):
        super().__init__(f"配置「{key}」已被更新（rev {expected} → {actual}），请刷新后重试")
        self.key, self.expected, self.actual = key, expected, actual


def _local_lock(key: str) -> threading.Lock:
    with _local_guard:
        return _local_locks.setdefault(key, threading.Lock())


def state_rev(value: Any) -> int:
    if isinstance(value, dict):
        try:
            return int(value.get(REV_KEY) or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def unwrap_state(value: Any) -> Tuple[Dict[str, Any], int]:
    """返回 (去掉信封保留键的 data, rev)；存量无信封数据 rev=0。"""
    if not isinstance(value, dict):
        return {}, 0
    data = {k: v for k, v in value.items() if k not in (ENVELOPE_KEY, REV_KEY)}
    return data, state_rev(value)


def wrap_state(data: Dict[str, Any], rev: int) -> Dict[str, Any]:
    out = {k: v for k, v in dict(data or {}).items()
           if k not in (ENVELOPE_KEY, REV_KEY)}
    out[ENVELOPE_KEY] = ENVELOPE_VERSION
    out[REV_KEY] = int(rev)
    return out


def read_state(session, key: str) -> Tuple[Dict[str, Any], int]:
    from ..models.schema import AppState

    row = session.get(AppState, key)
    return unwrap_state(row.value if row else None)


def _advisory_lock(session, key: str) -> None:
    """PG 事务级 advisory lock（commit/rollback 自动释放）；sqlite 跳过。"""
    try:
        bind = session.get_bind()
        if bind is None or bind.dialect.name != "postgresql":
            return
        from sqlalchemy import text

        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
            {"k": f"vl-app-state:{key}"},
        )
    except Exception:
        # 锁失败不阻断保存：仍有 rev 校验兜底
        pass


def merge_state(session, key: str, data: Dict[str, Any],
                expected_rev: Optional[int] = None) -> int:
    """CAS 写 AppState：校验 rev、递增 rev、写信封。返回新 rev。

    不 commit（跟随调用方事务）；expected_rev=None 表示不校验
    （worker 状态回写等后写胜出场景），但仍串行化 + 递增 rev。
    """
    from ..models.schema import AppState

    with _local_lock(key):
        _advisory_lock(session, key)
        row = session.get(AppState, key)
        actual = state_rev(row.value if row else None)
        if expected_rev is not None and int(expected_rev) != actual:
            raise StateConflict(key, int(expected_rev), actual)
        new_rev = actual + 1
        session.merge(AppState(key=key, value=wrap_state(data, new_rev)))
        if hasattr(session, "flush"):
            session.flush()
        return new_rev
