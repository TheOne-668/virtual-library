"""三模式映射独立 + 旧版迁移三份同源：原编排复制到三份，再独立调整。"""
from app.db.session import (
    get_collections_hidden, get_collections_order, get_emby_views_settings,
    save_collections_order, save_emby_views_settings_dict,
)
from app.models.schema import AppState


class FakeSession:
    def __init__(self):
        self.store = {}
    def get(self, model, key):
        return self.store.get(key)
    def merge(self, obj):
        self.store[obj.key] = obj
        return obj
    def commit(self):
        pass


def test_migration_and_isolation():
    s = FakeSession()
    # 旧数据：全库模式一份映射
    s.store["emby_views_settings"] = AppState(key="emby_views_settings", value={
        "order": ["追看", "电影"], "hidden": ["综艺"], "midnight_mode": "normal",
        "granularity": "coarse", "display_modes": {"电影": "flat"},
        "promoted_boxsets": ["box1"], "sublist_settings": {},
        "display_names": {"电影": "影片"}})
    full = get_emby_views_settings(s, mode="normal")
    assert full["order"] == ["追看", "电影"] and full["promoted_boxsets"] == ["box1"]
    # 迁移三份同源：常规/午夜与原编排一致，不默认初始化丢编排
    for mode in ("living_room", "midnight_only"):
        migrated = get_emby_views_settings(s, mode=mode)
        assert migrated["order"] == ["追看", "电影"] and migrated["hidden"] == ["综艺"]
        assert migrated["promoted_boxsets"] == ["box1"] and migrated["display_names"] == {"电影": "影片"}
        assert migrated["display_modes"]["电影"] == "flat"
    # 改常规：顺序/显隐/平铺/升主/重命名
    save_emby_views_settings_dict(s, {
        "order": ["我的", "追看", "电影", "电视剧", "动漫", "综艺", "纪录片", "演唱会", "儿童片"], "hidden": ["电影"], "display_modes": {"电影": "boxsets"},
        "promoted_boxsets": ["box2"], "display_names": {"追看": "追剧"},
        "adult_mode": "exclude"})
    regular = get_emby_views_settings(s, mode="living_room")
    assert regular["order"][:2] == ["我的", "追看"] and regular["hidden"] == ["电影"]
    assert regular["display_modes"]["电影"] == "boxsets" and regular["promoted_boxsets"] == ["box2"]
    assert regular["display_names"] == {"电影": "影片", "追看": "追剧"}
    # 全库不受影响
    full = get_emby_views_settings(s, mode="normal")
    assert full["order"] == ["追看", "电影"] and full["hidden"] == ["综艺"]
    assert full["display_modes"]["电影"] == "flat" and full["display_names"] == {"电影": "影片"}
    # 切模式只切当前，不改编排
    save_emby_views_settings_dict(s, {"midnight_mode": "midnight_only", "adult_mode": "only"})
    assert get_emby_views_settings(s)["midnight_mode"] == "midnight_only"
    assert get_emby_views_settings(s)["order"] == ["追看", "电影"]  # 午夜为迁移同源份
    assert get_emby_views_settings(s, mode="normal")["order"] == ["追看", "电影"]
    # 重置只重置目标模式
    save_emby_views_settings_dict(s, {"_reset_mapping": True, "adult_mode": "exclude"})
    assert get_emby_views_settings(s, mode="living_room")["order"] == []
    assert get_emby_views_settings(s, mode="normal")["order"] == ["追看", "电影"]


def test_collections_order_isolation():
    s = FakeSession()
    s.store["emby_views_settings"] = AppState(
        key="emby_views_settings", value={"midnight_mode": "normal"})
    s.store["collections_order"] = AppState(
        key="collections_order", value={"order": ["a", "b"], "hidden": ["x"]})
    assert get_collections_order(s, mode="normal") == ["a", "b"]
    # 我的片单顺序迁移同样三份同源
    assert get_collections_order(s, mode="midnight_only") == ["a", "b"]
    assert get_collections_order(s, mode="living_room") == ["a", "b"]
    assert get_collections_hidden(s, mode="only") == ["x"]
    save_collections_order(s, ["c"], ["y"], mode="only")
    assert get_collections_order(s, mode="midnight_only") == ["c"]
    assert get_collections_hidden(s, mode="only") == ["y"]
    assert get_collections_order(s, mode="normal") == ["a", "b"]
    assert get_collections_hidden(s, mode="all") == ["x"]


def test_partial_mode_mappings_filled_from_current():
    s = FakeSession()
    s.store["emby_views_settings"] = AppState(key="emby_views_settings", value={
        "midnight_mode": "normal",
        "mode_mappings": {"normal": {"order": ["电影"], "hidden": [], "granularity": "coarse", "promoted_boxsets": ["b1"],
                                     "display_names": {}, "display_modes": {}, "sublist_settings": {}}}})
    for mode in ("living_room", "midnight_only"):
        cfg = get_emby_views_settings(s, mode=mode)
        assert cfg["order"] == ["电影"] and cfg["promoted_boxsets"] == ["b1"]


if __name__ == "__main__":
    test_migration_and_isolation()
    test_collections_order_isolation()
    test_partial_mode_mappings_filled_from_current()
    print("ok")
