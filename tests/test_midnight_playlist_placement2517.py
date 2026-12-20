"""v2.5.17 午夜片单默认归午夜剧场、升主子菜单默认去重，手动可覆盖。"""
import sys
from pathlib import Path
sys.path.insert(0, "backend")
from app.emby_server.router import _hide_promoted_in_parent
from app.db.session import _normalize_sublist_settings

SRC = Path(__file__).resolve().parents[1] / "backend/app/emby_server/router.py"

def test_promoted_default_hidden_manual_visible():
    items=[{"Id":"a"},{"Id":"b"}]
    assert [x["Id"] for x in _hide_promoted_in_parent(items,["a"],True)]==["b"]
    assert [x["Id"] for x in _hide_promoted_in_parent(items,["a"],True,["a"])]==["a","b"]

def test_promoted_visible_normalized():
    out=_normalize_sublist_settings({"my":{"order":["a"],"hidden":[],"promoted_visible":["a"]},
                                     "midnight":{"order":[],"hidden":[],"promoted_visible":["b"]}})
    assert out["my"]["promoted_visible"]==["a"]
    assert out["midnight"]["promoted_visible"]==["b"]

def test_midnight_default_not_my_manual_my():
    s=SRC.read_text(encoding="utf-8")
    assert 'if not container_key and is_midnight_col and assignments.get(box_id) != "my"' in s
    assert 'if container_key == "midnight" and assignments.get(box_id) == "my"' in s
