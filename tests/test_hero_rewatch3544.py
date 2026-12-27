"""首页大海报 v3.5.44：优先百看不厌、其次最新入库、排除待审核（三空间）。

哥哥定：大海报优先用百看不厌的，其次最新入库（排除待审核）。
HasTmdbId=true 即 Vidora 首页推荐候选请求；此前只按最新入库
排，且午夜 pending 会混进午夜大海报（常规/AV 已排除）。
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.db.session import (Session, engine, reset_emby_mode_override,
                            set_emby_mode_override)
from app.emby_server import router as R
from app.models.schema import Base, Work
from app.services.perf_cache import invalidate_all_read_caches

TAG = "3544hero"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)

# space -> (mode_override, primary_category, classification_state, tmdb_id)
SPACES = {
    "regular": ("living_room", "华语电影", "normal", "99035441"),
    "midnight": ("midnight_only", "午夜剧场", "midnight", "99035442"),
    "av": ("av_only", "AV", "av", ""),
}


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


def _work(space, kind, days_ago, **kw):
    _, cat, state, tmdb = SPACES[space]
    if tmdb:  # uq_works_tmdb_type：同空间种子 TMDB 须唯一
        tmdb = tmdb + {"rewatch-old": "1", "rewatch-newer": "2",
                       "latest": "3", "pending": "4"}[kind]
    at = NOW - timedelta(days=days_ago)
    return Work(
        work_id=uuid.uuid4(), media_type="movie",
        canonical_title=f"{TAG}-{space}-{kind}",
        original_title=f"{TAG}-{space}-{kind}",
        sort_title=f"{TAG}-{space}-{kind}",
        primary_category=cat, classification_state=state,
        review_status=kw.pop("review_status", "confirmed"),
        asset_status="owned", year=2024, genres=[], tmdb_id=tmdb,
        rating=8.0, overview="简介", meta_json={},
        backdrop_path="/bd.jpg", poster_path="/p.jpg",
        first_seen_at=at, created_at=at, last_seen_at=at, **kw)


@pytest.fixture()
def seeded():
    rows = []
    for space in SPACES:
        rows += [
            # 百看不厌（旧入库）应排在最新入库之前
            _work(space, "rewatch-old", 30, personal_rating=9.5),
            _work(space, "rewatch-newer", 20, rewatch_worthy=True),
            # 最新入库（非百看不厌）
            _work(space, "latest", 1),
            # 待审核（最新 + 百看不厌）必须排除
            _work(space, "pending", 0, personal_rating=10.0,
                  review_status="pending"),
        ]
    with Session() as s:
        s.add_all(rows)
        s.commit()
    invalidate_all_read_caches(history=True)
    yield [r.work_id for r in rows]
    with Session() as s:
        for wid in [r.work_id for r in rows]:
            w = s.get(Work, wid)
            if w:
                s.delete(w)
        s.commit()
    invalidate_all_read_caches(history=True)


@pytest.mark.parametrize("space", list(SPACES))
def test_hero_rewatch_first_then_latest_no_pending(seeded, space):
    mode = SPACES[space][0]
    tok = set_emby_mode_override(mode)
    try:
        with Session() as s:
            rows, _total = R._query_works(
                s, include_types="Movie,Series", has_tmdb=True,
                sort_by="DateLastContentAdded", sort_order="Descending",
                start_index=0, limit=1000)
    finally:
        reset_emby_mode_override(tok)
    mine = [w.canonical_title for w in rows
            if w.canonical_title.startswith(f"{TAG}-{space}-")]
    assert mine == [f"{TAG}-{space}-rewatch-newer",
                    f"{TAG}-{space}-rewatch-old",
                    f"{TAG}-{space}-latest"], mine
    # 三空间不串台：其他空间的种子不得出现
    others = [w.canonical_title for w in rows
              if w.canonical_title.startswith(f"{TAG}-")
              and not w.canonical_title.startswith(f"{TAG}-{space}-")]
    assert others == [], others


def test_hero_explicit_sort_not_hijacked(seeded):
    """播放器明确选名称排序时不套大海报分档（v2.4.42）。"""
    tok = set_emby_mode_override("living_room")
    try:
        with Session() as s:
            rows, _total = R._query_works(
                s, include_types="Movie,Series", has_tmdb=True,
                sort_by="SortName", sort_order="Ascending",
                start_index=0, limit=1000)
    finally:
        reset_emby_mode_override(tok)
    mine = [w.canonical_title for w in rows
            if w.canonical_title.startswith(f"{TAG}-regular-")]
    assert mine == sorted(mine), mine
    assert f"{TAG}-regular-pending" not in mine
