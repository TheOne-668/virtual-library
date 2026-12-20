"""行为化收集（P1）：原脚本式顶层断言包入 test 函数，断言不变。"""


def test_test_perf_response_cache_script_assertions():
    """v2.3.84 响应缓存单测：命中不重算、失效后重算、地区码记忆化一致。"""
    import sys, pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
    from app.services.perf_cache import get_cached_response, invalidate_response_cache
    from app.services.classifier import work_region_code

    calls = {"n": 0}
    def builder():
        calls["n"] += 1
        return {"n": calls["n"]}
    invalidate_response_cache()
    assert get_cached_response("t", builder) == {"n": 1}
    assert get_cached_response("t", builder) == {"n": 1}  # 命中
    invalidate_response_cache()
    assert get_cached_response("t", builder) == {"n": 2}  # 失效重算

    class W: pass
    w = W(); w.tmdb_id = 1; w.imdb_id = ""; w.origin_country = ["KR"]
    w.original_title = "테스트"; w.overview = ""
    assert work_region_code(w) == work_region_code(w) == "kr"
    w.origin_country = ["JP"]
    assert work_region_code(w) == "jp"  # 字段变化不串旧缓存
    print("perf cache tests OK")
