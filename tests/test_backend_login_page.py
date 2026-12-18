"""后台登录页口径：超级管理员设密码内网也输密码，没设密码内网自动进入。"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("DATABASE_URL", "sqlite://")

INDEX = (ROOT / "backend/app/static/index.html").read_text()
MAIN = (ROOT / "backend/app/main.py").read_text()
ROUTES = (ROOT / "backend/app/api/v1/routes.py").read_text()
SECURITY = (ROOT / "backend/app/core/security.py").read_text()


def test_login_page_gate():
    assert 'id="loginPage"' in INDEX
    assert '请用自己的账号登录后台' in INDEX
    assert 'id="appLayout" style="visibility:hidden"' in INDEX
    assert 'showLoginPage()' in INDEX and 'bootBackend()' in INDEX


def test_super_password_rule_static():
    # 无密码自动进入，不再点免登按钮；设密码停登录页输密码
    assert 'superTrustedBox' not in INDEX
    assert 'vl_super_trusted_entered' not in INDEX
    assert '_authInfo.explicit_session||_authInfo.trusted_super_available' in INDEX
    assert 'super_has_password' in INDEX and 'super_username' in INDEX
    assert 'password_required' in MAIN
    assert 'vl_trusted_super_available' in MAIN
    assert 'trusted_super_available = not super_has_password' in MAIN
    assert 'super_has_password' in ROUTES and 'login_required' in ROUTES
    # 内网本身不再放行接口，只有无密码自动进入才放行
    assert '_trusted_super_ok(request)' in SECURITY
    users_src = (ROOT / "backend/app/services/users.py").read_text()
    runtime_src = (ROOT / "backend/app/services/runtime_config.py").read_text()
    assert 'def bump_admin_cache_epoch' in users_src
    assert 'bump_admin_cache_epoch()' in ROUTES
    assert 'bump_admin_cache_epoch()' in runtime_src
    assert 'or is_trusted_request(request)' not in SECURITY


def test_middleware_password_required_vs_auto_enter():
    from app.main import UserContextMiddleware

    async def run(has_password):
        captured = {}

        async def inner(scope, receive, send):
            captured.update(scope)

        mw = UserContextMiddleware(inner)
        mw._admin = lambda: {
            "user_id": "00000000-0000-0000-0000-000000000001",
            "username": "TheOne", "display_name": "TheOne",
            "role": "super_admin", "enabled": True,
            "has_password": has_password,
        }
        scope = {"type": "http", "method": "GET", "path": "/api/v1/auth/me",
                 "headers": [], "client": ("192.168.31.50", 12345),
                 "query_string": b"", "scheme": "http", "server": ("test", 80)}

        async def receive():
            return {"type": "http.request"}

        async def send(message):
            pass

        await mw(scope, receive, send)
        return captured

    locked = asyncio.run(run(True))
    assert locked["vl_user"] is None
    assert locked["vl_auth_source"] == "password_required"
    assert locked["vl_trusted_super_available"] is False
    assert locked["vl_super_has_password"] is True

    opened = asyncio.run(run(False))
    assert opened["vl_user"]["username"] == "TheOne"
    assert opened["vl_auth_source"] == "trusted_super"
    assert opened["vl_trusted_super_available"] is True
    assert opened["vl_super_has_password"] is False


def test_security_trusted_network_alone_not_enough():
    import pytest
    from fastapi import HTTPException
    from starlette.requests import Request

    from app.core.security import require_api_auth, require_emby_auth

    def req(available):
        return Request({"type": "http", "method": "GET", "path": "/",
                        "headers": [], "client": ("192.168.31.50", 12345),
                        "query_string": b"", "scheme": "http",
                        "server": ("test", 80),
                        "vl_auth_ok": False,
                        "vl_trusted_super_available": available})

    with pytest.raises(HTTPException):
        require_api_auth(req(False))
    with pytest.raises(HTTPException):
        require_emby_auth(req(False))
    require_api_auth(req(True))
    require_emby_auth(req(True))
