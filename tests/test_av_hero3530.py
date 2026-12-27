"""AV 首页大海报混入常规片回归（v3.5.30）。

《你好世界》误入 AV 基本盘，AV 分类=未分类（待复核）却
review=confirmed，混进 Vidora AV 首页大海报。修复：首页推荐
（HasTmdbId=true）排除 AV未分类（待复核）；存量回填翻回
pending（手动改空间不动）；分类浏览不受影响。
"""
import uuid
from datetime import datetime, timezone

import pytest

from app.db.session import (Session, _backfill_v3530, engine,
                            reset_emby_mode_override, set_emby_mode_override)
from app.emby_server import router as R
from app.models.schema import AppState, AvWorkMeta, Base, Work
from app.services.perf_cache import invalidate_all_read_caches

TAG = "3530hero"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


def _work(title, av_cat, review="confirmed", meta=None):
    w = Work(work_id=uuid.uuid4(), media_type="movie",
             canonical_title=f"{TAG}-{title}", original_title=f"{TAG}-{title}",
             sort_title=f"{TAG}-{title}", primary_category="AV",
             classification_state="av", review_status=review,
             asset_status="owned", year=2019, genres=[], tmdb_id="990353001", rating=7.0, overview="简介",
             meta_json=meta or {}, first_seen_at=NOW, created_at=NOW,
             last_seen_at=NOW)
    with Session() as s:
        s.add(w)
        s.add(AvWorkMeta(work_id=w.work_id, primary_av_category=av_cat))
        s.commit()
    return w.work_id


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def seeded():
    ids = [
        _work("你好世界", "AV未分类（待复核）"),
        _work("已确认有码", "有码"),
        _work("手动确认未分类", "AV未分类（待复核）",
              meta={"manual_category_override": True}),
    ]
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
        marker = s.get(AppState, "v3530_av_pending_done")
        if marker:
            s.delete(marker)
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


def test_av_hero_excludes_unclassified(seeded):
    # v3.5.38：AV HasTmdbId 回空（触发 Vidora 兜底），
    # 未分类/已确认都不进 TMDB 大海报候选。
    assert _items(True)["Items"] == []


def test_backfill_pending(seeded):
    _backfill_v3530()
    with Session() as s:
        assert s.get(Work, seeded[0]).review_status == "pending"
        assert s.get(Work, seeded[1]).review_status == "confirmed"
        # 手动改空间不动
        assert s.get(Work, seeded[2]).review_status == "confirmed"
    invalidate_all_read_caches(history=True)
    # pending 后 AV 主列表也不再出现（只进待审核入口）
    names = [x["Name"] for x in _items(None)["Items"]]
    assert f"{TAG}-你好世界" not in names
    assert f"{TAG}-已确认有码" in names
