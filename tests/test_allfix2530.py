"""v2.5.30 全部修复（哥哥 2026-12-22 批准）：
1 WebDAV 目录选择+新建文件夹（旧备份不动、折叠显示路径）；
2/3 收藏全 loved（播放器未看完也 loved、Trakt 想看只进待观看）；
4 index.html 截断门禁；5 删按服资源卡（评分接口保留）。
"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _read(p):
    return (ROOT / p).read_text(encoding="utf-8")


def test_webdav_browse_parse_and_mkdir():
    import sys
    sys.path.insert(0, str(ROOT / "backend"))
    import httpx
    from app.services.webdav_browse import (
        create_webdav_dir, list_webdav_dir, parse_propfind,
        validate_new_folder_name)

    xml = """<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">
    <d:response><d:href>/dav/</d:href><d:propstat><d:prop>
      <d:displayname>dav</d:displayname><d:resourcetype><d:collection/></d:resourcetype>
    </d:prop></d:propstat></d:response>
    <d:response><d:href>/dav/VirtualLibrary/</d:href><d:propstat><d:prop>
      <d:displayname>VirtualLibrary</d:displayname><d:resourcetype><d:collection/></d:resourcetype>
    </d:prop></d:propstat></d:response>
    <d:response><d:href>/dav/vl-full-20261222-112657.jsonl</d:href><d:propstat><d:prop>
      <d:displayname>vl-full-20261222-112657.jsonl</d:displayname>
      <d:resourcetype/><d:getcontentlength>96854344</d:getcontentlength>
    </d:prop></d:propstat></d:response>
    <d:response><d:href>https://evil.example.com/x/</d:href><d:propstat><d:prop>
      <d:resourcetype><d:collection/></d:resourcetype>
    </d:prop></d:propstat></d:response></d:multistatus>"""
    entries = parse_propfind(xml, "http://192.168.1.100:19798/dav/")
    assert [e["name"] for e in entries] == [
        "VirtualLibrary", "vl-full-20261222-112657.jsonl"]  # 目录在前、站外剔除
    assert entries[0]["is_dir"] and not entries[1]["is_dir"]
    assert entries[1]["size_bytes"] == 96854344

    seen = []

    def handler(request):
        seen.append((request.method, str(request.url)))
        if request.method == "PROPFIND":
            return httpx.Response(207, text=xml)
        if request.method == "MKCOL":
            return httpx.Response(201)
        return httpx.Response(405)

    transport = httpx.MockTransport(handler)
    out = list_webdav_dir("http://192.168.1.100:19798/dav", "u", "p",
                          transport=transport)
    assert out["url"].endswith("/dav/") and out["parent_url"].endswith(":19798/")
    made = create_webdav_dir(out["url"], "u", "p", "VL 备份", transport=transport)
    assert made["created"] and made["url"].endswith("/dav/VL%20%E5%A4%87%E4%BB%BD/")
    # 只列目录与新建，绝无删除/移动
    assert {m for m, _ in seen} <= {"PROPFIND", "MKCOL"}
    for bad in ("", "a/b", "..", "a\\b"):
        try:
            validate_new_folder_name(bad)
            raise AssertionError(bad)
        except ValueError:
            pass

    routes = _read("backend/app/api/v1/routes.py")
    assert "/settings/backup/webdav/list" in routes
    assert "/settings/backup/webdav/mkdir" in routes
    html = _read("backend/app/static/index.html")
    assert "选择保存目录" in html and "新建文件夹" in html and "选定此目录" in html
    assert "bk-dest-path" in html  # 折叠显示路径


def test_favorite_all_loved_and_trakt_watchlist_only_queue():
    router = _read("backend/app/emby_server/router.py")
    assert 'note="Vidora/Emby 收藏", loved=True' in router
    trakt = _read("backend/app/services/trakt_sync.py")
    # 想看只记 trakt_watchlist 进待观看，不点收藏
    wl = trakt.split("# 3. Watchlist")[1].split("# 4. Collection")[0]
    assert "trakt_watchlist" in wl and "_mark_fav" not in wl
    assert 'ensure_loved_intent(w)' in trakt  # 收藏/高分真收藏
    wq = _read("backend/app/services/watch_queue.py")
    assert 'intent = "loved"' in wq and 'else "want"' not in wq


def test_frontend_gate():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "check_frontend", ROOT / "backend/check_frontend.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.check(ROOT / "backend/app/static/index.html") == []
    trunc = ROOT / "tests" / "_trunc_tmp.html"
    try:
        trunc.write_bytes((ROOT / "backend/app/static/index.html")
                          .read_bytes()[:300_000])
        assert mod.check(trunc), "截断文件必须被门禁拦截"
    finally:
        trunc.unlink(missing_ok=True)
    dockerfile = _read("backend/Dockerfile")
    assert "check_frontend.py" in dockerfile  # 构建时门禁，不过不许 build


def test_per_server_cards_removed_rating_kept():
    for p in ("backend/app/emby_server/router.py",
              "backend/app/services/stream_resolver.py",
              "backend/app/static/index.html"):
        assert "per_server" not in _read(p), p
        assert "PER_SERVER" not in _read(p), p
    assert not (ROOT / "tests/test_per_server_media_cards.py").exists()
    # Web 详情资源平铺，不再按服分组
    html = _read("backend/app/static/index.html")
    assert "Object.entries(g)" not in html
    # 评分接口保留：播放器评分回写 + 评分≥8 自动收藏
    router = _read("backend/app/emby_server/router.py")
    assert "maybe_rating_auto_favorite" in router
    assert "push_trakt_rating_async" in router
    # 推荐聚合口径：build_emby_media_sources 默认 limit=5
    sr = _read("backend/app/services/stream_resolver.py")
    assert "def build_emby_media_sources(item_id: str, resolved_streams" in sr
    assert "limit: int = 5" in sr
