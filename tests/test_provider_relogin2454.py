# -*- coding: utf-8 -*-
"""v2.4.54 供源密码加密存储 + 重新登录 + 401 自动重登。"""
import os
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.connectors.emby import EmbyAuthError, EmbyConnector
from app.db.session import Session, init_db
from app.models.schema import Source
from app.services import provider_credentials as pc


def _mk_source(name):
    init_db()
    with Session() as s:
        old = s.query(Source).filter_by(name=name).first()
        if old:
            s.delete(old)
            s.commit()
        src = Source(
            kind="emby_provider", name=name, base_url="https://example.invalid",
            enabled=True,
            config_json={
                "access_token": "old-token", "user_id": "uid-old", "username": "TheOne",
                "provider_enabled": True, "provider_priority": 40,
                "lines": [{"id": "l1", "url": "https://example.invalid", "enabled": True, "name": "主线路"}],
            },
        )
        s.add(src)
        s.commit()
        return str(src.source_id)


def _cfg(sid):
    import uuid

    with Session() as s:
        return dict(s.get(Source, uuid.UUID(sid)).config_json or {})


def test_encrypt_decrypt_and_key_perms():
    enc = pc.encrypt_password("s3cret-pw")
    assert enc != "s3cret-pw" and "s3cret-pw" not in enc
    assert pc.decrypt_password(enc) == "s3cret-pw"
    key = Path(os.environ["VL_SECRET_DIR"]) / "provider-password.key"
    assert key.exists()
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert stat.S_IMODE(key.parent.stat().st_mode) == 0o700


def test_relogin_success_preserves_and_stores(monkeypatch):
    sid = _mk_source("重登测试服2454")
    monkeypatch.setattr(
        EmbyConnector, "authenticate_by_name",
        staticmethod(lambda host, username, password="", timeout=20.0, **kw: ("new-token", "uid-new", "MDL")),
    )
    res = pc.relogin_source(sid, "my-pw")
    assert res["ok"] and res["token"] == "new-token"
    cfg = _cfg(sid)
    assert cfg["access_token"] == "new-token" and cfg["user_id"] == "uid-new"
    assert cfg["provider_priority"] == 40 and cfg["lines"][0]["name"] == "主线路"
    assert pc.has_saved_password(cfg) and "my-pw" not in str(cfg)
    assert pc.decrypt_password(cfg["password_enc"]) == "my-pw"


def test_relogin_failure_keeps_old_token(monkeypatch):
    sid = _mk_source("重登失败服2454")

    def _deny(host, username, password="", timeout=20.0, **kw):
        raise EmbyAuthError("HTTP 401", status_code=401)

    monkeypatch.setattr(EmbyConnector, "authenticate_by_name", staticmethod(_deny))
    try:
        pc.relogin_source(sid, "wrong-pw")
        raise AssertionError("should fail")
    except pc.ReloginError as exc:
        assert exc.status_code == 401
    cfg = _cfg(sid)
    assert cfg["access_token"] == "old-token"
    assert not pc.has_saved_password(cfg)


def test_auto_relogin_and_cooldown(monkeypatch):
    sid = _mk_source("自动重登服2454")
    calls = {"n": 0}

    def _ok(host, username, password="", timeout=20.0, **kw):
        calls["n"] += 1
        assert password == "saved-pw"
        return ("auto-token", "uid-auto", "MDL")

    monkeypatch.setattr(EmbyConnector, "authenticate_by_name", staticmethod(_ok))
    # 先手动存密码
    pc.relogin_source(sid, "saved-pw")
    assert calls["n"] == 1
    # token 再失效：自动重登成功
    res = pc.auto_relogin_on_auth(sid, failed_token="auto-token")
    assert res and res["token"] == "auto-token" and calls["n"] == 2
    # 已被别人换好 token：不重复登录
    res2 = pc.auto_relogin_on_auth(sid, failed_token="stale-token")
    assert res2 and res2.get("already_renewed") and calls["n"] == 2
    # 清密码后自动重登不可用
    assert pc.clear_saved_password(sid) is True
    assert pc.auto_relogin_on_auth(sid, failed_token="auto-token") is None


def test_auto_relogin_failure_cooldown(monkeypatch):
    sid = _mk_source("自动重登失败服2454")
    calls = {"n": 0}

    def _deny(host, username, password="", timeout=20.0, **kw):
        calls["n"] += 1
        raise EmbyAuthError("HTTP 401", status_code=401)

    monkeypatch.setattr(EmbyConnector, "authenticate_by_name", staticmethod(_deny))
    # 手动存入密码（绕过登录校验直接写密文，模拟密码已变更）
    import uuid

    with Session() as s:
        src = s.get(Source, uuid.UUID(sid))
        cfg = dict(src.config_json or {})
        cfg["password_enc"] = pc.encrypt_password("old-pw")
        src.config_json = cfg
        s.commit()
    assert pc.auto_relogin_on_auth(sid, failed_token="old-token") is None
    assert calls["n"] == 1
    # 冷却期内不重复自动登录，防狂刷
    assert pc.auto_relogin_on_auth(sid, failed_token="old-token") is None
    assert calls["n"] == 1
    assert _cfg(sid)["access_token"] == "old-token"
