# -*- coding: utf-8 -*-
"""v2.5.26 Trakt 个人评分最新修改为准：rated_at vs personal_rating_updated_at。"""
from datetime import datetime, timezone

from sqlalchemy import select

from app.db.session import Session, init_db
from app.models.schema import Work
from app.services.trakt_sync import import_trakt_snapshot

init_db()


def _rated(score, rated_at, tmdb="990001", title="最新为准测试片"):
    return [{"rating": score, "rated_at": rated_at,
             "movie": {"title": title, "year": 2024, "ids": {"tmdb": tmdb}}}]


def _work(tmdb="990001"):
    with Session() as s:
        w = s.scalar(select(Work).where(Work.tmdb_id == tmdb))
        assert w is not None
        return w.personal_rating, w.personal_rating_updated_at, w.is_favorite


def _set_local(rating, ts):
    with Session() as s:
        w = s.scalar(select(Work).where(Work.tmdb_id == "990001"))
        w.personal_rating = rating
        w.personal_rating_updated_at = ts
        s.commit()


def test_trakt_rating_latest_wins():
    # 1. 本地无分：Trakt 分承接，时间戳记 rated_at
    res = import_trakt_snapshot(rated_movies=_rated(6, "2026-12-01T00:00:00Z"))
    assert res["ratings_from_trakt"] == 1
    rating, ts, _ = _work()
    assert rating == 6
    assert ts.replace(tzinfo=timezone.utc) == datetime(2026, 12, 1, tzinfo=timezone.utc)

    # 2. Trakt 更新（Infuse 改分经 Trakt）：覆盖本地旧分
    res = import_trakt_snapshot(rated_movies=_rated(9, "2026-12-20T00:00:00Z"))
    assert res["ratings_from_trakt"] == 1
    rating, ts, fav = _work()
    assert rating == 9 and fav is True  # >=8 自动收藏

    # 3. 本地更新：保留本地，收集 pushback 反推 Trakt
    _set_local(5, datetime(2026, 12, 21, tzinfo=timezone.utc))
    res = import_trakt_snapshot(rated_movies=_rated(9, "2026-12-20T00:00:00Z"))
    assert res["ratings_local_newer"] == 1
    assert res["_rating_pushbacks"][0]["rating"] == 5
    rating, _, _ = _work()
    assert rating == 5

    # 4. 本地清分更新：Trakt 旧分不复活；v2.5.49 批量只增不删，
    #    不反推删除 Trakt 评分（只计数 ratings_remove_skipped）
    _set_local(None, datetime(2026, 12, 22, tzinfo=timezone.utc))
    res = import_trakt_snapshot(rated_movies=_rated(9, "2026-12-20T00:00:00Z"))
    assert res["ratings_local_newer"] == 1
    assert res["_rating_pushbacks"] == []
    assert res["ratings_remove_skipped"] == 1
    rating, _, _ = _work()
    assert rating is None

    # 5. Trakt 再改分更新于清分：重新承接
    res = import_trakt_snapshot(rated_movies=_rated(8, "2026-12-23T00:00:00Z"))
    assert res["ratings_from_trakt"] == 1
    rating, _, _ = _work()
    assert rating == 8

    # 6. 分数一致：只收敛时间戳，不算冲突
    res = import_trakt_snapshot(rated_movies=_rated(8, "2026-12-24T00:00:00Z"))
    assert res["ratings_from_trakt"] == 0 and res["ratings_local_newer"] == 0
    rating, ts, _ = _work()
    assert rating == 8
    assert ts.replace(tzinfo=timezone.utc) == datetime(2026, 12, 24, tzinfo=timezone.utc)
