"""v2.5.30：虚拟服里点收藏进真收藏 loved（哥哥 2026-12-22 定）。

口径：
- 播放器入口（Vidora 连映射的虚拟服，含 FavoriteItems 与 UserData 两条路径，
  都汇到 _set_favorite）点收藏传 loved=True：未看完也记真收藏，看完不自动取消；
- 存量 want 收藏启动迁移升级 loved（幂等），普通用户状态同样；
- 取消收藏不受影响。
"""


def test_virtual_server_favorite_is_loved():
    import pathlib, sys, uuid
    root = pathlib.Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "backend"))
    from app.services.watch_queue import (
        apply_work_favorite,
        clear_want_favorite_on_finished,
        upgrade_want_favorite_to_loved,
    )

    class FakeSession:
        def __init__(self, works=(), states=()):
            self.rows = {}
            self._works, self._states = list(works), list(states)
            self.committed = False
        def get(self, model, wid):
            return self.rows.get(wid)
        def add(self, row):
            self.rows[row.work_id] = row
        def delete(self, row):
            self.rows.pop(row.work_id, None)
        def flush(self):
            pass
        def scalars(self, stmt):
            if self._works is not None:
                rows, self._works = self._works, None
                return type("R", (), {"all": lambda self: rows})()
            rows = self._states
            return type("R", (), {"all": lambda self: rows})()
        def commit(self):
            self.committed = True
        def scalar(self, stmt):
            return None

    class FakeWork:
        def __init__(self, played=False, fav=False, meta=None):
            self.work_id = uuid.uuid4()
            self.personal_rating = None
            self.is_favorite = fav
            self.is_played = played
            self.media_type = "movie"
            self.meta_json = meta or {}

    class FakeState:
        def __init__(self, intent):
            self.is_favorite = True
            self.favorite_intent = intent

    s = FakeSession()
    # 虚拟服未看完点收藏 => 真收藏 loved
    w = FakeWork(played=False)
    assert apply_work_favorite(s, w, True, note="Vidora/Emby 收藏", loved=True) == "loved"
    assert w.is_favorite and w.meta_json["favorite_intent"] == "loved"
    # 看完不自动取消真收藏
    w.is_played = True
    assert clear_want_favorite_on_finished(s, w) is False
    assert w.is_favorite and w.meta_json["favorite_intent"] == "loved"
    # 取消收藏照常
    assert apply_work_favorite(s, w, False, note="Vidora/Emby 收藏", loved=True) == ""
    assert not w.is_favorite and "favorite_intent" not in w.meta_json

    # 存量 want 启动迁移升级 loved，loved/空不动，普通用户状态同样
    want = FakeWork(fav=True, meta={"favorite_intent": "want"})
    loved = FakeWork(fav=True, meta={"favorite_intent": "loved"})
    st_want, st_loved = FakeState("want"), FakeState("loved")
    s2 = FakeSession([want, loved], [st_want, st_loved])
    assert upgrade_want_favorite_to_loved(s2) == 2
    assert want.meta_json["favorite_intent"] == "loved"
    assert loved.meta_json["favorite_intent"] == "loved"
    assert st_want.favorite_intent == "loved" and st_loved.favorite_intent == "loved"
    assert s2.committed

    # 接线静态断言：播放器入口传 loved=True，启动迁移已挂
    router = (root / "backend/app/emby_server/router.py").read_text(encoding="utf-8")
    assert 'apply_work_favorite(s, w, fav, note="Vidora/Emby 收藏", loved=True)' in router
    main = (root / "backend/app/main.py").read_text(encoding="utf-8")
    assert "upgrade_want_favorite_to_loved" in main
    print("test_virtual_favorite_loved2530 OK")
