"""V3.2.0 方案 C+ 一阶段隔离自动化测试（Vue 3 + TS SPA 挂载 + 账号空间硬 RBAC + 统一外部 Emby + 飞牛 AVDB 适配器）。

全量在独立 SQLite 测试库运行，零触碰生产 NAS 与真实外网。
"""
from __future__ import annotations

import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.adapters.avdb.client import AvdbClient
from app.domain.types import AssetState, SourceRole, Space, SyncDomain
from app.infra.auth_store import grant_user_mode
from app.models.schema import AvWorkMeta, Base, Source, UserModeGrant, VlUser, Work
from app.services import avdb_sync
from app.services import users as _users


def _make_isolated_env(monkeypatch, tmp_path: Path):
    """构建隔离 SQLite Session 并注入 app.db.session / routes / persons_routes / security / main。"""
    db_file = tmp_path / "v32_stage1.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    TestSession = sessionmaker(bind=eng, expire_on_commit=False)

    import app.api.v1.persons_routes as persons_routes_mod
    import app.api.v1.routes as routes_mod
    import app.db.session as db_session_mod
    import app.main as main_mod

    monkeypatch.setattr(db_session_mod, "Session", TestSession)
    monkeypatch.setattr(routes_mod, "Session", TestSession)
    monkeypatch.setattr(persons_routes_mod, "Session", TestSession)
    monkeypatch.setattr(main_mod, "Session", TestSession)

    # 禁用缓存防止不同账号与不同隔离库间串缓存
    from app.services import perf_cache
    perf_cache.invalidate_all_read_caches()
    monkeypatch.setattr(routes_mod, "get_cached_json_response", lambda _k, fn: fn())
    return TestSession, main_mod.app


# ---------------------------------------------------------------------------
# 1. 前端构建产物与 /v3 SPA 路由挂载验证
# ---------------------------------------------------------------------------
def test_v32_vue_spa_mounted_and_legacy_preserved(monkeypatch, tmp_path: Path):
    _Session, app = _make_isolated_env(monkeypatch, tmp_path)
    client = TestClient(app)

    # 阶段三全面切换：根路径 / 直接由 Vue 3 + TypeScript SPA 接管
    r_root = client.get("/")
    assert r_root.status_code == 200
    assert '<div id="app"></div>' in r_root.text
    assert "/assets/" in r_root.text

    # 全部一/二/三阶段前端深链直刷均返回 200 SPA 入口
    for sub in (
        "/board",
        "/library",
        "/watch",
        "/history",
        "/persons",
        "/ratings",
        "/collections",
        "/subscriptions",
        "/guide",
        "/settings/sources",
        "/settings/integrations",
        "/settings/security",
        "/settings/display",
        "/settings/system",
        "/v3",
        "/v3/settings/sources",
    ):
        r = client.get(sub)
        assert r.status_code == 200, f"{sub} should return 200"
        assert '<div id="app"></div>' in r.text

    # /assets/*.js 强缓存可正常加载
    import re as _re
    m = _re.search(r'src="(/assets/[^"]+\.js)"', r_root.text)
    assert m is not None, f"missing compiled JS asset in {r_root.text}"
    r_js = client.get(m.group(1))
    assert r_js.status_code == 200
    assert "immutable" in r_js.headers.get("cache-control", "")

    # 应急兜底 /legacy 无损保留
    r_legacy = client.get("/legacy")
    assert r_legacy.status_code == 200
    assert "doVlLogin" in r_legacy.text


# ---------------------------------------------------------------------------
# 2. 按账号空间显隐 + 后端 403 硬拦截 + 动态授权变更即时生效
# ---------------------------------------------------------------------------
def test_v32_per_account_space_rbac_and_dynamic_grants(monkeypatch, tmp_path: Path):
    TestSession, app = _make_isolated_env(monkeypatch, tmp_path)

    with TestSession() as s:
        admin = VlUser(
            username="super_steven",
            display_name="Steven",
            password_hash=_users.hash_password("admin1234"),
            role="super_admin",
            enabled=True,
        )
        kid = VlUser(
            username="family_regular",
            display_name="家庭成员",
            password_hash=_users.hash_password("kid12345"),
            role="user",
            enabled=True,
        )
        s.add_all([admin, kid])
        s.flush()
        grant_user_mode(s, admin.user_id, Space.REGULAR)
        grant_user_mode(s, admin.user_id, Space.MIDNIGHT)
        grant_user_mode(s, admin.user_id, Space.AV)
        # 家庭成员仅授予常规空间
        grant_user_mode(s, kid.user_id, Space.REGULAR)
        s.commit()
        admin_id, kid_id = str(admin.user_id), str(kid.user_id)

    client = TestClient(app)

    # A. 家庭成员登录 -> auth/me 仅返回 allowed_spaces=["regular"], is_admin=False
    r_login = client.post("/api/v1/auth/login", json={"username": "family_regular", "password": "kid12345"})
    assert r_login.status_code == 200, r_login.text
    r_me = client.get("/api/v1/auth/me")
    assert r_me.status_code == 200
    me_data = r_me.json()
    assert me_data["allowed_spaces"] == ["regular"]
    assert me_data["is_admin"] is False

    # 常规空间接口放行
    assert client.get("/api/v1/dashboard?adult_mode=exclude").status_code == 200
    assert client.get("/api/v1/persons/favorites?adult_mode=exclude").status_code == 200

    # 午夜 / AV / 全库 / AVDB 全部 403 硬拦
    for forbidden in (
        "/api/v1/dashboard?adult_mode=only",
        "/api/v1/dashboard?adult_mode=av",
        "/api/v1/dashboard?adult_mode=all",
        "/api/v1/persons/favorites?adult_mode=av",
        "/api/v1/smart-playlists?adult_mode=av",
        "/api/v1/ratings/summary?adult_mode=only",
        "/api/v1/ratings/works?adult_mode=av",
        "/api/v1/settings/emby-views?adult_mode=av",
        "/api/v1/watch-queue?bucket=queued&adult_mode=av",
        "/api/v1/avdb/subscriptions",
        "/api/v1/users",
    ):
        resp = client.get(forbidden)
        assert resp.status_code == 403, f"expected 403 on {forbidden}, got {resp.status_code}: {resp.text}"

    # B. 切换到管理员 -> 给家庭成员追加 midnight 授权，再次检查即时生效
    assert client.post("/api/v1/auth/login", json={"username": "super_steven", "password": "admin1234"}).status_code == 200
    r_admin_me = client.get("/api/v1/auth/me").json()
    assert r_admin_me["allowed_spaces"] == ["regular", "midnight", "av"]
    assert r_admin_me["is_admin"] is True

    r_grant = client.post(f"/api/v1/users/{kid_id}/grants", json={"spaces": ["regular", "midnight"]})
    assert r_grant.status_code == 200
    assert r_grant.json()["allowed_spaces"] == ["regular", "midnight"]

    # 新建用户自动授予默认 regular 空间
    r_new = client.post(
        "/api/v1/users",
        json={"username": "guest01", "display_name": "访客", "password": "guest1234", "role": "user"},
    )
    assert r_new.status_code == 200
    assert r_new.json()["user"]["allowed_spaces"] == ["regular"]

    # 切回家庭成员 -> 午夜已放行，AV 依然 403
    assert client.post("/api/v1/auth/login", json={"username": "family_regular", "password": "kid12345"}).status_code == 200
    assert client.get("/api/v1/auth/me").json()["allowed_spaces"] == ["regular", "midnight"]
    assert client.get("/api/v1/dashboard?adult_mode=only").status_code == 200
    assert client.get("/api/v1/dashboard?adult_mode=av").status_code == 403
    assert admin_id != kid_id


# ---------------------------------------------------------------------------
# 3. 统一外部 Emby 角色切换与 AV 默认基本盘零丢账平滑切换
# ---------------------------------------------------------------------------
def test_v32_unified_emby_role_and_av_base_swap(monkeypatch, tmp_path: Path):
    TestSession, app = _make_isolated_env(monkeypatch, tmp_path)

    with TestSession() as s:
        admin = VlUser(
            username="super_steven",
            display_name="Steven",
            password_hash=_users.hash_password("admin1234"),
            role="super_admin",
            enabled=True,
        )
        s.add(admin)
        s.flush()
        grant_user_mode(s, admin.user_id, Space.REGULAR)
        grant_user_mode(s, admin.user_id, Space.MIDNIGHT)
        grant_user_mode(s, admin.user_id, Space.AV)

        src_a = Source(
            kind="emby",
            role=SourceRole.OWNED_MEDIA.value,
            default_sync_domain=SyncDomain.AV.value,
            name="飞牛AV老盘",
            base_url="http://192.168.31.24:8096",
            secret_ref="db:a",
            enabled=True,
            scan_enabled=True,
            playback_enabled=True,
            is_default_base=True,
            config_json={},
        )
        src_b = Source(
            kind="emby_provider",
            role=SourceRole.PROVIDER_STREAM.value,
            default_sync_domain=SyncDomain.AV.value,
            name="飞牛AV新盘",
            base_url="http://192.168.31.25:8096",
            secret_ref="db:b",
            enabled=True,
            scan_enabled=False,
            playback_enabled=True,
            is_default_base=False,
            config_json={},
        )
        s.add_all([src_a, src_b])
        s.commit()
        id_a, id_b = str(src_a.source_id), str(src_b.source_id)

    client = TestClient(app)
    assert client.post("/api/v1/auth/login", json={"username": "super_steven", "password": "admin1234"}).status_code == 200

    # 将新盘升级为 AV 默认基本盘 -> 旧盘自动退为非默认，不丢历史账本
    r_swap = client.post(
        f"/api/v1/sources/{id_b}/role",
        json={
            "role": "owned_media",
            "default_sync_domain": "av",
            "is_default_base": True,
            "enabled": True,
        },
    )
    assert r_swap.status_code == 200, r_swap.text

    with TestSession() as s:
        a_after = s.get(Source, uuid.UUID(id_a))
        b_after = s.get(Source, uuid.UUID(id_b))
        assert b_after is not None and b_after.is_default_base is True
        assert b_after.role == SourceRole.OWNED_MEDIA.value
        assert b_after.scan_enabled is True
        assert a_after is not None and a_after.is_default_base is False


# ---------------------------------------------------------------------------
# 4. 飞牛 AVDB HTTP+OAuth2 适配器（401 自动重登 + JavDB 告警透传 + 两轴交叉关联 + 推送）
# ---------------------------------------------------------------------------
def test_v32_avdb_client_relogin_and_two_axis_enrichment(monkeypatch, tmp_path: Path):
    TestSession, app = _make_isolated_env(monkeypatch, tmp_path)

    # 模拟 AVDB FastAPI 响应：首次携带过期 token 返回 401 -> 客户端自动重登一次成功
    call_log: list[str] = []

    orig_post = httpx.Client.post
    orig_request = httpx.Client.request

    def fake_request(self, method: str, url: str, **kwargs):
        url_str = str(url)
        if not url_str.startswith("http://avdb.local:8020"):
            return orig_request(self, method, url, **kwargs)
        call_log.append(f"{method} {url_str}")
        if url_str.endswith("/api/v1/users/login"):
            return httpx.Response(200, json={"code": 200, "data": {"access_token": "tok_fresh_1"}})
        auth = (kwargs.get("headers") or {}).get("Authorization", "")
        if auth == "Bearer tok_expired":
            return httpx.Response(401, json={"detail": "expired"})
        if url_str.endswith("/api/v1/javdb/account"):
            return httpx.Response(
                200,
                json={"data": {"logged_in": False, "message": "JavDB 登录已失效，订阅同步已暂停"}},
            )
        if "/api/v1/javdb/subscriptions/completed" in url_str:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "total": 1,
                        "items": [
                            {
                                "id": 99,
                                "movie_id": "m99",
                                "number": "SSIS-001",
                                "title": "本地已播完结片",
                                "active": False,
                                "require_cnsub": True,
                            }
                        ],
                    }
                },
            )
        if "/api/v1/javdb/subscriptions" in url_str and method == "GET":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "total": 2,
                        "has_next": False,
                        "items": [
                            {
                                "id": 101,
                                "movie_id": "m101",
                                "number": "ABP-123",
                                "title": "115 仅记账片",
                                "active": True,
                                "require_cnsub": True,
                            },
                            {
                                "id": 102,
                                "movie_id": "m102",
                                "number": "FC2-PPV-4567890",
                                "title": "尚未入账新片",
                                "active": True,
                                "require_cnsub": False,
                            },
                        ],
                    }
                },
            )
        if "/api/v1/javdb/subscriptions" in url_str and method == "POST":
            body = kwargs.get("json") or {}
            return httpx.Response(200, json={"code": 200, "data": {"number": body.get("number"), "active": True}})
        return httpx.Response(404, json={"detail": "not found"})

    def fake_post(self, url: str, **kw):
        if not str(url).startswith("http://avdb.local:8020"):
            return orig_post(self, url, **kw)
        return fake_request(self, "POST", url, **kw)

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    monkeypatch.setattr(httpx.Client, "request", fake_request)

    # A. 验证 401 自动重登一次
    cli = AvdbClient(base_url="http://avdb.local:8020", username="admin", password="secret", _access_token="tok_expired")
    acc = cli.get_javdb_account_status()
    assert acc["javdb_logged_in"] is False
    assert "JavDB" in acc["warning"]
    assert any(c.endswith("/api/v1/users/login") for c in call_log)

    # B. 在隔离库预置 2 条 VL AV 账本（1 条飞牛基本盘可播，1 条 115 仅记账）
    with TestSession() as s:
        admin = VlUser(
            username="super_steven",
            display_name="Steven",
            password_hash=_users.hash_password("admin1234"),
            role="super_admin",
            enabled=True,
        )
        s.add(admin)
        s.flush()
        grant_user_mode(s, admin.user_id, Space.REGULAR)
        grant_user_mode(s, admin.user_id, Space.MIDNIGHT)
        grant_user_mode(s, admin.user_id, Space.AV)

        w1 = Work(
            media_type="movie",
            canonical_title="SSIS-001",
            asset_status="owned",
            classification_state="av",
            primary_category="AV",
        )
        w2 = Work(
            media_type="movie",
            canonical_title="ABP-123",
            asset_status="intent_only",
            classification_state="av",
            primary_category="AV",
        )
        s.add_all([w1, w2])
        s.flush()
        s.add_all(
            [
                AvWorkMeta(
                    work_id=w1.work_id,
                    canonical_code="SSIS-001",
                    identity_track="strict_code",
                    primary_av_category="有码",
                    is_playable=True,
                ),
                AvWorkMeta(
                    work_id=w2.work_id,
                    canonical_code="ABP-123",
                    identity_track="strict_code",
                    primary_av_category="有码",
                    is_playable=False,
                ),
            ]
        )
        s.commit()

    client = TestClient(app)
    assert client.post("/api/v1/auth/login", json={"username": "super_steven", "password": "admin1234"}).status_code == 200

    # C. 保存 AVDB 配置（加密落库，不回显明文密码）
    r_cfg = client.post(
        "/api/v1/avdb/config",
        json={
            "base_url": "http://avdb.local:8020",
            "username": "admin",
            "password": "secret_password_never_echo",
            "enabled": True,
            "test_login": True,
        },
    )
    assert r_cfg.status_code == 200, r_cfg.text
    cfg_payload = r_cfg.json()["config"]
    assert cfg_payload["configured"] is True
    assert cfg_payload["has_password"] is True
    assert "secret_password_never_echo" not in r_cfg.text

    # D. 同步 AVDB 并验证两轴映射（owned_playable / ledger_only / untracked）与 JavDB 告警透传
    r_sync = client.post("/api/v1/avdb/subscriptions/sync")
    assert r_sync.status_code == 200, r_sync.text
    sync_data = r_sync.json()
    assert sync_data["counts"]["owned_playable"] == 1
    assert sync_data["counts"]["ledger_only"] == 1
    assert sync_data["counts"]["untracked"] == 1
    assert "JavDB" in (sync_data["javdb_account"].get("warning") or "")

    # 验证 sources 表中 AVDB 严格锁定为 integration + scan_enabled=False + playback_enabled=False
    with TestSession() as s:
        src = s.scalar(select(Source).where(Source.kind == "avdb"))
        assert src is not None
        assert src.role == SourceRole.INTEGRATION.value
        assert src.default_sync_domain == SyncDomain.AV.value
        assert src.scan_enabled is False
        assert src.playback_enabled is False

    # E. 推送新番号至 AVDB
    r_push = client.post(
        "/api/v1/avdb/subscriptions/push",
        json={"number": "IPX-888", "title": "新片推送测试", "require_cnsub": True},
    )
    assert r_push.status_code == 200, r_push.text
    assert r_push.json()["ok"] is True

    # F. 验证阶段二 AV 海报墙接口 /api/v1/works?adult_mode=av 返回 av_meta（绿标可播 vs 橙标 115 仅记账）与分轨筛选
    from app.services import perf_cache
    perf_cache.invalidate_all_read_caches()
    r_av_works = client.get("/api/v1/works?adult_mode=av&category=有码")
    assert r_av_works.status_code == 200, r_av_works.text
    av_items = r_av_works.json()["items"]
    by_code = {(it.get("av_meta") or {}).get("canonical_code"): it for it in av_items}
    assert "SSIS-001" in by_code and by_code["SSIS-001"]["av_meta"]["is_playable"] is True
    assert "ABP-123" in by_code and by_code["ABP-123"]["av_meta"]["is_playable"] is False

    # 验证作品详情接口返回 av_meta
    r_detail = client.get(f"/api/v1/works/{by_code['SSIS-001']['work_id']}")
    assert r_detail.status_code == 200
    assert r_detail.json()["av_meta"]["canonical_code"] == "SSIS-001"
    assert r_detail.json()["av_meta"]["is_playable"] is True

    # G. 验证 V3.4.1 午夜/AV 待审核独立分轨（常规纯净 0，午夜仅影视灰区，AV 仅 AV 待复核）
    with TestSession() as s:
        w_mid_p = Work(
            media_type="movie",
            canonical_title="午夜灰区待审片",
            asset_status="owned",
            classification_state="midnight",
            primary_category="午夜剧场",
            review_status="pending",
        )
        w_av_p = Work(
            media_type="movie",
            canonical_title="AV待审片",
            asset_status="intent_only",
            classification_state="av",
            primary_category="AV",
            review_status="pending",
        )
        s.add_all([w_mid_p, w_av_p])
        s.commit()
    perf_cache.invalidate_all_read_caches()

    assert client.get("/api/v1/dashboard?adult_mode=exclude").json()["totals"]["pending_review"] == 0
    assert client.get("/api/v1/dashboard?adult_mode=only").json()["totals"]["pending_review"] == 1
    assert client.get("/api/v1/dashboard?adult_mode=av").json()["totals"]["pending_review"] == 1
    assert client.get("/api/v1/works?adult_mode=exclude&category=待审核").json()["items"] == []
    mid_titles = [x["title"] for x in client.get("/api/v1/works?adult_mode=only&category=待审核").json()["items"]]
    av_titles = [x["title"] for x in client.get("/api/v1/works?adult_mode=av&category=待审核").json()["items"]]
    assert mid_titles == ["午夜灰区待审片"]
    assert av_titles == ["AV待审片"]

    # H. 验证 V3.4.3 AV 6 一级分类树、仅看中字、本地女优搜索与洗版隐藏有码开关
    av_dash = client.get("/api/v1/dashboard?adult_mode=av").json()
    top_names = [c["name"] for c in av_dash["top_categories"]]
    assert top_names == ["日系 AV", "国产成人", "主播直播", "欧美成人", "里番动漫", "特色专区"]
    jp_subs = [ch["name"] for ch in av_dash["top_categories"][0]["children"]]
    assert {"中文字幕", "有码", "无码破解", "日系素人", "FC2"}.issubset(set(jp_subs))
    streamer_subs = [ch["name"] for ch in av_dash["top_categories"][2]["children"]]
    assert streamer_subs == ["中文主播", "韩国 BJ", "欧美主播"]

    # 给 SSIS-001 加女优 + 中字 + 无码破解双版，验证本地女优检索、仅看中字与洗版隐藏有码
    with TestSession() as s:
        m1 = s.scalar(select(AvWorkMeta).where(AvWorkMeta.canonical_code == "SSIS-001"))
        assert m1 is not None
        m1.has_zh_sub = True
        m1.actresses = ["三上悠亚"]
        m1.version_categories = ["有码", "无码破解"]
        s.commit()
    perf_cache.invalidate_all_read_caches()

    r_zh = client.get("/api/v1/works?adult_mode=av&only_zh_sub=true")
    assert r_zh.status_code == 200
    assert [x["title"] for x in r_zh.json()["items"]] == ["SSIS-001"]

    r_act = client.get("/api/v1/persons/search?q=三上&adult_mode=av")
    assert r_act.status_code == 200
    assert any(it["name"] == "三上悠亚" and it["source"] == "av_local" for it in r_act.json()["items"])

    # 开启同号洗版隐藏有码 -> SSIS-001（含无码破解）从「有码」隐藏，ABP-123（仅有码）仍在
    assert client.post("/api/v1/settings/av-display", json={"hide_censored_after_cracked": True}).status_code == 200
    assert client.get("/api/v1/settings/av-display").json()["hide_censored_after_cracked"] is True
    r_cens = client.get("/api/v1/works?adult_mode=av&category=有码")
    assert [x["title"] for x in r_cens.json()["items"]] == ["ABP-123"]

    # 关闭恢复双版并存
    assert client.post("/api/v1/settings/av-display", json={"hide_censored_after_cracked": False}).status_code == 200
    r_cens2 = client.get("/api/v1/works?adult_mode=av&category=有码")
    assert set(x["title"] for x in r_cens2.json()["items"]) == {"SSIS-001", "ABP-123"}
