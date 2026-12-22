"""v2.5.29：168 部空 intent 收藏加入真收藏（哥哥 2026-12-22 定）。

口径：
- 存量空 intent 收藏（Trakt/Emby 同步残留，含 Trakt 想看/示范）全部回填 loved；
- 同步/恢复路径写收藏时补 loved（v2.5.30 起空与旧 want 都升级）；
- 看完自动清理只清 want，loved 与空 intent 不误清。
"""


def test_empty_intent_backfill_and_no_recurrence():
    import pathlib, sys, uuid
    root = pathlib.Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "backend"))
    from app.services.watch_queue import (
        backfill_empty_favorite_intent,
        clear_want_favorite_on_finished,
        ensure_loved_intent,
    )

    class FakeWork:
        def __init__(self, fav=True, meta=None, media_type="movie"):
            self.work_id = uuid.uuid4()
            self.is_favorite = fav
            self.is_played = True
            self.media_type = media_type
            self.meta_json = meta or {}

    class FakeScalars:
        def __init__(self, rows):
            self._rows = rows
        def all(self):
            return self._rows

    class FakeSession:
        def __init__(self, works, states=()):
            self._works, self._states = works, list(states)
            self.committed = False
        def scalars(self, stmt):
            # Work 查询在前、UserWorkState 在后（按调用顺序区分）
            if self._works is not None:
                rows, self._works = self._works, None
                return FakeScalars(rows)
            return FakeScalars(self._states)
        def commit(self):
            self.committed = True
        def get(self, model, wid):
            return None
        def delete(self, row):
            pass
        def scalar(self, stmt):
            return None

    empty = FakeWork(meta={})
    want = FakeWork(meta={"favorite_intent": "want"})
    loved = FakeWork(meta={"favorite_intent": "loved"})
    s = FakeSession([empty, want, loved])
    assert backfill_empty_favorite_intent(s) == 1
    assert empty.meta_json["favorite_intent"] == "loved"
    assert want.meta_json["favorite_intent"] == "want"
    assert loved.meta_json["favorite_intent"] == "loved"
    assert s.committed
    # 幂等：再跑回填 0
    s2 = FakeSession([empty, want, loved])
    assert backfill_empty_favorite_intent(s2) == 0

    # 同步补写：空/want -> loved（v2.5.30）
    w = FakeWork(meta={})
    ensure_loved_intent(w)
    assert w.meta_json["favorite_intent"] == "loved"
    w2 = FakeWork(meta={"favorite_intent": "want"})
    ensure_loved_intent(w2)
    assert w2.meta_json["favorite_intent"] == "loved"

    # 看完清理：只清 want，空/loved 不误清
    fs = FakeSession([])
    assert clear_want_favorite_on_finished(fs, FakeWork(meta={})) is False
    assert clear_want_favorite_on_finished(fs, FakeWork(meta={"favorite_intent": "loved"})) is False
    w3 = FakeWork(meta={"favorite_intent": "want"})
    assert clear_want_favorite_on_finished(fs, w3) is True
    assert not w3.is_favorite

    # 接线静态断言：同步入口补 loved、启动回填
    sync = (root / "backend/app/services/sync_engine.py").read_text(encoding="utf-8")
    assert sync.count("ensure_loved_intent(") >= 2  # v2.5.37 仅拉收藏入口删除后剩全量/批量两处
    trakt = (root / "backend/app/services/trakt_sync.py").read_text(encoding="utf-8")
    assert "ensure_loved_intent(w)" in trakt
    main = (root / "backend/app/main.py").read_text(encoding="utf-8")
    assert "backfill_empty_favorite_intent" in main
    print("test_favorite_intent_backfill2529 OK")
