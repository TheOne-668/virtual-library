"""空间两轴统一回归（v3.5.23，审计批次1）。

覆盖：动态入口（收藏/历史/评分/百看不厌/待观看/观看中/追看/我的）
三空间断言、NextUp 空间过滤+NULLS LAST、订阅/日历 AV 不泄漏、
ParentId 空间白名单（av_grp/待审核/未知父级）、代理键空间绑定、
AV 302 前缀。修复前：常规收藏含 AV、AV 动态入口含常规+午夜、
NextUp 常规 Limit<=40 返回 0 且 AV 泄漏常规剧。
"""
import uuid
from datetime import datetime, timezone

import pytest

from app.db.session import (
    Session, engine, set_emby_mode_override, reset_emby_mode_override,
)
from app.emby_server import router as R
from app.models.schema import Base, Episode, Work
from app.services.perf_cache import invalidate_all_read_caches
from app.services.watch_queue import filter_watch_queue_by_mode

TAG = "3523twoaxis"


def _work(title, cat, state="normal", review="confirmed", media="movie", **kw):
    base = dict(
        work_id=uuid.uuid4(), media_type=media,
        canonical_title=f"{TAG}-{title}", sort_title=f"{TAG}-{title}",
        primary_category=cat, classification_state=state,
        review_status=review, is_favorite=True,
        meta_json={"favorite_intent": "loved"},
        personal_rating=10, rewatch_worthy=True,
        is_played=True, last_played_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
        asset_status="owned",
    )
    base.update(kw)
    return Work(**base)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def seeded():
    works = {
        "regular": _work("常规片", "华语电影"),
        "midnight": _work("午夜片", "午夜剧场", state="midnight"),
        "av": _work("AV片", "AV", state="av"),
        "pending": _work("待审核片", "华语电影", review="pending"),
        "reg_series": _work("常规剧", "国产剧", media="tv", is_played=False),
        "mid_series": _work("午夜剧", "午夜剧场", state="midnight",
                            media="tv", is_played=False),
    }
    eps = []
    for key in ("reg_series", "mid_series"):
        w = works[key]
        eps.append(Episode(episode_id=uuid.uuid4(), work_id=w.work_id,
                           season_number=1, episode_number=1,
                           is_played=True, last_played_at=None))
        eps.append(Episode(episode_id=uuid.uuid4(), work_id=w.work_id,
                           season_number=1, episode_number=2,
                           is_played=False, last_played_at=None))
    with Session() as s:
        s.add_all(list(works.values()) + eps)
        s.commit()
    invalidate_all_read_caches(history=True)
    yield works
    with Session() as s:
        for e in eps:
            row = s.get(Episode, e.episode_id)
            if row:
                s.delete(row)
        for w in works.values():
            row = s.get(Work, w.work_id)
            if row:
                s.delete(row)
        s.commit()
    invalidate_all_read_caches(history=True)


def _ids(mode, parent_id):
    tok = set_emby_mode_override(mode)
    try:
        with Session() as s:
            dead = R._active_tombstone_work_ids(s)
            return set(R._parent_work_ids(s, dead, parent_id) or [])
    finally:
        reset_emby_mode_override(tok)


def test_adult_mode_mapping_av_and_fail_closed():
    assert R._adult_mode_for_midnight_mode("av_only") == "av"
    assert R._adult_mode_for_midnight_mode("living_room") == "exclude"
    assert R._adult_mode_for_midnight_mode("midnight_only") == "only"
    assert R._adult_mode_for_midnight_mode("normal") == "all"
    assert R._adult_mode_for_midnight_mode("bogus") == "exclude"
    assert R._adult_mode_for_midnight_mode("") == "exclude"
    assert R._adult_mode_for_midnight_mode(None) == "exclude"


@pytest.mark.parametrize("parent_id", [
    R.FAV_ROOT_ID, R.HISTORY_ID, R.RATING_ID, R.REWATCH_ID,
    R.TRACK_ROOT_ID, R.MINE_ROOT_ID,
])
def test_dynamic_entries_three_spaces(seeded, parent_id):
    reg = _ids("living_room", parent_id)
    mid = _ids("midnight_only", parent_id)
    av = _ids("av_only", parent_id)
    assert seeded["regular"].work_id in reg
    assert seeded["av"].work_id not in reg
    assert seeded["midnight"].work_id not in reg
    assert seeded["pending"].work_id not in reg
    assert seeded["midnight"].work_id in mid
    assert seeded["regular"].work_id not in mid
    assert seeded["av"].work_id not in mid
    assert seeded["av"].work_id in av
    assert seeded["regular"].work_id not in av
    assert seeded["midnight"].work_id not in av


def test_watch_queue_filter_three_spaces():
    infos = {
        uuid.uuid4(): {"bucket": "watching", "is_av": True,
                       "is_midnight": False, "is_pending": False, "sources": []},
        uuid.uuid4(): {"bucket": "watching", "is_av": False,
                       "is_midnight": True, "is_pending": False, "sources": []},
        uuid.uuid4(): {"bucket": "watching", "is_av": False,
                       "is_midnight": False, "is_pending": True, "sources": []},
        uuid.uuid4(): {"bucket": "watching", "is_av": False,
                       "is_midnight": False, "is_pending": False, "sources": []},
    }
    keys = list(infos)
    av = filter_watch_queue_by_mode(infos, "av")
    assert set(av) == {keys[0]}
    only = filter_watch_queue_by_mode(infos, "only")
    assert set(only) == {keys[1]}
    excl = filter_watch_queue_by_mode(infos, "exclude")
    assert keys[0] not in excl
    assert excl[keys[1]]["bucket"] == "none"
    assert excl[keys[2]]["bucket"] == "none"
    assert excl[keys[3]]["bucket"] == "watching"
    allm = filter_watch_queue_by_mode(infos, "all")
    assert keys[0] not in allm and len(allm) == 3


def test_nextup_three_spaces(seeded):
    for mode, want_series, ban_series in [
            ("living_room", "reg_series", "mid_series"),
            ("midnight_only", "mid_series", "reg_series")]:
        tok = set_emby_mode_override(mode)
        try:
            items = R.shows_next_up(Limit=20)["Items"]
        finally:
            reset_emby_mode_override(tok)
        series_ids = {str(it.get("SeriesId") or "") for it in items}
        assert seeded[want_series].work_id.hex in series_ids
        assert seeded[ban_series].work_id.hex not in series_ids
    tok = set_emby_mode_override("av_only")
    try:
        items = R.shows_next_up(Limit=20)["Items"]
    finally:
        reset_emby_mode_override(tok)
    series_ids = {str(it.get("SeriesId") or "") for it in items}
    assert seeded["reg_series"].work_id.hex not in series_ids
    assert seeded["mid_series"].work_id.hex not in series_ids


def test_parent_whitelist_av_grp_and_pending(seeded):
    for mode in ("living_room", "midnight_only", "normal"):
        assert _ids(mode, "av_grp_00") == set()
        assert _ids(mode, "av_cat_00") == set()
    assert _ids("living_room", R.PENDING_ID) == set()
    mid_pend = _ids("midnight_only", R.PENDING_ID)
    assert seeded["pending"].work_id not in mid_pend
    assert seeded["av"].work_id not in mid_pend


def test_sub_filter_excludes_av_and_av_space_empty(seeded):
    ids = [seeded[k].work_id for k in ("regular", "midnight", "av")]
    for mode, expect in [("living_room", {"regular"}),
                         ("midnight_only", {"midnight"}),
                         ("av_only", set())]:
        tok = set_emby_mode_override(mode)
        try:
            with Session() as s:
                got = set(R._filter_sub_ids_by_mode(s, ids))
        finally:
            reset_emby_mode_override(tok)
        assert got == {seeded[k].work_id for k in expect}


def test_unknown_parent_returns_empty(seeded):
    tok = set_emby_mode_override("living_room")
    try:
        with Session() as s:
            rows, total = R._query_works(s, parent_id="bogus_parent_xyz")
        assert rows == [] and total == 0
    finally:
        reset_emby_mode_override(tok)


def test_proxy_key_binds_space_and_redirect_av_slug():
    from app.services.stream_resolver import lookup_stream_meta, register_proxy_url
    from app.services.stream_redirect import redirect_target

    tok = set_emby_mode_override("av_only")
    try:
        key = register_proxy_url(
            "https://example.com/v.mkv?api_key=x", {"kind": "hls"})
        assert lookup_stream_meta(key).get("vl_mode") == "av_only"
        loc = redirect_target(
            "https://example.com/v.mkv?api_key=x", ext="mkv", mode_slug="av")
        assert loc.startswith("/av/emby/StreamProxy/")
    finally:
        reset_emby_mode_override(tok)
