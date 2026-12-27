"""M1 安全隔离、分空间独立账密、自定义路径与零容忍越权负向测试矩阵。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from app.domain.auth.authorize import (
    AuthorizationError,
    GrantRecord,
    authorize,
    narrow_web_space,
)
from app.domain.auth.revocation import scoped_cache_key
from app.domain.auth.space_routes import SpaceRouteConfig, validate_custom_slug
from app.domain.auth.sync_domain import (
    assert_sync_domain_allows_space,
    assert_trakt_allowed,
    resolve_library_sync_domain,
)
from app.domain.types import Action, AuthContext, CredentialType, Space, SyncDomain

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"


# ---------------------------------------------------------------------------
# 1. Alembic 0001 -> 0004 -> downgrade -> upgrade 幂等性
# ---------------------------------------------------------------------------
def test_m1_alembic_0004_upgrade_downgrade_idempotent(tmp_path: Path):
    db_file = tmp_path / "m1_alembic.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_file}"

    for args in (
        ["-m", "alembic", "upgrade", "head"],
        ["-m", "alembic", "downgrade", "0003"],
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
    assert {"user_mode_grants", "api_tokens", "admin_tokens"}.issubset(tables)

    grant_cols = {c["name"] for c in insp.get_columns("user_mode_grants")}
    assert {"login_alias", "space_password_hash", "space_permission_version"}.issubset(grant_cols)
    src_cols = {c["name"] for c in insp.get_columns("sources")}
    assert {"role", "default_sync_domain"}.issubset(src_cols)
    lib_cols = {c["name"] for c in insp.get_columns("source_libraries")}
    assert "sync_domain" in lib_cols
    eng.dispose()


# ---------------------------------------------------------------------------
# 2. 纯领域 7 步 authorize() 与 sync_domain / Trakt / 自定义路径不变量
# ---------------------------------------------------------------------------
def test_m1_domain_authorize_matrix():
    uid = str(uuid.uuid4())
    reg_ctx = AuthContext(user_id=uid, cred_type=CredentialType.CLIENT_SESSION, mode_scope=Space.REGULAR, permission_version=2)
    adm_ctx = AuthContext(user_id=uid, cred_type=CredentialType.ADMIN_TOKEN, mode_scope=None, permission_version=2)
    reg_grant = GrantRecord(user_id=uid, mode=Space.REGULAR)

    # 正常放行
    authorize(reg_ctx, requested_mode=Space.REGULAR, action=Action.PLAY, grant=reg_grant, current_permission_version=2, resource_space=Space.REGULAR)
    authorize(adm_ctx, requested_mode=None, action=Action.ADMIN, current_permission_version=2)

    # 无凭据 / 过期水位 -> 401
    with pytest.raises(AuthorizationError) as e:
        authorize(None, requested_mode=Space.REGULAR, action=Action.READ)
    assert e.value.status_code == 401
    with pytest.raises(AuthorizationError) as e:
        authorize(reg_ctx, requested_mode=Space.REGULAR, action=Action.READ, grant=reg_grant, current_permission_version=3)
    assert e.value.status_code == 401

    # AdminToken 禁播 -> 403；Client 禁管理 -> 403
    for act in (Action.READ, Action.PLAY, Action.WRITE_STATE):
        with pytest.raises(AuthorizationError) as e:
            authorize(adm_ctx, requested_mode=Space.REGULAR, action=act, current_permission_version=2)
        assert e.value.status_code == 403
    with pytest.raises(AuthorizationError) as e:
        authorize(reg_ctx, requested_mode=Space.REGULAR, action=Action.ADMIN, grant=reg_grant, current_permission_version=2)
    assert e.value.status_code == 403

    # 跨空间换前缀 / 跨空间资源 ID -> 404
    for bad_space in (Space.MIDNIGHT, Space.AV):
        with pytest.raises(AuthorizationError) as e:
            authorize(reg_ctx, requested_mode=bad_space, action=Action.READ, grant=reg_grant, current_permission_version=2)
        assert e.value.status_code == 404
        with pytest.raises(AuthorizationError) as e:
            authorize(reg_ctx, requested_mode=Space.REGULAR, action=Action.READ, grant=reg_grant, current_permission_version=2, resource_space=bad_space)
        assert e.value.status_code == 404

    # Web adult_mode 禁止扩围 / all / full
    assert narrow_web_space(Space.REGULAR, "exclude") == Space.REGULAR
    for bad_param in ("all", "full", "only", "midnight", "av"):
        with pytest.raises(AuthorizationError) as e:
            narrow_web_space(Space.REGULAR, bad_param)
        assert e.value.status_code == 403


def test_m1_sync_domain_trakt_and_custom_slugs():
    assert resolve_library_sync_domain("film", "av") == SyncDomain.AV
    assert resolve_library_sync_domain("film", None) == SyncDomain.FILM
    assert resolve_library_sync_domain("film", "unknown_junk") == SyncDomain.IGNORE

    assert_sync_domain_allows_space(SyncDomain.FILM, Space.REGULAR)
    assert_sync_domain_allows_space(SyncDomain.FILM, Space.MIDNIGHT)
    assert_sync_domain_allows_space(SyncDomain.AV, Space.AV)
    with pytest.raises(ValueError):
        assert_sync_domain_allows_space(SyncDomain.AV, Space.REGULAR)
    with pytest.raises(ValueError):
        assert_sync_domain_allows_space(SyncDomain.FILM, Space.AV)

    assert_trakt_allowed(Space.REGULAR)
    assert_trakt_allowed(Space.MIDNIGHT)
    with pytest.raises(PermissionError):
        assert_trakt_allowed(Space.AV)

    assert scoped_cache_key(Space.REGULAR, "u1", 3, "views") == "regular:u1:pv3:views"

    # 自定义隐蔽路径 + 关闭默认前缀
    cfg = SpaceRouteConfig(
        custom_slugs={Space.MIDNIGHT: "m-9x4k", Space.AV: "v-7p2q"},
        hide_default_for=frozenset({Space.MIDNIGHT, Space.AV}),
    )
    assert cfg.match_path("/m-9x4k/System/Info/Public") == (Space.MIDNIGHT, "/System/Info/Public")
    assert cfg.match_path("/v-7p2q/Users/AuthenticateByName") == (Space.AV, "/Users/AuthenticateByName")
    assert cfg.match_path("/midnight/System/Info/Public") is None
    assert cfg.match_path("/AV/System/Info/Public") is None
    assert cfg.match_path("/regular/System/Info/Public") == (Space.REGULAR, "/System/Info/Public")

    for bad in ("full", "emby", "api", "a"):
        with pytest.raises(ValueError):
            validate_custom_slug(bad)


# ---------------------------------------------------------------------------
# 3. 端到端网关越权、分空间独立账密与跨空间字幕/图片/路径隔离
# ---------------------------------------------------------------------------
@pytest.fixture()
def isolated_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """在独立临时 SQLite 库上隔离测试 FastAPI 应用，绝不触碰任何外部库。"""
    db_file = tmp_path / "m1_e2e.db"
    poster_dir = tmp_path / "posters"
    poster_dir.mkdir(parents=True, exist_ok=True)

    from app.core import config
    from app.db import session as db_sess
    from app.models.schema import Base, ResourceVersion, Source, VlUser, Work
    from app.services import users as _users
    from app.infra import auth_store

    eng = create_engine(f"sqlite:///{db_file}", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    TestSession = sessionmaker(bind=eng, expire_on_commit=False)

    # 隔离替换 Session 与海报目录，清空全局内存缓存
    monkeypatch.setattr(db_sess, "engine", eng)
    monkeypatch.setattr(db_sess, "Session", TestSession)
    monkeypatch.setattr(config, "POSTER_DIR", poster_dir)
    monkeypatch.setattr(config, "API_TOKEN", "")

    import app.main as main_mod
    import app.emby_server.router as emby_router_mod

    monkeypatch.setattr(main_mod, "Session", TestSession)
    monkeypatch.setattr(emby_router_mod, "Session", TestSession)
    main_mod.UserContextMiddleware._admin_cache.update(at=0.0, user=None, epoch=-1)
    _users.bump_admin_cache_epoch()

    # 准备测试数据：超管（三空间独立账密与别名）、客厅专用号（仅 regular）、三空间各 1 部作品 + 午夜字幕源
    with TestSession() as s:
        admin = VlUser(
            username="TheOne",
            display_name="TheOne",
            password_hash=_users.hash_password("RegPass#2026"),
            role="super_admin",
            enabled=True,
            permission_version=1,
        )
        living = VlUser(
            username="livingroom",
            display_name="客厅电视",
            password_hash=_users.hash_password("TvPass#2026"),
            role="user",
            enabled=True,
            permission_version=1,
        )
        s.add_all([admin, living])
        s.flush()

        # 超管：常规用 TheOne + RegPass#2026；午夜用独立别名 TheOne_Mid + MidPass#2026；AV 用独立别名 TheOne_AV + AvPass#2026
        auth_store.grant_user_mode(s, admin.user_id, Space.REGULAR, space_password="RegPass#2026")
        auth_store.grant_user_mode(s, admin.user_id, Space.MIDNIGHT, login_alias="TheOne_Mid", space_password="MidPass#2026")
        auth_store.grant_user_mode(s, admin.user_id, Space.AV, login_alias="TheOne_AV", space_password="AvPass#2026")

        # 客厅号：仅授权 regular
        auth_store.grant_user_mode(s, living.user_id, Space.REGULAR)

        src = Source(name="TestBase", kind="emby", base_url="http://127.0.0.1:9", role="owned_media", default_sync_domain="film")
        s.add(src)
        s.flush()

        w_reg = Work(
            media_type="movie",
            canonical_title="常规电影样本",
            primary_category="华语电影",
            classification_state="normal",
            review_status="confirmed",
        )
        w_mid = Work(
            media_type="movie",
            canonical_title="午夜剧场样本",
            primary_category="午夜剧场",
            classification_state="midnight",
            review_status="confirmed",
        )
        w_av = Work(
            media_type="movie",
            canonical_title="SSIS-123",
            primary_category="AV",
            classification_state="av",
            review_status="confirmed",
        )
        s.add_all([w_reg, w_mid, w_av])
        s.flush()

        # 写入常规作品本地海报文件，用于校验 Cache-Control: private + Vary
        (poster_dir / f"{w_reg.work_id}_primary.jpg").write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")
        (poster_dir / f"{w_mid.work_id}_primary.jpg").write_bytes(b"\xff\xd8\xff\xe0MIDJPEG")

        rv_mid = ResourceVersion(
            work_id=w_mid.work_id,
            source_id=src.source_id,
            emby_item_id="mid_emby_1",
            media_source_id="msid_mid_secret_001",
            availability="current",
        )
        s.add(rv_mid)
        s.flush()

        _, admin_tok = auth_store.issue_admin_token(s, admin, purpose="ops")
        _, reg_api_tok = auth_store.issue_api_token(s, admin, Space.REGULAR, purpose="reg-script")

        data = {
            "admin_id": admin.user_id,
            "living_id": living.user_id,
            "w_reg_hex": w_reg.work_id.hex,
            "w_mid_hex": w_mid.work_id.hex,
            "w_av_hex": w_av.work_id.hex,
            "rv_mid_local_msid": f"local_{rv_mid.resource_id.hex}",
            "rv_mid_msid": rv_mid.media_source_id,
            "admin_tok": admin_tok,
            "reg_api_tok": reg_api_tok,
            "Session": TestSession,
        }
        s.commit()

    client = TestClient(main_mod.app, raise_server_exceptions=False)
    yield client, data
    eng.dispose()


def test_m1_e2e_three_spaces_independent_credentials_and_isolation(isolated_app, monkeypatch: pytest.MonkeyPatch):
    client, data = isolated_app
    from app.infra import auth_store

    # 1. 三空间独立 ServerId，绝不串客户端缓存
    r_pub_reg = client.get("/regular/System/Info/Public")
    r_pub_mid = client.get("/midnight/System/Info/Public")
    r_pub_av = client.get("/AV/System/Info/Public")
    assert r_pub_reg.status_code == 200
    assert r_pub_mid.status_code == 200
    assert r_pub_av.status_code == 200
    sids = {r_pub_reg.json()["Id"], r_pub_mid.json()["Id"], r_pub_av.json()["Id"]}
    assert len(sids) == 3, "三个空间必须返回完全不同的 ServerId"
    assert "AV" in r_pub_av.json()["ServerName"]

    # 2. 分空间独立账密与别名校验（彻底防常规账密穿透午夜/AV）
    # 拿常规账密登午夜 -> 401
    assert client.post("/midnight/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": "RegPass#2026"}).status_code == 401
    # 拿主用户名 + 午夜密码登午夜（已设 login_alias=TheOne_Mid）-> 401
    assert client.post("/midnight/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": "MidPass#2026"}).status_code == 401
    # 客厅号（仅 regular 授权）登午夜与 AV -> 401
    assert client.post("/midnight/Users/AuthenticateByName", json={"Username": "livingroom", "Pw": "TvPass#2026"}).status_code == 401
    assert client.post("/AV/Users/AuthenticateByName", json={"Username": "livingroom", "Pw": "TvPass#2026"}).status_code == 401
    # 客厅号登常规 -> 200
    r_tv = client.post("/regular/Users/AuthenticateByName", json={"Username": "livingroom", "Pw": "TvPass#2026"})
    assert r_tv.status_code == 200
    tv_tok = r_tv.json()["AccessToken"]

    # 超管三空间分别用各自独立账密登录 -> 200
    reg_tok = client.post("/regular/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": "RegPass#2026"}).json()["AccessToken"]
    mid_tok = client.post("/midnight/Users/AuthenticateByName", json={"Username": "TheOne_Mid", "Pw": "MidPass#2026"}).json()["AccessToken"]
    av_tok = client.post("/AV/Users/AuthenticateByName", json={"Username": "TheOne_AV", "Pw": "AvPass#2026"}).json()["AccessToken"]

    # 3. 改路径穿透测试（用户最担心场景）：拿常规 Token 改路径直访 /midnight 或 /AV -> 404！
    assert client.get("/regular/System/Info", headers={"X-Emby-Token": reg_tok}).status_code == 200
    assert client.get("/midnight/System/Info", headers={"X-Emby-Token": reg_tok}).status_code == 404
    assert client.get("/AV/System/Info", headers={"X-Emby-Token": reg_tok}).status_code == 404
    assert client.get("/midnight/System/Info", headers={"X-Emby-Token": tv_tok}).status_code == 404
    assert client.get("/regular/System/Info", headers={"X-Emby-Token": mid_tok}).status_code == 404
    assert client.get("/regular/System/Info", headers={"X-Emby-Token": av_tok}).status_code == 404

    # 4. 跨空间字幕流漏洞（原 router.py L6158）彻底封死 -> 404！
    assert client.get(
        f"/regular/Videos/{data['w_mid_hex']}/{data['rv_mid_local_msid']}/Subtitles/0/Stream.srt",
        headers={"X-Emby-Token": reg_tok},
    ).status_code == 404
    # 即使伪造常规 item_id + 午夜 media_source_id，反查 ResourceVersion -> Work 同样拦截 404！
    assert client.get(
        f"/regular/Videos/{data['w_reg_hex']}/{data['rv_mid_msid']}/Subtitles/0/Stream.srt",
        headers={"X-Emby-Token": reg_tok},
    ).status_code == 404

    # 5. 图片跨空间隔离 + Cache-Control: private + Vary（严禁 public）
    r_img_ok = client.get(
        f"/regular/Items/{data['w_reg_hex']}/Images/Primary?raw=1",
        headers={"X-Emby-Token": reg_tok},
    )
    assert r_img_ok.status_code == 200
    cc = r_img_ok.headers.get("cache-control", "").lower()
    assert "private" in cc and "public" not in cc
    assert "authorization" in r_img_ok.headers.get("vary", "").lower()

    # 常规 Token 直访午夜图片（无论走 /regular 还是换前缀走 /midnight）一律 404
    assert client.get(
        f"/regular/Items/{data['w_mid_hex']}/Images/Primary?raw=1",
        headers={"X-Emby-Token": reg_tok},
    ).status_code == 404
    assert client.get(
        f"/midnight/Items/{data['w_mid_hex']}/Images/Primary?raw=1",
        headers={"X-Emby-Token": reg_tok},
    ).status_code == 404

    # 6. AdminToken 禁播 -> 403；空间 ApiToken 禁调管理接口 -> 403
    assert client.get("/regular/System/Info", headers={"X-Emby-Token": data["admin_tok"]}).status_code == 403
    assert client.get("/api/v1/users", headers={"Authorization": f"Bearer {data['reg_api_tok']}"}).status_code == 403

    # 7. 修改午夜锁密码：立即只踢旧午夜 Token（401），客厅常规 Token 完全不受影响（200）！
    with data["Session"]() as s:
        auth_store.set_space_lock(s, data["admin_id"], Space.MIDNIGHT, password="NewMidPass#999")
        s.commit()
    assert client.get("/midnight/System/Info", headers={"X-Emby-Token": mid_tok}).status_code == 401
    assert client.get("/regular/System/Info", headers={"X-Emby-Token": reg_tok}).status_code == 200
    assert client.get("/AV/System/Info", headers={"X-Emby-Token": av_tok}).status_code == 200

    # 用新密码重登午夜成功，旧密码失败
    assert client.post("/midnight/Users/AuthenticateByName", json={"Username": "TheOne_Mid", "Pw": "MidPass#2026"}).status_code == 401
    assert client.post("/midnight/Users/AuthenticateByName", json={"Username": "TheOne_Mid", "Pw": "NewMidPass#999"}).status_code == 200

    # 8. /full 停用过渡门禁（无论有无 Token 均返回完全一致 410，零侧信道）
    monkeypatch.setenv("VL_DISABLE_FULL_MODE", "1")
    r_full_anon = client.get("/full/System/Info")
    r_full_tok = client.get("/全库/System/Info", headers={"X-Emby-Token": reg_tok})
    assert r_full_anon.status_code == 410
    assert r_full_tok.status_code == 410
    assert r_full_anon.json() == r_full_tok.json()
    assert r_full_anon.json()["code"] == "FULL_MODE_DEPRECATED"

    # 无前缀旧地址继续返回 410
    assert client.get("/System/Info").status_code == 410

    # 9. 自定义隐蔽路径（隐藏默认 /midnight 与 /AV 前缀）
    monkeypatch.setenv(
        "VL_SPACE_PATHS",
        json.dumps({"midnight": "m-9x4k", "av": "v-7p2q", "hide_default": ["midnight", "av"]}),
    )
    assert client.get("/m-9x4k/System/Info/Public").status_code == 200
    assert client.get("/v-7p2q/System/Info/Public").status_code == 200
    assert client.get("/midnight/System/Info/Public").status_code == 404
    assert client.get("/AV/System/Info/Public").status_code == 404
