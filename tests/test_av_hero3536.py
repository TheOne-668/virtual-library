"""AV 首页大海报字段齐全回归（v3.5.36）。

真机：AV 虚拟服首页无大海报、实体服有。最新 50 部仅 2 部有
评分，Vidora 筛候选后整块丢弃。修复：AV 首页推荐
（HasTmdbId=true）只回评分+简介+年份齐全作品；AV DTO
OfficialRating 缺失补 JP-18+；普通列表不受影响。
"""
import uuid
from datetime import datetime, timezone

import pytest

from app.db.session import (Session, engine, reset_emby_mode_override,
                            set_emby_mode_override)
from app.emby_server import router as R
from app.models.schema import AvWorkMeta, Base, Work
from app.services.perf_cache import invalidate_all_read_caches

TAG = "3536hero"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


def _work(title, rating=None, overview=""):
    w = Work(work_id=uuid.uuid4(), media_type="movie",
             canonical_title=f"{TAG}-{title}", original_title=f"{TAG}-{title}",
             sort_title=f"{TAG}-{title}", primary_category="AV",
             classification_state="av", review_status="confirmed",
             asset_status="owned", year=2024, genres=[], tmdb_id="",
             rating=rating, overview=overview, meta_json={}, backdrop_path="/bd.jpg", poster_path="/p.jpg",
             first_seen_at=NOW, created_at=NOW, last_seen_at=NOW)
    with Session() as s:
        s.add(w)
        s.add(AvWorkMeta(work_id=w.work_id, primary_av_category="有码",
                         duration_seconds=5400))
        s.commit()
    return w.work_id


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def seeded():
    ids = [_work("字段齐全", rating=6.58, overview="简介"),
           _work("无评分", overview="简介"),
           _work("无简介", rating=6.0)]
    invalidate_all_read_caches(history=True)
    yield ids
    with Session() as s:
        for wid in ids:
            m = s.get(AvWorkMeta, wid)
            if m:
                s.delete(m)
            w = s.get(Work, wid)
            if w:
                s.delete(w)
        s.commit()
    invalidate_all_read_caches(history=True)


def _items(has_tmdb):
    tok = set_emby_mode_override("av_only")
    try:
        return R.list_items(
            Ids="", AnyProviderIdEquals="", ParentId="",
            IncludeItemTypes="Movie,Series", SearchTerm=TAG, Filters="",
            Genres="", GenreIds="", Studios="", StudioIds="", Years="",
            PersonIds="", IsFavorite=None, IsPlayed=None,
            HasTmdbId=has_tmdb, SortBy="DateLastContentAdded,SortName",
            SortOrder="Descending", StartIndex=0, Limit=50, Fields="",
            Tags="")
    finally:
        reset_emby_mode_override(tok)


def test_av_hero_only_complete(seeded):
    # v3.5.40：AV HasTmdbId 回字段齐全真 AV（排除带 TMDB
    # 误入片）；字段齐全条目 CriticRating=评分×10。
    hero = _items(True)["Items"]
    assert [x["Name"] for x in hero] == [f"{TAG}-字段齐全"]
    items = [x for x in _items(None)["Items"]
             if x["Name"] == f"{TAG}-字段齐全"]
    assert len(items) == 1
    assert items[0]["CommunityRating"] == 6.58
    assert items[0]["CriticRating"] == 65.8
    assert items[0]["OfficialRating"] == "JP-18+"
    assert items[0]["RunTimeTicks"] == 5400 * 10_000_000
    assert items[0]["BackdropImageTags"]


def test_av_list_unaffected(seeded):
    names = [x["Name"] for x in _items(None)["Items"]]
    assert len(names) == 3
