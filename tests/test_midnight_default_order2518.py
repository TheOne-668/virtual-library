"""v2.5.18 午夜默认序：地区 → 主题（艺术/感官/情色高分）→ 地区精选；手动优先。"""
import sys
from pathlib import Path
sys.path.insert(0, "backend")
from app.emby_server.router import _is_legacy_midnight_default_order, _midnight_default_sort
from app.db.session import _normalize_sublist_settings

def _it(iid, name):
    return {"Id": iid, "Name": name}

ITEMS = [
    _it("mid_tier_recent", "最近添加"),
    _it("mid_tier_art", "艺术情色"),
    _it("mid_tier_adult", "感官三级"),
    _it("mid_region_cn", "大陆"), _it("mid_region_hktw", "港台"),
    _it("mid_region_kr", "韩国"), _it("mid_region_jp", "日本"),
    _it("mid_region_western", "欧美"), _it("mid_region_sea", "东南亚"),
    _it("mid_region_other", "其他"),
    _it("col_kr", "韩国精选 100 部"), _it("col_cn", "大陆精选 100 部"),
    _it("col_hk", "香港精选 100 部"), _it("col_tw", "台湾精选 100 部"),
    _it("col_jp", "日本精选 100 部"), _it("col_west", "欧美精选 100 部"),
    _it("col_erotic", "情色高分 100 部"),
]

def test_default_sort_regions_themes_selections():
    names = [x["Name"] for x in _midnight_default_sort(ITEMS)]
    assert names == ["最近添加", "大陆", "港台", "韩国", "日本", "欧美", "东南亚", "其他",
                     "艺术情色", "感官三级", "情色高分 100 部",
                     "大陆精选 100 部", "香港精选 100 部", "台湾精选 100 部",
                     "韩国精选 100 部", "日本精选 100 部", "欧美精选 100 部"]

def test_legacy_default_detected_manual_not():
    legacy = [x["Id"] for x in ITEMS]
    assert _is_legacy_midnight_default_order(legacy, ITEMS)
    manual = ["mid_region_jp"] + [x for x in legacy if x != "mid_region_jp"]
    assert not _is_legacy_midnight_default_order(manual, ITEMS)

def test_order_manual_preserved():
    out = _normalize_sublist_settings({"midnight": {"order": ["a"], "hidden": [], "order_manual": True}})
    assert out["midnight"]["order_manual"] is True


def test_legacy_living_room_snapshot_detected():
    items = [x for x in ITEMS if "精选" not in x["Name"]]
    legacy = ["mid_tier_art", "mid_tier_adult", "col_erotic"] + [
        x["Id"] for x in items if x["Id"].startswith("mid_region_")]
    assert _is_legacy_midnight_default_order(legacy, items)

def test_erotic_assignment_not_rejected():
    routes = (Path(__file__).resolve().parents[1] / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    router = (Path(__file__).resolve().parents[1] / "backend/app/emby_server/router.py").read_text(encoding="utf-8")
    assert "col.name.startswith(EROTIC_COLLECTION_PREFIX):\n                raise HTTPException" not in routes
    assert '_erotic_assign in ("", "midnight")' in router
    assert "and not c.name.startswith(EROTIC_COLLECTION_PREFIX)]" not in router


def test_midnight_assignment_options_restricted():
    routes = (Path(__file__).resolve().parents[1] / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    html = (Path(__file__).resolve().parents[1] / "backend/app/static/index.html").read_text(encoding="utf-8")
    assert 'ckey in ("chinese_movies", "foreign_movies")' in routes
    assert "MIDNIGHT_ASSIGN_OPTS=[['my','仅我的片单'],['subs','订阅中心'],['calendar','播出日历'],['midnight','午夜剧场']]" in html
    assert "isMidnight&&currentAdultMode()==='only'" in html
    assert '"is_midnight": _is_midnight_col(c)' in routes
