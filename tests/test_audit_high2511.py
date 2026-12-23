# v2.5.11 审计高1/高3/高2 回归：播放鉴权、未登录不超级、DB异常fail-closed、async重活线程池
import pathlib
root = pathlib.Path(__file__).resolve().parent.parent
router = (root/"backend/app/emby_server/router.py").read_text()
routes = (root/"backend/app/api/v1/routes.py").read_text()
main = (root/"backend/app/main.py").read_text()

def test_stream_session_endpoints_require_auth():
    for ln in router.splitlines():
        s = ln.strip()
        if s.startswith(('@router.post("/Sessions/', '@router.post("/emby/Sessions/',
                         '@router.api_route("/Videos/', '@router.api_route("/emby/Videos/',
                         '@router.api_route("/StreamProxy/', '@router.api_route("/emby/StreamProxy/')):
            assert 'require_emby_auth' in ln or 'Subtitles' in ln, ln
    assert router.count('Subtitles/{index}/Stream.{fmt}",\n                  methods=["GET", "HEAD"], dependencies=[Depends(require_emby_auth)])') == 2

def test_unauthenticated_request_not_super():
    from app.services import users
    # 无上下文（后台）按超级管理员，存量链路不变
    assert users.is_super() is True and users.is_privileged() is True
    tok = users.set_current_user(None)  # 请求上下文未登录
    try:
        assert users.is_super() is False
        assert users.is_privileged() is False
        assert users.is_admin() is False
        assert users.current_user() is None
    finally:
        users.reset_current_user(tok)
    tok = users.set_current_user({"user_id": "x", "role": "super_admin"})
    try:
        assert users.is_super() is True
    finally:
        users.reset_current_user(tok)
    tok = users.set_current_user({"user_id": "y", "role": "user"})
    try:
        assert users.is_super() is False and users.is_privileged() is False
    finally:
        users.reset_current_user(tok)

def test_db_error_fail_closed():
    seg = main.split("def _admin(self):", 1)[1].split("    # 静态图片白名单", 1)[0]
    assert '"has_password": True' in seg
    assert "bool(config.EMBY_PASSWORD)" not in seg

def test_async_heavy_in_threadpool():
    for fn in ("_auth_sync", "_upload_sync", "_userdata_sync", "_playing_sync",
               "_prepare_sync", "_candidates_sync", "_fresh_sync", "_subtitle_sync"):
        assert f"run_in_threadpool({fn})" in router, fn
    # 阶段3拆分：import_backup 已迁 backup_routes.py，断言改读新模块（内容不变）
    backup_routes = (root/"backend/app/api/v1/backup_routes.py").read_text()
    seg = backup_routes.split("async def import_backup", 1)[1]
    assert "await file.read(1024 * 1024)" in seg
    assert "await file.read()" not in seg
    assert "run_in_threadpool(_validate_and_restore)" in seg
