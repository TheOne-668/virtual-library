"""v2.3.99 升主项置顶保存不恢复原位 + 归属午夜升主不丢失。"""
import sys
sys.path.insert(0, "backend")
from app.db.session import _normalize_mapping_fields

def test_promoted_name_not_folded():
    # 置顶今日更新后保存的顺序（本名口径）读取时不能折回订阅中心
    f = _normalize_mapping_fields({
        "order": ["今日更新", "追看", "订阅中心", "播出日历"],
        "hidden": ["订阅中心"], "granularity": "coarse",
        "promoted_boxsets": ["subs_today", "subs_calendar"]})
    assert f["order"][:4] == ["今日更新", "追看", "订阅中心", "播出日历"], f["order"]  # 缺失一级默认补尾

def test_promoted_id_order_kept():
    # 新口径顺序存稳定 promoted_id，原样保留
    f = _normalize_mapping_fields({
        "order": ["subs_today", "追看", "我的"],
        "hidden": [], "granularity": "coarse",
        "promoted_boxsets": ["subs_today"]})
    assert f["order"][0] == "subs_today"

def test_legacy_fold_without_promoted():
    # 无升主的旧二级摊开顺序仍折叠为一级（迁移口径不变）
    f = _normalize_mapping_fields({
        "order": ["待观看", "今日更新", "电影"],
        "hidden": [], "granularity": "coarse", "promoted_boxsets": []})
    assert f["order"] == ["追看", "订阅中心", "电影"], f["order"]

if __name__ == "__main__":
    test_promoted_name_not_folded(); test_promoted_id_order_kept(); test_legacy_fold_without_promoted()
    print("ok")
