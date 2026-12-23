"""v2.5.37 同步锁排队治本 + 删仅拉收藏 + 旧同步按钮改新同步（哥哥 2026-12-22 批准建议）。

1. 轮次在跑时新触发（开启/手动/每日/详情）排队合并补跑，不跳过丢弃，
   逐台开启不漏服；补跑用新快照名单。
2. 仅拉收藏下线：前端下拉删两选项、后端旧 mode 兼容映射供源池、
   worker 每日自动拉删除、sync_emby_favorites_source 删除。
3. 每服旧「同步」按钮改走新同步（供源池也显示），开关未开提示先开。
"""
import pathlib
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def _wait_idle(ps, timeout=3):
    deadline = time.time() + timeout
    while ps.progress_sync_running() and time.time() < deadline:
        time.sleep(0.02)
    assert ps.progress_sync_running() is False


def test_enable_triggers_coalesce_into_one_rerun(monkeypatch):
    from app.services import progress_sync as ps

    calls = []
    gate = threading.Event()

    def fake_sync(trigger, only_work_id, only_source_id=None):
        calls.append(trigger)
        gate.wait(5)
        return {"ok": True}

    monkeypatch.setattr(ps, "_sync_progress", fake_sync)
    assert ps.trigger_progress_sync_async(trigger="enable") == "started"
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.02)
    # 逐台开启 7 台：全部排队，合并成一轮补跑
    for _ in range(7):
        res = ps.sync_progress_all(trigger="enable")
        assert res["queued"] is True
    gate.set()
    _wait_idle(ps)
    assert calls == ["enable", "enable"]


def test_detail_queued_and_covered_by_full(monkeypatch):
    import uuid

    from app.services import progress_sync as ps

    calls = []
    gate = threading.Event()

    def fake_sync(trigger, only_work_id, only_source_id=None):
        calls.append((trigger, only_work_id, only_source_id))
        gate.wait(5)
        return {"ok": True}

    monkeypatch.setattr(ps, "_sync_progress", fake_sync)
    assert ps.trigger_progress_sync_async(trigger="manual") == "started"
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.02)
    wid = uuid.uuid4()
    assert ps.sync_progress_for_work(wid)["queued"] is True
    # 全量待跑覆盖详情：只补跑全量一轮
    assert ps.sync_progress_all(trigger="enable")["queued"] is True
    gate.set()
    _wait_idle(ps)
    assert calls == [("manual", None, None), ("enable", None, None)]


def test_favorites_only_removed_everywhere():
    html = (ROOT / "backend/app/static/index.html").read_text(encoding="utf-8")
    assert 'value="favorites_only"' not in html
    # v2.5.38 哥哥定：供源池下拉整个去掉，登录并接入与上一行并一行
    assert 'id="nsMode"' not in html and 'id="mpMode"' not in html
    assert "const mode='provider_only'" in html
    assert 'value="favorites_and_provider"' not in html
    routes = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert "sync_emby_favorites_source" not in routes
    assert 'kind = "emby_provider"' in routes  # 旧 mode 兼容映射供源池
    worker = (ROOT / "backend/app/worker.py").read_text(encoding="utf-8")
    assert "sync_emby_favorites_source" not in worker
    assert 'Source.kind == "emby_favorites"' not in worker
    engine = (ROOT / "backend/app/services/sync_engine.py").read_text(encoding="utf-8")
    assert "def sync_emby_favorites_source" not in engine


def test_old_sync_button_goes_new_sync():
    html = (ROOT / "backend/app/static/index.html").read_text(encoding="utf-8")
    # 供源池行也显示同步按钮（不再只基本盘/仅拉收藏）
    assert "s.kind!=='mp'" in html
    assert "旧同步按钮改走新同步" in html
    routes = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert "纯供源池仅在播放与探测时实时提供线路" not in routes
    assert "同步开关未开启，请先打开最右侧同步开关" in routes
    assert 'trigger="manual-source"' in routes


def test_personal_source_provenance_recorded_and_used():
    """v2.5.38：供源池无资源映射，历史来源靠同步记录逐服显示，不回退基本盘。"""
    from types import SimpleNamespace

    from app.services.progress_sync import _record_personal_source

    work = SimpleNamespace(meta_json={"x": 1})
    src = SimpleNamespace(name="MDL（直连）")
    _record_personal_source(work, src, fav=True, played=True)
    rec = work.meta_json["personal_sync_sources"]["MDL（直连）"]
    assert rec["fav"] is True and rec["played"] is True and rec["at"]
    assert work.meta_json["x"] == 1
    # 只增不减：后续只收藏不抹掉已看归属
    _record_personal_source(work, src, fav=True, played=False)
    assert work.meta_json["personal_sync_sources"]["MDL（直连）"]["played"] is True
    routes = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert "personal_sync_sources" in routes
    assert "_personal_by_work" in routes


def test_fetch_filtered_verifies_userdata():
    """v2.5.39：服忽略 Filters 返回全库时逐条校验，不误记已看。"""
    from app.services.progress_sync import _fetch_filtered_items

    class FakeClient:
        user_id = "u1"

        def get_json(self, path, params=None, endpoint="progress"):
            return {"TotalRecordCount": 3, "Items": [
                {"Id": "1", "UserData": {"Played": True}},
                {"Id": "2", "UserData": {"Played": False}},
                {"Id": "3", "UserData": {}},
            ]}

    items, total, trunc = _fetch_filtered_items(FakeClient(), "IsPlayed", "Movie,Series")
    assert [i["Id"] for i in items] == ["1"]
    assert total == 3 and trunc is False


def test_no_external_id_filtered():
    """v2.5.40 哥哥定：无 TMDB 且无 IMDb 直接过滤。"""
    from types import SimpleNamespace

    from app.services.progress_sync import _ensure_remote_work, _has_external_id

    assert not _has_external_id({"ProviderIds": {"Douban": "123"}})
    assert _has_external_id({"ProviderIds": {"Tmdb": "1"}})
    assert _has_external_id({"ProviderIds": {"Imdb": "tt1"}})
    assert not _has_external_id(SimpleNamespace(tmdb_id="", imdb_id=None))
    assert _has_external_id(SimpleNamespace(tmdb_id="", imdb_id="tt1"))
    work, created = _ensure_remote_work(
        None, SimpleNamespace(source_id=__import__("uuid").uuid4(), name="X"),
        {"Type": "Movie", "Name": "无ID片", "ProviderIds": {}}, set(), "emby_history")
    assert work is None and created == "filtered_no_id"


def test_fetch_series_fallbacks():
    """v2.5.40：守候单条详情 400 时回退 Ids 列表/按名搜索。"""
    from app.services.progress_sync import _fetch_series

    class FakeClient:
        user_id = "u1"
        series_cache = {}

        def get_json(self, path, params=None, endpoint="progress"):
            if path.endswith("/Items/748599") or path == "/Items/748599":
                raise RuntimeError("HTTP 400")
            if (params or {}).get("Ids") == "748599":
                return {"Items": [{"Id": "748599", "Name": "萌探探探案",
                                   "ProviderIds": {"Tmdb": "999"}}]}
            raise AssertionError(path)

    out = _fetch_series(FakeClient(), "748599", "萌探探探案")
    assert out["ProviderIds"]["Tmdb"] == "999"


def test_monthly_global_and_low_freq_progress():
    """v2.5.41 哥哥批准：月度全局、进度低频、Trakt 月度手动双向。"""
    worker = (ROOT / "backend/app/worker.py").read_text(encoding="utf-8")
    assert 'sync_progress_all(trigger="monthly")' in worker
    assert "30 * 24 * 3600" in worker
    assert "sync_trakt_account()" not in worker  # Trakt 不再自动，手动双向
    ps = (ROOT / "backend/app/services/progress_sync.py").read_text(encoding="utf-8")
    assert "_DETAIL_THROTTLE_SECONDS = 3600" in ps
    assert "_PUSH_CAP_PER_SOURCE = 100" in ps
    assert "_PULL_CAP = 500" in ps
    ts = (ROOT / "backend/app/services/trakt_sync.py").read_text(encoding="utf-8")
    assert "_push_trakt_diff" in ts and "add_collection" in ts


def test_history_filters_no_id_works():
    """v2.5.42：观看历史过滤无 TMDB/IMDb 作品。"""
    routes = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert "_has_ext_id" in routes


def test_disabled_source_not_shown_and_perf_columns():
    """v2.5.43：关同步服来源不显示；历史构建列查询优化。"""
    routes = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert "_enabled_src_names" in routes
    assert "ev_source" in routes and "runtime_ticks_text" in routes
