"""行为化收集（P1）：原脚本式顶层断言包入 test 函数，断言不变。"""


def test_test_three_addr_modes_script_assertions():
    """v2.3.68 三地址固定模式单测：容器内 python tests/test_three_addr_modes.py。"""
    import asyncio, pathlib, sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
    from app.db.session import (
        EMBY_SLUG_MODES, get_emby_mode_override, get_server_id,
        reset_emby_mode_override, set_emby_mode_override)
    from app.main import EmbyModePrefixMiddleware
    from app.emby_server.router import _mode_allows_category

    assert EMBY_SLUG_MODES == {
        "regular": "living_room", "full": "normal", "midnight": "midnight_only"}

    seen = []
    async def inner(scope, receive, send):
        seen.append((scope["path"], get_emby_mode_override(), scope.get("vl_emby_mode")))
    mw = EmbyModePrefixMiddleware(inner)
    for path, want_path, want_mode in [
        ("/regular/emby/System/Info/Public", "/emby/System/Info/Public", "living_room"),
        ("/regular/System/Info/Public", "/System/Info/Public", "living_room"),
        ("/emby/full/Users/Public", "/Users/Public", "normal"),
        ("/midnight/emby/Users/00000000000000000000000000000001/Views",
         "/emby/Users/00000000000000000000000000000001/Views", "midnight_only"),
        ("/midnight", "/", "midnight_only"),
        ("/System/Info/Public", "/System/Info/Public", None),
        ("/regularx/System/Info/Public", "/regularx/System/Info/Public", None),
    ]:
        asyncio.run(mw({"type": "http", "path": path}, None, None))
        assert seen[-1] == (want_path, want_mode, want_mode), (path, seen[-1])
    assert get_emby_mode_override() is None  # 请求结束覆盖已重置，不串下一请求

    class FakeRow:
        value = {"id": "base-server-id"}
    class FakeSession:
        def get(self, model, key):
            return FakeRow()
    base = get_server_id(FakeSession())
    ids = {base}
    for mode in ("living_room", "normal", "midnight_only"):
        tok = set_emby_mode_override(mode)
        try:
            sid = get_server_id(FakeSession())
        finally:
            reset_emby_mode_override(tok)
        assert sid not in ids and len(sid) == 32
        ids.add(sid)
    assert len(ids) == 4  # 旧地址 + 三地址 ServerId 全独立

    for mode, mid_ok, reg_ok in [
        ("living_room", False, True), ("normal", True, True),
        ("midnight_only", True, False)]:
        tok = set_emby_mode_override(mode)
        try:
            assert _mode_allows_category("午夜剧场") is mid_ok, mode
            assert _mode_allows_category("电影") is reg_ok, mode
        finally:
            reset_emby_mode_override(tok)
    print("test_three_addr_modes OK")
