"""详情剧照多图回归（v3.5.24）：此前 Backdrop 恒 1 张。

哥哥定剧照多一些：详情 BackdropImageTags[0] 恒原背景图，
[1:] 额外剧照（常规/午夜 TMDB images、AV AVDB gallery、
回退上游 Emby Backdrop 索引），清单落盘缓存、三空间分目录。
"""
import uuid

from app.models.schema import Work
from app.services import backdrop_gallery as G


def _work(**kw):
    base = dict(work_id=uuid.uuid4(), media_type="movie",
                canonical_title="测试片", primary_category="欧美电影",
                classification_state="normal", review_status="confirmed",
                tmdb_id="278", backdrop_path="/cur.jpg", meta_json={})
    base.update(kw)
    return Work(**base)


def test_gallery_urls_skips_primary_and_dedupes():
    payload = {"stills": [
        {"kind": "primary", "source_url": "https://x/cover.jpg"},
        {"kind": "still", "source_url": "https://x/1.jpg"},
        "https://x/2.jpg",
        {"kind": "still", "source_url": "https://x/1.jpg"},
    ]}
    assert G._gallery_urls(payload) == ["https://x/1.jpg", "https://x/2.jpg"]


def test_tmdb_extras_excludes_current_and_sorts(monkeypatch):
    import httpx

    class Resp:
        status_code = 200

        def json(self):
            return {"backdrops": [
                {"file_path": "/cur.jpg", "width": 1920, "vote_average": 9},
                {"file_path": "/low.jpg", "width": 1280, "vote_average": 5},
                {"file_path": "/hi.jpg", "width": 1920, "vote_average": 8},
                {"file_path": "/small.jpg", "width": 300, "vote_average": 10},
            ]}

    class Cli:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None):
            assert "/movie/278/images" in url
            return Resp()

    monkeypatch.setattr(httpx, "Client", Cli)
    monkeypatch.setattr("app.services.tmdb_enricher.get_tmdb_api_key",
                        lambda s=None: "k")
    extras = G._tmdb_extras(None, _work())
    assert [e["src"] for e in extras] == [
        "https://image.tmdb.org/t/p/w1280/hi.jpg",
        "https://image.tmdb.org/t/p/w1280/low.jpg",
    ]


def test_tags_first_is_primary_and_manifest_cached(tmp_path, monkeypatch):
    monkeypatch.setattr(G.config, "POSTER_DIR", tmp_path)
    w = _work()
    calls = {"n": 0}

    def fake_tmdb(session, work):
        calls["n"] += 1
        return [{"kind": "url", "src": "https://x/a.jpg"},
                {"kind": "url", "src": "https://x/b.jpg"}]

    monkeypatch.setattr(G, "_tmdb_extras", fake_tmdb)
    tags = G.backdrop_tags(None, w, "orig-tag")
    assert tags[0] == "orig-tag" and len(tags) == 3
    assert tags[1] != tags[2]
    # 第二次走落盘清单，不再拉 TMDB
    assert G.backdrop_tags(None, w, "orig-tag") == tags
    assert calls["n"] == 1
    # 三空间物理分目录
    assert (tmp_path / "regular" / "backdrop_gallery").is_dir()


def test_av_space_dir_and_no_tmdb(tmp_path, monkeypatch):
    monkeypatch.setattr(G.config, "POSTER_DIR", tmp_path)
    w = _work(primary_category="AV", classification_state="av", tmdb_id="")
    monkeypatch.setattr(G, "_avdb_extras",
                        lambda s, work: [{"kind": "avdb", "src": "https://x/s.jpg",
                                          "code": "ABC-123"}])
    tags = G.backdrop_tags(None, w, "av-tag")
    assert len(tags) == 2 and tags[0] == "av-tag"
    assert (tmp_path / "av" / "backdrop_gallery").is_dir()


def test_extra_bytes_index_bounds(tmp_path, monkeypatch):
    monkeypatch.setattr(G.config, "POSTER_DIR", tmp_path)
    w = _work()
    monkeypatch.setattr(G, "_tmdb_extras",
                        lambda s, work: [{"kind": "url", "src": "https://x/a.jpg"}])
    monkeypatch.setattr(G, "_fetch_extra_bytes",
                        lambda s, work, e: b"\xff\xd8\xff" + b"x" * 2000)
    assert G.backdrop_extra_bytes(None, w, 0) is None
    assert G.backdrop_extra_bytes(None, w, 2) is None
    data = G.backdrop_extra_bytes(None, w, 1)
    assert data and len(data) > 500
    # 落盘后第二次直接读文件
    monkeypatch.setattr(G, "_fetch_extra_bytes", lambda s, work, e: None)
    assert G.backdrop_extra_bytes(None, w, 1) == data
