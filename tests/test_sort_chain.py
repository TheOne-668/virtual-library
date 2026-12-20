"""行为化收集（P1）：原脚本式顶层断言包入 test 函数，断言不变。"""


def test_test_sort_chain_script_assertions():
    """v2.3.60 排序链优化单测：在 vl-app 容器内运行 python -m pytest tests/test_sort_chain.py 或直接 python。"""
    import sys, pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
    from app.services.stream_resolver import sort_streams, _source_type_score, _hq_score
    from app.db.session import _normalize_sort_chain, DEFAULT_SORT_CHAIN

    def st(name, **kw):
        d = {"stream_key": name, "file_name": name, "container": "mkv", "height": 1080,
             "dynamic_range": "SDR", "bitrate": 10_000_000, "size_bytes": 5_000_000_000,
             "provider_priority": 100, "source_id": "s1", "subtitle_summary": "", "audio_summary": "", "video_codec": ""}
        d.update(kw); return d

    def names(out): return [x["stream_key"] for x in out]

    # 规格档位定稿
    assert _source_type_score("a.2160p.REMUX.mkv", "mkv", 2160) == 8
    assert _source_type_score("a.1080p.REMUX.mkv", "mkv", 1080) == 7
    assert _source_type_score("a.2160p.BluRay.mkv", "mkv", 2160) == 6
    assert _source_type_score("a.1080p.BluRay.mkv", "mkv", 1080) == 5
    assert _source_type_score("a.WEB-DL.mkv", "mkv", 2160) == 4
    assert _source_type_score("a.WEBRip.mkv", "mkv", 2160) == 3
    assert _hq_score("a.HQ.60fps.mkv") == 1 and _hq_score("a.mkv") == 0

    # 1080 REMUX vs 4K WEBRip：画质/混合下规格优先，REMUX 赢（旧链分辨率优先会反）
    remux = st("remux1080", file_name="a.1080p.REMUX.mkv", height=1080, bitrate=30_000_000)
    webrip = st("webrip4k", file_name="a.2160p.WEBRip.mkv", height=2160, bitrate=15_000_000)
    for strat in ("quality_first", "hybrid"):
        assert names(sort_streams([webrip, remux], strat, []))[0] == "remux1080", strat

    # 离线/非精确集降级：所有预设+自定义都先过可用性
    off = st("offline4k", file_name="a.2160p.REMUX.DV.mkv", height=2160, dynamic_range="DV", available=False, provider_priority=1)
    on = st("online1080", file_name="a.1080p.WEB-DL.mkv", provider_priority=999)
    inexact = st("inexact", file_name="a.2160p.REMUX.mkv", height=2160, exact_episode=False)
    for strat, chain in [("server_first", []), ("quality_first", []), ("hybrid", []), ("custom", ["hdr", "resolution", "server", "source_type", "bitrate", "hq"])]:
        out = names(sort_streams([off, inexact, on], strat, chain))
        assert out[0] == "online1080", (strat, out)

    # 超码率降级：150Mbps 输给 80Mbps（同规格同分辨率）
    hi = st("hi150", file_name="a.2160p.WEB-DL.mkv", height=2160, bitrate=150_000_000)
    ok = st("ok80", file_name="a.2160p.WEB-DL.mkv", height=2160, bitrate=80_000_000)
    assert names(sort_streams([hi, ok], "quality_first", []))[0] == "ok80"

    # HQ 排在码率前：同规格同动态同分辨率，HQ 低码率赢非 HQ 高码率
    hq = st("hq", file_name="a.1080p.WEB-DL.HQ.mkv", bitrate=12_000_000)
    nohq = st("nohq", file_name="a.1080p.WEB-DL.mkv", bitrate=20_000_000)
    assert names(sort_streams([nohq, hq], "quality_first", []))[0] == "hq"

    # 服优先：同可用性下高优先服赢，哪怕画质低；画质优先反之
    srv = st("srv1080", file_name="a.1080p.WEB-DL.mkv", provider_priority=1)
    qual = st("qual4k", file_name="a.2160p.REMUX.mkv", height=2160, provider_priority=999)
    assert names(sort_streams([qual, srv], "server_first", []))[0] == "srv1080"
    assert names(sort_streams([srv, qual], "quality_first", []))[0] == "qual4k"

    # 字幕 tie-break：全同条件中文组赢无字幕
    sub = st("sub", file_name="a.1080p.WEB-DL.mkv", subtitle_summary="中文")
    nosub = st("nosub", file_name="a.1080p.WEB-DL.mkv")
    assert names(sort_streams([nosub, sub], "hybrid", []))[0] == "sub"

    # 已保存自定义顺序不覆盖：normalize 保留原序，hq 追加链尾
    assert _normalize_sort_chain(["hdr", "resolution", "server", "source_type", "bitrate"]) == \
        ["hdr", "resolution", "server", "source_type", "bitrate", "hq"]
    assert DEFAULT_SORT_CHAIN == ["source_type", "hdr", "resolution", "hq", "bitrate", "server"]

    # 单片首选永远第一
    assert names(sort_streams([on, off], "hybrid", [], pref_key="offline4k"))[0] == "offline4k"
    print("ALL PASS")
