"""行为化收集（P1）：原脚本式顶层断言包入 test 函数，断言不变。"""


def test_test_watch_count_mode_script_assertions():
    """v2.3.96 待观看部数口径对齐单测：容器内 python tests/test_watch_count_mode.py。

    教训：封面胶囊/详情/成员列表曾用 compute_watch_queue 默认 exclude（常规口径），
    子片单 ChildCount 按生效模式算，全库 140 vs 143、纯午夜详情 140 vs 子片单 3。
    现统一走 _watch_queue（生效模式 -> adult_mode 唯一映射）。
    """
    import pathlib, sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
    from app.emby_server.router import _adult_mode_for_midnight_mode

    assert _adult_mode_for_midnight_mode("normal") == "all"
    assert _adult_mode_for_midnight_mode("living_room") == "exclude"
    assert _adult_mode_for_midnight_mode("midnight_only") == "only"
    assert _adult_mode_for_midnight_mode(None) == "all"
    assert _adult_mode_for_midnight_mode("bogus") == "all"

    src = (pathlib.Path(__file__).resolve().parents[1]
           / "backend/app/emby_server/router.py").read_text(encoding="utf-8")
    direct = [ln.strip() for ln in src.splitlines() if "compute_watch_queue(" in ln]
    assert direct == [
        "return compute_watch_queue("], direct  # 只有 _watch_queue 包装可直调
    for needle in ("_wq = _watch_queue(s)", "wq = _watch_queue(session)",
                   "bucket_ids(_watch_queue(session)",
                   "bucket_ids(_watch_queue(s)",
                   "queue_counts(_watch_queue(s))",
                   "_watch_queue(s, [w.work_id for w in rows])",
                   "_watch_queue(s, [w.work_id])"):
        assert needle in src, needle
    print("test_watch_count_mode OK")
