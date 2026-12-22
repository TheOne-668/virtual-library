"""Virtual Library FastAPI 主入口：同时承载管理台 API 与标准 Emby Server 协议伪装层。"""
import hmac
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response

from .api.v1.routes import router as api_router
from .api.v1.setup_routes import router as setup_router
from .core import config
from .db.session import EMBY_SLUG_MODES, Session, init_db, reset_emby_mode_override, set_emby_mode_override
from .emby_server.router import note_device_presence, router as emby_router
from .services.perf_cache import warm_startup_caches
from .services.cover_generator import load_cover_style_settings
from .services.runtime_config import apply_runtime_config

STATIC_DIR = Path(__file__).parent / "static"

@asynccontextmanager
async def _lifespan(_app):
    init_db()
    with Session() as _s:
        load_cover_style_settings(_s)  # 一级/二级封面风格启动即生效，签名与设置一致
    try:  # 存量明文 secret 一次性加密（v2.5.23，幂等）
        from .services.secret_vault import sweep_plaintext_secrets
        with Session() as _s:
            sweep_plaintext_secrets(_s)
    except Exception:
        pass
    try:  # 存量空 intent 收藏回填真收藏 loved（v2.5.29，幂等）
        from .services.watch_queue import backfill_empty_favorite_intent
        with Session() as _s:
            backfill_empty_favorite_intent(_s)
    except Exception:
        pass
    try:  # 存量 want 收藏升级真收藏 loved（v2.5.30 虚拟服收藏=真收藏，幂等）
        from .services.watch_queue import upgrade_want_favorite_to_loved
        with Session() as _s:
            upgrade_want_favorite_to_loved(_s)
    except Exception:
        pass
    apply_runtime_config()  # 页面覆盖（服务器名称/用户名等）启动即生效，重启不回落环境变量
    try:  # 基本盘补登记：向导/设置填的 Emby 在覆盖生效后登记为基本盘源（v2.4.34）
        from .services.base_sources import ensure_base_sources
        with Session() as _s:
            ensure_base_sources(_s)
    except Exception:
        pass
    warm_startup_caches()
    yield
    try:  # 退出前 flush 请求统计缓冲（10 秒/100 条一批，最后不满一批不丢）
        from .services.provider_stats import flush_stats
        flush_stats()
    except Exception:
        pass


app = FastAPI(title="Virtual Library", version=config.VERSION, lifespan=_lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1024)


class EmbyModePrefixMiddleware:
    """三档媒体库模式各一个 Emby 虚拟库地址（v2.3.68，老板定）。

    播放器把 /regular（常规·隐藏午夜）、/full（全库含午夜）、/midnight（纯午夜）
    各加为一个 Emby 服务器：请求先剥掉模式前缀再走原 Emby 协议路由，并把模式
    固定进请求上下文，首页库清单/搜索/详情/播放全程按该档隔离，互不串。
    兼容播放器两种拼法：基址后拼 /emby/... 或直接拼 /System/...；也兼容
    /emby/regular 形式。无前缀旧地址不变，继续跟随映射设置的播放器模式。
    """

    _PREFIXES = tuple(
        ((f"/emby/{slug}" if alias else f"/{slug}"), mode)
        for alias in ("emby", "")
        for slug, mode in EMBY_SLUG_MODES.items()
    )

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "/")
        for prefix, mode in sorted(self._PREFIXES, key=lambda x: -len(x[0])):
            if path == prefix or path.startswith(prefix + "/"):
                rest = path[len(prefix):] or "/"
                scope = dict(scope)
                scope["path"] = rest
                scope["raw_path"] = rest.encode("utf-8")
                scope["vl_emby_mode"] = mode
                token = set_emby_mode_override(mode)
                try:
                    await self.app(scope, receive, send)
                finally:
                    reset_emby_mode_override(token)
                return
        await self.app(scope, receive, send)


class DevicePresenceMiddleware:
    """记录播放设备局域网在场：供流式代理智能判定区分 Tailscale 在家/外地。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            client = scope.get("client") or ("", 0)
            headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                       for k, v in scope.get("headers") or []}
            note_device_presence(str(client[0] or ""), headers)
        await self.app(scope, receive, send)


class UserContextMiddleware:
    """多用户上下文（v2.4.15）：解析会话 token 定当前用户，贯穿 Web/播放器。

    优先级：会话 cookie/Bearer/Emby token > 旧 API token（超级管理员）> 内网自动进入。
    内网自动进入仅限超级管理员未设密码；设了密码，内网也必须输密码登录（老板定）。
    普通用户登录后 cookie 优先，数据按其隔离；老板与存量播放器无感。
    """

    _admin_cache = {"at": 0.0, "user": None, "epoch": -1}

    def __init__(self, app):
        self.app = app

    def _admin(self):
        import time as _time

        now = _time.time()
        from .services.users import ADMIN_CACHE_EPOCH
        if (self._admin_cache["user"] and now - self._admin_cache["at"] < 60
                and self._admin_cache.get("epoch") == ADMIN_CACHE_EPOCH):
            return self._admin_cache["user"]
        try:
            from .services.users import admin_user_dict

            with Session() as s:
                user = admin_user_dict(s)
                s.commit()
        except Exception:
            # DB 异常 fail-closed（v2.5.11 审计高3）：查不到超级管理员是否设了
            # 密码时按"已设密码"处理，内网不自动进入；不缓存失败，下个请求重试。
            return {"user_id": "", "username": config.EMBY_USERNAME or "TheOne",
                    "display_name": config.EMBY_USERNAME or "TheOne",
                    "role": "super_admin", "enabled": True,
                    "has_password": True}
        self._admin_cache.update(at=now, user=user, epoch=ADMIN_CACHE_EPOCH)
        return user

    # 静态图片白名单（v2.4.30）：海报墙海量图片请求且未带任何凭据时，
    # 免查用户上下文（不解析会话、不查超级管理员）；带 cookie/token 的
    # 请求仍走完整解析，保留多用户封面隔离与鉴权口径。图片 GET 本身
    # 无鉴权依赖（公开缓存图），无凭据时当前用户本就等价超级管理员/
    # 匿名，跳过不改变可见结果。
    _IMAGE_PATH_RE = None

    @classmethod
    def _is_anonymous_image(cls, scope) -> bool:
        import re as _re
        if cls._IMAGE_PATH_RE is None:
            cls._IMAGE_PATH_RE = _re.compile(
                r"^/(?:(?:regular|full|midnight)/)?(?:emby/)?Items/[^/]+/Images/"
                r"(?:Primary|Backdrop|Thumb)(?:/\d+)?$",
                _re.IGNORECASE)
        if scope.get("method") not in ("GET", "HEAD"):
            return False
        path = str(scope.get("path") or "")
        if path != "/favicon.ico" and not cls._IMAGE_PATH_RE.match(path):
            return False
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers") or []}
        if any(headers.get(h) for h in ("authorization", "x-emby-token",
                                         "x-mediabrowser-token",
                                         "x-emby-authorization")):
            return False
        if "vl_session=" in headers.get("cookie", ""):
            return False
        qs = (scope.get("query_string") or b"").decode("latin-1", "ignore").lower()
        if "api_key=" in qs or "token=" in qs:
            return False
        return True

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        from .core.security import extract_emby_token, is_trusted_request
        from .services.users import SESSION_COOKIE, reset_current_user, resolve_token, set_current_user
        from starlette.requests import Request as _Req

        if self._is_anonymous_image(scope):
            scope = dict(scope)
            scope["vl_auth_ok"] = False
            scope["vl_auth_source"] = "anonymous_image"
            scope["vl_trusted"] = is_trusted_request(_Req(scope))
            scope["vl_trusted_super_available"] = False
            scope["vl_super_has_password"] = None
            scope["vl_super_username"] = None
            scope["vl_user"] = None
            ctx = set_current_user(None)
            try:
                await self.app(scope, receive, send)
            finally:
                reset_current_user(ctx)
            return

        req = _Req(scope)
        token = (req.cookies.get(SESSION_COOKIE) or "").strip() or extract_emby_token(req)
        user = None
        auth_ok = False
        auth_source = None
        trusted = is_trusted_request(req)
        if token and config.API_TOKEN and hmac.compare_digest(token, config.API_TOKEN):
            user, auth_ok, auth_source = self._admin(), True, "api_token"
        elif token:
            try:
                with Session() as s:
                    user = resolve_token(s, token)
            except Exception:
                user = None
            auth_ok = user is not None
            if auth_ok:
                auth_source = "session"
        super_has_password = None
        super_username = None
        trusted_super_available = False
        if user is None and trusted:
            admin = self._admin()
            super_has_password = bool(admin.get("has_password"))
            super_username = admin.get("username")
            # 老板定：超级管理员设了密码，内网也输密码；没设密码，内网自动进入。
            trusted_super_available = not super_has_password
            if trusted_super_available:
                user = admin
                auth_source = "trusted_super"
            elif auth_source is None:
                auth_source = "password_required"
        scope = dict(scope)
        scope["vl_auth_ok"] = auth_ok
        scope["vl_auth_source"] = auth_source
        scope["vl_trusted"] = trusted
        scope["vl_trusted_super_available"] = trusted_super_available
        scope["vl_super_has_password"] = super_has_password
        scope["vl_super_username"] = super_username
        scope["vl_user"] = user
        ctx = set_current_user(user)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_current_user(ctx)


app.add_middleware(DevicePresenceMiddleware)
app.add_middleware(EmbyModePrefixMiddleware)
app.add_middleware(UserContextMiddleware)


_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#111621"/>'
    '<path d="M26 20v24l20-12z" fill="#f5b942"/></svg>'
)


@app.get("/favicon.ico")
def favicon():
    """站点图标（v2.4.30）：内联 SVG 消浏览器默认请求 404 日志噪音。"""
    return Response(content=_FAVICON_SVG, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=604800"})


@app.get("/setup")
def setup_page():
    return FileResponse(STATIC_DIR / "setup.html", headers={"Cache-Control": "no-cache"})


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


app.include_router(setup_router)
app.include_router(api_router)
app.include_router(emby_router)
