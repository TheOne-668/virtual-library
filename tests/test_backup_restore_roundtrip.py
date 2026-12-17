# -*- coding: utf-8 -*-
"""v2.4.47 备份恢复往返测试：导出→清空标注/片单/编排→恢复→断言一致。

覆盖审计缺口：三模式编排不被打掉、个人标注/asset_status/片单/墓碑恢复、
旧备份（只有 order）不覆盖现有编排、原子写不留 tmp。
"""
import json
import uuid

from sqlalchemy import delete, select

from app.core import config
from app.db.session import Session, _get_collections_mode_orders, init_db
from app.models.schema import AppState, Collection, CollectionItem, Tombstone, Work
from app.worker import export_portable_backup, restore_portable_backup

init_db()


def _seed():
    with Session() as s:
        w = Work(media_type="movie", canonical_title="往返测试片", year=2020,
                 tmdb_id="999001", primary_category="午夜剧场", sub_category="港台",
                 category_source="manual", category_locked=True, asset_status="intent",
                 is_favorite=True, is_played=True, personal_rating=9,
                 rewatch_worthy=True, rewatch_count=2, personal_tags=["经典"],
                 personal_note="必看", is_pinned=True)
        s.add(w)
        s.flush()
        col = Collection(name="往返片单", description="测试")
        s.add(col)
        s.flush()
        s.add(CollectionItem(collection_id=col.collection_id, work_id=w.work_id, sort_order=0))
        s.add(Tombstone(scope="work", work_id=w.work_id, reason="测试墓碑", active=True))
        modes = {"normal": {"order": ["a"], "hidden": ["b"]},
                 "living_room": {"order": ["c"], "hidden": []},
                 "midnight_only": {"order": ["d"], "hidden": ["e"]}}
        s.merge(AppState(key="collections_order",
                         value={"order": ["a"], "hidden": ["b"], "mode_orders": modes}))
        s.commit()
        return str(w.work_id), str(col.collection_id)


def _wipe(wid, cid):
    with Session() as s:
        w = s.get(Work, uuid.UUID(wid))
        w.is_favorite = False
        w.is_played = False
        w.personal_rating = None
        w.rewatch_worthy = False
        w.rewatch_count = 0
        w.personal_tags = []
        w.personal_note = ""
        w.is_pinned = False
        w.category_locked = False
        s.execute(delete(CollectionItem))
        s.execute(delete(Collection))
        s.execute(delete(Tombstone))
        row = s.get(AppState, "collections_order")
        if row:
            s.delete(row)
        s.commit()


def test_backup_restore_roundtrip():
    wid, cid = _seed()
    fp = export_portable_backup()
    assert not list(config.BACKUP_DIR.glob("*.tmp")), "原子写不应留 tmp 文件"
    name = fp.rsplit("/", 1)[-1]
    _wipe(wid, cid)
    res = restore_portable_backup(name)
    assert res["ok"], res
    assert res["annotations_applied"] >= 1
    assert res["collections_restored"] >= 1
    assert res["tombstones_restored"] >= 1
    with Session() as s:
        w = s.get(Work, uuid.UUID(wid))
        assert w.is_favorite and w.is_played and w.personal_rating == 9
        assert w.rewatch_worthy and w.rewatch_count == 2
        assert w.personal_tags == ["经典"] and w.personal_note == "必看" and w.is_pinned
        assert w.category_locked and w.sub_category == "港台"
        assert w.asset_status == "intent", "intent 不得被恢复写成 owned"
        col = s.scalar(select(Collection).where(Collection.name == "往返片单"))
        assert col is not None
        items = s.scalars(select(CollectionItem).where(
            CollectionItem.collection_id == col.collection_id)).all()
        assert [str(i.work_id) for i in items] == [wid]
        tb = s.scalar(select(Tombstone).where(Tombstone.work_id == uuid.UUID(wid),
                                              Tombstone.active.is_(True)))
        assert tb is not None
        modes = _get_collections_mode_orders(s)
        assert modes["normal"] == {"order": ["a"], "hidden": ["b"]}
        assert modes["living_room"] == {"order": ["c"], "hidden": []}
        assert modes["midnight_only"] == {"order": ["d"], "hidden": ["e"]}


def test_old_backup_order_only_does_not_wipe_modes():
    """旧备份只有 order：恢复不得打掉现有 hidden/其他模式编排。"""
    modes = {"normal": {"order": ["x"], "hidden": ["y"]},
             "living_room": {"order": ["z"], "hidden": []},
             "midnight_only": {"order": [], "hidden": ["w"]}}
    with Session() as s:
        s.merge(AppState(key="collections_order",
                         value={"order": ["x"], "hidden": ["y"], "mode_orders": modes}))
        s.commit()
    config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    fp = config.BACKUP_DIR / "vl-assets-20000101-000000.jsonl"
    fp.write_text(json.dumps({"kind": "app_state", "key": "collections_order",
                              "value": {"order": ["old"]}}) + "\n", encoding="utf-8")
    res = restore_portable_backup(fp.name)
    assert res["ok"], res
    with Session() as s:
        got = _get_collections_mode_orders(s)
        assert got["normal"] == {"order": ["x"], "hidden": ["y"]}
        assert got["living_room"] == {"order": ["z"], "hidden": []}
        assert got["midnight_only"] == {"order": [], "hidden": ["w"]}
