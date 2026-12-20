"""行为化收集（P1）：原脚本式顶层断言包入 test 函数，断言不变。"""


def test_test_rating_auto_favorite_script_assertions():
    """v2.3.98 评分自动收藏 + 影视收藏分类筛选单测：容器内 python tests/test_rating_auto_favorite.py。

    老板 2026-12-15 定：手动评分 >=8 自动加入收藏；10 分或值得重刷进百看不厌
    （判定口径 rewatch_worthy or personal_rating==10，本版核对一致未改）；
    影视收藏加分类筛选（八大类，只显示有数据括号带数量）。
    口径：手动取消收藏记 rating_fav_optout，改评分不强行加回；手动再收藏解除；
    评分降到 8 以下不自动取消收藏。
    """
    import pathlib, sys, uuid
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
    from app.services.watch_queue import apply_work_favorite, maybe_rating_auto_favorite


    class FakeSession:
        def __init__(self):
            self.rows = {}
        def get(self, model, wid):
            return self.rows.get(wid)
        def add(self, row):
            self.rows[row.work_id] = row
        def delete(self, row):
            self.rows.pop(row.work_id, None)


    class FakeWork:
        def __init__(self, rating=None, fav=False, played=True, meta=None):
            self.work_id = uuid.uuid4()
            self.personal_rating = rating
            self.is_favorite = fav
            self.is_played = played
            self.meta_json = meta or {}


    s = FakeSession()
    # 8 分自动收藏（真收藏 loved），不重复
    w = FakeWork(rating=8)
    assert maybe_rating_auto_favorite(s, w) is True
    assert w.is_favorite and w.meta_json["favorite_intent"] == "loved"
    assert maybe_rating_auto_favorite(s, w) is False
    # 7 分不自动收藏
    w2 = FakeWork(rating=7)
    assert maybe_rating_auto_favorite(s, w2) is False and not w2.is_favorite
    # 未看完但评 9 分也算真收藏
    w3 = FakeWork(rating=9, played=False)
    assert maybe_rating_auto_favorite(s, w3) is True
    assert w3.meta_json["favorite_intent"] == "loved"
    # 手动取消后改评分不强行加回；手动再收藏解除 optout
    apply_work_favorite(s, w, False)
    assert not w.is_favorite and w.meta_json.get("rating_fav_optout") is True
    w.personal_rating = 10
    assert maybe_rating_auto_favorite(s, w) is False and not w.is_favorite
    apply_work_favorite(s, w, True)
    assert w.is_favorite and "rating_fav_optout" not in w.meta_json
    # 已收藏 + 降分不自动取消（helper 只加不删）
    w.personal_rating = 5
    assert maybe_rating_auto_favorite(s, w) is False and w.is_favorite

    # 前端/后端接线静态断言
    root = pathlib.Path(__file__).resolve().parents[1]
    routes = (root / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert routes.count("maybe_rating_auto_favorite(s, w)") == 2  # review + quick-rate
    assert '"midnight": {"午夜剧场"}' in routes
    html = (root / "backend/app/static/index.html").read_text(encoding="utf-8")
    assert "state.category==='影视收藏'" in html and "['midnight','午夜剧场']" in html
    print("test_rating_auto_favorite OK")
