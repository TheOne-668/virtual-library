"""行为化收集（P1）：原脚本式顶层断言包入 test 函数，断言不变。"""


def test_test_three_mode_scope259_script_assertions():
    # -*- coding: utf-8 -*-
    """v2.5.9 三档同类过滤误伤回归：订阅来源标记对称 + 评分收藏 + 人物跳转。"""
    import pathlib, sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
    from app.services.mp_sync import subscription_scope, _scope_for_push

    # 显式标记优先于大类（双向对称）
    assert subscription_scope({"vl_scope": "regular"}, "午夜剧场") == "regular"
    assert subscription_scope({"vl_scope": "midnight"}, "欧美电影") == "midnight"
    assert subscription_scope({"vl_adult_mode": "only"}, "欧美电影") == "midnight"
    assert subscription_scope({"vl_adult_mode": "exclude"}, "午夜剧场") == "regular"
    # 无标记存量按大类回退
    assert subscription_scope({}, "午夜剧场") == "midnight"
    assert subscription_scope({}, "欧美电影") == "regular"
    assert subscription_scope(None, "") == "regular"

    class W:
        def __init__(self, cat): self.primary_category = cat
    assert _scope_for_push("exclude", W("午夜剧场")) == "regular"
    assert _scope_for_push("only", W("欧美电影")) == "midnight"
    assert _scope_for_push("all", W("午夜剧场")) == "midnight"
    assert _scope_for_push(None, W("欧美电影")) == "regular"

    root = pathlib.Path(__file__).resolve().parents[1]
    routes = (root / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert 'compute_watch_queue(s, [wid], adult_mode="all")' in routes
    assert 'tier == "favorite"' in routes and '"favorite_count"' in routes
    emby = (root / "backend/app/emby_server/router.py").read_text(encoding="utf-8")
    assert 'elif key == "favorites":' in emby
    assert "_filter_sub_ids_by_mode" in emby
    html = (root / "backend/app/static/index.html").read_text(encoding="utf-8")
    # 评分中心顺序：重刷 pill 在收藏 pill 前；行内重刷按钮在收藏按钮前
    assert html.index("['rewatch','重刷',s.rewatch_count") < html.index("['favorite','收藏',s.favorite_count")
    assert html.index("doQuickRewatch('${it.work_id}'") < html.index("doQuickFavorite('${it.work_id}'")
    assert "scrollIntoView({behavior:'smooth'" in html
    print("test_three_mode_scope259 OK")
