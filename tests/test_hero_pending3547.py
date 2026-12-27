"""v3.5.47 AV 大海报待审核混入：pending/AV 不下发 Tmdb 身份。

根因：HasTmdbId 正路已排除 pending，但待审核主映射上首页后
Latest/首页行把 pending 喂进 Vidora 大海报候选池，客户端硬筛
ProviderIds.Tmdb，带误配 TMDB 的 pending 合集被选作大海报。
"""
import uuid
from datetime import datetime, timezone

import pytest

from app.db.session import (Session, engine, reset_emby_mode_override,
                            set_emby_mode_override)
from app.emby_server import router as R
from app.models.schema import Base, Work
from app.services.perf_cache import invalidate_all_read_caches

TAG = "3547pend"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


def _work(kind, cat, state, review, tmdb):
    return Work(
        work_id=uuid.uuid4(), media_type="movie",
        canonical_title=f"{TAG}-{kind}", original_title=f"{TAG}-{kind}",
        sort_title=f"{TAG}-{kind}", primary_category=cat,
        classification_state=state, review_status=review,
        asset_status="owned", year=2024, genres=[], tmdb_id=tmdb,
        rating=8.0, overview="简介", meta_json={},
        backdrop_path="/bd.jpg", poster_path="/p.jpg",
        first_seen_at=NOW, created_at=NOW, last_seen_at=NOW)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def seeded():
    rows = [
        _work("av-pending", "AV", "av", "pending", "99035471"),
        _work("av-confirmed", "AV", "av", "confirmed", "99035472"),
        _work("mid-pending", "午夜剧场", "midnight", "pending", "99035473"),
        _work("reg-confirmed", "华语电影", "normal", "confirmed", "99035474"),
    ]
    with Session() as s:
        s.add_all(rows); s.commit()
    invalidate_all_read_caches(history=True)
    yield rows
    with Session() as s:
        for r in rows:
            w = s.get(Work, r.work_id)
            if w:
                s.delete(w)
        s.commit()
    invalidate_all_read_caches(history=True)


def test_provider_ids_no_tmdb_for_av_or_pending(seeded):
    by = {r.canonical_title: r for r in seeded}
    assert "Tmdb" not in R._provider_ids(by[f"{TAG}-av-pending"])
    assert "Tmdb" not in R._provider_ids(by[f"{TAG}-av-confirmed"])
    assert "Tmdb" not in R._provider_ids(by[f"{TAG}-mid-pending"])
    assert R._provider_ids(by[f"{TAG}-reg-confirmed"])["Tmdb"] == "99035474"


def test_pending_library_latest_dtos_have_no_tmdb(seeded):
    """待审核库 Latest/首页行 DTO 无 Tmdb，大海报候选筛不中。"""
    tok = set_emby_mode_override("av_only")
    try:
        with Session() as s:
            rows, _ = R._query_works(s, parent_id=R.PENDING_ID, limit=1000)
            dtos = [R._work_dto(w, "sid") for w in rows
                    if w.canonical_title.startswith(TAG)]
    finally:
        reset_emby_mode_override(tok)
    assert [d["Name"] for d in dtos] == [f"{TAG}-av-pending"]
    assert "Tmdb" not in (dtos[0].get("ProviderIds") or {})


def test_hero_query_still_excludes_pending(seeded):
    tok = set_emby_mode_override("av_only")
    try:
        with Session() as s:
            rows, _ = R._query_works(
                s, parent_id=R.PENDING_ID, has_tmdb=True, limit=1000)
    finally:
        reset_emby_mode_override(tok)
    assert [w for w in rows if w.canonical_title.startswith(TAG)] == []
