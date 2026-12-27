"""M3 AV 独立域四轨识别、版本驱动分流、碎片合集、/AV 网关视图、Shadow Diff 与强契约测试。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from app.api.admin.schemas import AvKpiOut, ShadowDiffReportOut, SpaceLockConfigOut
from app.domain.av.classifier import (
    AvVersionInput,
    classify_av_work,
    compute_av_kpi,
    rank_av_versions_for_category,
)
from app.domain.av.identity import parse_av_identity
from app.domain.types import CensorEdition, Space, ZhSubType
from app.sync.shadow_diff import ShadowSnapshot, run_shadow_diff

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"


# ---------------------------------------------------------------------------
# 1. Alembic 0001 -> 0006 -> downgrade 0005 -> upgrade head 幂等性
# ---------------------------------------------------------------------------
def test_m3_alembic_0006_upgrade_downgrade_idempotent(tmp_path: Path):
    db_file = tmp_path / "m3_alembic.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_file}"

    for args in (
        ["-m", "alembic", "upgrade", "head"],
        ["-m", "alembic", "downgrade", "0005"],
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
    assert {"av_work_meta", "file_fingerprints", "classification_decisions"}.issubset(tables)
    rv_cols = {c["name"] for c in insp.get_columns("resource_versions")}
    assert {"censor_edition", "zh_sub_type"}.issubset(rv_cols)
    eng.dispose()


# ---------------------------------------------------------------------------
# 2. AV 四轨身份解析（番号 / 里番 / 欧美 / 无番号指纹与碎片合集）
# ---------------------------------------------------------------------------
def test_m3_av_four_track_identity_and_version_classification():
    # 轨 1：同号多版本剥离 -C / -UC 归同一主码 SSIS-123
    id_c = parse_av_identity("SSIS-123-C.mp4")
    id_uc = parse_av_identity("SSIS-123-UC-CD1.mkv")
    assert id_c.identity_track == "strict_code" and id_c.canonical_code == "SSIS-123"
    assert id_c.censor_edition == CensorEdition.CENSORED and id_c.zh_sub_type == ZhSubType.HARDSUB_ZH
    assert id_uc.identity_track == "strict_code" and id_uc.canonical_code == "SSIS-123"
    assert id_uc.censor_edition == CensorEdition.UNCENSORED_CRACKED and id_uc.zh_sub_type == ZhSubType.HARDSUB_ZH
    assert id_uc.part_number == 1

    # FC2 归轨 1：v1.1 (P1-1) 仅命中明确无码信号才标原生无码，无版本信号保 UNKNOWN
    id_fc2_explicit = parse_av_identity("FC2-PPV-1234567_无码_中文字幕.mp4")
    assert id_fc2_explicit.canonical_code == "FC2-PPV-1234567" and id_fc2_explicit.is_fc2 is True
    assert id_fc2_explicit.censor_edition == CensorEdition.UNCENSORED_NATIVE
    id_fc2_unknown = parse_av_identity("FC2-PPV-7654321_中文字幕.mp4")
    assert id_fc2_unknown.canonical_code == "FC2-PPV-7654321" and id_fc2_unknown.is_fc2 is True
    assert id_fc2_unknown.censor_edition == CensorEdition.UNKNOWN

    # 轨 2：里番连载归剧集轨，不碎成 6 张卡
    id_h = parse_av_identity("某里番OVA 第2集.mp4", library_name="里番")
    assert id_h.identity_track == "episodic" and id_h.is_episodic is True and id_h.episode_number == 2

    # 轨 3：欧美商业场景不跑日系正则
    id_w = parse_av_identity("Blacked.2025.08.12.Sample.Scene.1080p.mp4")
    assert id_w.identity_track == "western_scene"
    assert id_w.studio_hint == "blacked"

    # 轨 4：无番号碎片小视频按创作者聚合合集卡
    id_short = parse_av_identity("[广告abc.com]@糖心小樱 卧室私拍.mp4", duration_seconds=180)
    assert id_short.identity_track == "uncoded_fingerprint"
    assert id_short.canonical_code == ""
    assert id_short.creator_group == "糖心小樱"
    assert id_short.norm_title_hash != ""

    # 版本驱动核心：「有码进有码，无码破解进无码破解」
    v_censored = AvVersionInput("r1", CensorEdition.CENSORED, ZhSubType.HARDSUB_ZH, True)
    v_cracked = AvVersionInput("r2", CensorEdition.UNCENSORED_CRACKED, ZhSubType.HARDSUB_ZH, True)

    cls_both = classify_av_work(id_c, [v_censored, v_cracked])
    assert set(cls_both.version_categories) == {"有码", "无码破解"}
    assert cls_both.has_zh_sub is True

    # 可选开关：洗版得破解后从有码隐藏
    cls_hide = classify_av_work(id_c, [v_censored, v_cracked], hide_censored_after_cracked=True)
    assert cls_hide.version_categories == ("无码破解",)

    # 线路排序：在「无码破解」打开优先破解线，在「有码」打开优先有码线
    assert rank_av_versions_for_category([v_censored, v_cracked], "无码破解")[0].resource_id == "r2"
    assert rank_av_versions_for_category([v_censored, v_cracked], "有码")[0].resource_id == "r1"

    # KPI 去重：同号双版只算 1 部作品，账本与可播严格分显
    kpi = compute_av_kpi([("w1", True), ("w1", False), ("w2", False)])
    assert kpi == {"ledger_total": 2, "playable_total": 1, "ledger_only_total": 1}


# ---------------------------------------------------------------------------
# 3. 端到端 AV 入账（115 仅记账 vs 飞牛 AV 基本盘可播）、碎片合集与 /AV 网关视图
# ---------------------------------------------------------------------------
def test_m3_e2e_av_store_and_gateway_views(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "m3_e2e.db"
    from app.core import config
    from app.db import session as db_sess
    from app.infra import auth_store, av_store
    from app.infra.av_store import AvIngestPayload
    from app.models.schema import Base, Source, VlUser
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

    with TestSession() as s:
        admin = VlUser(
            username="TheOne",
            display_name="TheOne",
            password_hash=_users.hash_password("RegPass#2026"),
            role="super_admin",
            enabled=True,
            permission_version=1,
        )
        src_av_base = Source(name="飞牛AV基本盘", kind="emby", role="owned_media", default_sync_domain="av")
        src_115_idx = Source(name="115AV索引", kind="emby", role="ledger_index", default_sync_domain="av")
        src_film_base = Source(name="绿联影视基本盘", kind="emby", role="owned_media", default_sync_domain="film")
        s.add_all([admin, src_av_base, src_115_idx, src_film_base])
        s.flush()
        auth_store.grant_user_mode(s, admin.user_id, Space.AV, login_alias="TheOne_AV", space_password="AvPass#2026")

        # 强护栏：film 域来源试图塞进 AV 入账直接拒收
        with pytest.raises(ValueError):
            av_store.ingest_av_item(
                s,
                AvIngestPayload(source_id=src_film_base.source_id, emby_item_id="bad1", raw_name="SSIS-123.mp4"),
            )

        # 同号双版（-C 有码 + -UC 无码破解）归并到同一个 work_id，两库均可查到且路由对应版本
        w1, m1 = av_store.ingest_av_item(
            s,
            AvIngestPayload(source_id=src_av_base.source_id, emby_item_id="av_1", raw_name="SSIS-123-C.mp4", actresses=("三上悠亚",)),
        )
        w1_dup, m1_dup = av_store.ingest_av_item(
            s,
            AvIngestPayload(source_id=src_av_base.source_id, emby_item_id="av_2", raw_name="SSIS-123-UC.mp4"),
        )
        assert w1.work_id == w1_dup.work_id, "同号双版必须归并到唯一 work_id"
        assert set(m1_dup.version_categories) == {"有码", "无码破解"}
        assert m1_dup.is_playable is True

        # 115 索引导入仅记账：绝不标可播（is_playable=False）
        _w_idx, m_idx = av_store.ingest_av_item(
            s,
            AvIngestPayload(source_id=src_115_idx.source_id, emby_item_id="idx_99", raw_name="IPX-888-C.mp4"),
        )
        assert m_idx.is_playable is False

        # 无番号探花/私拍短视频按 gcid 去重 + 按创作者聚合合集卡
        w_clip1, _ = av_store.ingest_av_item(
            s,
            AvIngestPayload(
                source_id=src_av_base.source_id, emby_item_id="clip_1", raw_name="卧室短片1.mp4",
                folder_name="主播小美", gcid="GCID_AAA111", size_bytes=102400, duration_seconds=210,
            ),
        )
        # 相同 gcid 换标题不裂账
        w_clip1_same, _ = av_store.ingest_av_item(
            s,
            AvIngestPayload(
                source_id=src_115_idx.source_id, emby_item_id="clip_1_115", raw_name="[xxx.com]换壳标题.mp4",
                folder_name="主播小美", gcid="GCID_AAA111", size_bytes=102400, duration_seconds=210,
            ),
        )
        assert w_clip1.work_id == w_clip1_same.work_id
        w_clip2, _ = av_store.ingest_av_item(
            s,
            AvIngestPayload(
                source_id=src_av_base.source_id, emby_item_id="clip_2", raw_name="卧室短片2.mp4",
                folder_name="主播小美", gcid="GCID_BBB222", size_bytes=204800, duration_seconds=195,
            ),
        )
        cols = av_store.query_av_creator_collections(s)
        assert len(cols["主播小美"]) == 2

        # 核验 KPI 分显：3 部唯一作品（SSIS-123 / IPX-888 / 主播小美2条=共4部），其中 3 部可播、1 部仅记账
        kpi = av_store.get_av_kpi_summary(s)
        assert AvKpiOut(**kpi).model_dump() == {"ledger_total": 4, "playable_total": 3, "ledger_only_total": 1}

        # 核验版本对应线路排序
        assert av_store.get_ranked_versions_for_av_work(s, w1.work_id, "无码破解")[0].censor_edition == CensorEdition.UNCENSORED_CRACKED
        assert av_store.get_ranked_versions_for_av_work(s, w1.work_id, "有码")[0].censor_edition == CensorEdition.CENSORED
        s.commit()

    # 通过 /AV 真实 Emby 网关查询 Views（彻底隔离常规/午夜库）
    client = TestClient(main_mod.app, raise_server_exceptions=False)
    av_tok = client.post("/AV/Users/AuthenticateByName", json={"Username": "TheOne_AV", "Pw": "AvPass#2026"}).json()["AccessToken"]
    r_views = client.get("/AV/Users/0000000000000000000000000001/Views", headers={"X-Emby-Token": av_tok})
    assert r_views.status_code == 200
    view_names = [it["Name"] for it in r_views.json()["Items"]]
    assert "日系 AV" in view_names and "国产成人" in view_names
    assert "午夜剧场" not in view_names and "华语电影" not in view_names
    eng.dispose()


# ---------------------------------------------------------------------------
# 4. Shadow Diff 对账器、Pydantic 强契约与前端 V3 新规则卡校验
# ---------------------------------------------------------------------------
def test_m3_shadow_diff_contracts_and_v3_frontend_guide():
    legacy = ShadowSnapshot(
        label="v2.6.7",
        regular_work_ids=frozenset({"w1", "w2"}),
        midnight_work_ids=frozenset({"m1"}),
        av_work_ids=frozenset(),
        manual_locked_ids=frozenset({"w1"}),
        favorite_ids=frozenset({"w1"}),
        played_ids=frozenset({"w1"}),
        resume_work_ids_sequence=("w2", "w2", "w2"),  # 旧版同剧散落 3 条
    )
    v3_ok = ShadowSnapshot(
        label="v3",
        regular_work_ids=frozenset({"w1", "w2"}),
        midnight_work_ids=frozenset({"m1"}),
        av_work_ids=frozenset({"a1"}),
        manual_locked_ids=frozenset({"w1"}),
        favorite_ids=frozenset({"w1"}),
        played_ids=frozenset({"w1"}),
        resume_work_ids_sequence=("w2",),  # V3 严格一剧一条
    )
    from dataclasses import asdict
    rep_ok = run_shadow_diff(legacy, v3_ok)
    assert rep_ok.passed is True
    assert ShadowDiffReportOut(**asdict(rep_ok)).passed is True

    # 模拟跨空间泄漏 + 人工锁丢失 -> 必须判不通过
    v3_bad = ShadowSnapshot(
        label="v3-bad",
        regular_work_ids=frozenset({"w1", "a1"}),
        midnight_work_ids=frozenset({"m1"}),
        av_work_ids=frozenset({"a1"}),
        manual_locked_ids=frozenset(),
        favorite_ids=frozenset({"w1"}),
        played_ids=frozenset({"w1"}),
        resume_work_ids_sequence=("w2", "w2"),
        av_ledger_only_marked_playable_ids=frozenset({"a1"}),
    )
    rep_bad = run_shadow_diff(legacy, v3_bad)
    assert rep_bad.passed is False
    assert rep_bad.cross_space_leaks == 1
    assert rep_bad.manual_lock_lost == 1
    assert rep_bad.resume_duplicate_series_v3 == 1
    assert rep_bad.av_false_playable_count == 1

    # Pydantic 强契约：禁止未声明多余字段与非法空间值
    cfg = SpaceLockConfigOut(space="midnight", has_grant=True, has_space_password=True, login_alias="TheOne_Mid", space_permission_version=2)
    assert cfg.space == "midnight"
    with pytest.raises(ValidationError):
        SpaceLockConfigOut(space="full", has_grant=True, has_space_password=False, space_permission_version=1)  # type: ignore[arg-type]

    # 前端 V3 12 大完整 SVG 规则卡与常规/午夜/AV 三空间 UI 校验
    html = (BACKEND_DIR / "app" / "static" / "index.html").read_text(encoding="utf-8")
    assert "Virtual Library V3 完整 12 大架构、规则与全流程图解" in html
    for cid in (
        "guideCard01",
        "guideCard02",
        "guideCard03",
        "guideCard04",
        "guideMidnightClassify",
        "guideCard06",
        "guideCard07",
        "guideCard08",
        "guideCard09",
        "guideLibraryStatus",
        "guideCard11",
        "guideCard12",
    ):
        assert f'id="{cid}"' in html, f"缺少图解卡片 {cid}"
    assert "有码进有码，无码破解进无码破解" in html
    assert 'data-mode="av"' in html
    assert 'onclick="setViewMode(\'all\')"' not in html
    assert 'id="spaceLockBox"' in html
    assert "内网密码留空" not in html
    assert "继续可用、跟随映射模式" not in html


def test_v301_av_mode_and_space_locks_api(tmp_path):
    """验证 v3.0.1 后端 adult_mode=av 隔离查询与三空间独立加锁 API。"""
    import uuid
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.api.v1 import routes as v1_routes
    from app.core import security as sec_mod
    from app.db import session as db_session_mod
    from app.main import app
    from app.models.schema import Base, Work
    from app.services import perf_cache, users as users_svc

    db_file = tmp_path / "v301_api.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    w_reg_id, w_mid_id, w_av_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with TestSession() as s:
        users_svc.ensure_admin(s)
        s.add_all([
            Work(work_id=w_reg_id, canonical_title="常规片", media_type="movie", primary_category="电影", classification_state="normal", review_status="confirmed", asset_status="owned"),
            Work(work_id=w_mid_id, canonical_title="午夜片", media_type="movie", primary_category="午夜剧场", classification_state="midnight", review_status="confirmed", asset_status="owned"),
            Work(work_id=w_av_id, canonical_title="AV片", media_type="movie", primary_category="AV", classification_state="av", review_status="confirmed", asset_status="owned"),
        ])
        s.commit()

    orig_routes_session = v1_routes.Session
    orig_db_session = db_session_mod.Session
    v1_routes.Session = TestSession
    db_session_mod.Session = TestSession
    perf_cache.invalidate_all_read_caches()
    app.dependency_overrides[sec_mod.require_api_auth] = lambda: None
    app.dependency_overrides[sec_mod.require_admin] = lambda: None
    try:
        client = TestClient(app)
        # 1. adult_mode=av 仅返回 AV，且 exclude/only/all 均严格隔离 AV
        r_av = client.get("/api/v1/works", params={"adult_mode": "av"})
        assert r_av.status_code == 200
        assert [it["work_id"] for it in r_av.json()["items"]] == [str(w_av_id)]

        r_reg = client.get("/api/v1/works", params={"adult_mode": "exclude"})
        assert r_reg.status_code == 200
        assert [it["work_id"] for it in r_reg.json()["items"]] == [str(w_reg_id)]

        r_mid = client.get("/api/v1/works", params={"adult_mode": "only"})
        assert r_mid.status_code == 200
        assert [it["work_id"] for it in r_mid.json()["items"]] == [str(w_mid_id)]

        r_dash = client.get("/api/v1/dashboard", params={"adult_mode": "av"})
        assert r_dash.status_code == 200
        dash_body = r_dash.json()
        assert dash_body["adult_mode"] == "av"
        assert dash_body["totals"]["works"] == 1
        assert dash_body["totals"]["movies"] == 1

        # 2. 三空间独立加锁读取、设置与清除
        r_locks = client.get("/api/v1/space-locks")
        assert r_locks.status_code == 200
        spaces = {item["space"]: item for item in r_locks.json()["spaces"]}
        assert set(spaces.keys()) == {"regular", "midnight", "av"}
        assert spaces["midnight"]["has_space_password"] is False

        r_set = client.post("/api/v1/space-locks/midnight", json={"password": "MidLock#2026", "login_alias": "TheOne_Mid"})
        assert r_set.status_code == 200
        assert r_set.json()["has_space_password"] is True
        assert r_set.json()["login_alias"] == "TheOne_Mid"
        assert r_set.json()["space_permission_version"] == 2

        r_clear = client.post("/api/v1/space-locks/midnight", json={"clear_password": True, "clear_alias": True})
        assert r_clear.status_code == 200
        assert r_clear.json()["has_space_password"] is False
        assert r_clear.json()["login_alias"] is None
    finally:
        v1_routes.Session = orig_routes_session
        db_session_mod.Session = orig_db_session
        perf_cache.invalidate_all_read_caches()
        app.dependency_overrides.pop(sec_mod.require_api_auth, None)
        app.dependency_overrides.pop(sec_mod.require_admin, None)
        engine.dispose()
