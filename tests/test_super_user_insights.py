"""超级管理员查看观影数据；密码哈希不可看只能重设（老板 2026-12-16 改定）。"""
import pathlib
ROOT=pathlib.Path(__file__).resolve().parents[1]
INDEX=(ROOT/"backend/app/static/index.html").read_text()
ROUTES=(ROOT/"backend/app/api/v1/routes.py").read_text()
SCHEMA=(ROOT/"backend/app/models/schema.py").read_text()

def test_password_hash_only_reset():
    assert "password_cipher" not in SCHEMA
    assert "PASSWORD_VAULT" not in (ROOT/"backend/app/core/config.py").read_text()
    assert "密码哈希不可查看原文、只能重设" in INDEX
    assert "查看密码" not in INDEX

def test_insights_super_only_and_audit():
    assert '"/users/{user_id}/insights"' in ROUTES
    assert "仅超级管理员可查看其他用户观影数据" in ROUTES
    assert "super_view_user_insights" in ROUTES
    assert "loadUserInsights" in INDEX and "观影数据" in INDEX
