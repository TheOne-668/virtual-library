"""v2.5.48 阶段2：cache_epoch、回调解耦、http_routing 下沉、SWR TtlCache、setup 状态。"""
import time


def test_ttl_cache_swr_states():
    from app.core.ttl_cache import TtlCache
    c = TtlCache(ttl=0.05, stale_ttl=10)
    c.set("k", 1)
    assert c.get_entry("k") == (1, "fresh")
    c.set_aged("k", 2, age=1)
    assert c.get_entry("k") == (2, "stale")
    assert c.get("k") is None  # get 仍只回新鲜值
    c.set_aged("k", 3, age=20)
    assert c.get_entry("k") == (None, "miss")


def test_root_boxsets_on_ttl_cache():
    from app.core.ttl_cache import TtlCache
    from app.emby_server import router as R
    assert isinstance(R._root_boxsets_cache, TtlCache)


def test_perf_cache_no_reverse_imports():
    import pathlib
    src = pathlib.Path("backend/app/services/perf_cache.py").read_text()
    assert "emby_server" not in src and "api.v1" not in src and "api import" not in src
    from app.services import perf_cache
    # routes/router 已注册回调（import app 即注册）
    import app.main  # noqa: F401
    assert "root_boxsets" in perf_cache._cache_invalidators
    assert "routes" in perf_cache._warm_hooks
    assert "emby_views" in perf_cache._warm_hooks


def test_http_routing_core_and_shim_same_module():
    from app.core import http_routing
    from app.services import route_policy
    assert route_policy is http_routing
    import pathlib
    emby = pathlib.Path("backend/app/connectors/emby.py").read_text()
    assert "services import route_policy" not in emby
    assert "core import http_routing" in emby


def test_cache_epoch_bump_and_watcher():
    from app.db.session import Session, init_db
    from app.services.cache_epoch import EpochWatcher, bump_cache_epoch, current_epoch
    init_db()
    with Session() as s:
        e0 = current_epoch(s)
        e1 = bump_cache_epoch(s)
        s.commit()
    assert e1 == e0 + 1
    assert current_epoch() == e1
    w = EpochWatcher(interval=0)
    seen = []
    assert w.check(seen.append) is False  # 首查记基线
    bump_cache_epoch()
    assert w.check(seen.append) is True
    assert seen and seen[0] == e1 + 1
    assert w.check(seen.append) is False  # 无变化不重复触发


def test_setup_state_existing_instance_completed():
    # 存量实例（有自有作品、向导窗口关）不再报 needs_setup；
    # host.docker.internal 不再误判 emby 未配置（源码口径断言，防回退）
    import pathlib
    src = pathlib.Path("backend/app/api/v1/setup_routes.py").read_text()
    assert 'not in str(config.EMBY_NEW_HOST)' not in src
    assert "_wizard_window_open()" in src


def test_mode_only_post_lightweight_no_cache_clear():
    import pathlib
    src = pathlib.Path("backend/app/api/v1/routes.py").read_text()
    assert "_mode_only" in src
    html = pathlib.Path("backend/app/static/index.html").read_text()
    # 模式保存并行 + keepCache + SWR 先渲染
    assert "keepCache:true" in html
    assert "SWR：过期先回旧值" in html
    assert "syncPlayerModeFromView().catch" in html


def test_external_emby_card_ui():
    import pathlib
    html = pathlib.Path("backend/app/static/index.html").read_text()
    assert "同步说明（点开）" in html
    assert "待首次同步" in html and "同步未开启" in html and "上次同步" in html
    assert "MoviePilot 订阅中心</div>" in html
    assert "基本盘</span>" in html
    assert "···</summary>" in html
    # 旧误导显示已移除
    assert ":'未同步'" not in html


def test_progress_sync_writes_last_success():
    import pathlib
    src = pathlib.Path("backend/app/services/progress_sync.py").read_text()
    assert "src.last_success_at = finished" in src


def test_same_title_different_tmdb_not_merged():
    from app.db.session import Session, init_db
    from app.services.sync_engine import _find_or_create_work
    init_db()
    with Session() as s:
        w1, _ = _find_or_create_work(s, media_type="movie", title="同名片测试",
                                     year=2020, tmdb_id="111001", imdb_id="tt1110001")
        s.commit()
        w2, created = _find_or_create_work(s, media_type="movie", title="同名片测试",
                                           year=2020, tmdb_id="222002", imdb_id="tt2220002")
        s.commit()
        assert created and w2.work_id != w1.work_id
        # EmbyItemId 复用但官方 ID 不同也不合并
        w3, _ = _find_or_create_work(s, media_type="movie", title="条目复用测试",
                                     year=2021, tmdb_id="333003",
                                     emby_item_id="item-reuse-1", source_key="srcA")
        s.commit()
        w4, created4 = _find_or_create_work(s, media_type="movie", title="条目复用测试",
                                            year=2021, tmdb_id="444004",
                                            emby_item_id="item-reuse-1", source_key="srcA")
        s.commit()
        assert created4 and w4.work_id != w3.work_id
        # 无年份不按名合并（有 ID 时新建分开）
        w5, _ = _find_or_create_work(s, media_type="movie", title="无年份同名",
                                     year=2019, tmdb_id="555005")
        s.commit()
        w6, created6 = _find_or_create_work(s, media_type="movie", title="无年份同名",
                                            year=None, tmdb_id="666006")
        s.commit()
        assert created6 and w6.work_id != w5.work_id
        # 同 TMDB 仍合并同一部
        w7, created7 = _find_or_create_work(s, media_type="movie", title="同名片测试",
                                            year=2020, tmdb_id="111001")
        assert not created7 and w7.work_id == w1.work_id
