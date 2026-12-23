# -*- coding: utf-8 -*-
"""v2.5.49 Trakt 安全口径：分页拉全、Collection 只认已在 VL、无时间
不伪造、午夜不推、续播不推、批量只增不删、VL 独有评分推出。"""
from datetime import datetime, timezone

import httpx
from sqlalchemy import select

from app.connectors.trakt import TraktConnector
from app.db.session import Session, init_db
from app.models.schema import Episode, Work
from app.services.trakt_sync import _push_trakt_diff, import_trakt_snapshot

init_db()
TS = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _movie(tmdb, title="安全测试片"):
    return {"title": title, "year": 2024, "ids": {"tmdb": tmdb}}


def test_connector_paginates_and_progress():
    seen = []

    def handler(request):
        seen.append((request.url.path, dict(request.url.params)))
        page = int(request.url.params.get("page", "1"))
        items = [{"n": page}] if page <= 3 else []
        return httpx.Response(200, json=items,
                              headers={"x-pagination-page-count": "3"})

    conn = TraktConnector(client_id="cid", access_token="tok")
    conn.client = httpx.Client(base_url="https://api.trakt.tv",
                               transport=httpx.MockTransport(handler))
    try:
        rows = conn.watched_shows("")
        assert [r["n"] for r in rows] == [1, 2, 3]
        assert all(p["extended"] == "full,progress" for _, p in seen)
        assert all(p["limit"] == "250" for _, p in seen)
        seen.clear()
        assert len(conn.collection("movies", "")) == 3
        assert len(conn.ratings("shows", "")) == 3
    finally:
        conn.close()


def test_collection_only_preexisting_no_create():
    # 先建一部已在 VL 的作品
    import_trakt_snapshot(watched_movies=[
        {"movie": _movie("991001", "已在VL"), "last_watched_at": "2026-12-01T00:00:00Z"}])
    res = import_trakt_snapshot(collection_movies=[
        {"movie": _movie("991001", "已在VL")},
        {"movie": _movie("991002", "不在VL不新建")},
    ])
    assert res["collection_synced"] == 1
    assert res["collection_skipped_not_in_vl"] == 1
    with Session() as s:
        assert s.scalar(select(Work).where(Work.tmdb_id == "991002")) is None
        w = s.scalar(select(Work).where(Work.tmdb_id == "991001"))
        assert w.is_favorite is False  # Collection 只记匹配，不爆收藏


def test_watched_no_time_not_faked():
    res = import_trakt_snapshot(watched_movies=[{"movie": _movie("991003", "无时间已看")}])
    assert res["watched_no_time"] >= 1
    with Session() as s:
        w = s.scalar(select(Work).where(Work.tmdb_id == "991003"))
        assert w.is_played is True
        assert w.last_played_at is None  # 不伪造现在


class _FakeConn:
    def __init__(self):
        self.calls = []

    def _rec(self, name):
        def fn(payload):
            self.calls.append((name, payload))
            return {}
        return fn

    def __getattr__(self, name):
        return self._rec(name)


def _mk(tmdb, title, **kw):
    with Session() as s:
        w = Work(media_type=kw.pop("media_type", "movie"), canonical_title=title,
                 year=2024, tmdb_id=tmdb, asset_status="owned", **kw)
        s.add(w)
        s.commit()
        return w.work_id


def test_push_diff_safety():
    _mk("991010", "正常已看有时间", is_played=True, last_played_at=TS,
        is_favorite=True, personal_rating=9, personal_rating_updated_at=TS,
        playback_position_ticks=12345)
    _mk("991011", "已看无时间", is_played=True, last_played_at=None)
    _mk("991012", "午夜已看收藏评分", is_played=True, last_played_at=TS,
        is_favorite=True, personal_rating=10, personal_rating_updated_at=TS,
        primary_category="午夜剧场")
    wid = _mk("991013", "剧集逐集", media_type="tv")
    with Session() as s:
        s.add(Episode(work_id=wid, season_number=1, episode_number=1,
                      is_played=True, last_played_at=TS))
        s.add(Episode(work_id=wid, season_number=1, episode_number=2,
                      is_played=True, last_played_at=None))
        s.commit()
    conn = _FakeConn()
    out = _push_trakt_diff(conn, [], [], [], [], [], [], [], [])
    flat = str(conn.calls)
    assert "991010" in flat          # 历史+收藏+评分推出
    assert "991011" not in flat      # 无时间不推
    assert "991012" in flat  # v2.5.50 午夜可推
    assert out["history_movies_skipped_no_time"] >= 1
    assert out["history_episodes_skipped_no_time"] >= 1
    assert out["midnight_push_skipped"] == 0
    assert out["resume_not_pushed"] >= 1
    assert out["ratings_pushed"] >= 1
    assert out["collection_pushed"] >= 1
    # 逐集只推有时间的第 1 集
    show_calls = [p for n, p in conn.calls if n == "add_history" and "shows" in p]
    eps = [e["number"] for p in show_calls for sh in p["shows"]
           if str(sh["ids"].get("tmdb")) == "991013"
           for sea in sh["seasons"] for e in sea["episodes"]]
    assert eps == [1]
    # 只增不删：没有任何 remove 调用
    assert not any("remove" in n for n, _ in conn.calls)
