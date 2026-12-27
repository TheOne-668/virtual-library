"""待审核播放 v3.5.42：AV pending 成员能列、点开全 404 修复。

根因：_parent_work_ids 的 AV 待审核分支返回 527 部成员，但
_mode_allows_work 对 av_only 一律排除 pending，详情/海报/
PlaybackInfo/流代理全 404，播放不了；AV Views 又不露待审核
入口。修复：直达访问 allow_pending 放行本空间待审核，列表/
计数/搜索仍严格排除，AV 主映射补待审核入口与午夜同口径。
"""
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from app.db.session import (Session, engine, get_server_id,
                            reset_emby_mode_override,
                            set_emby_mode_override)
from app.emby_server import router as R
from app.models.schema import Base, Work
from app.services.perf_cache import invalidate_all_read_caches

TAG = "3542pend"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def seeded():
    wid = uuid.uuid4()
    w = Work(work_id=wid, media_type="movie",
             canonical_title=f"{TAG}-PEND-001", original_title=f"{TAG}-PEND-001",
             sort_title=f"{TAG}-PEND-001", primary_category="AV",
             classification_state="av", review_status="pending",
             asset_status="owned", year=2020, genres=[], tmdb_id="",
             rating=6.5, overview="简介", meta_json={},
             backdrop_path="/bd.jpg", poster_path="/p.jpg",
             first_seen_at=NOW, created_at=NOW, last_seen_at=NOW)
    with Session() as s:
        s.add(w)
        s.commit()
    invalidate_all_read_caches(history=True)
    yield wid
    with Session() as s:
        w = s.get(Work, wid)
        if w:
            s.delete(w)
        s.commit()
    invalidate_all_read_caches(history=True)


def test_av_pending_direct_allow_list_strict(seeded):
    tok = set_emby_mode_override("av_only")
    try:
        with Session() as s:
            w = s.get(Work, seeded)
            # 列表/动态入口严格口径仍排除 pending
            assert R._mode_allows_work(w, s) is False
            # 直达详情/播放放行本空间待审核
            assert R._mode_allows_work(w, s, allow_pending=True) is True
            R._assert_mode_allows_item(s, seeded.hex)  # PlaybackInfo/流同门
            ids = R._parent_work_ids(s, set(), R.PENDING_ID) or []
            assert seeded in ids
    finally:
        reset_emby_mode_override(tok)


def test_av_pending_cross_space_still_404(seeded):
    for mode in ("living_room", "midnight_only"):
        tok = set_emby_mode_override(mode)
        try:
            with Session() as s:
                w = s.get(Work, seeded)
                assert R._mode_allows_work(w, s, allow_pending=True) is False
                with pytest.raises(HTTPException):
                    R._assert_mode_allows_item(s, seeded.hex)
                assert seeded not in (R._parent_work_ids(s, set(), R.PENDING_ID) or [])
        finally:
            reset_emby_mode_override(tok)


def test_av_pending_detail_and_views_entry(seeded, monkeypatch):
    monkeypatch.setattr(R, "get_virtual_media_source_enabled", lambda s: False)
    tok = set_emby_mode_override("av_only")
    try:
        dto = R.get_item_detail(seeded.hex)
        assert dto["Id"] == seeded.hex
        folder = R.get_item_detail(R.PENDING_ID)
        assert folder["Name"] == "待审核" and folder["ChildCount"] >= 1
        with Session() as s:
            views = R._av_views_response(s, get_server_id(s))
        pend = [x for x in views["Items"] if x["Id"] == R.PENDING_ID]
        assert pend and pend[0]["ChildCount"] >= 1
    finally:
        reset_emby_mode_override(tok)
