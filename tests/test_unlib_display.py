"""行为化收集（P1）：原脚本式顶层断言包入 test 函数，断言不变。"""


def test_test_unlib_display_script_assertions():
    """未入库全显示+缺源橙点单测（老板 2026-12-15 口径）：容器内 python tests/test_unlib_display.py。"""
    import inspect
    import pathlib
    import sys
    import uuid
    from types import SimpleNamespace

    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
    from app.emby_server import router as emby_router
    from app.services.stream_resolver import is_work_missing_source, is_work_not_in_library


    def work(asset_status="owned", availability=""):
        return SimpleNamespace(
            work_id=uuid.UUID("07bd1e89-dbbb-45af-9a73-e850b3ed5866"),
            asset_status=asset_status,
            meta_json={"provider_availability": availability} if availability else {},
        )


    # 未入库口径：主库未 owned 即未入库，与源池无关；缺源=未入库且源池全无
    assert is_work_not_in_library(work("intent")) is True
    assert is_work_not_in_library(work("intent", "available")) is True
    assert is_work_not_in_library(work("suspected_missing")) is True
    assert is_work_not_in_library(work("owned")) is False
    assert is_work_missing_source(work("intent", "missing")) is True
    assert is_work_missing_source(work("intent", "available")) is False
    assert is_work_missing_source(work("owned", "missing")) is False

    # 播放器海报 tag：只有缺源 _u 后缀（橙点+刷缓存）；未入库可播/未探测不标橙点
    assert emby_router._primary_image_tag(work("intent", "missing")).endswith("_u")
    assert not emby_router._primary_image_tag(work("intent", "available")).endswith("_u")
    assert not emby_router._primary_image_tag(work("intent")).endswith("_u")
    assert not emby_router._primary_image_tag(work("owned", "missing")).endswith("_u")
    assert not emby_router._primary_image_tag(work("owned")).endswith("_u")

    # 分类成员函数不再隐藏待观看（未入库全部显示）
    for fn in (emby_router._top_group_works, emby_router._category_works,
               emby_router._midnight_region_works, emby_router._midnight_tier_works,
               emby_router._chinese_movie_sub_works, emby_router._foreign_movie_sub_works):
        src = inspect.getsource(fn)
        assert "queued" not in src, fn.__name__

    # 智能场景：仅可播/最近入库按定义排除未入库，其余全部显示
    src = inspect.getsource(emby_router._dyn_works)
    assert 'key in ("playable_high", "recent")' in src
    print("test_unlib_display OK")
