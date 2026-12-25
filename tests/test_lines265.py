# -*- coding: utf-8 -*-
"""v2.6.5 线路只暴露 current + 同大小同码率去重（记账不删）。"""
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as NS
from app.services.stream_resolver import filter_exposed_resources as f
now = datetime.now(timezone.utc)
def rv(av, size, br, days=0):
    return NS(availability=av, size_bytes=size, bitrate=br, last_seen_at=now - timedelta(days=days))
def test_jiazai_aomen_three_lines_to_one():
    rows = [rv('suspected_missing', 4979675360, 14602928, 2),
            rv('missing_once', 4979675360, 14602928, 1),
            rv('current', 4979675360, 14602928, 0)]
    out = f(rows); assert len(out) == 1 and out[0].availability == 'current'
def test_no_current_fallback_latest():
    out = f([rv('suspected_missing', 100, 10, 5), rv('missing_once', 200, 20, 1)])
    assert len(out) == 1 and out[0].size_bytes == 200
def test_current_dedup_same_size_bitrate():
    assert len(f([rv('current',100,10), rv('current',100,10), rv('current',200,20)])) == 2
def test_zero_size_not_deduped():
    assert len(f([rv('current',0,0), rv('current',0,0)])) == 2
def test_empty():
    assert f([]) == []
