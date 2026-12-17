"""聚合线路只显示服名（v2.4.49 老板定）单测。

口径：聚合线路前面去掉「基本盘 Emby（…）」描述与方括号，直接显示服名称；
设置页/基本盘卡仍用 display_source_name 完整口径，不受影响。
"""
import os, sys
from types import SimpleNamespace
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
os.environ.setdefault("DATABASE_URL", "sqlite://")

from app.models.schema import Source
from app.services.base_sources import display_source_name, line_source_name, plain_line_source_name
from app.services.stream_resolver import (
    _annotate_stream_display,
    build_emby_media_sources,
    local_resource_display_name,
    media_source_display_path,
)


def test_line_name_is_plain_server_name():
    src = Source(kind="emby", name="基本盘 Emby",
                 config_json={"server_name": "HomeEmby（New）"})
    assert line_source_name(src) == "HomeEmby（New）"
    # 设置页口径不变
    assert display_source_name(src) == "基本盘 Emby（HomeEmby（New））"


def test_line_name_custom_wins_and_fallbacks():
    src = Source(kind="emby", name="基本盘 Emby",
                 config_json={"server_name": "HomeEmby（New）", "display_name": "家里主线"})
    assert line_source_name(src) == "家里主线"
    assert line_source_name(Source(kind="emby_provider", name="公益服A", config_json={})) == "公益服A"
    assert line_source_name(Source(kind="emby", name="基本盘 Emby", config_json={})) == "基本盘 Emby"
    assert line_source_name(None) == ""


def test_plain_cleaning_old_cached_names():
    assert plain_line_source_name("基本盘 Emby（HomeEmby（New））") == "HomeEmby（New）"
    assert plain_line_source_name("[基本盘 Emby (HomeEmby (New))]") == "HomeEmby (New)"
    assert plain_line_source_name("[公益服A]") == "公益服A"
    assert plain_line_source_name("HomeEmby（New）") == "HomeEmby（New）"
    assert plain_line_source_name("") == ""


def test_local_display_no_brackets_no_base_prefix():
    rv = SimpleNamespace(
        file_name="欢迎来龙餐馆 (2026) - 2160p.WEB-DL.DoVi P5.H.265.10-bit.24fps.DDP 5.1-CHDWEB.mkv",
        height=2160, dynamic_range="DV", source_type="", video_codec="HEVC",
        size_bytes=int(28.8 * 1024 ** 3), bitrate=29_400_000,
    )
    display = local_resource_display_name("基本盘 Emby（HomeEmby（New））", rv)
    assert display.startswith("HomeEmby（New） · 2160p")
    assert "基本盘" not in display
    assert not display.startswith("[")
    path = media_source_display_path(display, "mkv")
    assert path.startswith("/virtual/HomeEmby（New） · 2160p")


def test_aggregate_stream_display_no_brackets():
    streams = [{
        "stream_key": "pvs_plain", "source_id": "x",
        "source_name": "基本盘 Emby（HomeEmby（New））",
        "line_note": "", "quality_label": "2160p DV HEVC",
        "size_bytes": int(28.8 * 1024 ** 3), "bitrate": 29_400_000,
        "file_name": "movie.mkv", "container": "mkv",
    }]
    _annotate_stream_display(streams, "")
    assert streams[0]["source_name"] == "HomeEmby（New）"
    assert streams[0]["display_name"].startswith("HomeEmby（New） · 2160p")
    assert "基本盘" not in streams[0]["display_name"]
    ms = build_emby_media_sources("item1", streams)
    assert ms[0]["Name"].startswith("HomeEmby（New） ·")
    assert ms[0]["Path"].startswith("/virtual/HomeEmby（New） ·")
