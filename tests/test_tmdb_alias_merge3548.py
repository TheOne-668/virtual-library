"""v3.5.48 TMDB 重复条目别名合并：《依娜和恰恰》255612/323790 同一作品。

TMDB 本身两条重复条目，外部源用 255612、基本盘用 323790，
儿童片列表出现两部同名。人工确认合并后源 ID 留别名行，
后续同步带别名 ID 必须命中主档，不再拆出重复。
同名不同作品（其余 10 组）不合并，官方 ID 口径不变。
"""
import uuid
from datetime import datetime, timezone

import pytest

from app.db.session import Session, engine
from app.models.schema import Base, ExternalId, Work
from app.services.sync_engine import _find_or_create_work

TAG = "3548alias"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def seeded():
    dst = Work(
        work_id=uuid.uuid4(), media_type="tv",
        canonical_title=f"{TAG}-show", original_title=f"{TAG}-show",
        sort_title=f"{TAG}-show", primary_category="儿童片",
        classification_state="normal", review_status="confirmed",
        asset_status="owned", year=2024, genres=[], tmdb_id="99035481",
        meta_json={"tmdb_alias_ids": ["99035482"]},
        first_seen_at=NOW, created_at=NOW, last_seen_at=NOW)
    with Session() as s:
        s.add(dst); s.flush()
        s.add(ExternalId(work_id=dst.work_id, provider="tmdb",
                         provider_scope="tv", external_id="99035482",
                         source_key="", is_primary=False))
        s.commit()
    yield dst
    with Session() as s:
        for ex in s.query(ExternalId).filter_by(work_id=dst.work_id).all():
            s.delete(ex)
        w = s.get(Work, dst.work_id)
        if w:
            s.delete(w)
        s.commit()


def test_alias_tmdb_hits_main_work(seeded):
    with Session() as s:
        w, created = _find_or_create_work(
            s, media_type="tv", title=f"{TAG}-show", year=2024,
            tmdb_id="99035482", asset_status="intent")
        assert created is False
        assert w.work_id == seeded.work_id
        assert str(w.tmdb_id) == "99035481"  # 主 ID 不被别名覆盖
        s.rollback()


def test_unknown_tmdb_still_creates(seeded):
    with Session() as s:
        w, created = _find_or_create_work(
            s, media_type="tv", title=f"{TAG}-other", year=2024,
            tmdb_id="99035483", asset_status="intent")
        assert created is True
        assert w.work_id != seeded.work_id
        s.rollback()
