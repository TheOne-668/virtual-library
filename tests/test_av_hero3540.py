"""AV 首页大海报 v3.5.40：av_grp 首页行附电影 + Views 缓存上下文。

对照实测：Porn 服 HasTmdbId 返回 3231 部带真实 TMDB 条目；
飞牛 AV 实体同请求回 0，但媒体库行直接回电影供 Vidora
兜底。VL AV 此前 HasTmdbId 回空且 av_grp 行恒只回分类
BoxSet，候选池为空。另 perf_cache 后台刷新丢空间
ContextVar，AV Views 会被常规结果污染。
"""
import contextvars
import threading
import time
import uuid
from datetime import datetime, timezone

import pytest

from app.db.session import (Session, engine, get_emby_mode_override,
                            reset_emby_mode_override,
                            set_emby_mode_override)
from app.emby_server import router as R
from app.models.schema import AvWorkMeta, Base, Work
from app.services import perf_cache
from app.services.perf_cache import invalidate_all_read_caches

TAG = "3540hero"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def seeded():
    wid = uuid.uuid4()
    w = Work(work_id=wid, media_type="movie",
             canonical_title=f"{TAG}-JUL-275", original_title=f"{TAG}-JUL-275",
             sort_title=f"{TAG}-JUL-275", primary_category="AV",
             classification_state="av", review_status="confirmed",
             asset_status="owned", year=2020, genres=[], tmdb_id="",
             rating=6.58, overview="简介", meta_json={},
             backdrop_path="/bd.jpg", poster_path="/p.jpg",
             first_seen_at=NOW, created_at=NOW, last_seen_at=NOW)
    with Session() as s:
        s.add(w)
        s.add(AvWorkMeta(work_id=wid, primary_av_category="有码",
                         duration_seconds=9129, canonical_code="JUL-275"))
        s.commit()
    invalidate_all_read_caches(history=True)
    yield wid
    with Session() as s:
        m = s.get(AvWorkMeta, wid)
        if m:
            s.delete(m)
        w = s.get(Work, wid)
        if w:
            s.delete(w)
        s.commit()
    invalidate_all_read_caches(history=True)


def test_av_grp_home_row_has_movies_after_boxsets(seeded):
    tok = set_emby_mode_override("av_only")
    try:
        out = R.list_items(
            Ids="", AnyProviderIdEquals="", ParentId="av_grp_00",
            IncludeItemTypes="Movie,Series,BoxSet", SearchTerm="",
            Filters="", Genres="", GenreIds="", Studios="", StudioIds="",
            Years="", PersonIds="", IsFavorite=None, IsPlayed=None,
            HasTmdbId=None, SortBy="DateLastContentAdded,SortName",
            SortOrder="Descending", StartIndex=0, Limit=20, Fields="",
            Tags="")
    finally:
        reset_emby_mode_override(tok)
    types = [x["Type"] for x in out["Items"]]
    assert "BoxSet" in types
    movies = [x for x in out["Items"] if x["Type"] == "Movie"]
    assert movies, "首页行必须含电影供大海报兜底"
    assert all(x.get("BackdropImageTags") for x in movies)
    # 分类卡在电影之前（定稿结构不变）
    assert types.index("BoxSet") < types.index("Movie")


def test_av_grp_browse_unchanged(seeded):
    tok = set_emby_mode_override("av_only")
    try:
        out = R.list_items(
            Ids="", AnyProviderIdEquals="", ParentId="av_grp_00",
            IncludeItemTypes="Movie,Series,BoxSet", SearchTerm="",
            Filters="", Genres="", GenreIds="", Studios="", StudioIds="",
            Years="", PersonIds="", IsFavorite=None, IsPlayed=None,
            HasTmdbId=None, SortBy="DateLastContentAdded,SortName",
            SortOrder="Descending", StartIndex=0, Limit=50, Fields="",
            Tags="")
    finally:
        reset_emby_mode_override(tok)
    assert out["Items"]
    assert all(x["Type"] == "BoxSet" for x in out["Items"])


def test_perf_cache_bg_refresh_keeps_mode_context():
    perf_cache.invalidate_response_cache()
    key = "test-3540-ctx"
    tok = set_emby_mode_override("av_only")
    try:
        first = perf_cache.get_cached_response(
            key, lambda: get_emby_mode_override(), ttl=0.01)
        assert first == "av_only"
        time.sleep(0.02)
        # 过期触发 SWR 后台刷新，builder 在新线程执行
        perf_cache.get_cached_response(
            key, lambda: get_emby_mode_override(), ttl=0.01)
        deadline = time.time() + 5
        val = None
        while time.time() < deadline:
            with perf_cache._response_lock:
                hit = perf_cache._response_cache.get(
                    perf_cache.__dict__.get("_k", "") or "")
            # 直接读缓存（键含用户前缀，遍历找）
            with perf_cache._response_lock:
                vals = [v for k, (t, v) in perf_cache._response_cache.items()
                        if key in k]
            if vals and vals[0] == "av_only":
                val = vals[0]
                break
            time.sleep(0.05)
        assert val == "av_only"
    finally:
        reset_emby_mode_override(tok)
        perf_cache.invalidate_response_cache()
