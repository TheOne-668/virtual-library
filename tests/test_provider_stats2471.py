# -*- coding: utf-8 -*-
"""v2.4.71 统计计数口径对账：整桶窗口、total=趋势=日桶=端点、
逐线窗口计数+未归线=total、已移除线路、401/5xx 互斥、重登逐线计数。

背景：逐线「共 X 次」原为累计值、窗口多含一个部分小时桶、重登逐线
尝试只记 1 次汇总，导致卡面各数字互相对不上（哥哥质疑）。
"""
import sys
import uuid
from datetime import timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.connectors.emby import EmbyAuthError, EmbyConnector
from app.db.session import Session, init_db
from app.models.schema import (ProviderLineHourly, ProviderLineStatus,
                               ProviderRequestHourly, Source, utcnow)
from app.services import provider_credentials as pc
from app.services import provider_stats as ps

LINE_A = "https://a.example.invalid"
LINE_B = "https://b.example.invalid"
LINE_C = "https://c.example.invalid"


def _mk_source(name, lines=None):
    init_db()
    with Session() as s:
        old = s.query(Source).filter_by(name=name).first()
        if old:
            s.delete(old)
            s.commit()
        cfg = {"provider_enabled": True, "username": "TheOne",
               "access_token": "old-token", "user_id": "uid-old"}
        if lines:
            cfg["lines"] = [{"id": f"l{i}", "url": u, "enabled": True, "name": n}
                            for i, (u, n) in enumerate(lines)]
        src = Source(kind="emby_provider", name=name,
                     base_url=lines[0][0] if lines else "https://example.invalid",
                     enabled=True, config_json=cfg)
        s.add(src)
        s.commit()
        return str(src.source_id)


def _item(ov, sid):
    return next(x for x in ov["sources"] if x["source_id"] == sid)


def test_window_bucket_alignment():
    now = utcnow()
    cur = ps._bucket_hour(now)
    assert ps._window_start(24, now) == cur - timedelta(hours=23)
    assert len(ps._zero_filled({}, ps._window_start(24, now), now, hourly=True)) == 24
    assert len(ps._zero_filled({}, ps._window_start(168, now), now, hourly=False)) == 7
    assert len(ps._zero_filled({}, ps._window_start(720, now), now, hourly=False)) == 30
    # 7 天窗口起点 = 上海时间 6 天前 00:00
    start_cst = ps._cst(ps._window_start(168, now))
    assert (start_cst.hour, start_cst.minute, start_cst.second) == (0, 0, 0)
    assert (ps._cst(now).date() - start_cst.date()).days == 6


def test_classify_auth_server_mutually_exclusive():
    assert ps.classify(401) == "auth_error"
    assert ps.classify(403) == "auth_error"
    assert ps.classify(502) == "server_error"
    assert ps.classify(404) == "client_error"
    assert ps.classify(200) == "ok"
    assert ps.classify(None, "ReadTimeout") == "timeout_error"


def test_overview_reconciliation():
    sid = _mk_source("对账测试服2471", [(LINE_A, "线路A"), (LINE_B, "线路B")])
    suid = uuid.UUID(sid)
    cur = ps._bucket_hour(utcnow())
    with Session() as s:
        def ep(bucket, endpoint, total, ok, auth=0, server=0, network=0):
            s.add(ProviderRequestHourly(
                source_id=suid, bucket_hour=bucket, endpoint=endpoint,
                total=total, ok=ok, auth_error=auth, server_error=server,
                network_error=network, latency_sum_ms=total * 100,
                latency_max_ms=100, last_status=200, last_error=""))
        # 窗口内（最近 24 整桶）：total 11 = ok 6 + 401 1 + 5xx 4
        ep(cur - timedelta(hours=23), "items", 3, 2, auth=1)
        ep(cur, "test", 5, 1, server=4)
        ep(cur, "search", 2, 2)
        ep(cur, "relogin", 1, 1)
        # 窗口外：第 25 个桶（旧逻辑会误含）与未来桶
        ep(cur - timedelta(hours=24), "items", 100, 100)
        ep(cur + timedelta(hours=1), "items", 50, 50)

        def ln(bucket, key, label, total, ok, errors, auth=0, server=0):
            s.add(ProviderLineHourly(
                source_id=suid, bucket_hour=bucket, line_key=key, label=label,
                total=total, ok=ok, errors=errors, auth_error=auth,
                server_error=server, latency_sum_ms=total * 100))
        ln(cur, ps.line_key_of(LINE_A), "线路A", 6, 4, 2, auth=1, server=1)
        ln(cur - timedelta(hours=23), ps.line_key_of(LINE_B), "线路B", 3, 2, 1, server=1)
        ln(cur, "deadbeef00", "旧线路", 1, 0, 1, server=1)  # 已删除线路
        # 累计值与窗口值分离
        s.add(ProviderLineStatus(source_id=suid, line_key=ps.line_key_of(LINE_A),
                                 label="线路A", last_category="ok",
                                 total=999, ok=900, errors=99))
        s.commit()

    ov = ps.provider_stats_overview(hours=24)
    x = _item(ov, sid)
    assert x["total"] == 11 and x["ok"] == 6 and x["errors"] == 5
    assert x["auth_error"] == 1 and x["server_error"] == 4
    assert x["ok"] + x["auth_error"] + x["server_error"] == x["total"]  # 互斥闭合
    assert x["error_rate"] == round(5 * 100.0 / 11, 1)
    assert len(x["hourly"]) == 24
    assert sum(h["total"] for h in x["hourly"]) == x["total"]
    assert sum(d["total"] for d in x["daily"]) == x["total"]
    assert sum(e["total"] for e in x["endpoints"].values()) == x["total"]
    assert x["endpoints"]["items"]["total"] == 3
    assert x["endpoints"]["test"]["total"] == 5
    assert x["last_24h"]["total"] == 11
    # 逐线窗口计数 + 未归线 = total
    by_label = {l["label"]: l for l in x["lines"]}
    assert by_label["线路A"]["total"] == 6
    assert by_label["线路A"]["cumulative_total"] == 999
    assert by_label["线路B"]["total"] == 3
    assert by_label["已移除线路"]["total"] == 1
    assert x["lines_window_total"] == 10
    assert x["unassigned_total"] == 1
    assert x["lines_window_total"] + x["unassigned_total"] == x["total"]
    assert sum(l["ok"] for l in x["lines"]) + x["unassigned_ok"] == x["ok"]
    assert sum(l["errors"] for l in x["lines"]) + x["unassigned_errors"] == x["errors"]
    assert "取流预检" in ov["scope_note"] and "聚合/搜索/测速/重登" in ov["scope_note"]

    ov7 = ps.provider_stats_overview(hours=168)
    x7 = _item(ov7, sid)
    assert x7["total"] == 111  # 含第 25 桶的 100，不含未来桶 50
    assert len(x7["daily"]) == 7
    assert sum(d["total"] for d in x7["daily"]) == x7["total"]
    assert sum(h["total"] for h in x7["hourly"]) == x7["total"]
    assert sum(e["total"] for e in x7["endpoints"].values()) == x7["total"]
    assert x7["lines_window_total"] + x7["unassigned_total"] == x7["total"]
    assert x7["last_24h"]["total"] == 11  # last_24h 同口径

    ov30 = ps.provider_stats_overview(hours=720)
    x30 = _item(ov30, sid)
    assert len(x30["daily"]) == 30
    assert sum(d["total"] for d in x30["daily"]) == x30["total"]


def test_record_request_syncs_line_hourly():
    sid = _mk_source("逐线记账服2471", [(LINE_A, "线路A"), (LINE_B, "线路B")])
    ps.record_request(sid, "items", 200, 100, line_url=LINE_A, line_name="线路A")
    ps.record_request(sid, "test", 502, 100, "HTTP 502", line_url=LINE_B, line_name="线路B")
    ps.record_request(sid, "relogin", 401, 100, "HTTP 401")  # 无线路 -> 未归线
    ps.flush_stats()
    x = _item(ps.provider_stats_overview(hours=24), sid)
    assert x["total"] == 3 and x["ok"] == 1 and x["auth_error"] == 1 and x["server_error"] == 1
    by_label = {l["label"]: l for l in x["lines"]}
    assert by_label["线路A"]["total"] == 1 and by_label["线路A"]["ok"] == 1
    assert by_label["线路B"]["total"] == 1 and by_label["线路B"]["errors"] == 1
    assert x["unassigned_total"] == 1
    assert x["lines_window_total"] + x["unassigned_total"] == x["total"]


def test_relogin_counts_each_line_attempt(monkeypatch):
    sid = _mk_source("重登逐线服2471",
                     [(LINE_A, "线路A"), (LINE_B, "线路B"), (LINE_C, "线路C")])
    calls = []

    def _auth(host, username, password="", **kw):
        calls.append(host)
        if host == LINE_A:
            raise EmbyAuthError("HTTP 502", status_code=502)
        if host == LINE_B:
            raise ConnectionError("boom")
        return ("new-token", "uid-new", "MDL")

    monkeypatch.setattr(EmbyConnector, "authenticate_by_name", staticmethod(_auth))
    res = pc.relogin_source(sid, "my-pw")
    assert res["ok"] and calls == [LINE_A, LINE_B, LINE_C]
    ps.flush_stats()
    x = _item(ps.provider_stats_overview(hours=24), sid)
    assert x["total"] == 3  # 逐线 3 次尝试各记 1 次，无汇总重复
    assert x["endpoints"]["relogin"]["total"] == 3
    assert x["ok"] == 1 and x["server_error"] == 1 and x["network_error"] == 1
    by_label = {l["label"]: l for l in x["lines"]}
    assert by_label["线路A"]["total"] == 1 and by_label["线路A"]["server_error"] == 1
    assert by_label["线路B"]["total"] == 1 and by_label["线路B"]["errors"] == 1
    assert by_label["线路C"]["total"] == 1 and by_label["线路C"]["ok"] == 1
    assert x["unassigned_total"] == 0


def test_relogin_401_stops_at_first_line(monkeypatch):
    sid = _mk_source("重登401服2471",
                     [(LINE_A, "线路A"), (LINE_B, "线路B"), (LINE_C, "线路C")])
    calls = []

    def _deny(host, username, password="", **kw):
        calls.append(host)
        raise EmbyAuthError("HTTP 401", status_code=401)

    monkeypatch.setattr(EmbyConnector, "authenticate_by_name", staticmethod(_deny))
    try:
        pc.relogin_source(sid, "wrong-pw")
        raise AssertionError("should fail")
    except pc.ReloginError as exc:
        assert exc.status_code == 401
    assert calls == [LINE_A]  # 401 停线逻辑不变
    ps.flush_stats()
    x = _item(ps.provider_stats_overview(hours=24), sid)
    assert x["total"] == 1 and x["auth_error"] == 1
    assert x["endpoints"]["relogin"]["total"] == 1
    by_label = {l["label"]: l for l in x["lines"]}
    assert by_label["线路A"]["total"] == 1 and by_label["线路A"]["auth_error"] == 1
    assert by_label["线路B"]["total"] == 0 and by_label["线路C"]["total"] == 0
    assert x["unassigned_total"] == 0
