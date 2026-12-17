"""一级子片单编排：页签按左侧栏顺序、午夜含追看/我的（v2.3.104/2.3.107）。"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
ROUTES = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
INDEX = (ROOT / "backend/app/static/index.html").read_text(encoding="utf-8")


def test_containers_follow_main_mapping_order():
    fn = ROUTES[ROUTES.index("def get_all_mapping_sublists"):]
    fn = fn[: fn.index('@router.post("/mapping/sublists/')]
    # 容器按当前模式主映射一级顺序生成，不再午夜只给午夜剧场
    assert '_read_emby_views_uncached(amode)' in fn
    assert 'if amode == "only":' not in fn
    # 取数切所选模式口径，全库编辑「我的」不被全局午夜过滤
    assert "set_emby_mode_override" in fn
    assert "reset_emby_mode_override" in fn


def test_frontend_jump_fallback():
    assert "await loadBoxsetsOrder(key)" in INDEX
    assert "一级已隐藏" in INDEX


def test_tabs_follow_sidebar_order():
    fn = ROUTES[ROUTES.index("def get_all_mapping_sublists"):]
    fn = fn[: fn.index('@router.post("/mapping/sublists/')]
    # 页签固定左侧栏顺序：追看→我的→订阅中心→播出日历→我的片单→大类→午夜
    assert "_sidebar_tab_rank" in fn
    ranks = fn[fn.index("_sidebar_tab_rank"):]
    keys = ["track", "mine", "subs", "calendar", "my", "top_movie", "midnight"]
    pos = [ranks.index(f'"{k}"') for k in keys]
    assert pos == sorted(pos)
    assert "defs.sort(key=lambda d: _sidebar_tab_rank.get(d[0], 99))" in fn
