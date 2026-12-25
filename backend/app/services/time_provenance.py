"""观看时间出处铁律（v2.5.77）：未知不填充、推导不外推、回流丢弃。

last_played_at 只接受源服真实日期 / Trakt / 手动(Vidora) 三类出处并记
last_played_source。跨出处按可信度：manual/vidora > emby/trakt > import/derived。
存量无出处（unknown）被任一真实出处覆盖（哪怕更旧——假时间常是最大值，
单调取大会把真实旧时间永远挡在外面）。
"""
from datetime import datetime, timezone

TRUST = {"manual": 3, "vidora": 3, "emby": 2, "trakt": 2,
         "import": 1, "derived": 1, "sync": 1, "unknown": 0, "": 0}

def _aware(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

def is_blocked_fake(obj, dt) -> bool:
    if dt is None or obj is None:
        return False
    meta = getattr(obj, "meta_json", None)
    if not isinstance(meta, dict):
        return False
    for raw in meta.get("blocked_fake_last_played") or []:
        try:
            b = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if abs((_aware(dt) - _aware(b)).total_seconds()) < 2:
                return True
        except Exception:
            continue
    return False

def record_last_played(obj, dt, source: str) -> bool:
    """按出处规则写入 last_played_at。dt 为 None 绝不编造。返回是否写入。"""
    dt = _aware(dt)
    if dt is None or obj is None or is_blocked_fake(obj, dt):
        return False
    src = str(source or "unknown").strip().lower() or "unknown"
    cur = _aware(getattr(obj, "last_played_at", None))
    cur_src = str(getattr(obj, "last_played_source", "") or "unknown").strip().lower()
    if cur is not None:
        if TRUST.get(src, 0) < TRUST.get(cur_src, 0):
            return False
        if TRUST.get(src, 0) == TRUST.get(cur_src, 0) and dt <= cur:
            return False
        # 可信度更高：即使更旧也覆盖（出处升级，治假时间最大值污染）
    obj.last_played_at = dt
    try:
        obj.last_played_source = src
    except Exception:
        pass
    return True

def may_export_last_played(obj) -> bool:
    """外推门控：推导/导入时间永不外推；无出处且带微秒（本地写入特征）
    且无本地事件佐证时不外推（沿用 v2.5.71 口径的出处版）。"""
    dt = getattr(obj, "last_played_at", None)
    if dt is None:
        return False
    src = str(getattr(obj, "last_played_source", "") or "").strip().lower()
    if src in ("derived", "import"):
        return False
    if src in ("manual", "vidora", "emby", "trakt", "sync"):  # v2.6.6 同步补时间可外推
        return True
    return not bool(getattr(dt, "microsecond", 0))
