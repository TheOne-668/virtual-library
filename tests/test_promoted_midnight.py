"""v2.4.1 午夜升主显示：追看/我的/午夜母级升主项在午夜显示，
母一级隐藏不连带；v2.5.9 订阅中心按来源标记分档，午夜升主显示午夜子集；新升主紧跟母级排序。"""
import pathlib
import sys

sys.path.insert(0, "backend")
from app.emby_server.router import _mapping_order_rank, _promoted_in_midnight

ROOT = pathlib.Path(__file__).resolve().parents[1]
ROUTES = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
ROUTER = (ROOT / "backend/app/emby_server/router.py").read_text(encoding="utf-8")


def test_midnight_parents():
    assert _promoted_in_midnight("我的") is True       # 百看不厌
    assert _promoted_in_midnight("追看") is True       # 待观看/观看中/观看历史
    assert _promoted_in_midnight("午夜剧场") is True
    assert _promoted_in_midnight("订阅中心") is True   # v2.5.9 午夜标记订阅子集
    assert _promoted_in_midnight("自定义片单") is False
    assert _promoted_in_midnight("电影") is False
    assert _promoted_in_midnight("") is False
    assert _promoted_in_midnight(None) is False


def test_order_rank_follows_parent():
    order = {"追看": 0, "我的": 1, "午夜剧场": 6}
    # 已存顺序优先
    assert _mapping_order_rank(["cat_rewatch"], "我的", {**order, "cat_rewatch": 3}) == 3
    # 新升主未进顺序：紧跟母一级之后，不掉最后
    assert _mapping_order_rank(["cat_rewatch"], "我的", order) == 1.5
    assert _mapping_order_rank(["x"], "订阅中心", order) == 9999


def test_both_surfaces_share_rule():
    # 设置页与播放器 Views 共用同一口径，不再只认母级=午夜剧场
    assert "_promoted_in_midnight(x.get(\"promoted_parent\"))" in ROUTES
    assert "_promoted_in_midnight(it.get(\"_promoted_parent\"))" in ROUTER
    # 升主即补进顺序
    assert "_order.append(bid)" in ROUTES
    # 观看历史午夜详情不拦截（午夜子集，升主可达）
    detail = ROUTER[ROUTER.index("def get_item_detail"):]
    assert "FAV_ROOT_ID, HISTORY_ID" not in detail[:2000]


if __name__ == "__main__":
    test_midnight_parents(); test_order_rank_follows_parent()
    test_both_surfaces_share_rule(); print("ok")
