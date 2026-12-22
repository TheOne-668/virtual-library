"""v2.5.36 标题栏「立即同步」按钮（哥哥 2026-12-22 定）。

接入外部 Emby 卡标题行右侧按钮：对全部开同步开关的服立即跑一轮
（收藏/历史单向进 VL 不推出、播放进度双向），后台运行；
已有轮次在跑时不重复启动。
"""
import pathlib
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def test_title_bar_button_and_route_present():
    html = (ROOT / "backend/app/static/index.html").read_text(encoding="utf-8")
    assert 'id="psSyncNowBtn"' in html
    assert 'onclick="syncProgressNow()"' in html
    assert ">立即同步</button>" in html
    # 按钮在接入卡标题行内（标题与按钮同一 flex 行）
    title_at = html.index("接入外部 Emby 服务器（供源池 / 收藏·历史同步）")
    btn_at = html.index('id="psSyncNowBtn"')
    assert 0 < btn_at - title_at < 400
    assert "/api/v1/sources/progress-sync/run" in html
    routes = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert '@router.post("/sources/progress-sync/run"' in routes
    assert "trigger_progress_sync_async" in routes


def test_trigger_async_queues_rerun_instead_of_dropping(monkeypatch):
    # v2.5.37 哥哥定：已有轮次在跑时排队补跑，不再丢弃（逐台开启不漏服）
    from app.services import progress_sync as ps

    calls = []
    gate = threading.Event()

    def fake_sync(trigger, only_work_id):
        calls.append((trigger, only_work_id))
        gate.wait(5)
        return {"ok": True}

    monkeypatch.setattr(ps, "_sync_progress", fake_sync)
    assert ps.progress_sync_running() is False
    assert ps.trigger_progress_sync_async(trigger="manual") == "started"
    # 已有轮次在跑：第二次排队补跑，不并发叠加
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.02)
    assert calls == [("manual", None)]
    assert ps.progress_sync_running() is True
    assert ps.trigger_progress_sync_async(trigger="manual") == "queued"
    gate.set()
    deadline = time.time() + 2
    while ps.progress_sync_running() and time.time() < deadline:
        time.sleep(0.02)
    assert ps.progress_sync_running() is False
    # 首轮 + 补跑一轮
    assert calls == [("manual", None), ("manual", None)]


def test_history_source_specific_server_sorted():
    """来源 Emby 写具体服名、按供源排序（哥哥 2026-12-22 定）。"""
    from types import SimpleNamespace

    from app.services.base_sources import provider_sort_key

    def src(name, kind, prio=None):
        cfg = {} if prio is None else {"provider_priority": prio}
        return SimpleNamespace(name=name, kind=kind, config_json=cfg)

    rows = [
        src("UHD", "emby_provider", 30),
        src("MDL（直连）", "emby_provider", 10),
        src("TheOne（New）", "emby", None),      # 基本盘默认 1，最前
        src("守候（直连）", "emby_provider", 10),  # 同优先级按名
        src("收藏服", "emby_favorites", None),    # 默认 50，最后
    ]
    ordered = [r.name for r in sorted(rows, key=provider_sort_key)]
    assert ordered[0] == "TheOne（New）"
    assert ordered[-1] == "收藏服"
    assert ordered.index("MDL（直连）") < ordered.index("UHD")

    routes = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert "sorted(per.values(), key=provider_sort_key)" in routes
    assert '"sources": _source_facets' in routes
    html = (ROOT / "backend/app/static/index.html").read_text(encoding="utf-8")
    assert "fc.sources" in html and "Emby · " in html
