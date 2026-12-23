"""后续项 2+4：首次安装一次性 token 防抢占 + 封面生僻字回退。

2：向导窗口内未带 token 401、带对 token 放行、错 token 401、已登录
管理员免填、存量实例（窗口关）不查 token、完成销毁、过期重启换发、
env 预置 token、尝试过多 429、状态不回显 token。
4：保留全字体，生僻字不豆腐（掩码 != .notdef）、衬线子集外整题回退
黑体、无字形极罕见字换「·」、含生僻字标题封面可渲染。
"""
import hashlib
import time
import types

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.v1 import setup_routes as sr
from app.core import config
from app.models.schema import AppState, Base, Work
from app.services import users as users_svc
from app.services.cover_generator import (
    _char_covered, _load_font, _load_serif, render_collection_cover_bytes,
    sanitize_cover_text,
)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    maker = sessionmaker(bind=e, expire_on_commit=False)
    monkeypatch.setattr(sr, "Session", maker)
    monkeypatch.setattr(sr, "apply_runtime_config", lambda: None)
    monkeypatch.setattr(config, "SECRET_DIR", tmp_path)
    monkeypatch.delenv("VL_SETUP_TOKEN", raising=False)
    sr._token_failures.clear()
    monkeypatch.setattr(users_svc, "current_user", lambda: None)
    return maker, tmp_path


def _req(token="", auth_ok=False, ip="192.168.1.50"):
    headers = {"x-setup-token": token} if token else {}
    return types.SimpleNamespace(
        headers=headers, query_params={}, scope={"vl_auth_ok": auth_ok},
        client=types.SimpleNamespace(host=ip))


def _issued_token(tmp_path):
    return (tmp_path / "setup-token.txt").read_text().strip()


def test_wizard_requires_token_and_accepts_issued(env):
    maker, tmp_path = env
    with pytest.raises(HTTPException) as ei:
        sr.require_setup_admin(_req())
    assert ei.value.status_code == 401
    token = _issued_token(tmp_path)
    assert len(token) >= 24
    # 库里只存哈希，不存明文
    with maker() as s:
        rec = s.get(AppState, sr.TOKEN_KEY).value
    assert rec["hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(rec)
    sr.require_setup_admin(_req(token))  # 带对放行
    with pytest.raises(HTTPException) as ei:
        sr.require_setup_admin(_req("wrong-token-value"))
    assert ei.value.status_code == 401


def test_status_reports_required_without_leaking_token(env):
    maker, tmp_path = env
    st = sr._state()
    assert st["needs_setup"] and st["setup_token_required"]
    assert not st["setup_token_expired"]
    assert _issued_token(tmp_path) not in str(st)


def test_logged_in_admin_bypasses_token(env, monkeypatch):
    monkeypatch.setattr(users_svc, "current_user",
                        lambda: {"role": "super_admin"})
    sr.require_setup_admin(_req(auth_ok=True))  # 无 token 也放行


def test_trusted_super_without_login_still_needs_token(env, monkeypatch):
    # 内网免登：current_user 是超级管理员但 vl_auth_ok=False，仍须 token
    monkeypatch.setattr(users_svc, "current_user",
                        lambda: {"role": "super_admin"})
    with pytest.raises(HTTPException) as ei:
        sr.require_setup_admin(_req(auth_ok=False))
    assert ei.value.status_code == 401


def test_normal_user_forbidden(env, monkeypatch):
    monkeypatch.setattr(users_svc, "current_user", lambda: {"role": "user"})
    with pytest.raises(HTTPException) as ei:
        sr.require_setup_admin(_req(auth_ok=True))
    assert ei.value.status_code == 403


def test_existing_instance_unaffected(env, monkeypatch):
    maker, tmp_path = env
    with maker() as s:  # 存量：向导已完成
        s.merge(AppState(key=sr.STATE_KEY, value={"completed": True}))
        s.commit()
    # 窗口关后走 require_admin：未登录 401 且不生成 token 文件
    with pytest.raises(HTTPException) as ei:
        sr.require_setup_admin(_req())
    assert ei.value.status_code == 401
    assert not (tmp_path / "setup-token.txt").exists()
    assert not sr._state()["setup_token_required"]


def test_destroy_on_complete(env):
    maker, tmp_path = env
    sr.require_setup_admin(_req(_issued_token_after(env)))
    sr._destroy_setup_token()
    assert not (tmp_path / "setup-token.txt").exists()
    with maker() as s:
        assert s.get(AppState, sr.TOKEN_KEY) is None


def _issued_token_after(env):
    maker, tmp_path = env
    sr._setup_token_record()
    return _issued_token(tmp_path)


def test_expired_token_reissued_after_restart(env, monkeypatch):
    maker, tmp_path = env
    old = _issued_token_after(env)
    with maker() as s:  # 造过期记录（创建时间在本进程启动前）
        rec = dict(s.get(AppState, sr.TOKEN_KEY).value)
        rec["created_at"] = sr._PROCESS_STARTED_AT - 100
        rec["expires_at"] = time.time() - 1
        s.merge(AppState(key=sr.TOKEN_KEY, value=rec))
        s.commit()
    sr.require_setup_admin(_req(_issued_token_after(env)))  # 换发后新 token 可用
    assert _issued_token(tmp_path) != old
    with pytest.raises(HTTPException):
        sr.require_setup_admin(_req(old))


def test_env_preset_token(env, monkeypatch):
    maker, tmp_path = env
    monkeypatch.setenv("VL_SETUP_TOKEN", "preset-token-123456")
    sr.require_setup_admin(_req("preset-token-123456"))
    assert not (tmp_path / "setup-token.txt").exists()  # 不落文件
    with pytest.raises(HTTPException):
        sr.require_setup_admin(_req("nope-nope-nope-nope"))


def test_rate_limit(env):
    _issued_token_after(env)
    for _ in range(sr._TOKEN_FAIL_LIMIT):
        with pytest.raises(HTTPException):
            sr.require_setup_admin(_req("bad", ip="192.168.1.99"))
    with pytest.raises(HTTPException) as ei:
        sr.require_setup_admin(_req("bad", ip="192.168.1.99"))
    assert ei.value.status_code == 429


# ---- 4：字体生僻字回退（保留全字体） ----

RARE = "玥祎璟龘爨麤鱻灥尛孖嘦嫐巭镸齉䶮珏玊"


def test_rare_chars_covered_by_full_font_no_tofu():
    f = _load_font(48, weight=900)
    notdef = bytes(f.getmask("\uffff"))
    for ch in RARE:
        assert _char_covered(ch), ch
        assert bytes(f.getmask(ch)) != notdef, ch
    assert sanitize_cover_text(f"人物 · {RARE}") == f"人物 · {RARE}"


def test_serif_subset_falls_back_to_sans_for_rare():
    # 衬线子集只有 236 字：含生僻字整题回退黑体全字体
    f = _load_serif(48, "龘")
    assert "Sans" in f.getname()[0]
    notdef = bytes(f.getmask("\uffff"))
    assert bytes(f.getmask("龘")) != notdef


def test_uncovered_ext_b_char_replaced_not_tofu():
    assert not _char_covered("\U00020000")  # 扩展 B，全字体无字形
    assert sanitize_cover_text("片单\U00020000精选") == "片单·精选"


def test_cover_with_rare_title_renders():
    data = render_collection_cover_bytes(
        f"人物收藏 · {RARE[:6]}", 12, [], smart_key="person")
    assert data[:2] == b"\xff\xd8" and len(data) > 5000  # JPEG
