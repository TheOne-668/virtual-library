"""v2.5.27：VL 管理台内点收藏=真收藏 loved（哥哥 2026-12-22 定）。

口径：
- VL 内单点收藏 / 批量收藏（loved=True）：未看完也记 loved，看完不自动取消；
- 播放器（Vidora/Emby）未看完点收藏：v2.5.30 起也记 loved，看完不取消；
- 已看完点收藏、评分>=8 自动收藏：loved（不变）；
- VL 内对存量 want 再点收藏：升级 loved 且来源备注同步。
"""


def test_vl_internal_favorite_is_loved():
    import pathlib, sys, uuid
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
    from app.services.watch_queue import apply_work_favorite

    class FakeSession:
        def __init__(self):
            self.rows = {}
        def get(self, model, wid):
            return self.rows.get(wid)
        def add(self, row):
            self.rows[row.work_id] = row
        def delete(self, row):
            self.rows.pop(row.work_id, None)
        def flush(self):
            pass

    class FakeWork:
        def __init__(self, played=False, fav=False, meta=None):
            self.work_id = uuid.uuid4()
            self.personal_rating = None
            self.is_favorite = fav
            self.is_played = played
            self.meta_json = meta or {}

    s = FakeSession()
    # VL 内未看完点收藏 => 真收藏 loved
    w = FakeWork(played=False)
    assert apply_work_favorite(s, w, True, note="管理台收藏", loved=True) == "loved"
    assert w.is_favorite and w.meta_json["favorite_intent"] == "loved"
    # 播放器未看完点收藏 => loved（v2.5.30 哥哥定）
    w2 = FakeWork(played=False)
    assert apply_work_favorite(s, w2, True, note="Vidora/Emby 收藏", loved=True) == "loved"
    assert w2.meta_json["favorite_intent"] == "loved"
    # VL 内对存量 want 再点收藏 => 升级 loved，备注同步
    assert apply_work_favorite(s, w2, True, note="管理台收藏", loved=True) == "loved"
    assert w2.meta_json["favorite_intent"] == "loved"
    assert s.rows[w2.work_id].note == "管理台收藏"
    # 播放器已看完点收藏 => loved（不变）
    w3 = FakeWork(played=True)
    assert apply_work_favorite(s, w3, True, note="Vidora/Emby 收藏") == "loved"
    # 取消收藏不受 loved 参数影响
    assert apply_work_favorite(s, w, False, note="管理台收藏", loved=True) == ""
    assert not w.is_favorite and "favorite_intent" not in w.meta_json

    # 接线静态断言：VL 内两处与播放器入口都传 loved=True（v2.5.30）
    root = pathlib.Path(__file__).resolve().parents[1]
    routes = (root / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert 'note="管理台收藏", loved=True' in routes
    assert 'note="批量收藏", loved=True' in routes
    router = (root / "backend/app/emby_server/router.py").read_text(encoding="utf-8")
    assert 'note="Vidora/Emby 收藏", loved=True' in router
    print("test_vl_favorite_loved2527 OK")
