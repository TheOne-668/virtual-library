"""线路名称自定义并同步播放器（v2.4.39 老板定）单测。

口径：供源服自定义名 config_json['display_name'] 优先于真实服名/源名，
Web 与播放器 MediaSource 共用；每条 endpoint 线路 name 同步进展示名，
旧 note 数据兼容；改名后缓存线路按当前配置刷新。
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
os.environ.setdefault("DATABASE_URL", "sqlite://")

from app.models.schema import Source
from app.services.base_sources import display_source_name, source_custom_name
from app.services.stream_resolver import (
    _annotate_stream_display,
    build_emby_media_sources,
    normalize_source_lines,
)


def test_custom_name_wins_over_server_name():
    src = Source(kind="emby", name="基本盘 Emby",
                 config_json={"server_name": "HomeEmby（New）", "display_name": "家里主线"})
    assert display_source_name(src) == "家里主线"


def test_default_name_unchanged_without_custom():
    src = Source(kind="emby", name="基本盘 Emby",
                 config_json={"server_name": "HomeEmby（New）"})
    assert display_source_name(src) == "基本盘 Emby（HomeEmby（New））"
    src2 = Source(kind="emby_provider", name="公益服A", config_json={})
    assert display_source_name(src2) == "公益服A"
    assert display_source_name(None) == ""


def test_source_custom_name_unified_entry():
    src = Source(kind="emby_provider", name="公益服A",
                 config_json={"display_name": "  我的服  ", "remote_server_name": "Remote"})
    assert source_custom_name(src) == "我的服"
    assert display_source_name(src) == "我的服"
    assert source_custom_name(None) == ""
    assert source_custom_name(Source(kind="emby", name="x", config_json=None)) == ""


def test_normalize_lines_name_note_compat():
    lines = normalize_source_lines({"lines": [
        {"url": "http://a:8096", "enabled": True, "name": "直连"},
        {"url": "http://b:8096", "enabled": True, "note": "中转"},
        {"url": "http://c:8096", "enabled": False},
    ]})
    assert [x["name"] for x in lines] == ["直连", "中转", ""]
    assert [x["note"] for x in lines] == ["直连", "中转", ""]


def test_display_name_and_media_source_carry_custom_names():
    streams = [{
        "stream_key": "pvs_test", "source_id": "x", "source_name": "家里主线",
        "line_note": "直连", "quality_label": "2160p", "size_bytes": 10_000_000_000,
        "bitrate": 20_000_000, "file_name": "movie.mkv", "container": "mkv",
    }]
    _annotate_stream_display(streams, "")
    assert streams[0]["display_name"].startswith("家里主线 · 直连")
    ms = build_emby_media_sources("item1", streams)
    assert ms[0]["Name"].startswith("家里主线 · 直连")
    assert "家里主线" in ms[0]["Path"]


def test_line_note_same_as_source_name_not_duplicated():
    streams = [{
        "stream_key": "pvs_test2", "source_id": "x", "source_name": "家里主线",
        "line_note": "家里主线", "quality_label": "1080p", "size_bytes": 1_000_000_000,
        "bitrate": 8_000_000, "file_name": "m.mkv", "container": "mkv",
    }]
    _annotate_stream_display(streams, "")
    assert streams[0]["display_name"].startswith("家里主线 ·")
