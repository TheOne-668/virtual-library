# -*- coding: utf-8 -*-
"""v2.4.53 供源请求统计 + token 失效熔断：401 记账、连续 3 次熔断、半开/重置、聚合接口数据。"""
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.db.session import Session, init_db
from app.models.schema import ProviderCircuitState, Source, utcnow
from app.services import provider_stats as ps


def _mk_source(name):
    init_db()
    with Session() as s:
        old = s.query(Source).filter_by(name=name).first()
        if old:
            s.delete(old)
            s.commit()
        src = Source(kind="emby_provider", name=name, base_url="https://example.invalid",
                     enabled=True, config_json={"provider_enabled": True})
        s.add(src)
        s.commit()
        return str(src.source_id)


def test_auth_circuit_and_stats():
    sid = _mk_source("统计测试服2453")
    assert ps.circuit_allows(sid)[0] is True
    for _ in range(2):
        assert ps.record_request(sid, "items", 401, 120, "HTTP 401") == "auth_error"
    assert ps.circuit_allows(sid)[0] is True  # 未达阈值
    ps.record_request(sid, "items", 401, 110, "HTTP 401")
    allowed, why = ps.circuit_allows(sid)
    assert allowed is False and "熔断" in why and "token" in why
    ps.record_request(sid, "items", 200, 300)
    ps.record_request(sid, "items", 502, 5000, "HTTP 502")
    ps.flush_stats()
    ov = ps.provider_stats_overview(hours=24)
    item = next(x for x in ov["sources"] if x["source_id"] == sid)
    assert item["total"] == 5 and item["ok"] == 1 and item["auth_error"] == 3
    assert item["server_error"] == 1 and item["error_rate"] == 80.0
    assert item["peak_hour_total"] >= 5
    # 成功已关闭熔断，历史401只作统计不再告警（v2.4.70）
    assert item["circuit"]["state"] == "closed"
    assert not any(a["source_id"] == sid and "token" in a["message"] for a in ov["alerts"])


def test_circuit_backoff_half_open_and_reset():
    sid = _mk_source("熔断测试服2453")
    for _ in range(3):
        ps.record_request(sid, "test", 401, 100, "HTTP 401")
    assert ps.circuit_allows(sid)[0] is False
    # 模拟退避到期 -> 半开只放一个探针
    with Session() as s:
        row = s.get(ProviderCircuitState, __import__("uuid").UUID(sid))
        assert row.state == "open" and row.reason == "auth" and row.open_count == 1
        row.open_until = utcnow() - timedelta(minutes=1)
        s.commit()
    assert ps.circuit_allows(sid)[0] is True
    assert ps.circuit_allows(sid)[0] is False  # 第二个并发探针被拦
    # 半开探针仍 401 -> 升档退避（2 小时）
    ps.record_request(sid, "items", 401, 100, "HTTP 401")
    with Session() as s:
        row = s.get(ProviderCircuitState, __import__("uuid").UUID(sid))
        assert row.state == "open" and row.open_count == 2
        ou=row.open_until if row.open_until.tzinfo else row.open_until.replace(tzinfo=__import__("datetime").timezone.utc)
        assert (ou - utcnow()).total_seconds() > 3600
    assert ps.reset_circuit(sid) is True
    assert ps.circuit_allows(sid)[0] is True


def test_overview_cache_and_fresh():
    ps.invalidate_overview_cache()
    a = ps.provider_stats_overview_cached(hours=24)
    b = ps.provider_stats_overview_cached(hours=24)
    assert a["generated_at"] == b["generated_at"]  # 60s 内命中服务端缓存
    c = ps.provider_stats_overview_cached(hours=24, fresh=True)
    assert c["totals"]["total"] >= a["totals"]["total"]
    ps.invalidate_overview_cache()
    d = ps.provider_stats_overview_cached(hours=24)
    assert d["totals"]["total"] >= c["totals"]["total"]
