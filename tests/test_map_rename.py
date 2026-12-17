"""v2.3.85 主映射重命名：默认我的片单 / 覆盖 / 恢复默认 / 规范化。"""
import sys
sys.path.insert(0, "/app")
from app.db.session import mapping_display_name, _normalize_display_names

def test_default_custom_to_my():
    assert mapping_display_name({}, "自定义片单", "自定义片单") == "我的片单"
    assert mapping_display_name({"display_names": {}}, "电影", "电影") == "电影"

def test_override_and_restore():
    cfg = {"display_names": {"电影": "大片库", "自定义片单": "私藏片单"}}
    assert mapping_display_name(cfg, "电影", "电影") == "大片库"
    assert mapping_display_name(cfg, "自定义片单", "自定义片单") == "私藏片单"
    # 恢复默认 = 删覆盖后回默认映射
    assert mapping_display_name({"display_names": {}}, "自定义片单", "自定义片单") == "我的片单"

def test_promoted_key_by_id():
    cfg = {"display_names": {"col_abc": "精选"}}
    assert mapping_display_name(cfg, "col_abc", "艺术情色") == "精选"

def test_normalize():
    assert _normalize_display_names({" 电影 ": " 大片 ", "x": "", "y": None}) == {"电影": "大片"}
    assert _normalize_display_names(None) == {}
