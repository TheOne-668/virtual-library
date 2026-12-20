"""v2.3.80 二级升一级后原位置隐藏：母一级仍显示则母合集内隐藏升主项，撤回恢复。"""
import sys
sys.path.insert(0, "backend")
from app.emby_server.router import (
    CAL_ROOT_ID, SUB_ROOT_ID, _cat_id, _hide_promoted_in_parent,
    _promoted_parent_displayed,
)

ITEMS = [{"Id": "subs_today", "Name": "今日更新"},
         {"Id": "subs_calendar", "Name": "播出日历"},
         {"Id": "subs_grp_all", "Name": "全部"}]
PROMOTED = ["subs_today", "subs_calendar"]

def test_hide_when_parent_displayed():
    out = _hide_promoted_in_parent(ITEMS, PROMOTED, True)
    assert [x["Id"] for x in out] == ["subs_grp_all"]

def test_keep_when_parent_hidden():
    out = _hide_promoted_in_parent(ITEMS, PROMOTED, False)
    assert [x["Id"] for x in out] == [x["Id"] for x in ITEMS]

def test_withdraw_restores():
    out = _hide_promoted_in_parent(ITEMS, [], True)
    assert len(out) == 3

def test_parent_displayed_rules():
    base = {"hidden": [], "midnight_mode": "normal", "promoted_boxsets": PROMOTED}
    assert _promoted_parent_displayed(SUB_ROOT_ID, base) is True
    assert _promoted_parent_displayed(SUB_ROOT_ID, {**base, "hidden": ["订阅中心"]}) is False
    assert _promoted_parent_displayed(_cat_id("午夜剧场"), {**base, "midnight_mode": "living_room"}) is False
    # v2.4.1 口径：订阅中心在纯午夜仍显示（PROMOTED_MIDNIGHT_PARENTS），母合集内隐藏升主项
    assert _promoted_parent_displayed(SUB_ROOT_ID, {**base, "midnight_mode": "midnight_only"}) is True
    # 播出日历已升主 -> 视为显示，星期升主项在日历内隐藏
    assert _promoted_parent_displayed(CAL_ROOT_ID, base) is True
    assert _promoted_parent_displayed(CAL_ROOT_ID, {**base, "hidden": ["播出日历"]}) is False

if __name__ == "__main__":
    test_hide_when_parent_displayed(); test_keep_when_parent_hidden()
    test_withdraw_restores(); test_parent_displayed_rules(); print("ok")
