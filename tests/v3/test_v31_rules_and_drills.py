"""V3.1.0 全量规则与专项演练隔离测试套件（严格隔离库运行，零触碰生产）。

覆盖：
1. Alembic 0007 幂等升级/降级（含 sources 能力列、client_kind、复核审计列、av_tags）；
2. 10 源校准器（MoviePilot -> integration、外部 Porn 源一期强关+清缓存+重启/恢复防复活）；
3. AV v1.1（VR 标签+筛选投影不抢主分类、FC2 版本细分、L0 安全域 > L1 域内人工锁）；
4. 飞牛 AV 基本盘可更换 4 场景硬验证（A->B 同片复用 work_id、缺片保账、同名不同码不误合、个人状态零重置）；
5. 手动选线白名单与 30 天无密钥缓存（禁跨空间/禁 Porn/禁 115/禁 MP、去凭据白名单）；
6. 双维度鉴权限流、明确 TTL、Token 日志脱敏、user_mode_grants 恢复安全重置与管理员主密码恢复引导；
7. 专用临时测试账号真实跨空间 Token 负向矩阵 + 敏感空间 private, no-store + /full 410 退场；
8. 115 仅记账导入 API、可预览可撤销复核台 API（含 L0 拦截）与 exclude_av 隐私备份接口。
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker

from app.adapters.av_pipeline.ledger_importer import import_av_ledger_manifest
from app.domain.av.classifier import (
    AvVersionInput,
    classify_av_work,
    resolve_space_and_category,
)
from app.domain.av.identity import parse_av_identity
from app.domain.routing.whitelist import (
    SourceCandidate,
    build_keyless_cache_key,
    sanitize_keyless_cache_payload,
    select_playback_route,
)
from app.domain.types import CensorEdition, SourceRole, Space, SyncDomain, ZhSubType
from app.infra.auth_store import (
    SpaceLoginRateLimiter,
    authenticate_for_space,
    ensure_super_grants,
    grant_user_mode,
    issue_scoped_session,
    redact_sensitive_text,
    reset_grants_after_backup_restore,
    revoke_user_mode,
    set_space_lock,
    resolve_credential,
)
from app.infra.av_store import AvIngestPayload, get_av_kpi_summary, ingest_av_item, swap_av_base_source
from app.infra.source_calibrator import calibrate_sources, enforce_phase1_porn_disabled
from app.models.schema import (
    AvWorkMeta,
    Base,
    ProviderLineStatus,
    ResourceVersion,
    Source,
    SubscriptionIntent,
    UserModeGrant,
    VlUser,
    Work,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"


# ---------------------------------------------------------------------------
# 1. Alembic 0007 幂等性校验
# ---------------------------------------------------------------------------
def test_v31_alembic_0007_upgrade_downgrade_idempotent(tmp_path: Path):
    db_file = tmp_path / "v31_alembic.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_file}"

    for args in (
        ["-m", "alembic", "upgrade", "head"],
        ["-m", "alembic", "downgrade", "0006"],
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
    assert {"scan_enabled", "playback_enabled", "is_default_base"}.issubset(
        {c["name"] for c in insp.get_columns("sources")}
    )
    assert "client_kind" in {c["name"] for c in insp.get_columns("playback_events")}
    assert {"decision_status", "previous_space", "previous_category", "reviewed_by"}.issubset(
        {c["name"] for c in insp.get_columns("classification_decisions")}
    )
    assert "av_tags" in {c["name"] for c in insp.get_columns("av_work_meta")}
    eng.dispose()


# ---------------------------------------------------------------------------
# 2. 10 源角色校准（MoviePilot -> integration、外部 Porn 强关+清缓存+防复活）
# ---------------------------------------------------------------------------
def test_v31_source_calibrator_mp_integration_and_porn_disabled_resilience(tmp_path: Path):
    eng = create_engine(f"sqlite:///{tmp_path / 'cal.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    TSess = sessionmaker(bind=eng, expire_on_commit=False)

    with TSess() as s:
        # 复刻线上真实 10 条 sources 拓扑
        s_main = Source(kind="emby", name="TheOne（New）", role="owned_media", default_sync_domain="film", enabled=True)
        providers = [
            Source(
                kind="emby_provider", name=n,
                base_url=("https://g.pornemby.org" if n == "影视服（直连）" else ""),
                role="owned_media", default_sync_domain="film", enabled=True,
            )
            for n in ("守候（直连）", "HDSky", "影视服（直连）", "TheOne（影视）", "MDL（直连）", "UHD")
        ]
        s_porn1 = Source(kind="emby_provider", name="Porn服（直连）", base_url="https://p.pornemby.org", role="owned_media", default_sync_domain="film", enabled=True)
        s_porn2 = Source(kind="emby_provider", name="🔞Porn", base_url="http://192.168.1.24:19880", role="owned_media", default_sync_domain="film", enabled=True)
        s_mp = Source(kind="mp", name="MoviePilot订阅中心", role="owned_media", default_sync_domain="film", enabled=True)
        s.add_all([s_main, *providers, s_porn1, s_porn2, s_mp])
        s.flush()

        # 给 🔞Porn 塞一条历史线路缓存与资源版本 + 给 MP 塞一条历史订阅意图，验证清缓存且保订阅
        w = Work(canonical_title="测试订阅片", media_type="tv", primary_category="国产剧")
        s.add(w)
        s.flush()
        s.add(
            ProviderLineStatus(
                source_id=s_porn2.source_id,
                line_key="porn_l1",
                label="porn_direct",
                last_status=200,
                last_category="ok",
                last_latency_ms=80,
            )
        )
        s.add(
            ResourceVersion(
                source_id=s_porn2.source_id,
                emby_item_id="porn_old_1",
                media_source_id="ms_old_1",
                work_id=w.work_id,
                file_name="porn_old.mp4",
                availability="current",
            )
        )
        s.add(SubscriptionIntent(work_id=w.work_id, tmdb_id="1001", media_type="tv", status="active", detail={"name": "测试订阅片"}))
        s.commit()

        # 1) dry_run 预览不写库
        preview = calibrate_sources(s, dry_run=True)
        assert preview["total_sources"] == 10
        assert preview["disabled_porn_count"] == 2
        assert preview["changed_count"] == 10
        s.refresh(s_porn1)
        assert s_porn1.enabled is True

        # 2) 实写校准
        applied = calibrate_sources(s, dry_run=False)
        s.commit()
        assert applied["total_sources"] == 10
        assert applied["disabled_porn_count"] == 2
        assert applied["purged_stream_caches"] == 2

        # 验证 MP 独立为 integration 且历史订阅零丢失
        s.refresh(s_mp)
        assert s_mp.role == SourceRole.INTEGRATION.value
        assert s_mp.scan_enabled is False and s_mp.playback_enabled is False and s_mp.is_default_base is False
        assert s.scalar(select(SubscriptionIntent).where(SubscriptionIntent.tmdb_id == "1001")) is not None

        # 验证 Porn 双源彻底禁用且历史线路状态与有效资源已清
        for sp in (s_porn1, s_porn2):
            s.refresh(sp)
            assert sp.role == SourceRole.PROVIDER_STREAM.value
            assert sp.default_sync_domain == SyncDomain.AV.value
            assert sp.enabled is False and sp.scan_enabled is False and sp.playback_enabled is False
        assert s.scalars(select(ProviderLineStatus)).all() == []
        rv_porn = s.scalar(select(ResourceVersion).where(ResourceVersion.source_id == s_porn2.source_id))
        assert rv_porn is not None and rv_porn.availability == "unavailable"

        # 3) 模拟重启/异常篡改重新开启 Porn -> 守护函数强制再压回关闭
        s_porn1.enabled = True
        s_porn1.playback_enabled = True
        s.flush()
        enforced = enforce_phase1_porn_disabled(s)
        assert enforced == 1
        assert s_porn1.enabled is False and s_porn1.playback_enabled is False
    eng.dispose()


# ---------------------------------------------------------------------------
# 3. AV v1.1：VR 降级标签/筛选入口、FC2 版本细分、L0 安全域 > L1 域内人工锁
# ---------------------------------------------------------------------------
def test_v31_av_v11_vr_tag_fc2_refinement_and_l0_l1_boundary():
    # VR 绝不抢占日本有码主分类，而是挂 av_tags=["VR"] + 投影到 version_categories["VR专区"]
    id_vr = parse_av_identity("SIVR-321-C.mp4")
    assert id_vr.is_vr is True and id_vr.canonical_code == "SIVR-321"
    cls_vr = classify_av_work(id_vr, [AvVersionInput("r1", CensorEdition.CENSORED, ZhSubType.HARDSUB_ZH, True)])
    assert cls_vr.primary_category == "有码"
    assert "VR" in cls_vr.av_tags
    assert "VR专区" in cls_vr.version_categories

    # 探花/素人/主播与低置信兜底
    id_th = parse_av_identity("91探花 酒店实录.mp4")
    assert id_th.is_tanhua_streamer is True
    cls_th = classify_av_work(id_th, [])
    assert cls_th.primary_category == "探花约拍"

    id_low = parse_av_identity("random_clip_001.mp4", duration_seconds=900)
    cls_low = classify_av_work(id_low, [])
    assert cls_low.primary_category == "AV未分类（待复核）" and cls_low.needs_review is True

    # L0 安全域 > L1 域内人工锁（P1-2）
    blocked = resolve_space_and_category(
        source_sync_domain=SyncDomain.AV,
        current_space=Space.AV,
        auto_space=Space.AV,
        auto_category="有码",
        manual_locked=True,
        locked_space=Space.REGULAR,
        locked_category="欧美电影",
    )
    assert blocked.effective_space == Space.AV
    assert blocked.conflict_pending is True
    assert blocked.conflict_reason == "manual_lock_cross_av_domain_denied"

    # 同空间内 L1 人工锁最高
    allowed = resolve_space_and_category(
        source_sync_domain=SyncDomain.AV,
        current_space=Space.AV,
        auto_space=Space.AV,
        auto_category="有码",
        manual_locked=True,
        locked_space=Space.AV,
        locked_category="无码破解",
    )
    assert allowed.effective_space == Space.AV
    assert allowed.effective_category == "无码破解"
    assert allowed.conflict_pending is False


# ---------------------------------------------------------------------------
# 4. 飞牛 AV 基本盘可更换 4 场景硬验证（P1-10）
# ---------------------------------------------------------------------------
def test_v31_av_base_swap_four_scenarios_p1_10(tmp_path: Path):
    eng = create_engine(f"sqlite:///{tmp_path / 'swap.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    TSess = sessionmaker(bind=eng, expire_on_commit=False)

    with TSess() as s:
        src_a = Source(
            kind="emby", name="飞牛AV-A", role=SourceRole.OWNED_MEDIA.value,
            default_sync_domain=SyncDomain.AV.value, enabled=True, scan_enabled=True,
            playback_enabled=True, is_default_base=True,
        )
        src_b = Source(
            kind="emby", name="飞牛AV-B", role=SourceRole.OWNED_MEDIA.value,
            default_sync_domain=SyncDomain.AV.value, enabled=False, scan_enabled=False,
            playback_enabled=False, is_default_base=False,
        )
        s.add_all([src_a, src_b])
        s.flush()

        # 在基本盘 A 入库 3 部片（含两部同名但不同番号的作品）
        w_shared, _ = ingest_av_item(
            s, AvIngestPayload(source_id=src_a.source_id, emby_item_id="A_101", raw_name="SSIS-888-C.mp4", title="热片")
        )
        w_shared.is_favorite = True
        w_shared.is_played = True
        w_shared.personal_rating = 9.0
        w_shared.category_locked = True

        w_only_a, _ = ingest_av_item(
            s, AvIngestPayload(source_id=src_a.source_id, emby_item_id="A_102", raw_name="IPX-999-UC.mp4", title="仅A存在")
        )
        w_same_title_1, _ = ingest_av_item(
            s, AvIngestPayload(source_id=src_a.source_id, emby_item_id="A_103", raw_name="SSIS-777-C.mp4", title="同名测试片")
        )
        s.commit()

        # 切换基本盘 A -> B
        swap_res = swap_av_base_source(s, new_source_id=src_b.source_id, old_source_id=src_a.source_id)
        s.commit()
        assert swap_res["retired_sources"] == 1
        assert swap_res["works_preserved"] == 3
        assert swap_res["works_temporarily_unavailable"] == 3

        # B 扫入 SSIS-888（全新 Emby ItemId）+ 不同番号同名片 ABP-777
        w_shared_b, meta_shared_b = ingest_av_item(
            s, AvIngestPayload(source_id=src_b.source_id, emby_item_id="B_9001", raw_name="SSIS-888-C.mp4", title="热片")
        )
        w_same_title_2, _ = ingest_av_item(
            s, AvIngestPayload(source_id=src_b.source_id, emby_item_id="B_9002", raw_name="ABP-777-C.mp4", title="同名测试片")
        )
        s.commit()

        # 场景 1：同片复用原 work_id，不重复建账，个人收藏/评分/已看/人工锁零丢失
        assert w_shared_b.work_id == w_shared.work_id
        assert meta_shared_b.is_playable is True
        assert w_shared_b.is_favorite is True and w_shared_b.is_played is True
        assert w_shared_b.personal_rating == 9.0 and w_shared_b.category_locked is True

        # 场景 2：B 缺失的 IPX-999 仍保留在账本中，仅标不可播，不删除
        w_a_after = s.get(Work, w_only_a.work_id)
        m_a_after = s.get(AvWorkMeta, w_only_a.work_id)
        assert w_a_after is not None and m_a_after is not None
        assert m_a_after.is_playable is False and w_a_after.asset_status == "intent"

        # 场景 3：同名不同番号（SSIS-777 vs ABP-777）严禁误合并
        assert w_same_title_2.work_id != w_same_title_1.work_id

        # 场景 4：总账 4 部（无删除、无重建）、可播 2 部（SSIS-888 + ABP-777）、暂不可播 2 部
        kpi = get_av_kpi_summary(s)
        assert kpi == {"ledger_total": 4, "playable_total": 2, "ledger_only_total": 2}
    eng.dispose()


# ---------------------------------------------------------------------------
# 5. 播放选线白名单与 30 天无密钥缓存契约（P1-5 / P1-9）
# ---------------------------------------------------------------------------
def test_v31_playback_route_whitelist_and_keyless_cache_p1_9():
    cands = [
        SourceCandidate("s_reg_base", "常规基本盘", SourceRole.OWNED_MEDIA, Space.REGULAR, True, True, True, 20),
        SourceCandidate("s_reg_bad", "故障常规线", SourceRole.PROVIDER_STREAM, Space.REGULAR, True, True, False, 10),
        SourceCandidate("s_mid", "午夜源", SourceRole.OWNED_MEDIA, Space.MIDNIGHT, True, True, True, 5),
        SourceCandidate("s_porn_off", "🔞Porn", SourceRole.PROVIDER_STREAM, Space.AV, False, False, True, 5),
        SourceCandidate("s_115", "115索引", SourceRole.LEDGER_INDEX, Space.AV, True, False, True, 5),
        SourceCandidate("s_mp", "MoviePilot", SourceRole.INTEGRATION, Space.REGULAR, True, False, True, 5),
    ]

    # 跨空间/禁用 Porn/115 仅记账/MP 集成源手动提交一律硬拒绝，绝不静默回退
    assert select_playback_route(cands, authorized_space=Space.REGULAR, requested_source_id="s_mid").rejected_reason == "cross_space_denied"
    assert select_playback_route(cands, authorized_space=Space.AV, requested_source_id="s_porn_off").rejected_reason == "source_disabled"
    assert select_playback_route(cands, authorized_space=Space.AV, requested_source_id="s_115").rejected_reason == "playback_disabled"
    assert select_playback_route(cands, authorized_space=Space.REGULAR, requested_source_id="s_mp").rejected_reason == "playback_disabled"

    # AV 空间无可用健康源时直接失败，绝不跨域回退到常规或午夜
    av_none = select_playback_route(cands, authorized_space=Space.AV)
    assert av_none.allowed is False and av_none.rejected_reason == "no_eligible_healthy_source_in_space"

    # 手动选线故障：硬强制报错 vs 软强制在同空间合法白名单内回退并标记 fallback_triggered=True
    hard_fail = select_playback_route(cands, authorized_space=Space.REGULAR, requested_source_id="s_reg_bad", hard_force_manual=True)
    assert hard_fail.allowed is False and hard_fail.rejected_reason == "manual_source_unhealthy_hard_force"
    soft_fb = select_playback_route(cands, authorized_space=Space.REGULAR, requested_source_id="s_reg_bad", hard_force_manual=False)
    assert soft_fb.allowed is True and soft_fb.selected.source_id == "s_reg_base" and soft_fb.fallback_triggered is True

    # 30 天无密钥缓存脱敏白名单
    k = build_keyless_cache_key(space=Space.AV, work_id="w1", episode_id="", source_id="s1", media_source_id="m1")
    assert len(k) == 64
    san = sanitize_keyless_cache_payload({
        "container": "mp4",
        "width": 3840,
        "api_key": "SECRET",
        "X-Emby-Token": "LEAK",
        "direct_url": "https://x?token=123",
    })
    assert san == {"container": "mp4", "width": 3840}


# ---------------------------------------------------------------------------
# 6. 双维度限流、明确 TTL、日志脱敏与恢复安全重置（P0-3 / P1-4 / P1-11 / P2-4）
# ---------------------------------------------------------------------------
def test_v31_security_dual_rate_limit_ttl_redaction_and_restore_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 1) 双维度限流：同 IP 5 次锁；多 IP 同账号 10 次全局锁
    rl = SpaceLoginRateLimiter()
    for i in range(5):
        locked, reason = rl.record_failure(client_ip="10.0.0.1", space=Space.MIDNIGHT, login_id="alice", now_ts=1000.0 + i)
    assert locked is True and reason == "ip_space_rate_limited"
    ok, retry, rsn = rl.check(client_ip="10.0.0.1", space=Space.MIDNIGHT, login_id="alice", now_ts=1010.0)
    assert ok is False and retry > 0 and rsn == "ip_space_rate_limited"

    # 10 个不同 IP 轮换攻击同一 (av, bob) -> 第 10 次触发全局账号空间锁
    for i in range(10):
        locked2, reason2 = rl.record_failure(client_ip=f"10.0.1.{i}", space=Space.AV, login_id="bob", now_ts=2000.0 + i)
    assert locked2 is True and reason2 == "account_space_rate_limited"
    ok2, _, rsn2 = rl.check(client_ip="10.0.9.99", space=Space.AV, login_id="bob", now_ts=2020.0)
    assert ok2 is False and rsn2 == "account_space_rate_limited"

    # 2) 日志/URL 凭据脱敏
    red = redact_sensitive_text("GET /AV/Items?api_key=abc123&token=xyz789 X-Emby-Token: secret_tok")
    assert "abc123" not in red and "xyz789" not in red and "secret_tok" not in red
    assert "***REDACTED***" in red

    # 3) TTL 策略 + 恢复安全重置演练（撤权 -> 备份 -> 恢复 -> 旧凭据/旧密码全拒 + 管理员主密可恢复）
    from app.core import config
    from app.services import full_backup, users as users_svc

    db1 = tmp_path / "src_restore.db"
    db2 = tmp_path / "dst_restore.db"
    eng1 = create_engine(f"sqlite:///{db1}", connect_args={"check_same_thread": False})
    eng2 = create_engine(f"sqlite:///{db2}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng1)
    Base.metadata.create_all(eng2)
    S1 = sessionmaker(bind=eng1, expire_on_commit=False)
    S2 = sessionmaker(bind=eng2, expire_on_commit=False)

    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path / "bks")
    monkeypatch.setenv("VL_LOCKED_SPACE_TTL_HOURS", "12")

    with S1() as s:
        admin = users_svc.ensure_admin(s)
        admin.password_hash = users_svc.hash_password("AdminMaster#2026")
        ensure_super_grants(s, admin)
        set_space_lock(s, admin.user_id, Space.MIDNIGHT, password="OldMidLock#99")
        # 签发午夜会话并校验绝对 TTL = 12h
        tok_mid = issue_scoped_session(s, admin, Space.MIDNIGHT)
        # 构造一个被撤销 AV 授权的普通用户
        u_rev = VlUser(username="revoked_guy", password_hash=users_svc.hash_password("GuyPass#123"), role="user", enabled=True)
        s.add(u_rev)
        s.flush()
        grant_user_mode(s, u_rev.user_id, Space.AV)
        revoke_user_mode(s, u_rev.user_id, Space.AV)
        # 放一条外部 Porn 源验证恢复后仍被压回关闭
        s.add(Source(kind="emby_provider", name="🔞Porn", role="provider_stream", default_sync_domain="av", enabled=True))
        s.commit()

        from app.models.schema import VlSession
        sess_row = s.scalars(select(VlSession)).first()
        delta_h = (sess_row.expires_at.replace(tzinfo=timezone.utc) - sess_row.created_at.replace(tzinfo=timezone.utc)).total_seconds() / 3600.0
        assert 11.9 <= delta_h <= 12.1

    monkeypatch.setattr(full_backup, "Session", S1)
    exp_path = full_backup.export_full_backup()
    assert exp_path and Path(exp_path).is_file()

    # 恢复到全新空库 db2
    monkeypatch.setattr(full_backup, "Session", S2)
    rst = full_backup.restore_full_backup(Path(exp_path).name, reset_space_passwords=True)
    assert rst["ok"] is True
    assert rst["security_reset"]["space_passwords_cleared"] == 1
    assert rst["security_reset"]["revoked_grants_preserved"] == 1
    assert rst["porn_sources_enforced_disabled"] == 1

    with S2() as s:
        # 旧 Token 失效（凭据表已排除且权限版本 +100）
        assert resolve_credential(s, tok_mid) is None
        # 旧午夜锁密已清空，不能再用旧锁密登录午夜
        assert authenticate_for_space(s, Space.MIDNIGHT, "TheOne", "OldMidLock#99") is None
        # 管理员凭主密码仍可正常恢复登录（不依赖旧 admin token、不开放匿名入口）
        assert authenticate_for_space(s, Space.REGULAR, "TheOne", "AdminMaster#2026") is not None
        # 已撤销用户的 AV 授权保持撤销（绝不复活）
        assert authenticate_for_space(s, Space.AV, "revoked_guy", "GuyPass#123") is None
        # Porn 源恢复后强制关闭
        porn = s.scalar(select(Source).where(Source.name == "🔞Porn"))
        assert porn is not None and porn.enabled is False and porn.playback_enabled is False

    eng1.dispose()
    eng2.dispose()


# ---------------------------------------------------------------------------
# 7. 专用临时测试账号真实跨空间 Token 负向矩阵 + no-store + /full 410 退场
# ---------------------------------------------------------------------------
def test_v31_dedicated_test_account_cross_space_token_matrix_and_full_410(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.core import config
    from app.db import session as db_sess
    import app.emby_server.router as emby_router_mod
    import app.main as main_mod
    from app.services import users as users_svc

    eng = create_engine(f"sqlite:///{tmp_path / 'matrix.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    TSess = sessionmaker(bind=eng, expire_on_commit=False)

    monkeypatch.setattr(db_sess, "engine", eng)
    monkeypatch.setattr(db_sess, "Session", TSess)
    monkeypatch.setattr(main_mod, "Session", TSess)
    monkeypatch.setattr(emby_router_mod, "Session", TSess)
    monkeypatch.setattr(config, "API_TOKEN", "")
    monkeypatch.setenv("VL_DISABLE_FULL_MODE", "1")
    main_mod.UserContextMiddleware._admin_cache.update(at=0.0, user=None, epoch=-1)

    with TSess() as s:
        admin = users_svc.ensure_admin(s)
        admin.password_hash = users_svc.hash_password("SuperPass#2026")
        ensure_super_grants(s, admin)

        # 专用临时测试账号：仅授 regular 空间，不授 midnight / av
        tester = VlUser(username="v31_audit_tester", password_hash=users_svc.hash_password("TestOnly#2026"), role="user", enabled=True)
        s.add(tester)
        s.flush()
        grant_user_mode(s, tester.user_id, Space.REGULAR)
        reg_token = issue_scoped_session(s, tester, Space.REGULAR, kind="emby", device="AuditRunner")
        mid_admin_token = issue_scoped_session(s, admin, Space.MIDNIGHT, kind="emby", device="AuditAdmin")

        w_mid = Work(canonical_title="午夜机密片", media_type="movie", primary_category="午夜剧场", classification_state="midnight", asset_status="owned")
        w_av = Work(canonical_title="AV机密片", media_type="movie", primary_category="AV", classification_state="av", asset_status="owned")
        s.add_all([w_mid, w_av])
        s.commit()
        tester_uid = tester.user_id.hex
        admin_uid = admin.user_id.hex
        mid_wid = w_mid.work_id.hex
        av_wid = w_av.work_id.hex

    client = TestClient(main_mod.app)
    reg_hdr = {"X-Emby-Token": reg_token}

    # 1) /full 开启退场开关后公开信息与数据接口全部 410 Gone
    assert client.get("/full/System/Info/Public").status_code == 410
    assert client.get(f"/full/Users/{tester_uid}/Views", headers=reg_hdr).status_code == 410

    # 2) 真实 regular Token 访问本空间放行
    assert client.get(f"/regular/Users/{tester_uid}/Views", headers=reg_hdr).status_code == 200

    # 3) 真实 regular Token 跨空间访问 midnight / AV（Views、Items、搜索、字幕、图片、管理 API）一律拦截且不泄密
    for path in (
        f"/midnight/Users/{tester_uid}/Views",
        f"/midnight/Users/{tester_uid}/Items?SearchTerm=午夜",
        f"/midnight/Items/{mid_wid}/Images/Primary",
        f"/AV/Users/{tester_uid}/Views",
        f"/AV/Users/{tester_uid}/Items/{av_wid}",
        f"/AV/Items/{av_wid}/Images/Primary",
        f"/AV/Videos/{av_wid}/m1/Subtitles/0/Stream.srt",
        "/api/v1/space-locks",
    ):
        resp = client.get(path, headers=reg_hdr)
        assert resp.status_code in (401, 403, 404), f"{path} unexpected {resp.status_code}"
        assert "午夜机密片" not in resp.text and "AV机密片" not in resp.text

    # 4) 午夜合法 Token 访问图片返回 Cache-Control: private, no-store + 完整 Vary
    img_r = client.get(f"/midnight/Users/{admin_uid}/Views", headers={"X-Emby-Token": mid_admin_token})
    assert img_r.status_code == 200
    # 校验 router 的缓存头构造器在午夜(midnight_only)/AV(av_only) 模式强制 private, no-store
    from app.db.session import reset_emby_mode_override, set_emby_mode_override
    for slug in ("midnight_only", "av_only"):
        tk = set_emby_mode_override(slug)
        try:
            hdrs_sens = emby_router_mod._image_cache_headers()
            assert hdrs_sens["Cache-Control"] == "private, no-store"
            assert "X-Emby-Authorization" in hdrs_sens["Vary"]
        finally:
            reset_emby_mode_override(tk)

    # 5) 清理并吊销专用测试账号
    with TSess() as s:
        revoke_user_mode(s, uuid.UUID(tester_uid), Space.REGULAR)
        s.commit()
    assert client.get(f"/regular/Users/{tester_uid}/Views", headers=reg_hdr).status_code in (401, 403)
    eng.dispose()


# ---------------------------------------------------------------------------
# 8. 115 仅记账导入 + 可撤销复核台 API（含 L0 拦截）+ 隐私备份 API
# ---------------------------------------------------------------------------
def test_v31_115_ledger_import_and_reversible_review_queue_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.api.v1 import routes as v1_routes
    from app.core import config, security as sec_mod
    from app.db import session as db_sess
    from app.main import app
    from app.services import full_backup, perf_cache, users as users_svc

    eng = create_engine(f"sqlite:///{tmp_path / 'v31_api.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    TSess = sessionmaker(bind=eng, expire_on_commit=False)

    with TSess() as s:
        users_svc.ensure_admin(s)
        w_pending = Work(
            canonical_title="失乐园", year=1997, media_type="movie",
            primary_category="午夜剧场", classification_state="normal",
            review_status="pending", asset_status="intent", tmdb_id="68606",
        )
        s.add(w_pending)
        s.commit()
        pending_id = str(w_pending.work_id)

    orig_r_sess = v1_routes.Session
    orig_db_sess = db_sess.Session
    v1_routes.Session = TSess
    db_sess.Session = TSess
    monkeypatch.setattr(full_backup, "Session", TSess)
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path / "bks_api")
    perf_cache.invalidate_all_read_caches()
    app.dependency_overrides[sec_mod.require_api_auth] = lambda: None
    app.dependency_overrides[sec_mod.require_admin] = lambda: None
    try:
        client = TestClient(app)
        # 1) 115 仅记账导入（干跑 + 实写）
        manifest = "/115/有码/SSIS-555-C.mp4\n/115/杂项/random_unknown_clip.mp4\n"
        r_dry = client.post("/api/v1/av/import-ledger", json={"manifest_text": manifest, "dry_run": True})
        assert r_dry.status_code == 200 and r_dry.json()["parsed_count"] == 2

        r_imp = client.post("/api/v1/av/import-ledger", json={"manifest_text": manifest, "dry_run": False})
        assert r_imp.status_code == 200
        body = r_imp.json()
        assert body["role"] == "ledger_index" and body["playback_enabled"] is False
        assert body["unique_works"] == 2 and body["needs_review_count"] == 1

        # 2) 复核台可见 pending 作品 + AV 低置信作品
        r_q = client.get("/api/v1/review-queue")
        assert r_q.status_code == 200
        q_items = r_q.json()["items"]
        av_pending = next(x for x in q_items if x["classification_state"] == "av")

        # L0 安全域拦截：禁止把 AV 作品移入常规空间
        r_l0 = client.post(f"/api/v1/review-queue/{av_pending['work_id']}/confirm", json={"space": "regular"})
        assert r_l0.status_code == 400 and "L0" in r_l0.json()["detail"]

        # 确认午夜待审片《失乐园》归午夜，然后撤销恢复原状
        r_ok = client.post(f"/api/v1/review-queue/{pending_id}/confirm", json={"space": "midnight", "note": "人工核定"})
        assert r_ok.status_code == 200 and r_ok.json()["space"] == "midnight"

        r_undo = client.post(f"/api/v1/review-queue/{pending_id}/undo")
        assert r_undo.status_code == 200 and r_undo.json()["restored_space"] == "regular"

        # 3) 隐私分区备份（exclude_av=true）生成 -noav 文件
        r_bk = client.post("/api/v1/backups/run", params={"exclude_av": "true"})
        assert r_bk.status_code == 200 and r_bk.json()["exclude_av"] is True
        assert "-noav" in r_bk.json()["file"]
    finally:
        v1_routes.Session = orig_r_sess
        db_sess.Session = orig_db_sess
        perf_cache.invalidate_all_read_caches()
        app.dependency_overrides.pop(sec_mod.require_api_auth, None)
        app.dependency_overrides.pop(sec_mod.require_admin, None)
        eng.dispose()


# ---------------------------------------------------------------------------
# 9. V3.1.1 全 Web 管理台 Tab 的 AV 空间零串扰隔离回归（订阅/人物/片单/智能片单/历史/评分/缺源/映射）
# ---------------------------------------------------------------------------
def test_v311_web_api_av_zero_leak_across_all_tabs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.api.v1 import persons_routes, routes as v1_routes
    from app.core import security as sec_mod
    from app.db import session as db_sess
    from app.main import app
    from app.models.schema import Collection, CollectionItem
    from app.services import perf_cache, users as users_svc

    eng = create_engine(f"sqlite:///{tmp_path / 'v311_iso.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    TSess = sessionmaker(bind=eng, expire_on_commit=False)

    with TSess() as s:
        users_svc.ensure_admin(s)
        w_reg = Work(
            canonical_title="凡人修仙传", year=2020, media_type="tv",
            primary_category="国漫", classification_state="normal",
            review_status="confirmed", asset_status="owned", is_played=True, personal_rating=9.0,
        )
        w_mid = Work(
            canonical_title="午夜伦理片", year=1998, media_type="movie",
            primary_category="午夜剧场", classification_state="midnight",
            review_status="confirmed", asset_status="owned",
        )
        s.add_all([w_reg, w_mid])
        s.flush()
        col_reg = Collection(name="常规精选片单", description="reg")
        s.add(col_reg)
        s.flush()
        s.add(CollectionItem(collection_id=col_reg.collection_id, work_id=w_reg.work_id))
        s.add(SubscriptionIntent(work_id=w_reg.work_id, tmdb_id="999", media_type="tv", status="active", detail={"name": "凡人修仙传"}))
        db_sess.save_favorite_persons(s, [
            {"person_id": "p1", "name": "周星驰", "role": "演员", "scope": "regular"},
            {"person_id": "p2", "name": "翁虹", "role": "演员", "scope": "midnight"},
        ])
        s.commit()

    orig_r_sess = v1_routes.Session
    orig_p_sess = persons_routes.Session
    orig_db_sess = db_sess.Session
    v1_routes.Session = TSess
    persons_routes.Session = TSess
    db_sess.Session = TSess
    monkeypatch.setattr(v1_routes, "get_mp_subscriptions", lambda: {
        "configured": True,
        "items": [{"work_id": "", "name": "凡人修仙传", "status": "active", "media_type": "tv"}],
    })
    perf_cache.invalidate_all_read_caches()
    app.dependency_overrides[sec_mod.require_api_auth] = lambda: None
    app.dependency_overrides[sec_mod.require_admin] = lambda: None
    try:
        client = TestClient(app)

        # 1) dashboard: AV 空间下 works / collections / favorite_persons / subscriptions 全为 0
        r_dash = client.get("/api/v1/dashboard", params={"adult_mode": "av"})
        assert r_dash.status_code == 200
        tot = r_dash.json()["totals"]
        assert tot["works"] == 0
        assert tot["collections"] == 0
        assert tot["favorite_persons"] == 0
        assert tot["subscriptions"] == 0

        # 2) 订阅中心：AV 模式绝不漏入 MoviePilot 常规订阅
        r_mp = client.get("/api/v1/mp-subscriptions", params={"adult_mode": "av"})
        assert r_mp.status_code == 200 and r_mp.json()["items"] == []

        # 3) 人物收藏：AV 模式绝不漏入周星驰/翁虹；且 AV 空间新收藏人物只归 AV
        r_pf = client.get("/api/v1/persons/favorites", params={"adult_mode": "av"})
        assert r_pf.status_code == 200 and r_pf.json() == []
        r_add_av = client.post("/api/v1/persons/favorites", json={"name": "AV专属演员", "role": "演员", "scope": "av"})
        assert r_add_av.status_code == 200
        assert [p["name"] for p in client.get("/api/v1/persons/favorites", params={"adult_mode": "av"}).json()] == ["AV专属演员"]
        assert "AV专属演员" not in [p["name"] for p in client.get("/api/v1/persons/favorites", params={"adult_mode": "exclude"}).json()]
        assert "AV专属演员" not in [p["name"] for p in client.get("/api/v1/persons/favorites", params={"adult_mode": "only"}).json()]

        # 4) 自定义片单 / 智能片单 / 模板 / 评分中心 / 缺源中心 / 历史 / 映射设置：AV 模式全零泄漏
        assert client.get("/api/v1/collections", params={"adult_mode": "av"}).json() == []
        assert client.get("/api/v1/smart-playlists", params={"adult_mode": "av"}).json() == []
        assert client.get("/api/v1/smart-playlists/templates", params={"adult_mode": "av"}).json() == []
        assert client.get("/api/v1/ratings/summary", params={"adult_mode": "av"}).json()["rated_count"] == 0
        assert client.get("/api/v1/missing-center", params={"adult_mode": "av"}).json()["total_count"] == 0
        assert client.get("/api/v1/history", params={"adult_mode": "av"}).json()["items"] == []
        _av_containers = client.get("/api/v1/mapping/sublists", params={"adult_mode": "av"}).json()["containers"]
        assert all(item.get("count", 0) == 0 for c in _av_containers for item in c.get("items", []))
        r_views = client.get("/api/v1/settings/emby-views", params={"adult_mode": "av"})
        assert r_views.status_code == 200 and r_views.json()["adult_mode"] == "av"
    finally:
        v1_routes.Session = orig_r_sess
        persons_routes.Session = orig_p_sess
        db_sess.Session = orig_db_sess
        perf_cache.invalidate_all_read_caches()
        app.dependency_overrides.pop(sec_mod.require_api_auth, None)
        app.dependency_overrides.pop(sec_mod.require_admin, None)
        eng.dispose()
