"""Batch 2 (v3.5.52) 三空间安全隔离、AV 零外泄、SWR 上下文与短事务回归测试（C1/C2/C5/C6/C21/C22）。"""
from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.adapters.av_metadata.provider import fetch_avdb_cover_proxy_bytes
from app.core.security import enforce_web_space_access, enforce_work_space_access
from app.emby_server import router as emby_router
from app.models.schema import Base, UserModeGrant, VlUser, Work
from app.services import mp_sync, smart_playlists, tmdb_enricher, trakt_sync, watch_queue
from app.services.users import reset_current_user, set_current_user


@pytest.fixture
def mem_session():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def test_p0_6_midnight_pending_excluded_from_mode_filters_and_buckets():
    """P0-6 / C1：午夜待审核 pending 作品严禁进入 midnight_only / normal 正式视图与空间桶。"""
    w_mid_pending = Work(
        media_type="movie",
        canonical_title="午夜待审片",
        primary_category="午夜剧场",
        classification_state="midnight",
        review_status="pending",
    )
    w_mid_ok = Work(
        media_type="movie",
        canonical_title="午夜已审片",
        primary_category="午夜剧场",
        classification_state="midnight",
        review_status="confirmed",
    )
    assert emby_router._adult_mode_allows_work("only", w_mid_pending) is False
    assert emby_router._adult_mode_allows_work("all", w_mid_pending) is False
    assert emby_router._adult_mode_allows_work("only", w_mid_ok) is True
    assert emby_router._space_buckets("midnight", "午夜剧场", "pending") == []
    assert "midnight_only" in emby_router._space_buckets("midnight", "午夜剧场", "confirmed")


def test_p0_8_avdb_cover_proxy_blocks_ssrf_and_arbitrary_paths(mem_session: Session):
    """P0-8 / C1：avdb-image 代理严拒任意非白名单相对路径与内网/回环 SSRF URL。"""
    with patch("app.adapters.av_metadata.provider._get_avdb_client") as mock_cli:
        assert fetch_avdb_cover_proxy_bytes(mem_session, "/api/v1/users/me") is None
        assert fetch_avdb_cover_proxy_bytes(mem_session, "/api/v1/img-proxy/../../etc/passwd") is None
        assert fetch_avdb_cover_proxy_bytes(mem_session, "http://127.0.0.1:8080/secret") is None
        assert fetch_avdb_cover_proxy_bytes(mem_session, "http://192.168.31.1/admin") is None
        assert fetch_avdb_cover_proxy_bytes(mem_session, "http://169.254.169.254/latest/meta-data") is None
        assert fetch_avdb_cover_proxy_bytes(mem_session, "file:///etc/passwd") is None
        mock_cli.assert_not_called()


def test_c1_c5_enforce_work_space_access_blocks_cross_space_user(mem_session: Session):
    """C1/C5：仅获 regular 授权的普通用户访问午夜或 AV 单作品必须返回 403。"""
    u = VlUser(username="reg_only", display_name="Regular User", role="user", enabled=True)
    mem_session.add(u)
    mem_session.flush()
    mem_session.add(UserModeGrant(user_id=u.user_id, mode="regular", can_read=True))
    mem_session.flush()

    w_reg = Work(media_type="movie", canonical_title="Regular", primary_category="电影", classification_state="normal")
    w_mid = Work(media_type="movie", canonical_title="Midnight", primary_category="午夜剧场", classification_state="midnight")
    w_av = Work(media_type="movie", canonical_title="SSIS-001", primary_category="AV", classification_state="av")

    tok = set_current_user({"user_id": str(u.user_id), "username": "reg_only", "role": "user"})
    try:
        enforce_work_space_access(w_reg, session=mem_session)
        with pytest.raises(HTTPException) as e_mid:
            enforce_work_space_access(w_mid, session=mem_session)
        assert e_mid.value.status_code == 403
        with pytest.raises(HTTPException) as e_av:
            enforce_work_space_access(w_av, session=mem_session)
        assert e_av.value.status_code == 403
        with pytest.raises(HTTPException) as e_all:
            enforce_web_space_access("all", session=mem_session)
        assert e_all.value.status_code == 403
    finally:
        reset_current_user(tok)


def test_c2_av_zero_leak_tmdb_mp_smart_playlists(mem_session: Session):
    """C2/P0-9：AV 作品严禁进入 TMDB 刮削、MoviePilot 推送与智能片单求值。"""
    w_av = Work(
        media_type="movie",
        canonical_title="SSIS-777",
        primary_category="AV",
        classification_state="av",
        tmdb_id="999999",
        rating=9.5,
        year=2025,
    )
    w_reg = Work(
        media_type="movie",
        canonical_title="Regular Hit",
        primary_category="电影",
        classification_state="normal",
        tmdb_id="12345",
        rating=9.0,
        year=2025,
    )
    mem_session.add_all([w_av, w_reg])
    mem_session.flush()

    assert tmdb_enricher.enrich_work_with_tmdb(mem_session, w_av, "fake-key") is False

    with pytest.raises(ValueError, match="AV"):
        mp_sync.push_work_to_mp_subscribe(mem_session, w_av)

    matched = smart_playlists.eval_smart_playlist_works(
        mem_session, [w_av, w_reg], {"top_group": "", "rating_min": 8.0}
    )
    assert [w.work_id for w in matched] == [w_reg.work_id]


def test_c6_watch_queue_cold_cache_work_ids_av(mem_session: Session):
    """C6：冷缓存状态下按 work_ids 查询 AV 作品追看队列，不得被 adult_mode='all' 误滤空。"""
    w_av = Work(
        media_type="movie",
        canonical_title="SONE-555",
        primary_category="AV",
        classification_state="av",
        is_favorite=True,
        playback_position_ticks=120 * 10_000_000,
    )
    mem_session.add(w_av)
    mem_session.flush()

    watch_queue.invalidate_watch_queue_cache(hard=True)
    with patch("app.services.perf_cache.get_alive_works_snapshot", return_value=([w_av], {w_av.work_id: w_av}, set())):
        res = watch_queue.compute_watch_queue(mem_session, [w_av.work_id], adult_mode="av")
    assert w_av.work_id in res
    assert res[w_av.work_id]["is_av"] is True
    assert res[w_av.work_id]["bucket"] == "watching"
