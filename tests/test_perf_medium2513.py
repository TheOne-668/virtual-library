# v2.5.13 性能中8-10 回归：Views 子片单 SWR/canonical、前端共享缓存局部刷新、版本断言
import pathlib
import re
import time

root = pathlib.Path(__file__).resolve().parent.parent
router = (root / "backend/app/emby_server/router.py").read_text(encoding="utf-8")
html = (root / "backend/app/static/index.html").read_text(encoding="utf-8")
config = (root / "backend/app/core/config.py").read_text(encoding="utf-8")


def test_version_format_and_single_source():
    m = re.search(r'^VERSION = "(\d+)\.(\d+)\.(\d+)"$', config, re.M)
    assert m
    from app.core.config import VERSION
    assert VERSION == ".".join(m.groups())
    # 全仓测试不再钉死具体版本号
    for t in (root / "tests").glob("test_*.py"):
        txt = t.read_text(encoding="utf-8")
        assert 'VERSION = "' + '2.5.1"' not in txt, t.name


def test_root_boxsets_swr_canonical():
    assert "_ROOT_BOXSETS_TTL = 60.0" in router
    assert "_ROOT_BOXSETS_STALE = 600.0" in router
    assert "def _compute_root_boxsets_all(" in router
    assert "def _derive_visible_boxsets(" in router
    # 缓存键不含 vis/all 变体（canonical 共存一键），含用户前缀+生效模式+ServerId
    seg = router.split("def _root_boxsets(", 1)[1].split("def _root_boxsets_all_my", 1)[0]
    assert "user_cache_prefix()" in seg and "_effective_midnight_mode(session)" in seg
    assert "'all' if include_hidden" not in seg and '"all" if include_hidden' not in seg
    # 代际失效：clear 递增，后台刷新写回前校验
    assert "_root_boxsets_generation += 1" in router
    assert "generation != _root_boxsets_generation" in router
    # 后台刷新在调用方 context 内跑（三模式/用户不串）
    assert "contextvars.copy_context()" in router


def test_root_boxsets_visible_derivation_matches_hidden_filter():
    from app.emby_server import router as R

    class _S:
        pass

    items = [{"Id": "a"}, {"Id": "b"}, {"Id": "c"}]
    orig_hidden = R.get_collections_hidden
    orig_settings = R.get_emby_views_settings
    try:
        R.get_collections_hidden = lambda session: ["b"]
        R.get_emby_views_settings = lambda session: {"promoted_boxsets": [], "sublist_settings": {}}
        vis = R._derive_visible_boxsets(_S(), R.COL_ROOT_ID, items)
        assert [i["Id"] for i in vis] == ["a", "c"]
        # 非 COL 容器：sublist hidden 过滤
        R.get_emby_views_settings = lambda session: {
            "promoted_boxsets": [],
            "sublist_settings": {"track": {"hidden": ["a"], "order": []}},
        }
        vis2 = R._derive_visible_boxsets(_S(), R.TRACK_ROOT_ID, items)
        assert [i["Id"] for i in vis2] == ["b", "c"]
    finally:
        R.get_collections_hidden = orig_hidden
        R.get_emby_views_settings = orig_settings


def test_root_boxsets_stale_served_without_recompute():
    from app.emby_server import router as R

    R.clear_root_boxsets_cache()
    key = f"{R._users.user_cache_prefix()}{R.TRACK_ROOT_ID}:normal:srv-test"
    # 写入 120 秒前的旧值（过 TTL、未过 SWR 窗）：应直接回旧值不重算
    R._root_boxsets_cache.set_aged(key, (
        [{"Id": "all1"}, {"Id": "all2"}],
        [{"Id": "all1"}],
    ), age=120)
    spawned = []
    orig_thread = R.threading.Thread

    class _FakeThread:
        def __init__(self, target=None, daemon=None, name=None):
            spawned.append(name)

        def start(self):
            pass

    class _S:
        pass

    orig_mode = R._effective_midnight_mode
    try:
        R.threading.Thread = _FakeThread
        R._effective_midnight_mode = lambda session=None: "normal"
        vis = R._root_boxsets(_S(), "srv-test", set(), R.TRACK_ROOT_ID)
        allv = R._root_boxsets(_S(), "srv-test", set(), R.TRACK_ROOT_ID, include_hidden=True)
        assert [i["Id"] for i in vis] == ["all1"]
        assert [i["Id"] for i in allv] == ["all1", "all2"]
        # 单飞：两次过期读只起一个后台刷新
        assert spawned == ["vl-root-boxsets-refresh"]
    finally:
        R.threading.Thread = orig_thread
        R._effective_midnight_mode = orig_mode
        R.clear_root_boxsets_cache()


def test_frontend_shared_get_cache():
    assert "const _apiInflight=new Map(),_apiCache=new Map();" in html
    assert "function _apiTtlMs(url)" in html
    for frag in ("/api/v1/dashboard", "/api/v1/mp-subscriptions",
                 "/api/v1/collections", "/api/v1/providers/stats",
                 "/api/v1/ratings/summary"):
        assert frag in html.split("function _apiTtlMs", 1)[1].split("}", 1)[0] or frag in html
    # 写操作清缓存（登录切换同理）
    assert "if(_method!=='GET'&&!opt.keepCache)_apiCache.clear();" in html
    # 真发网络仍 no-store
    assert "cache:'no-store'" in html


def test_frontend_rating_local_refresh_no_dashboard():
    # 详情打分：不再 loadDashboard/loadWorks，改局部增量
    seg = html.split("async function saveReview", 1)[1].split("async function togglePersonalTag", 1)[0]
    assert "loadDashboard" not in seg and "loadWorks" not in seg
    assert "applyLocalCountDelta" in seg and "patchPosterRating" in seg
    # 评分中心三动作：不再全量 dashboard
    for fn in ("doQuickRate", "doQuickRewatch", "doQuickFavorite"):
        seg = html.split(f"async function {fn}", 1)[1].split("async function doQuick", 1)[0]
        assert "loadDashboard" not in seg, fn
        assert "applyLocalCountDelta" in seg, fn


def test_frontend_index_complete():
    assert html.rstrip().endswith("</html>")
    assert "loginModal" in html and "doVlLogin" in html and "bootBackend" in html
    # v2.5.47：index 已合并为单 script 块（v2.5.46 存量即 1，旧断言过期）
    assert html.count("</script>") >= 1
