# -*- coding: utf-8 -*-
"""v2.6.4 播放地址模式前缀：PlaybackInfo/列表/字幕/转码地址带 /常规|/全库|/午夜，
无前缀协议请求仍 410（旧地址停用不回退）。"""
import asyncio

from app.db.session import (
    prefix_emby_url, reset_emby_mode_override, set_emby_mode_override,
)
from app.emby_server.router import _absolutize, _rewrite_hls_playlist, _virtual_media_sources
from app.services.stream_resolver import build_emby_media_sources, sanitize_media_streams

MODES = [("living_room", "常规"), ("normal", "全库"), ("midnight_only", "午夜")]


def test_prefix_three_modes():
    for mode, slug in MODES:
        tok = set_emby_mode_override(mode)
        try:
            assert prefix_emby_url("/emby/Videos/x/stream.mkv?a=1") == f"/{slug}/emby/Videos/x/stream.mkv?a=1"
            assert prefix_emby_url("/emby/StreamProxy/k/master.m3u8") == f"/{slug}/emby/StreamProxy/k/master.m3u8"
            # 已带前缀（中/英）不重复拼
            assert prefix_emby_url(f"/{slug}/emby/Videos/x") == f"/{slug}/emby/Videos/x"
            assert prefix_emby_url("/full/emby/Videos/x") == "/full/emby/Videos/x"
            # 非协议根不动
            assert prefix_emby_url("/api/v1/works") == "/api/v1/works"
            assert prefix_emby_url("https://example.com/emby/Videos/x") == "https://example.com/emby/Videos/x"
        finally:
            reset_emby_mode_override(tok)


def test_prefix_no_mode_unchanged():
    assert prefix_emby_url("/emby/Videos/x/stream.mkv") == "/emby/Videos/x/stream.mkv"
    assert prefix_emby_url("/emby/Videos/x", "normal") == "/全库/emby/Videos/x"


class _FakeUrl:
    scheme = "http"
    netloc = "192.168.1.100:18097"


class _FakeRequest:
    def __init__(self, mode):
        self.headers = {"host": "192.168.1.100:18097"}
        self.url = _FakeUrl()
        self.scope = {"vl_emby_mode": mode}


def test_absolutize_three_modes():
    for mode, slug in MODES:
        req = _FakeRequest(mode)
        assert _absolutize(req, "/emby/Videos/x/stream.mkv") == \
            f"http://192.168.1.100:18097/{slug}/emby/Videos/x/stream.mkv"
        assert _absolutize(req, f"/{slug}/emby/StreamProxy/k/master.m3u8") == \
            f"http://192.168.1.100:18097/{slug}/emby/StreamProxy/k/master.m3u8"


def test_media_sources_and_subtitle_prefixed():
    for mode, slug in MODES:
        tok = set_emby_mode_override(mode)
        try:
            ms = build_emby_media_sources("item1", [{
                "stream_key": "pvs_abc", "container": "mkv",
                "provider_base_url": "http://provider:8096",
                "media_streams": [{
                    "Type": "Subtitle", "Codec": "srt", "Index": 2,
                    "DeliveryUrl": "/Videos/r1/Subtitles/2/Stream.srt",
                }],
            }])
            assert ms[0]["DirectStreamUrl"].startswith(f"/{slug}/emby/Videos/item1/stream.mkv")
            sub = [s for s in ms[0]["MediaStreams"] if s.get("DeliveryUrl")]
            assert sub and sub[0]["DeliveryUrl"].startswith(f"/{slug}/emby/StreamProxy/")
            vms = _virtual_media_sources("item1", "片名", playable=True)
            assert vms[0]["DirectStreamUrl"].startswith(f"/{slug}/emby/Videos/item1/stream.")
            # 缓存回放的字幕代理地址只重拼当前模式前缀
            again = sanitize_media_streams(
                [{"Type": "Subtitle", "Codec": "srt",
                  "DeliveryUrl": "/emby/StreamProxy/sub_x/subtitle.srt"}],
                "http://provider:8096")
            assert again[0]["DeliveryUrl"] == f"/{slug}/emby/StreamProxy/sub_x/subtitle.srt"
        finally:
            reset_emby_mode_override(tok)


def test_hls_segments_prefixed():
    tok = set_emby_mode_override("normal")
    try:
        out = _rewrite_hls_playlist("#EXTM3U\nseg1.ts\n", "http://provider:8096/emby/StreamProxy/k/master.m3u8")
        assert "/全库/emby/StreamProxy/" in out
    finally:
        reset_emby_mode_override(tok)


def test_middleware_no_prefix_still_410():
    from app.main import EmbyModePrefixMiddleware

    async def _app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def _run(path):
        sent = []
        mw = EmbyModePrefixMiddleware(_app)
        await mw({"type": "http", "path": path, "headers": []},
                 lambda: None, lambda m: sent.append(m) or asyncio.sleep(0))
        return sent[0]["status"]

    assert asyncio.run(_run("/emby/Videos/x/stream.mkv")) == 410
    assert asyncio.run(_run("/全库/emby/Videos/x/stream.mkv")) == 200
    assert asyncio.run(_run("/full/emby/Videos/x/stream.mkv")) == 200
    assert asyncio.run(_run("/午夜/emby/StreamProxy/k/master.m3u8")) == 200
