"""批次3回归（v3.5.26）：播放/UserData/MediaStreams 去造假、
Views 缓存/Fields/Genre SQL、排序分页/Resume/集名、P2。"""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.db.session import (
    Session, engine, set_emby_mode_override, reset_emby_mode_override,
)
from app.emby_server import router as R
from app.models.schema import Base, Episode, WatchEvent, WatchState, Work
from app.services.perf_cache import invalidate_all_read_caches
from app.services.stream_resolver import build_emby_media_sources

TAG = "3526batch3"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


def _work(title, cat="华语电影", media="movie", **kw):
    base = dict(
        work_id=uuid.uuid4(), media_type=media,
        canonical_title=f"{TAG}-{title}", original_title=f"{TAG}-{title}",
        sort_title=f"{TAG}-{title}", primary_category=cat,
        classification_state="normal", review_status="confirmed",
        asset_status="owned", year=2024, genres=[f"{TAG}类型"],
        meta_json={"runtime_ticks": 3600 * 10_000_000,
                   "critic_rating": 79,
                   "studios": [{"Name": f"{TAG}片商 Inc."},
                               {"Name": f"{TAG}片商"}],
                   "people": [
                       {"Name": f"{TAG}导演", "Type": "Director"},
                       {"Name": f"{TAG}演员", "Type": "Actor", "Role": "主演"}]},
        first_seen_at=NOW - timedelta(days=30),
        created_at=NOW - timedelta(days=30), last_seen_at=NOW,
    )
    base.update(kw)
    return Work(**base)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def seeded():
    movie = _work("电影", rating=8.0)
    null_year = _work("空年份", year=None, rating=None)
    series = _work("剧", cat="国产剧", media="tv", season_count=1,
                   episode_count=2, is_favorite=True,
                   meta_json={"runtime_ticks": 3600 * 10_000_000,
                              "favorite_intent": "loved"})
    av_pending = _work("AV待审", cat="AV", classification_state="av",
                       review_status="pending", genres=[])
    works = [movie, null_year, series, av_pending]
    eps = [
        Episode(episode_id=uuid.uuid4(), work_id=series.work_id,
                season_number=1, episode_number=1,
                title=f"{TAG}剧.2024.S01E01.第1集.1080p.WEB-DL.H.264.AAC",
                meta_json={"runtime_ticks": 1800 * 10_000_000,
                           "still_path": "/still3526.jpg"},
                first_seen_at=NOW - timedelta(days=1)),
        Episode(episode_id=uuid.uuid4(), work_id=series.work_id,
                season_number=1, episode_number=2, title="真正的集名",
                meta_json={}, first_seen_at=NOW),
    ]
    with Session() as s:
        s.add_all(works); s.commit(); s.add_all(eps); s.commit()
    R._NAMED_ENTITY_CACHE.update({"map": {}, "at": 0.0})
    R._PERSON_INDEX.update({"map": {}, "at": 0.0})
    invalidate_all_read_caches(history=True)
    yield {"movie": movie, "null_year": null_year, "series": series,
           "av_pending": av_pending, "eps": eps}
    with Session() as s:
        s.query(WatchEvent).filter(
            WatchEvent.work_id.in_([w.work_id for w in works])).delete(
                synchronize_session=False)
        s.query(WatchState).filter(
            WatchState.work_id.in_([w.work_id for w in works])).delete(
                synchronize_session=False)
        s.commit()
        for row in [s.get(Episode, e.episode_id) for e in eps] + \
                   [s.get(Work, w.work_id) for w in works]:
            if row:
                s.delete(row)
        s.commit()
    invalidate_all_read_caches(history=True)


def _mode(mode, fn):
    tok = set_emby_mode_override(mode)
    try:
        return fn()
    finally:
        reset_emby_mode_override(tok)


def test_media_streams_no_fabrication(seeded):
    ms = R._virtual_media_sources("x", "无证据", "", playable=False)
    assert ms[0]["MediaStreams"] == []
    assert ms[0]["SupportsDirectPlay"] is False
    assert ms[0].get("Size", 0) == 0
    built = build_emby_media_sources("x", [{"stream_key": "k1", "name": "源", "url": "http://a/b"}])
    assert built[0]["MediaStreams"] == []
    assert built[0]["Size"] == 0 and built[0]["RunTimeTicks"] == 0
    assert built[0]["Bitrate"] == 0


def test_dto_fields_critic_studio_people_episode(seeded):
    with Session() as s:
        w = s.get(Work, seeded["movie"].work_id)
        d = R._work_dto(w, "sid")
        assert d["CriticRating"] == 79
        assert "Tvdb" not in d["ProviderIds"]  # 无源不编
        assert [x["Name"] for x in d["Studios"]] == [f"{TAG}片商"]
        assert d["People"][0]["Type"] == "Actor"  # 导演不排第一
        assert d["Chapters"] == []
        assert "Logo" not in d["ImageTags"]
        sw = s.get(Work, seeded["series"].work_id)
        ep = s.get(Episode, seeded["eps"][0].episode_id)
        ed = R._episode_dto(sw, ep, "sid")
        assert ed["Name"] == "第 1 集"
        assert ed["UserData"]["IsFavorite"] is True  # 单集红心跟整剧
        assert ed["PrimaryImageAspectRatio"] == pytest.approx(1.7777778, abs=1e-6)
        ep2 = s.get(Episode, seeded["eps"][1].episode_id)
        assert R._episode_dto(sw, ep2, "sid")["Name"] == "真正的集名"


def test_fields_trim_and_episode_include_and_null_sort(seeded):
    def run():
        out = R.list_items(Ids="", AnyProviderIdEquals="", ParentId="",
                           IncludeItemTypes="Episode",
                           SearchTerm=TAG, Filters="", Genres="",
                           GenreIds="", Studios="", StudioIds="", Years="",
                           PersonIds="", IsFavorite=None, IsPlayed=None,
                           HasTmdbId=None, SortBy="DateCreated",
                           SortOrder="Descending", StartIndex=0, Limit=10,
                           Fields="", Tags="")
        assert out["TotalRecordCount"] >= 2
        assert all(x["Type"] == "Episode" for x in out["Items"])
        trimmed = R._apply_fields(
            [{"Id": "1", "Name": "n", "Overview": "o", "People": [1],
              "MediaSources": [1], "UserData": {}}], "Overview")
        assert "Overview" in trimmed[0] and "People" not in trimmed[0]
        assert "MediaSources" not in trimmed[0]
        movies = R.list_items(Ids="", AnyProviderIdEquals="", ParentId="",
                              IncludeItemTypes="Movie", SearchTerm=TAG,
                              Filters="", Genres="", GenreIds="", Studios="",
                              StudioIds="", Years="", PersonIds="",
                              IsFavorite=None, IsPlayed=None, HasTmdbId=None,
                              SortBy="ProductionYear", SortOrder="Descending",
                              StartIndex=0, Limit=1000, Fields="", Tags="")
        titles = [x["Name"] for x in movies["Items"]]
        if f"{TAG}-空年份" in titles and f"{TAG}-电影" in titles:
            assert titles.index(f"{TAG}-电影") < titles.index(f"{TAG}-空年份")
    _mode("living_room", run)


def test_userdata_progress_rating_played_idempotent(seeded):
    wid = seeded["movie"].work_id.hex
    def run():
        R._set_progress(wid, 123456789)
        cur = R._current_userdata(wid)
        assert cur["PlaybackPositionTicks"] == 123456789
        R._set_progress(wid, 0)
        assert R._current_userdata(wid)["PlaybackPositionTicks"] == 0
        with pytest.raises(HTTPException) as ei:
            R._current_userdata(uuid.uuid4().hex)
        assert ei.value.status_code == 404
        # 7.5 不进位、不自动收藏
        out = R._set_rating(wid, 7.5)
        assert out["Rating"] == 7.5
        with Session() as s:
            w = s.get(Work, seeded["movie"].work_id)
            assert float(w.personal_rating) == 7.5
            assert not w.is_favorite
        R._set_rating(wid, 0)
        # 重复已看幂等
        R._set_played(wid, True)
        with Session() as s:
            w = s.get(Work, seeded["movie"].work_id)
            rc1 = int(w.rewatch_count or 0)
            ev1 = s.query(WatchEvent).filter(
                WatchEvent.work_id == w.work_id).count()
        R._set_played(wid, True)
        with Session() as s:
            w = s.get(Work, seeded["movie"].work_id)
            assert int(w.rewatch_count or 0) == rc1
            assert s.query(WatchEvent).filter(
                WatchEvent.work_id == w.work_id).count() == ev1
        R._set_played(wid, False)
        R._set_played(wid, False)
    _mode("living_room", run)


def test_sessions_event_and_registry(seeded):
    assert R._session_event_from_path("/Sessions/Playing") == "start"
    assert R._session_event_from_path("/emby/Sessions/Playing/Progress") == "progress"
    assert R._session_event_from_path("/Sessions/Playing/Stopped") == "stopped"
    assert R._session_event_from_path("/Sessions/Playing/Ping") == "ping"
    assert R._max_width_bucket(300) == 360
    assert R._max_width_bucket(800) == 0


def test_av_pending_excluded_and_counts_boxset(seeded):
    def run_av():
        with Session() as s:
            w = s.get(Work, seeded["av_pending"].work_id)
            assert R._mode_allows_work(w, s) is False
    _mode("av_only", run_av)
    def run_reg():
        views = R.user_views(R.EMBY_USER_ID)
        counts = R.items_counts()
        assert counts["BoxSetCount"] == len(views["Items"])
    _mode("living_room", run_reg)


def test_resume_total_startindex(seeded):
    wid = seeded["movie"].work_id.hex
    def run():
        R._set_progress(wid, 999999999)
        try:
            out = R.resume_items(R.EMBY_USER_ID, Limit=1, StartIndex=0)
            assert out["TotalRecordCount"] >= 1
            assert out["StartIndex"] == 0
            assert len(out["Items"]) == 1
            if out["TotalRecordCount"] > 1:
                page2 = R.resume_items(R.EMBY_USER_ID, Limit=1, StartIndex=1)
                assert page2["Items"][0]["Id"] != out["Items"][0]["Id"]
                assert page2["TotalRecordCount"] == out["TotalRecordCount"]
        finally:
            R._set_progress(wid, 0)
    _mode("living_room", run)


def test_studio_normalize_no_merge_distinct():
    assert R._normalize_studio_name("Universal Pictures Inc.") == "Universal Pictures"
    assert R._normalize_studio_name("Universal Studios") == "Universal Studios"
    assert R._normalize_studio_name("Nikkatsu Corporation") == "Nikkatsu Corporation"
    assert R._clean_episode_title(
        "宝宝巴士儿歌.2023.S01E269.第269集.1080p.SDR.H.264.25fps.AAC 2.0",
        269, "宝宝巴士儿歌") == "第 269 集"
