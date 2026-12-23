# -*- coding: utf-8 -*-
"""v2.5.50 单服同步隔离：点单台只跑该台，立即同步才全部；
进度按 server_id 隔离，文案通俗（每台 3 阶段，不显全局 21 步）。"""
import pathlib
import sys
import threading
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
HTML = (ROOT / "backend/app/static/index.html").read_text(encoding="utf-8")
ROUTES = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")


def _wait_idle(ps, timeout=3):
    deadline = time.time() + timeout
    while ps.progress_sync_running() and time.time() < deadline:
        time.sleep(0.02)
    assert ps.progress_sync_running() is False


def test_single_source_only_runs_that_source(monkeypatch):
    from app.services import progress_sync as ps
    calls = []
    monkeypatch.setattr(
        ps, "_sync_progress",
        lambda trigger, only_work_id, only_source_id=None:
        calls.append((trigger, only_source_id)) or {"ok": True})
    sid = str(uuid.uuid4())
    assert ps.trigger_progress_sync_async(
        trigger="manual-source", only_source_id=sid) == "started"
    _wait_idle(ps)
    assert calls == [("manual-source", sid)]


def test_single_queued_dedup_and_full_covers(monkeypatch):
    from app.services import progress_sync as ps
    calls = []
    gate = threading.Event()

    def fake(trigger, only_work_id, only_source_id=None):
        calls.append((trigger, only_source_id))
        gate.wait(5)
        return {"ok": True}

    monkeypatch.setattr(ps, "_sync_progress", fake)
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    assert ps.trigger_progress_sync_async(trigger="manual") == "started"
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.02)
    # 同服重复点只排一轮；不同服各排一轮
    assert ps.sync_progress_source(a)["queued"] is True
    assert ps.sync_progress_source(a)["queued"] is True
    assert ps.sync_progress_source(b)["queued"] is True
    gate.set()
    _wait_idle(ps)
    assert calls == [("manual", None), ("manual-source", a),
                     ("manual-source", b)]


def test_routes_single_and_enable_pass_source_id():
    assert 'only_source_id=str(sid)' in ROUTES
    assert 'sync_progress_source(sid, trigger="enable")' in ROUTES
    # 立即同步仍全部
    assert 'trigger_progress_sync_async(trigger="manual")' in ROUTES


def test_progress_wording_plain_per_source():
    assert "第 ${Math.min(3,dn+1)}/3 阶段" in HTML
    assert "等待同步 · 前面还有服务器在同步" in HTML
    # 不再把全局步数贴到每张卡（21 步串台文案）
    assert "已处理 ${st.done_steps||0}/${st.total_steps} 步" not in HTML


def test_settings_blocks_swapped():
    assert HTML.index("接入外部 Emby 服务器（供源池") < \
        HTML.index("TMDB 自动刮削补全")


def test_tmdb_auto_enrich_all_and_stats():
    assert 'id="tmdbMissingInfo"' in HTML
    assert "立即补全全部（剩余" in HTML
    assert "补不上原因" in HTML
    assert "补全缺失(30部)" not in HTML
    assert "/api/v1/works/enrich-tmdb/status" in HTML
    enr = (ROOT / "backend/app/services/tmdb_enricher.py").read_text(encoding="utf-8")
    assert "def tmdb_missing_stats" in enr
    assert "tmdb_enrich_attempt" in enr
    assert "time.sleep(0.25)" in enr  # 限流
    wk = (ROOT / "backend/app/worker.py").read_text(encoding="utf-8")
    assert 'enrich_missing_works(limit=50, trigger="worker")' in wk


def test_provider_pool_below_trakt():
    assert HTML.index("Trakt 全量同步（") < HTML.index("多 Emby 供源池与播放线路优先级") \
        < HTML.index(">④ 播放出口</div>")
