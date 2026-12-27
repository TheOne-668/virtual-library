"""M4 隔离环境全量备份恢复演练（含防撤权复活与 AV 隐私分区）+ v2.6.7->V3 干跑/幂等迁移测试。"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.domain.personal.arbiter import IncomingProgressEvent
from app.domain.types import Space, TimeProvenance
from app.infra import auth_store, av_store, personal_store
from app.infra.av_store import AvIngestPayload
from app.infra.v3_migrator import migrate_legacy_to_v3
from app.models.schema import (
    AdminToken,
    ApiToken,
    AvWorkMeta,
    Base,
    Episode,
    FavoriteSuppression,
    Source,
    UserEpisodeState,
    UserModeGrant,
    UserWorkProjection,
    UserWorkState,
    VlSession,
    VlUser,
    Work,
)
from app.services import full_backup, users as _users
from app.sync.shadow_diff import ShadowSnapshot, run_shadow_diff


# ---------------------------------------------------------------------------
# 1. 隔离环境全量备份 -> 校验 -> 空库原子恢复 -> 计数/锁/撤权不复活/AV 分区演练
# ---------------------------------------------------------------------------
def test_m4_isolated_backup_restore_drill_and_no_revoked_resurrection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    src_db = tmp_path / "m4_src.db"
    dst_db = tmp_path / "m4_dst.db"
    cloud_dst_db = tmp_path / "m4_cloud_dst.db"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)

    from app.core import config

    monkeypatch.setattr(config, "BACKUP_DIR", backup_dir)

    eng_src = create_engine(f"sqlite:///{src_db}", future=True)
    Base.metadata.create_all(eng_src)
    SrcSession = sessionmaker(bind=eng_src, expire_on_commit=False)

    now = datetime.now(timezone.utc)
    with SrcSession() as s:
        admin = VlUser(
            username="TheOne",
            display_name="TheOne",
            password_hash=_users.hash_password("RegPass#2026"),
            role="super_admin",
            enabled=True,
            permission_version=1,
        )
        src_film = Source(name="绿联影视", kind="emby", role="owned_media", default_sync_domain="film")
        src_av = Source(name="飞牛AV", kind="emby", role="owned_media", default_sync_domain="av")
        s.add_all([admin, src_film, src_av])
        s.flush()

        auth_store.grant_user_mode(s, admin.user_id, Space.REGULAR, space_password="RegPass#2026")
        auth_store.grant_user_mode(s, admin.user_id, Space.MIDNIGHT, login_alias="TheOne_Mid", space_password="OldMid#111")
        auth_store.grant_user_mode(s, admin.user_id, Space.AV, login_alias="TheOne_AV", space_password="AvPass#2026")

        # 签发三类旧凭据，然后改午夜锁密码并做一次全局撤权 -> 全部旧凭据失效
        old_mid_sess = auth_store.issue_scoped_session(s, admin, Space.MIDNIGHT)
        _, old_reg_api = auth_store.issue_api_token(s, admin, Space.REGULAR)
        _, old_adm_tok = auth_store.issue_admin_token(s, admin)

        auth_store.set_space_lock(s, admin.user_id, Space.MIDNIGHT, password="NewMid#999")
        auth_store.bump_user_permission_version(s, admin.user_id)

        # 写入常规作品（带手动锁与收藏抑制） + AV 作品
        w_reg = Work(media_type="movie", canonical_title="常规大片", primary_category="华语电影", classification_state="normal", review_status="confirmed")
        s.add(w_reg)
        s.flush()

        personal_store.apply_progress_event_single_track(
            s, user_id=admin.user_id, work_id=w_reg.work_id, idempotency_key="m4-lock-1",
            incoming=IncomingProgressEvent(provenance=TimeProvenance.MANUAL, is_played=True, event_at=now),
        )
        personal_store.apply_favorite_event_single_track(
            s, user_id=admin.user_id, work_id=w_reg.work_id, event_kind="explicit_user_unfavorite",
        )
        w_av, _ = av_store.ingest_av_item(
            s, AvIngestPayload(source_id=src_av.source_id, emby_item_id="av1", raw_name="SSIS-999-UC.mp4"),
        )
        admin_id = admin.user_id
        w_reg_id = w_reg.work_id
        w_av_id = w_av.work_id
        s.commit()

    # 1. 从源库导出完整备份 + 隐私分区云端备份（exclude_av=True 自动带 -noav 后缀防覆盖全量）
    monkeypatch.setattr(full_backup, "Session", SrcSession)
    full_path = Path(full_backup.export_full_backup(encrypt=False, exclude_av=False))
    cloud_path = Path(full_backup.export_full_backup(encrypt=False, exclude_av=True))
    assert full_path != cloud_path and "-noav" in cloud_path.name

    # 校验备份内容绝不含 vl_sessions / api_tokens / admin_tokens 任何凭据材料
    full_text = full_path.read_text(encoding="utf-8")
    manifest = json.loads(full_text.splitlines()[0])
    assert {"vl_sessions", "api_tokens", "admin_tokens"}.issubset(set(manifest["excluded_tables"]))
    assert old_mid_sess not in full_text and old_reg_api not in full_text and old_adm_tok not in full_text

    # 干跑演练校验通过
    drill = full_backup.verify_full_backup(full_path.name)
    assert drill["ok"] is True and drill["drill"] is True

    # 2. 原子恢复到全新空库 dst_db
    eng_dst = create_engine(f"sqlite:///{dst_db}", future=True)
    Base.metadata.create_all(eng_dst)
    DstSession = sessionmaker(bind=eng_dst, expire_on_commit=False)
    monkeypatch.setattr(full_backup, "Session", DstSession)

    restored = full_backup.restore_full_backup(full_path.name, reset_space_passwords=False)
    assert restored["ok"] is True and restored["atomic"] is True

    with DstSession() as s:
        # 计数、人工锁、收藏持续抑制、AV 元数据、撤权水位 100% 还原
        u = s.get(VlUser, admin_id)
        assert u is not None and int(u.permission_version) >= 102
        g_mid = s.get(UserModeGrant, (admin_id, "midnight"))
        assert g_mid is not None and int(g_mid.space_permission_version) >= 102

        uws = s.get(UserWorkState, (admin_id, w_reg_id))
        assert uws is not None and uws.manual_locked is True and uws.is_played is True
        assert s.get(FavoriteSuppression, (admin_id, w_reg_id)) is not None
        assert s.get(AvWorkMeta, w_av_id) is not None
        assert s.get(UserWorkProjection, (admin_id, w_reg_id)) is not None

        # 关键安全门禁：恢复后旧凭据 0 复活，旧密码 0 登录，新午夜密码正常登录
        assert s.scalars(select(VlSession)).all() == []
        assert s.scalars(select(ApiToken)).all() == []
        assert s.scalars(select(AdminToken)).all() == []
        assert auth_store.resolve_credential(s, old_mid_sess) is None
        assert auth_store.resolve_credential(s, old_reg_api) is None
        assert auth_store.resolve_credential(s, old_adm_tok) is None
        assert auth_store.authenticate_for_space(s, Space.MIDNIGHT, "TheOne_Mid", "OldMid#111") is None
        assert auth_store.authenticate_for_space(s, Space.MIDNIGHT, "TheOne_Mid", "NewMid#999") is not None

    # 3. 校验云端隐私分区备份（exclude_av=True）恢复后零 AV 作品
    eng_cloud = create_engine(f"sqlite:///{cloud_dst_db}", future=True)
    Base.metadata.create_all(eng_cloud)
    CloudSession = sessionmaker(bind=eng_cloud, expire_on_commit=False)
    monkeypatch.setattr(full_backup, "Session", CloudSession)
    res_cloud = full_backup.restore_full_backup(cloud_path.name)
    assert res_cloud["ok"] is True
    with CloudSession() as s:
        assert s.get(Work, w_reg_id) is not None
        assert s.get(Work, w_av_id) is None
        assert s.scalars(select(AvWorkMeta)).all() == []

    eng_src.dispose()
    eng_dst.dispose()
    eng_cloud.dispose()


# ---------------------------------------------------------------------------
# 2. v2.6.7 -> V3 干跑迁移（零写入）+ 实写迁移（幂等）+ Shadow Diff 零差异
# ---------------------------------------------------------------------------
def test_m4_legacy_v267_dry_run_and_idempotent_migration(tmp_path: Path):
    db_file = tmp_path / "m4_migrate.db"
    eng = create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(eng)
    TestSession = sessionmaker(bind=eng, expire_on_commit=False)

    now = datetime.now(timezone.utc)
    t1 = now - timedelta(hours=2)
    t2 = now - timedelta(hours=1)

    with TestSession() as s:
        admin = VlUser(
            username="TheOne",
            display_name="TheOne",
            password_hash=_users.hash_password("RegPass#2026"),
            role="super_admin",
            enabled=True,
            permission_version=1,
        )
        s.add(admin)
        s.flush()

        # 模拟 v2.6.7 现网状态：超管个人态全部写在 works/episodes 全局字段，user_work_state 为 0 行
        w_movie = Work(
            media_type="movie", canonical_title="手动已看电影", primary_category="华语电影",
            classification_state="normal", review_status="confirmed",
            is_played=True, is_favorite=True, personal_rating=10.0,
            last_played_at=t2, last_played_source="manual",
            meta_json={"manual_locked": True},
        )
        w_xz = Work(
            media_type="tv", canonical_title="雪中悍刀行", primary_category="国产剧",
            classification_state="normal", review_status="confirmed",
        )
        s.add_all([w_movie, w_xz])
        s.flush()

        ep1 = Episode(
            work_id=w_xz.work_id, season_number=1, episode_number=1, title="第1集",
            is_played=False, playback_position_ticks=100_000, last_played_at=t1,
            last_played_source="emby", meta_json={"progress_observed_at": t1.isoformat()},
        )
        ep4 = Episode(
            work_id=w_xz.work_id, season_number=1, episode_number=4, title="第4集",
            is_played=False, playback_position_ticks=400_000, last_played_at=t2,
            last_played_source="emby", meta_json={"progress_observed_at": t2.isoformat()},
        )
        s.add_all([ep1, ep4])
        s.commit()

        # 1. Dry-run：零写入，完整报告冲突（雪中多集断点）与待保留人工锁
        rep_dry = migrate_legacy_to_v3(s, dry_run=True)
        assert rep_dry.dry_run is True
        assert rep_dry.works_converged == 2
        assert rep_dry.episodes_converged == 2
        assert rep_dry.manual_locks_preserved == 1
        assert rep_dry.grants_bootstrapped == 3
        assert len(rep_dry.multi_episode_resume_conflicts) == 1
        assert "雪中悍刀行" in rep_dry.multi_episode_resume_conflicts[0]
        # 验证 dry_run 绝对零写入
        assert s.scalars(select(UserWorkState)).all() == []
        assert s.scalars(select(UserWorkProjection)).all() == []

        # 2. 实写迁移
        rep_apply = migrate_legacy_to_v3(s, dry_run=False)
        s.commit()
        assert rep_apply.dry_run is False
        assert rep_apply.works_converged == 2
        assert rep_apply.episodes_converged == 2
        assert rep_apply.grants_bootstrapped == 3

        # 3. 再次运行验证 100% 幂等（0 重复收敛、0 新增授权）
        rep_again = migrate_legacy_to_v3(s, dry_run=False)
        assert rep_again.works_converged == 0
        assert rep_again.episodes_converged == 0
        assert rep_again.grants_bootstrapped == 0

        # 4. 用 Shadow Diff 对账：手工锁=0 丢失、Resume 严守一剧一条（代表集为 E04）
        resume_rows = personal_store.query_resume_projections(s, user_id=admin.user_id, space=Space.REGULAR, limit=10)
        assert len(resume_rows) == 1 and resume_rows[0].resume_episode_id == str(ep4.episode_id)

        legacy_snap = ShadowSnapshot(
            label="v2.6.7",
            regular_work_ids=frozenset({str(w_movie.work_id), str(w_xz.work_id)}),
            midnight_work_ids=frozenset(),
            av_work_ids=frozenset(),
            manual_locked_ids=frozenset({str(w_movie.work_id)}),
            favorite_ids=frozenset({str(w_movie.work_id)}),
            played_ids=frozenset({str(w_movie.work_id)}),
            resume_work_ids_sequence=(str(w_xz.work_id), str(w_xz.work_id)),
        )
        locked_v3 = {
            str(r.work_id)
            for r in s.scalars(select(UserWorkState).where(UserWorkState.manual_locked.is_(True))).all()
        }
        v3_snap = ShadowSnapshot(
            label="v3",
            regular_work_ids=frozenset({str(w_movie.work_id), str(w_xz.work_id)}),
            midnight_work_ids=frozenset(),
            av_work_ids=frozenset(),
            manual_locked_ids=frozenset(locked_v3),
            favorite_ids=frozenset({str(w_movie.work_id)}),
            played_ids=frozenset({str(w_movie.work_id)}),
            resume_work_ids_sequence=tuple(r.work_id for r in resume_rows),
        )
        diff = run_shadow_diff(legacy_snap, v3_snap)
        assert diff.passed is True
        assert diff.manual_lock_lost == 0
        assert diff.cross_space_leaks == 0
        assert diff.resume_duplicate_series_v3 == 0

    eng.dispose()
