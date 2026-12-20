"""行为化收集（P1）：原脚本式顶层断言包入 test 函数，断言不变。"""


def test_test_missing_unmatched_center_script_assertions():
    """v2.3.81 缺源中心合并待匹配：分类口径与统一入口单测。"""
    import pathlib, sys, uuid
    from types import SimpleNamespace
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
    from app.api.v1.routes import _clean_match_title, _is_unmatched_work, _missing_issue_types

    wid = uuid.uuid4()
    no_tmdb = SimpleNamespace(work_id=wid, tmdb_id="", imdb_id="tt4577398")
    has_tmdb = SimpleNamespace(work_id=uuid.uuid4(), tmdb_id="399905", imdb_id="")
    assert _is_unmatched_work(no_tmdb) is False  # 有 IMDb 算已匹配（老板 2026-12-15 修订）
    no_id = SimpleNamespace(work_id=uuid.uuid4(), tmdb_id="", imdb_id="")
    assert _is_unmatched_work(no_id) is True  # 无 TMDB 且无 IMDb 才待匹配
    assert _is_unmatched_work(has_tmdb) is False
    assert _missing_issue_types(no_id, {no_id.work_id}, set()) == ["missing", "unmatched"]
    assert _missing_issue_types(no_id, set(), {no_id.work_id}) == ["unmatched", "stale"]
    assert _clean_match_title("女人的战争之肮脏的交易（2015）（更清晰）") == "女人的战争之肮脏的交易"

    root = pathlib.Path(__file__).resolve().parents[1]
    html = (root / "backend/app/static/index.html").read_text()
    for needle in ["全部问题", "待匹配（无TMDB/IMDb）", "搜索绑定 TMDB", "mcFilterBar", "missing_center_total"]:
        assert needle in html, needle
    routes = (root / "backend/app/api/v1/routes.py").read_text()
    for needle in ["unmatched_items", "tmdb-candidates", "bind-tmdb", "人工确认"]:
        assert needle in routes, needle
    print("test_missing_unmatched_center OK")
