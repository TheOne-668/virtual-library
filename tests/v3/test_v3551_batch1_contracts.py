"""Batch 1 (v3.5.51) 核心契约回归测试（C4/C7/C8/C10/C11/C12/C16/C20/C23）。"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.adapters.av_metadata import provider as av_provider
from app.adapters.avdb.client import AvdbApiError, AvdbClient
from app.infra.av_store import AvIngestPayload, count_av_categories, ingest_av_item, query_av_by_category, reclassify_av_library
from app.models.schema import (
    AvWorkIdentifier,
    AvWorkMeta,
    Base,
    Episode,
    Favorite,
    FileFingerprint,
    IntakeRecord,
    ResourceEpisodeLink,
    ResourceVersion,
    Source,
    Tombstone,
    WatchState,
    Work,
)
from app.services import progress_sync, stream_resolver
from app.services.tombstone_service import (
    build_tombstone_fingerprint,
    count_active_tombstones_by_space,
    is_av_tombstoned,
    list_tombstones_enriched,
    purge_tombstones,
    restore_tombstones_batch,
)
from app.services.watch_queue import apply_work_favorite, favorite_intent_of


@pytest.fixture
def mem_session():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def test_p0_1_apply_played_work_does_not_clear_is_played(mem_session: Session):
    """P0-1 / C11：_apply_played_work 写 is_played=True 后不得被 _touch_parent_work 清回 False。"""
    w = Work(
        media_type="movie",
        canonical_title="Played Movie",
        tmdb_id="10001",
        is_played=False,
    )
    mem_session.add(w)
    mem_session.flush()

    changed = progress_sync._apply_played_work(
        mem_session,
        w,
        {
            "Played": True,
            "LastPlayedDate": "2026-12-26T10:00:00Z",
            "PlaybackPositionTicks": 0,
        },
    )
    assert changed is True
    assert w.is_played is True
    assert w.last_played_at is not None

    # 人工锁定保护：手动锁定作品不得被外部已看覆盖
    w_locked = Work(
        media_type="movie",
        canonical_title="Manual Locked",
        tmdb_id="10002",
        is_played=False,
        last_played_source="manual",
    )
    mem_session.add(w_locked)
    mem_session.flush()
    changed_locked = progress_sync._apply_played_work(
        mem_session,
        w_locked,
        {"Played": True, "LastPlayedDate": "2026-12-26T10:00:00Z", "PlaybackPositionTicks": 0},
    )
    assert changed_locked is False
    assert w_locked.is_played is False


def test_c7_favorite_tiering_av_loved_vs_external_film_want(mem_session: Session):
    """C7（方式 1）：AV 源同步收藏 = loved；外部 7 台影视服同步收藏 = want；VL 主动收藏 = loved。"""
    src_film = Source(kind="emby_provider", role="provider_stream", default_sync_domain="film", name="MDL（直连）")
    src_av = Source(kind="emby_provider", role="provider_stream", default_sync_domain="av", name="Porn服（直连）")
    w_film = Work(media_type="movie", canonical_title="Film A", tmdb_id="20001", classification_state="normal")
    w_av = Work(media_type="movie", canonical_title="SSIS-100", primary_category="AV", classification_state="av")
    mem_session.add_all([src_film, src_av, w_film, w_av])
    mem_session.flush()

    assert progress_sync._apply_favorite(mem_session, src_film, w_film) is True
    assert w_film.is_favorite is True
    assert favorite_intent_of(w_film) == "want"

    assert progress_sync._apply_favorite(mem_session, src_av, w_av) is True
    assert w_av.is_favorite is True
    assert favorite_intent_of(w_av) == "loved"


def test_c10_disabled_lines_fallback_for_progress_sync():
    """C10：播片子线路全停用时播片选线返回空，但进度同步 allow_disabled_lines=True 仍回退 base_url。"""
    src = Source(
        source_id=uuid.uuid4(),
        kind="emby_provider",
        name="守候（直连）",
        base_url="https://s3.example.com",
        enabled=False,
        config_json={
            "access_token": "tok123",
            "user_id": "u1",
            "progress_sync": True,
            "lines": [{"url": "https://line1.example.com", "enabled": False}],
        },
    )
    base_play, _, _, _ = stream_resolver._source_credentials(src, allow_disabled_lines=False)
    base_sync, tok_sync, uid_sync, _ = stream_resolver._source_credentials(src, allow_disabled_lines=True)
    assert base_play == ""
    assert base_sync == "https://s3.example.com"
    assert tok_sync == "tok123"
    assert uid_sync == "u1"


def test_c12_external_porn_av_intent_guards_and_code_search(mem_session: Session):
    """C12：外部 Porn 服库外收藏/已看经 4 道守卫自动建 AV intent；空壳/无番号/墓碑拦截；按番号搜服推送。"""
    src_porn = Source(
        kind="emby_provider",
        role="provider_stream",
        default_sync_domain="av",
        name="Porn服（直连）",
        base_url="https://porn.example.com",
    )
    mem_session.add(src_porn)
    mem_session.flush()

    # 1. 0 字节空壳被拒绝
    w_shell, flag_shell = progress_sync._ensure_remote_av_work(
        mem_session,
        src_porn,
        {"Id": "s1", "Type": "Movie", "Name": "某女优合集目录", "MediaSources": [{"Size": 0}]},
        set(),
        "emby_favorite",
    )
    assert w_shell is None
    assert flag_shell == "filtered_no_id"

    # 2. 有效番号创建纯 AV intent（零 TMDB、is_playable=False）
    w_ok, created = progress_sync._ensure_remote_av_work(
        mem_session,
        src_porn,
        {
            "Id": "m1",
            "Type": "Video",
            "Name": "SONE-248 糸井瑠花 中文字幕",
            "Path": "/av/SONE-248-C.mp4",
            "RunTimeTicks": 7200 * 10_000_000,
            "MediaSources": [{"Size": 4_000_000_000}],
            "PremiereDate": "2025-05-10T00:00:00Z",
            "People": [{"Name": "糸井瑠花", "Type": "Actor"}],
        },
        set(),
        "emby_favorite",
    )
    assert created is True
    assert w_ok is not None
    assert w_ok.classification_state == "av"
    assert w_ok.asset_status == "intent"
    assert w_ok.tmdb_id == ""
    assert w_ok.imdb_id == ""
    avm = mem_session.get(AvWorkMeta, w_ok.work_id)
    assert avm is not None
    assert avm.canonical_code == "SONE-248"
    assert avm.is_playable is False

    # 3. 按规范番号搜目标服（AV 双向进度推送）
    class _FakeCli:
        user_id = "u1"
        def get_json(self, path, params=None):
            return {
                "Items": [
                    {"Id": "remote-999", "Name": "SONE-248 糸井瑠花", "Path": "/data/SONE-248.mkv"}
                ]
            }

    found = progress_sync._search_remote_work(_FakeCli(), w_ok, session=mem_session)
    assert found is not None
    assert found["Id"] == "remote-999"


def test_c16_av_empty_shell_cleanup_and_category_excludes_tombstone_and_pending(mem_session: Session):
    """C16：早年自动锁的 0 字节伪空壳必须剥离误刮 TMDB 并入空壳墓碑；AV 分类计数与查询排除活跃墓碑与 pending。"""
    src = Source(kind="emby", role="owned_media", default_sync_domain="av", name="🔞Porn")
    mem_session.add(src)
    mem_session.flush()

    # 模拟现网 37 条逃逸伪空壳（category_locked=True 但 category_source='auto'，0 字节且挂了误刮 tmdb_id）
    w_shell = Work(
        media_type="movie",
        canonical_title="托里和洛奇塔",
        tmdb_id="849869",
        imdb_id="tt18317064",
        primary_category="AV",
        classification_state="av",
        category_locked=True,
        category_source="auto",
        review_status="confirmed",
    )
    w_real = Work(
        media_type="movie",
        canonical_title="SSIS-888 正片",
        primary_category="AV",
        classification_state="av",
        review_status="confirmed",
    )
    w_pending = Work(
        media_type="movie",
        canonical_title="待审核AV",
        primary_category="AV",
        classification_state="av",
        review_status="pending",
    )
    mem_session.add_all([w_shell, w_real, w_pending])
    mem_session.flush()
    mem_session.add_all([
        AvWorkMeta(work_id=w_shell.work_id, canonical_code="", primary_av_category="有码", version_categories=["有码"], is_playable=True),
        AvWorkMeta(work_id=w_real.work_id, canonical_code="SSIS-888", primary_av_category="有码", version_categories=["有码"], is_playable=True),
        AvWorkMeta(work_id=w_pending.work_id, canonical_code="SSIS-889", primary_av_category="有码", version_categories=["有码"], is_playable=True),
        ResourceVersion(source_id=src.source_id, emby_item_id="sh1", media_source_id="sh1_unknown", work_id=w_shell.work_id, file_name="托里和洛奇塔", size_bytes=0, provenance="av_emby"),
        ResourceVersion(source_id=src.source_id, emby_item_id="r1", media_source_id="r1_ms", work_id=w_real.work_id, file_name="SSIS-888.mp4", size_bytes=2_000_000_000, provenance="av_emby"),
        ResourceVersion(source_id=src.source_id, emby_item_id="p1", media_source_id="p1_ms", work_id=w_pending.work_id, file_name="SSIS-889.mp4", size_bytes=1_500_000_000, provenance="av_emby"),
    ])
    mem_session.flush()

    st = reclassify_av_library(mem_session, clean_empty_shells=True)
    assert st["shells_hidden"] == 1
    assert st["tmdb_cleared"] >= 1
    assert w_shell.tmdb_id == ""
    assert w_shell.imdb_id == ""

    # 显式保持 w_pending 为 pending，验证 AV 分类查询与计数严格排除墓碑空壳与 pending
    w_pending.review_status = "pending"
    mem_session.flush()
    mem_session.info.clear()
    cnts = count_av_categories(mem_session, ["日系 AV", "有码"])
    assert cnts["有码"] == 1
    assert cnts["日系 AV"] == 1
    queried = query_av_by_category(mem_session, "有码")
    assert [w.work_id for w, _ in queried] == [w_real.work_id]


def test_c4_tombstone_enriched_facets_and_cascade_purge_fingerprint(mem_session: Session):
    """C4：墓碑回收站先空间后过滤、双维分类计数、24 张子表安全级联彻底清除与防复活指纹保留/解除。"""
    src = Source(kind="emby", role="owned_media", default_sync_domain="av", name="🔞Porn")
    mem_session.add(src)
    mem_session.flush()

    w1, m1 = ingest_av_item(
        mem_session,
        AvIngestPayload(source_id=src.source_id, emby_item_id="av1", raw_name="ABP-777.mp4", title="ABP-777 测试", size_bytes=1024),
    )
    w2 = Work(media_type="movie", canonical_title="Regular Movie", tmdb_id="55555", primary_category="电影", classification_state="normal")
    mem_session.add(w2)
    mem_session.flush()
    mem_session.add(Favorite(work_id=w1.work_id, note="test"))
    mem_session.add(WatchState(work_id=w1.work_id, status="watched", progress_seconds=10))
    mem_session.add(Episode(work_id=w2.work_id, season_number=1, episode_number=1, title="E1"))
    mem_session.flush()

    tb1 = Tombstone(
        scope="work",
        work_id=w1.work_id,
        reason="自动隐藏 Emby 空目录/合集壳（0 字节无视频文件，未删源盘）",
        media_type="av",
        title_snapshot=w1.canonical_title,
        identity_fingerprint=build_tombstone_fingerprint(w1, m1),
    )
    tb2 = Tombstone(
        scope="work",
        work_id=w2.work_id,
        reason="手动删除",
        media_type="movie",
        title_snapshot=w2.canonical_title,
        tmdb_snapshot="55555",
        identity_fingerprint=build_tombstone_fingerprint(w2),
    )
    mem_session.add_all([tb1, tb2])
    mem_session.flush()

    # 按空间筛选与双维计数
    av_res = list_tombstones_enriched(mem_session, adult_mode="av")
    assert av_res["total"] == 1
    assert av_res["items"][0]["canonical_code"] == "ABP-777"
    assert av_res["facets"]["by_reason"]["empty_shell"] == 1
    assert count_active_tombstones_by_space(mem_session, "av") == 1
    assert count_active_tombstones_by_space(mem_session, "exclude") == 1

    # 默认彻底清除（保留防复活指纹，不占主列表，阻止 AV 重入）
    purge_res = purge_tombstones(mem_session, tombstone_ids=[str(tb1.tombstone_id)], allow_reimport=False)
    assert purge_res["deleted_works"] == 1
    assert purge_res["fingerprints_kept"] == 1
    assert mem_session.get(Work, w1.work_id) is None
    assert mem_session.get(AvWorkMeta, w1.work_id) is None
    assert count_active_tombstones_by_space(mem_session, "av") == 0

    av_after = list_tombstones_enriched(mem_session, adult_mode="av")
    assert av_after["total"] == 0
    assert av_after["purged_fingerprints"] == 1
    assert is_av_tombstoned(mem_session, canonical_code="ABP-777", title="ABP-777 测试") is True

    # 解除防复活（删除指纹）后允许重新入库
    lift_res = purge_tombstones(mem_session, tombstone_ids=[str(tb1.tombstone_id)], allow_reimport=True)
    assert lift_res["fingerprints_removed"] == 1
    assert is_av_tombstoned(mem_session, canonical_code="ABP-777", title="ABP-777 测试") is False

    # 批量恢复常规墓碑
    rest_res = restore_tombstones_batch(mem_session, [str(tb2.tombstone_id)])
    assert rest_res["restored"] == 1
    assert count_active_tombstones_by_space(mem_session, "exclude") == 0


def test_c20_c23_avdb_breaker_and_provider_persons_fallback(mem_session: Session):
    """C20/C23：AVDB 503 立即触发熔断；自动回退已启用 AV 供源服标准 /emby/Persons -> PersonIds 并带代理封面。"""
    src_porn = Source(
        kind="emby_provider",
        role="provider_stream",
        default_sync_domain="av",
        name="Porn服（直连）",
        base_url="https://porn.example.com",
        enabled=True,
        config_json={"access_token": "tok-abc", "user_id": "u42"},
    )
    mem_session.add(src_porn)
    mem_session.flush()

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
        def json(self):
            return self._payload

    calls = []
    def _fake_routed(method, url, **kwargs):
        calls.append((url, kwargs.get("params")))
        if url.endswith("/emby/Persons"):
            return _FakeResp(200, {"Items": [{"Id": "11968", "Name": "糸井瑠花"}]}), "direct"
        return _FakeResp(
            200,
            {
                "Items": [
                    {
                        "Id": "item-77",
                        "Name": "SONE-901 糸井瑠花",
                        "ProductionYear": 2025,
                        "PremiereDate": "2025-10-01T00:00:00Z",
                        "Studios": [{"Name": "S1"}],
                    }
                ]
            },
        ), "direct"

    with patch("app.services.stream_resolver._route.routed_request", side_effect=_fake_routed), \
         patch("app.adapters.av_metadata.provider._get_avdb_client", return_value=None):
        res = av_provider.get_av_person_all_works(mem_session, "糸井瑠花")

    assert res["counts"]["outside"] == 1
    out_item = res["items"][0]
    assert out_item["number"] == "SONE-901"
    assert out_item["provider_source_id"] == str(src_porn.source_id)
    assert out_item["provider_item_id"] == "item-77"
    assert "/api/v1/persons/provider-image" in out_item["poster_url"]
    assert any(u.endswith("/emby/Persons") for u, _ in calls)

    # C23：AvdbClient 503 时 reachable=False
    cli = AvdbClient(base_url="http://127.0.0.1:8020", username="u", password="p")
    with patch.object(AvdbClient, "_request", side_effect=AvdbApiError("503", status_code=503)):
        st = cli.get_javdb_account_status()
    assert st["reachable"] is False
    assert st["javdb_logged_in"] is False
