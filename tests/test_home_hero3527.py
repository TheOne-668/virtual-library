"""v3.5.27 首页大海报回归：Vidora 首页推荐带 HasTmdbId=true，
AV 无 TMDB 不能被过滤成空；常规/午夜保持 TMDB 口径。"""
import uuid
from datetime import datetime, timezone

import pytest

from app.db.session import Session, engine, set_emby_mode_override, reset_emby_mode_override
from app.emby_server import router as R
from app.models.schema import Base, Work
from app.services.perf_cache import invalidate_all_read_caches

TAG = "3527hero"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


def _work(title, cat, state, tmdb=""):
    return Work(
        work_id=uuid.uuid4(), media_type="movie",
        canonical_title=f"{TAG}-{title}", original_title=f"{TAG}-{title}",
        sort_title=f"{TAG}-{title}", primary_category=cat,
        classification_state=state, review_status="confirmed",
        asset_status="owned", year=2024, genres=[], tmdb_id=tmdb, rating=7.0, overview="简介",
        meta_json={}, first_seen_at=NOW, created_at=NOW, last_seen_at=NOW)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def seeded():
    works = [
        _work("常规有TMDB", "华语电影", "normal", tmdb="990352701"),
        _work("常规无TMDB", "华语电影", "normal"),
        _work("午夜有TMDB", "午夜剧场", "midnight", tmdb="990352702"),
        _work("AV无TMDB", "AV", "av"),
    ]
    with Session() as s:
        s.add_all(works); s.commit()
    invalidate_all_read_caches(history=True)
    yield works
    with Session() as s:
        for w in works:
            row = s.get(Work, w.work_id)
            if row:
                s.delete(row)
        s.commit()
    invalidate_all_read_caches(history=True)


def _hero(mode):
    tok = set_emby_mode_override(mode)
    try:
        return R.list_items(
            Ids="", AnyProviderIdEquals="", ParentId="",
            IncludeItemTypes="Movie,Series", SearchTerm=TAG, Filters="",
            Genres="", GenreIds="", Studios="", StudioIds="", Years="",
            PersonIds="", IsFavorite=None, IsPlayed=None, HasTmdbId=True,
            SortBy="DateLastContentAdded,SortName", SortOrder="Descending",
            StartIndex=0, Limit=50, Fields="", Tags="")
    finally:
        reset_emby_mode_override(tok)


def test_home_hero_has_tmdb_three_spaces(seeded):
    regular = [x["Name"] for x in _hero("living_room")["Items"]]
    assert regular == [f"{TAG}-常规有TMDB"]
    midnight = [x["Name"] for x in _hero("midnight_only")["Items"]]
    assert midnight == [f"{TAG}-午夜有TMDB"]
    # v3.5.40：AV HasTmdbId 回字段齐全真 AV（评分+简介+
    # 年份，排除带 TMDB 误入片）；Porn 服靠真实 TMDB 条目、
    # 飞牛实体靠电影库行兜底，VL 两条候选路都补齐。
    av = _hero("av_only")
    assert [x["Name"] for x in av["Items"]] == [f"{TAG}-AV无TMDB"]
