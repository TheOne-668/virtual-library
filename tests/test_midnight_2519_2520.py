"""v2.5.19/20 行为化补测：情色高分归属可改、三档归属隔离、
午夜默认序认「大陆午夜精选」新名（v2.5.20 改名）。"""
import sys

sys.path.insert(0, "backend")

from app.emby_server.router import _midnight_default_sort


def _it(iid, name):
    return {"Id": iid, "Name": name}


def test_default_sort_recognizes_renamed_mainland_selection():
    items = [
        _it("mid_tier_art", "艺术情色"),
        _it("col_erotic", "情色高分 100 部"),
        _it("col_cn", "大陆午夜精选 100 部"),  # v2.5.20 新名
        _it("col_kr", "韩国精选 100 部"),
        _it("mid_region_cn", "大陆"),
        _it("mid_tier_recent", "最近添加"),
    ]
    names = [x["Name"] for x in _midnight_default_sort(items)]
    assert names == ["最近添加", "大陆", "艺术情色", "情色高分 100 部",
                     "大陆午夜精选 100 部", "韩国精选 100 部"]


def test_erotic_collection_not_hard_excluded_from_custom():
    """v2.5.19：情色高分不再写死排除出自定义片单（归属可手动改）。"""
    import inspect

    from app.emby_server import router

    src = inspect.getsource(router._custom_collections)
    assert "EROTIC_COLLECTION_PREFIX" not in src
    assert "startswith" not in src.split("MOVED_COLLECTION_NAMES")[0].split("return")[-1]
