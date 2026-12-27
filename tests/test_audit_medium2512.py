# v2.5.12 审计中4-7 回归：SSRF/信息泄露/登录限流/备份恢复路径
import pathlib
import pytest
root = pathlib.Path(__file__).resolve().parent.parent
router = (root/"backend/app/emby_server/router.py").read_text()
routes = (root/"backend/app/api/v1/routes.py").read_text()

def test_ssrf_guard_rejects():
    from app.services.http_guard import validate_public_https_url
    for bad in ("http://www.douban.com/x", "https://127.0.0.1/x",
                "https://192.168.1.100:18097/x", "https://169.254.169.254/latest",
                "https://evil.example.com/x", "https://www.douban.com:8443/x"):
        with pytest.raises(ValueError):
            validate_public_https_url(bad, allowed_hosts=("douban.com", "imdb.com", "trakt.tv"))
    intake = (root/"backend/app/services/intake_importers.py").read_text()
    assert "fetch_capped" in intake and "httpx.get" not in intake
    poster = (root/"backend/app/services/poster_cache.py").read_text()
    assert "fetch_capped" in poster

def test_info_leak_closed():
    seg = routes.split("def health(request: Request):", 1)[1].split("# ---------------- 多用户", 1)[0]
    assert "vl_trusted_super_available" in seg and seg.index("mount_lan_host") > seg.index("vl_auth_ok")
    assert '@router.get("/Users", dependencies=[Depends(require_emby_auth)])' in router
    assert '@router.get("/Users/Query", dependencies=[Depends(require_emby_auth)])' in router
    pub = router.split("def users_public():", 1)[1].split("def users_list", 1)[0]
    assert 'VlUser.role == "super_admin"' in pub
    img = router.split("def get_item_image(", 1)[1][:1800]
    assert "force=not _authed" in img

def test_login_rate_limit_bounded_and_ip_key():
    from app.services import users
    users._failures.clear()
    for i in range(30):
        users.note_login_failure("ip:1.2.3.4")
    assert users.login_rate_limited("ip:1.2.3.4") is True
    assert users.login_rate_limited("1.2.3.4:alice") is False
    for i in range(10):
        users.note_login_failure("1.2.3.4:alice")
    assert users.login_rate_limited("1.2.3.4:alice") is True
    users._failures.clear()
    assert 'login_rate_limited(f"ip:{_ip}")' in router
    assert 'login_rate_limited(f"ip:{_ip}")' in routes
    src = (root/"backend/app/services/users.py").read_text()
    assert "_DUMMY_HASH" in src and "_FAIL_MAX_KEYS" in src

def test_restore_path_validation():
    from app.worker import restore_portable_backup
    for bad in ("../secret.jsonl", "a/b.jsonl", "x.txt", "", "nope.jsonl"):
        assert restore_portable_backup(bad)["ok"] is False
    src = (root/"backend/app/worker.py").read_text()
    assert "safe_name.parent != config.BACKUP_DIR.resolve()" in src
