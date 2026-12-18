# -*- coding: utf-8 -*-
"""v2.4.55 Emby webhook 防抖合并 + 24h 全量兜底默认值。"""
import time

from app.core import config
from app.services import sync_engine as se


def test_default_full_sync_interval_24h():
    assert config.SYNC_INTERVAL_HOURS == 24


def test_webhook_debounce_merges_batch(monkeypatch):
    calls = []
    monkeypatch.setattr(se, "sync_emby_items_incremental",
                        lambda batch: calls.append(dict(batch)) or {"items": len(batch)})
    monkeypatch.setattr(config, "EMBY_WEBHOOK_DEBOUNCE_SECONDS", 1)
    r1 = se.schedule_emby_webhook_sync(["a1"], "library.new")
    r2 = se.schedule_emby_webhook_sync(["a2", "a1"], "library.new")
    assert r1["accepted"] and r2["pending"] == 2
    time.sleep(1.6)
    assert calls == [{"a1": "library.new", "a2": "library.new"}]
    st = se.emby_webhook_status()
    assert st["pending"] == 0 and st["last"]["ok"] is True
