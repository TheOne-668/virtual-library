"""v2.4.80：午夜地区旧默认编排序迁移，播放器不再东南亚在欧美前。"""
from app.db.session import _normalize_sublist_settings

NEW = [
    "mid_region_cn", "mid_region_hktw", "mid_region_kr", "mid_region_jp",
    "mid_region_western", "mid_region_sea", "mid_region_other",
]


def _order(raw):
    return _normalize_sublist_settings({"midnight": {"order": raw, "hidden": []}})["midnight"]["order"]


def test_legacy_default_order_migrates_preserving_non_region_slots():
    raw = [
        "mid_tier_art", "col_custom", "mid_region_kr", "mid_region_jp",
        "mid_region_hktw", "mid_region_cn", "mid_region_sea",
        "mid_region_western", "mid_region_other",
    ]
    assert _order(raw) == ["mid_tier_art", "col_custom"] + NEW


def test_v2478_wrong_order_migrates():
    raw = [
        "mid_region_cn", "mid_region_hktw", "mid_region_sea", "mid_region_kr",
        "mid_region_jp", "mid_region_western", "mid_region_other",
    ]
    assert _order(raw) == NEW


def test_manual_custom_region_order_is_preserved():
    raw = [
        "mid_region_jp", "mid_region_cn", "mid_region_other", "mid_region_kr",
        "mid_region_hktw", "mid_region_western", "mid_region_sea",
    ]
    assert _order(raw) == raw
