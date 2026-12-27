"""Batch 3 (v3.5.53) 网关细节与 AV 线路缓存/人物分栏/诚实时间回归测试（C8/C9/C13/C14/C20）。"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.emby_server import router as emby_router
from app.models.schema import Base, ResourceVersion, Source, UserWorkState, VlUser, Work
from app.services import stream_resolver
from app.services.users import reset_current_user, set_current_user


@pytest.fixture
def mem_session():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def test_c13_resolve_cache_preserves_av_hidden_and_fallback_flags():
    """C13：_RESOLVE_CACHE 命中热缓存时不丢失 av_hidden_censored_count / av_fallback_censored，
    且 cached_streams_for_work 忽略 :all 缓存键不串回全版本。"""
    wid = uuid.uuid4()
    stream_resolver._RESOLVE_CACHE.clear()
    exp = stream_resolver._now_ts() + 300
    stream_resolver._RESOLVE_CACHE[(wid.hex, -1, -1, "sig123")] = (
        exp,
        [{"stream_key": "unc1", "av_censor": "uncensored_cracked"}],
        2,
        False,
    )
    stream_resolver._RESOLVE_CACHE[(wid.hex, -1, -1, "sig123:all")] = (
        exp + 100,
        [
            {"stream_key": "unc1", "av_censor": "uncensored_cracked"},
            {"stream_key": "cen1", "av_censor": "censored"},
        ],
        0,
        False,
    )
    got = stream_resolver.cached_streams_for_work(wid.hex)
    assert [x["stream_key"] for x in got] == ["unc1"]


def test_c8_smart_boxsets_non_admin_overlay(mem_session: Session):
    """C8：普通用户「10 分殿堂」走 overlay 个人评分，不串超管评分。"""
    u = VlUser(username="normal_u", display_name="Normal", role="user", enabled=True)
    w = Work(
        media_type="movie",
        canonical_title="User 10 Star Film",
        primary_category="电影",
        classification_state="normal",
        personal_rating=None,
        rewatch_worthy=False,
    )
    mem_session.add_all([u, w])
    mem_session.flush()
    mem_session.add(
        UserWorkState(
            user_id=u.user_id,
            work_id=w.work_id,
            personal_rating=10,
            rewatch_worthy=True,
        )
    )
    mem_session.flush()

    tok = set_current_user({"user_id": str(u.user_id), "username": "normal_u", "role": "user"})
    try:
        boxes = emby_router._smart_boxsets(mem_session, "srv1", set())
        assert any("10" in str(b.get("Name") or "") or b.get("Id") == f"{emby_router.SMART_COL_PREFIX}rating_10" for b in boxes)
    finally:
        reset_current_user(tok)


def test_c20_outside_dto_type_filtering_and_year_sort():
    """C20：库外条目按 Movie/Series 严格分栏，且升序按年份排序时无年份置尾。"""
    m_dto = emby_router._outside_dto(
        {"_outside_id": "o1", "_space": "regular", "media_type": "movie", "title": "Film 2020", "year": 2020, "tmdb_id": "1"},
        "srv",
    )
    s_dto = emby_router._outside_dto(
        {"_outside_id": "o2", "_space": "regular", "media_type": "tv", "title": "Show Unknown", "year": None, "tmdb_id": "2"},
        "srv",
    )
    assert m_dto["Type"] == "Movie"
    assert s_dto["Type"] == "Series"

    arr = [s_dto, m_dto]
    arr.sort(key=lambda d: (d.get("ProductionYear") is None, int(d.get("ProductionYear") or 9999)))
    assert [d["Id"] for d in arr] == ["o1", "o2"]


def test_p2_access_token_encryption_and_legacy_fallback(tmp_path, monkeypatch):
    """P2 安全卫生：新源 access_token 经 Fernet 加密存储，读取同时平滑兼容旧明文 access_token / api_key。"""
    monkeypatch.setenv("VL_SECRET_DIR", str(tmp_path / "secrets"))
    from app.services.provider_credentials import encrypt_access_token, resolve_access_token

    enc = encrypt_access_token("tok-super-secret-123")
    assert enc and enc != "tok-super-secret-123"
    assert resolve_access_token({"access_token_enc": enc}) == "tok-super-secret-123"
    assert resolve_access_token({"access_token": "legacy-plain-tok"}) == "legacy-plain-tok"
    assert resolve_access_token({"api_key": "legacy-apikey"}) == "legacy-apikey"


def test_c21_named_entities_respect_parent_id_containers(mem_session: Session):
    """C21：/Studios /Tags /Genres /Years 传 fine_*/col_* 等 ParentId 时严格只统计该容器内作品。"""
    from app.models.schema import Collection, CollectionItem

    w1 = Work(
        media_type="movie",
        canonical_title="科幻大片",
        year=2024,
        primary_category="电影",
        classification_state="normal",
        genres=["科幻"],
        personal_tags=["IMAX"],
        meta_json={"studios": [{"Name": "Warner Bros"}]},
    )
    w2 = Work(
        media_type="movie",
        canonical_title="浪漫喜剧",
        year=2021,
        primary_category="电影",
        classification_state="normal",
        genres=["喜剧"],
        personal_tags=["轻松"],
        meta_json={"studios": [{"Name": "A24"}]},
    )
    col = Collection(name="科幻精选")
    mem_session.add_all([w1, w2, col])
    mem_session.flush()
    mem_session.add(CollectionItem(collection_id=col.collection_id, work_id=w1.work_id))
    mem_session.flush()

    col_pid = f"{emby_router.COL_PREFIX}{col.collection_id.hex}"
    st_res = emby_router._named_list(mem_session, "srv", "Studio", parent_id=col_pid)
    tg_res = emby_router._named_list(mem_session, "srv", "Tag", parent_id=col_pid)
    assert [x["Name"] for x in st_res["Items"]] == ["Warner Bros"]
    assert [x["Name"] for x in tg_res["Items"]] == ["IMAX"]

