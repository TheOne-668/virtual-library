"""M2 个人状态全员单轨、手动锁、雪中悍刀行回归、收藏抑制、Outbox 回读、读空熔断与切线审计测试。"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker

from app.domain.personal.arbiter import (
    IncomingProgressEvent,
    ProgressSnapshot,
    arbitrate_progress,
    should_push_played_false,
)
from app.domain.personal.favorite import resolve_favorite_transition
from app.domain.routing.audit import build_routing_audit
from app.domain.types import FavoriteState, Space, TimeProvenance
from app.sync.circuit_breaker import ScanHealthProbe, evaluate_scan_circuit
from app.sync.outbox import RemoteUserData, claim_pending_outbox, enqueue_outbox, process_outbox_item

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"


# ---------------------------------------------------------------------------
# 1. Alembic 0001 -> 0005 -> downgrade 0004 -> upgrade head 幂等性
# ---------------------------------------------------------------------------
def test_m2_alembic_0005_upgrade_downgrade_idempotent(tmp_path: Path):
    db_file = tmp_path / "m2_alembic.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_file}"

    for args in (
        ["-m", "alembic", "upgrade", "head"],
        ["-m", "alembic", "downgrade", "0004"],
        ["-m", "alembic", "upgrade", "head"],
    ):
        res = subprocess.run(
            [sys.executable, *args],
            cwd=str(BACKEND_DIR),
            env=env,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"alembic {args} failed:\n{res.stdout}\n{res.stderr}"

    eng = create_engine(f"sqlite:///{db_file}")
    insp = inspect(eng)
    tables = set(insp.get_table_names())
    assert {
        "favorite_suppressions",
        "playback_events",
        "user_work_projection",
        "sync_outbox",
        "playback_routing_logs",
    }.issubset(tables)

    for tbl in ("user_work_state", "user_episode_state"):
        cols = {c["name"] for c in insp.get_columns(tbl)}
        assert {"manual_locked", "manual_locked_at", "last_played_source", "watched_at", "observed_at", "synced_at"}.issubset(cols)
    eng.dispose()


# ---------------------------------------------------------------------------
# 2. 人工锁、已看不回退、防回声与彻底消灭盲写 Played: False
# ---------------------------------------------------------------------------
def test_m2_arbiter_manual_lock_echo_and_zero_played_false():
    t1 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)

    # 手动标已看 -> 自动加人工锁
    r1 = arbitrate_progress(
        ProgressSnapshot(),
        IncomingProgressEvent(provenance=TimeProvenance.MANUAL, is_played=True, event_at=t1),
    )
    assert r1.outcome == "applied"
    assert r1.next_state.is_played is True
    assert r1.next_state.manual_locked is True
    assert r1.next_state.last_played_source == "manual"

    # 自动同步试图把已看打回未看或推残留断点 -> 零容忍拦截
    for ev in (
        IncomingProgressEvent(provenance=TimeProvenance.EMBY, is_played=False, ticks=12345, event_at=t2),
        IncomingProgressEvent(provenance=TimeProvenance.TRAKT, is_played=False, event_at=t2),
        IncomingProgressEvent(provenance=TimeProvenance.VIDORA, ticks=99999, event_at=t2),
    ):
        r_blk = arbitrate_progress(r1.next_state, ev)
        assert r_blk.outcome == "rejected_manual_lock"
        assert r_blk.changed is False
        assert r_blk.next_state.is_played is True

    # 防回声：命中自身外推的 origin_event_id 直接 echo_verified
    r_echo = arbitrate_progress(
        ProgressSnapshot(is_played=False, ticks=5000, watched_at=t1),
        IncomingProgressEvent(provenance=TimeProvenance.EMBY, ticks=5000, event_at=t2, origin_event_id="ev-self-01"),
        known_echo_origin_ids=frozenset({"ev-self-01"}),
    )
    assert r_echo.outcome == "echo_verified"
    assert r_echo.changed is False

    # 迁移/导入无时间补录绝不污染 observed_at
    r_mig = arbitrate_progress(
        ProgressSnapshot(),
        IncomingProgressEvent(provenance=TimeProvenance.IMPORT, ticks=8888, event_at=None, observed_now=t2),
    )
    assert r_mig.next_state.ticks == 8888
    assert r_mig.next_state.observed_at is None
    assert r_mig.next_state.watched_at is None

    # 铁律：目标已看且无人工标未看命令，绝不下发 Played=False
    assert should_push_played_false(target_is_played=True, explicit_manual_unplayed=False) is False
    assert should_push_played_false(target_is_played=True, explicit_manual_unplayed=True) is True
    assert should_push_played_false(target_is_played=False, explicit_manual_unplayed=False) is True

    # 源码硬门禁：progress_sync.py 已彻底删除硬编码 "Played": False
    ps_src = (BACKEND_DIR / "app" / "services" / "progress_sync.py").read_text(encoding="utf-8")
    assert '"Played": False' not in ps_src


def test_m2_legacy_progress_sync_manual_lock_and_honest_observed():
    from app.services.progress_sync import apply_progress_candidate

    class FakeEp:
        def __init__(self):
            self.is_played = False
            self.playback_position_ticks = 0
            self.last_played_at = None
            self.last_played_source = ""
            self.meta_json = {}

    # 1. 无时间同步补录绝不写 progress_observed_at
    ep1 = FakeEp()
    assert apply_progress_candidate(ep1, 123456, None) == "updated"
    assert ep1.last_played_source == "sync"
    assert "progress_observed_at" not in ep1.meta_json

    # 2. 手动锁定的单集绝不被自动进度覆盖
    ep2 = FakeEp()
    ep2.last_played_source = "manual"
    ep2.meta_json = {"manual_locked": True}
    assert apply_progress_candidate(ep2, 999999, datetime.now(timezone.utc)) == "manual_locked"
    assert ep2.playback_position_ticks == 0


# ---------------------------------------------------------------------------
# 3. 115 / CD2 读空与骤降 >=30% 熔断器 + 播放切线禁止静默
# ---------------------------------------------------------------------------
def test_m2_circuit_breaker_and_routing_audit():
    healthy_probe = ScanHealthProbe(connected=True, library_count=3, pagination_complete=True)
    # 读空 -> 熔断
    d_empty = evaluate_scan_circuit(probe=healthy_probe, prev_complete_count=1000, current_count=0)
    assert d_empty.aborted is True
    assert d_empty.status == "aborted_circuit_open"
    assert d_empty.allow_missing_streak_advance is False

    # 骤降 35% (>=30%) -> 熔断
    d_drop = evaluate_scan_circuit(probe=healthy_probe, prev_complete_count=1000, current_count=650)
    assert d_drop.aborted is True
    assert d_drop.status == "aborted_circuit_open"
    assert d_drop.allow_missing_streak_advance is False

    # 正常波动 5% (<30%) -> 放行
    d_ok = evaluate_scan_circuit(probe=healthy_probe, prev_complete_count=1000, current_count=950)
    assert d_ok.aborted is False
    assert d_ok.allow_missing_streak_advance is True

    # 探针失败 -> 熔断
    bad_probe = ScanHealthProbe(connected=False, library_count=0, error="timeout")
    d_bad = evaluate_scan_circuit(probe=bad_probe, prev_complete_count=1000, current_count=1000)
    assert d_bad.aborted is True
    assert d_bad.status == "aborted_health_probe"

    # 切线审计：静默切线（无理由）必须抛错
    with pytest.raises(ValueError):
        build_routing_audit(
            user_id="u1",
            space=Space.REGULAR,
            work_id="w1",
            requested_line="绿联基本盘",
            actual_line="外服供源B",
            fallback_reason="",
        )
    ok_fb = build_routing_audit(
        user_id="u1",
        space=Space.REGULAR,
        work_id="w1",
        requested_line="绿联基本盘",
        actual_line="外服供源B",
        fallback_reason="line_a_http_502",
    )
    assert ok_fb.is_fallback is True
    assert ok_fb.actual_line == "外服供源B"


# ---------------------------------------------------------------------------
# 4. 端到端数据库回归：《雪中悍刀行》一剧一条 + 118部老电影 + 收藏抑制 + Outbox 回读
# ---------------------------------------------------------------------------
def test_m2_e2e_xuezhong_resume_suppression_outbox_and_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "m2_e2e.db"
    from app.core import config
    from app.db import session as db_sess
    from app.infra import auth_store, personal_store
    from app.models.schema import Base, Episode, PlaybackRoutingLog, Source, VlUser, Work
    from app.services import users as _users

    eng = create_engine(f"sqlite:///{db_file}", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    TestSession = sessionmaker(bind=eng, expire_on_commit=False)

    monkeypatch.setattr(db_sess, "engine", eng)
    monkeypatch.setattr(db_sess, "Session", TestSession)
    monkeypatch.setattr(config, "API_TOKEN", "")
    import app.main as main_mod
    import app.emby_server.router as emby_router_mod

    monkeypatch.setattr(main_mod, "Session", TestSession)
    monkeypatch.setattr(emby_router_mod, "Session", TestSession)
    main_mod.UserContextMiddleware._admin_cache.update(at=0.0, user=None, epoch=-1)
    _users.bump_admin_cache_epoch()

    now = datetime.now(timezone.utc)
    t1 = now - timedelta(hours=3)
    t2 = now - timedelta(hours=2)
    t3 = now - timedelta(hours=1)

    with TestSession() as s:
        admin = VlUser(
            username="TheOne",
            display_name="TheOne",
            password_hash=_users.hash_password("RegPass#2026"),
            role="super_admin",
            enabled=True,
            permission_version=1,
        )
        src = Source(name="BaseEmby", kind="emby", base_url="http://127.0.0.1:9", role="owned_media", default_sync_domain="film")
        s.add_all([admin, src])
        s.flush()
        auth_store.grant_user_mode(s, admin.user_id, Space.REGULAR, space_password="RegPass#2026")

        # 构造《雪中悍刀行》：E01 / E02 / E04 同时存在未看完断点
        xz = Work(
            media_type="tv",
            canonical_title="雪中悍刀行",
            primary_category="国产剧",
            classification_state="normal",
            review_status="confirmed",
        )
        s.add(xz)
        s.flush()

        ep1 = Episode(
            work_id=xz.work_id, season_number=1, episode_number=1, title="第1集",
            is_played=False, playback_position_ticks=100_000_000,
            last_played_at=t1, last_played_source="emby",
            meta_json={"progress_observed_at": t1.isoformat()},
        )
        ep2 = Episode(
            work_id=xz.work_id, season_number=1, episode_number=2, title="第2集",
            is_played=False, playback_position_ticks=200_000_000,
            last_played_at=t2, last_played_source="emby",
            meta_json={"progress_observed_at": t2.isoformat()},
        )
        ep4 = Episode(
            work_id=xz.work_id, season_number=1, episode_number=4, title="第4集",
            is_played=False, playback_position_ticks=350_000_000,
            last_played_at=t3, last_played_source="emby",
            meta_json={"progress_observed_at": t3.isoformat()},
        )
        s.add_all([ep1, ep2, ep4])
        s.flush()

        # 构造 118 部存量 sync 补时间老电影（曾把《雪中》挤出前 50！）
        legacy_movies = []
        for idx in range(118):
            m = Work(
                media_type="movie",
                canonical_title=f"存量老电影_{idx:03d}",
                primary_category="欧美电影",
                classification_state="normal",
                review_status="confirmed",
                is_played=False,
                playback_position_ticks=50_000_000,
                last_played_at=now,  # 即使是今天同步补的时间，只要 source='sync' 必须沉底！
                last_played_source="sync",
                meta_json={},
            )
            legacy_movies.append(m)
        s.add_all(legacy_movies)
        s.flush()

        # --- A. 写时投影验证（单轨 personal_store）---
        personal_store.apply_progress_event_single_track(
            s, user_id=admin.user_id, work_id=xz.work_id, episode_id=ep1.episode_id,
            idempotency_key="xz-ep1",
            incoming=IncomingProgressEvent(provenance=TimeProvenance.EMBY, ticks=100_000_000, event_at=t1, observed_now=t1),
        )
        personal_store.apply_progress_event_single_track(
            s, user_id=admin.user_id, work_id=xz.work_id, episode_id=ep2.episode_id,
            idempotency_key="xz-ep2",
            incoming=IncomingProgressEvent(provenance=TimeProvenance.EMBY, ticks=200_000_000, event_at=t2, observed_now=t2),
        )
        personal_store.apply_progress_event_single_track(
            s, user_id=admin.user_id, work_id=xz.work_id, episode_id=ep4.episode_id,
            idempotency_key="xz-ep4",
            incoming=IncomingProgressEvent(provenance=TimeProvenance.EMBY, ticks=350_000_000, event_at=t3, observed_now=t3),
        )
        # 幂等重复投递不报错且不重复改写
        dup_res = personal_store.apply_progress_event_single_track(
            s, user_id=admin.user_id, work_id=xz.work_id, episode_id=ep4.episode_id,
            idempotency_key="xz-ep4",
            incoming=IncomingProgressEvent(provenance=TimeProvenance.EMBY, ticks=999, event_at=now),
        )
        assert dup_res.outcome == "duplicate"

        # 写入部分存量迁移电影投影（无真实观看时间）
        for m in legacy_movies[:25]:
            personal_store.apply_progress_event_single_track(
                s, user_id=admin.user_id, work_id=m.work_id,
                idempotency_key=f"mig-{m.work_id.hex}",
                incoming=IncomingProgressEvent(provenance=TimeProvenance.IMPORT, ticks=50_000_000, event_at=None, observed_now=now),
            )

        proj_rows = personal_store.query_resume_projections(s, user_id=admin.user_id, space=Space.REGULAR, limit=20)
        xz_projs = [r for r in proj_rows if r.work_id == str(xz.work_id)]
        assert len(xz_projs) == 1, "写时投影必须严格一剧一条"
        assert xz_projs[0].resume_episode_id == str(ep4.episode_id), "应选中最新观测的 E04 作为唯一代表集"
        assert proj_rows[0].work_id == str(xz.work_id), "《雪中》必须排在第一位，不被存量迁移老电影挤出"

        # --- B. 收藏双层与持续抑制 + 合片迁移 ---
        assert personal_store.apply_favorite_event_single_track(s, user_id=admin.user_id, work_id=xz.work_id, event_kind="explicit_user_loved").state == FavoriteState.LOVED
        # 播放器点想看绝不降级已有真收藏
        assert personal_store.apply_favorite_event_single_track(s, user_id=admin.user_id, work_id=xz.work_id, event_kind="explicit_user_want").state == FavoriteState.LOVED
        # 手动取消收藏 -> 建立持续抑制
        dec_unfav = personal_store.apply_favorite_event_single_track(s, user_id=admin.user_id, work_id=xz.work_id, event_kind="explicit_user_unfavorite")
        assert dec_unfav.state == FavoriteState.NONE and dec_unfav.suppressed is True
        # 自动同步与评分>=8 全部被抑制阻断
        assert personal_store.apply_favorite_event_single_track(s, user_id=admin.user_id, work_id=xz.work_id, event_kind="sync_loved").state == FavoriteState.NONE
        assert personal_store.apply_favorite_event_single_track(s, user_id=admin.user_id, work_id=xz.work_id, event_kind="rating_auto_favorite", rating=9).state == FavoriteState.NONE
        # 身份合并迁移抑制记录到目标作品
        target_work = legacy_movies[0]
        assert personal_store.migrate_suppression_on_work_merge(s, from_work_id=xz.work_id, to_work_id=target_work.work_id) == 1
        assert personal_store.apply_favorite_event_single_track(s, user_id=admin.user_id, work_id=target_work.work_id, event_kind="sync_want").state == FavoriteState.NONE
        # 用户显式重新收藏释放抑制
        assert personal_store.apply_favorite_event_single_track(s, user_id=admin.user_id, work_id=target_work.work_id, event_kind="explicit_user_want").state == FavoriteState.WANT
        # 看完自动清除 want
        assert personal_store.apply_favorite_event_single_track(s, user_id=admin.user_id, work_id=target_work.work_id, event_kind="finished_watching").state == FavoriteState.NONE

        # --- C. PG Outbox 强制 GET 回读验真 + 只读源降级 + 防覆盖已看 ---
        # C1: 目标服已看且残留断点 -> Outbox 绝不盲写 Played=False
        send_called = {"n": 0}
        ob_prot = enqueue_outbox(
            s, target_source_id=src.source_id, user_id=admin.user_id, work_id=xz.work_id, episode_id=ep4.episode_id,
            action_type="push_progress", payload={"Played": False, "PlaybackPositionTicks": 350_000_000, "LastPlayedDate": t3.isoformat()},
            origin_event_id="ev-prot",
        )
        st_prot = process_outbox_item(
            s, ob_prot,
            read_remote=lambda _it: RemoteUserData(ticks=50_000, played=True, last_played_date=t3.isoformat()),
            send_remote=lambda _it, _p: (send_called.__setitem__("n", send_called["n"] + 1) or True),
        )
        assert st_prot == "verified"
        assert send_called["n"] == 0, "目标已看时禁止发起 Played=False 写入"

        # C2: 假成功只读源（POST 200 但回读无变化）-> 3 次后自动降级标 read_only_source
        ob_ro = enqueue_outbox(
            s, target_source_id=src.source_id, user_id=admin.user_id, work_id=xz.work_id, episode_id=ep2.episode_id,
            action_type="push_progress", payload={"Played": False, "PlaybackPositionTicks": 200_000_000, "LastPlayedDate": t2.isoformat()},
            origin_event_id="ev-ro",
        )
        for step in range(3):
            cur_st = process_outbox_item(
                s, ob_ro,
                read_remote=lambda _it: RemoteUserData(ticks=0, played=False, last_played_date=None),
                send_remote=lambda _it, _p: True,
                now=now + timedelta(minutes=step * 10),
            )
        assert cur_st == "read_only_source"

        # C3: 真实写入成功且 GET 回读三项吻合 -> verified
        remote_box = {"data": RemoteUserData(ticks=0, played=False, last_played_date=None)}
        ob_ok = enqueue_outbox(
            s, target_source_id=src.source_id, user_id=admin.user_id, work_id=xz.work_id, episode_id=ep1.episode_id,
            action_type="push_progress", payload={"Played": False, "PlaybackPositionTicks": 100_000_000, "LastPlayedDate": t1.isoformat()},
            origin_event_id="ev-ok",
        )
        def _real_send(_it, p):
            remote_box["data"] = RemoteUserData(ticks=p["PlaybackPositionTicks"], played=p["Played"], last_played_date=p["LastPlayedDate"])
            return True
        claimed = claim_pending_outbox(s, limit=10, now=now + timedelta(hours=1))
        assert any(c.outbox_id == ob_ok.outbox_id for c in claimed)
        assert process_outbox_item(s, ob_ok, read_remote=lambda _it: remote_box["data"], send_remote=_real_send) == "verified"

        # --- D. 播放切线审计落库 ---
        personal_store.record_routing_log(
            s, user_id=admin.user_id, space=Space.REGULAR, work_id=xz.work_id, episode_id=ep4.episode_id,
            requested_line="绿联基本盘", actual_line="外服备线B", fallback_reason="upstream_502",
        )
        logs = s.scalars(select(PlaybackRoutingLog).where(PlaybackRoutingLog.work_id == xz.work_id)).all()
        assert len(logs) == 1 and logs[0].is_fallback is True and logs[0].actual_line == "外服备线B"

        xz_id_hex = xz.work_id.hex
        ep4_id_hex = ep4.episode_id.hex
        s.commit()

    # --- E. 真实 Emby 网关 /regular/Users/{uid}/Items/Resume 端到端验证 ---
    client = TestClient(main_mod.app, raise_server_exceptions=False)
    tok = client.post("/regular/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": "RegPass#2026"}).json()["AccessToken"]
    r_res = client.get("/regular/Users/0000000000000000000000000001/Items/Resume?Limit=20", headers={"X-Emby-Token": tok})
    assert r_res.status_code == 200
    items = r_res.json()["Items"]
    xz_items = [it for it in items if it.get("SeriesName") == "雪中悍刀行"]
    assert len(xz_items) == 1, f"Emby Resume 中《雪中悍刀行》必须只有 1 条，实际: {len(xz_items)}"
    assert xz_items[0]["IndexNumber"] == 4, "Emby Resume 应返回最新观看的第 4 集"
    assert items[0]["SeriesName"] == "雪中悍刀行", "《雪中悍刀行》必须排在第 1 位，不被 118 部存量电影挤出"

    # --- F. 通过网关手动标记 E04 已看 -> 写 manual_locked 且不再被自动同步覆盖 ---
    r_play = client.post(
        f"/regular/Users/0000000000000000000000000001/PlayedItems/ep_{ep4_id_hex}",
        headers={"X-Emby-Token": tok},
    )
    assert r_play.status_code == 200
    with TestSession() as s:
        ep4_db = s.get(Episode, uuid.UUID(ep4_id_hex))
        assert ep4_db is not None
        assert ep4_db.is_played is True
        assert ep4_db.last_played_source == "manual"
        assert (ep4_db.meta_json or {}).get("manual_locked") is True

    eng.dispose()
