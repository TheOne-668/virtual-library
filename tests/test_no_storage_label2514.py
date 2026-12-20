# v2.5.14 哥哥定：聚合线路展示名不再标注本地/网盘，选线/去重不受影响
from app.services.stream_resolver import _annotate_stream_display, dedupe_streams

def _st(kind, msid):
    return {"stream_key": msid, "source_name": "TheOne", "line_note": "",
            "storage_kind": kind, "quality_label": "2160p HDR", "size_bytes": 1500000000,
            "bitrate": 20000000, "file_name": "movie.mkv",
            "source_id": "s1", "remote_item_id": "i1", "remote_media_source_id": msid,
            "line_host": "h1"}

def test_display_name_no_storage_label():
    streams = [_st("本地", "a"), _st("网盘", "b")]
    _annotate_stream_display(streams, "")
    for st in streams:
        assert "本地" not in st["display_name"]
        assert "网盘" not in st["display_name"]
        assert "2160p HDR" in st["display_name"]

def test_dedupe_keeps_both_versions():
    streams = [_st("本地", "a"), _st("网盘", "b"), _st("本地", "a")]
    assert len(dedupe_streams(streams)) == 2
