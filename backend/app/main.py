"""Virtual Library FastAPI 主入口：同时承载管理台 API 与标准 Emby Server 协议伪装层。"""
import gzip
import hashlib
import hmac
import logging
import re
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import Response
try:
    from fastapi.responses import ORJSONResponse as _DefaultJSONResponse
except Exception:  # orjson 未装时回落标准 JSON，不阻断启动
    from fastapi.responses import JSONResponse as _DefaultJSONResponse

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
    # v2.5.90 哥哥定：播放器收藏=want 想看，启动不再把 want 升级真收藏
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


# v2.6.1 速度优化：默认 ORJSONResponse（大列表序列化显著快于标准 json），无 orjson 自动回落
app = FastAPI(title="Virtual Library", version=config.VERSION, lifespan=_lifespan,
              default_response_class=_DefaultJSONResponse)
# v2.5.63：API 响应 gzip 6 级（9 级每请求多耗 CPU、体积差 <1%）
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)


class CacheEpochMiddleware:
    """双进程缓存一致性（v2.5.48）：worker 递增 cache_epoch 后，
    app 请求前节流比对，变化清读缓存并后台预热。不上 Redis。"""

    def __init__(self, app):
        self.app = app
        from .services.cache_epoch import EpochWatcher
        self._watcher = EpochWatcher(interval=2.0)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            def _on_change(_epoch):
                from .services.perf_cache import invalidate_all_read_caches
                invalidate_all_read_caches(history=True)
                warm_startup_caches()
            try:
                self._watcher.check(_on_change)
            except Exception:
                pass
        await self.app(scope, receive, send)


app.add_middleware(CacheEpochMiddleware)


class _RedactTokenLogFilter(logging.Filter):
    """访问日志脱敏（v2.5.47）：webhook ?token= / api_key= 等查询凭据
    不得明文进 docker logs。uvicorn.access 的 args 含完整 path。"""

    _RE = re.compile(r"([?&](?:token|api_key|access_token|password)=)[^&\s\"']+", re.I)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = self._RE.sub(r"\1***", record.msg)
            if record.args:
                record.args = tuple(
                    self._RE.sub(r"\1***", a) if isinstance(a, str)
                    else (self._RE.sub(r"\1***", str(a))
                          if "api_key=" in str(a) or "token=" in str(a) else a)
                    for a in record.args)
        except Exception:
            pass
        return True


for _ln in ("uvicorn.access", "uvicorn.error", "uvicorn", "httpx", "httpcore"):  # v2.5.81 httpx URL 含 api_key 一并脱敏
    logging.getLogger(_ln).addFilter(_RedactTokenLogFilter())


class SecurityHeadersMiddleware:
    """安全响应头：防 MIME 嗅探/点击劫持/Referer 泄漏。

    CSP 保守版：管理台是单文件内联脚本+内联样式、海报直拉 TMDB
    https 图，故 script/style 保留 'unsafe-inline'、img 放行 https；
    object-src 'none' + base-uri 'self' + frame-ancestors 'self'
    先把注入面收住，不破现有页面。已有同名头不覆盖。"""

    _HEADERS = (
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"SAMEORIGIN"),
        (b"referrer-policy", b"same-origin"),
        (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=()"),
        (b"x-permitted-cross-domain-policies", b"none"),
        (b"content-security-policy", (
            b"default-src 'self'; "
            b"script-src 'self' 'unsafe-inline'; "
            b"style-src 'self' 'unsafe-inline'; "
            b"img-src 'self' data: blob: https: http:; "
            b"media-src 'self' blob: https: http:; "
            b"connect-src 'self' https: http: ws: wss:; "
            b"font-src 'self' data:; "
            b"object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
        )),
    )

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def _send(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {k.lower() for k, _v in headers}
                for k, v in self._HEADERS:
                    if k not in present:
                        headers.append((k, v))
                message = dict(message)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, _send)


app.add_middleware(SecurityHeadersMiddleware)


class EmbyModePrefixMiddleware:
    """三档媒体库模式各一个 Emby 虚拟库地址（v2.3.68，老板定）。

    播放器把 /regular（常规·隐藏午夜）、/full（全库含午夜）、/midnight（纯午夜）
    各加为一个 Emby 服务器：请求先剥掉模式前缀再走原 Emby 协议路由，并把模式
    固定进请求上下文，首页库清单/搜索/详情/播放全程按该档隔离，互不串。
    兼容播放器两种拼法：基址后拼 /emby/... 或直接拼 /System/...；也兼容
    /emby/regular 形式。无前缀旧地址已停用（v2.5.50），协议请求返回 410，取图除外。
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
        # v2.5.50 旧地址（无模式后缀）停用：播放器协议请求必须带
        # /regular、/full 或 /midnight；Web 预览取图/上传封面仍放行。
        _emby_roots = ("/emby/", "/System/", "/Users/", "/Items/",
                       "/Videos/", "/Sessions/", "/Library/", "/Persons")
        if path.startswith(_emby_roots) and "/Images/" not in path:
            body = ('{"detail":"旧地址已停用，请在地址后加 /常规、'
                    '/全库 或 /午夜 后重新添加服务器"}').encode("utf-8")
            await send({"type": "http.response.start", "status": 410,
                        "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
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
                r"^/(?:(?:regular|full|midnight|常规|全库|午夜)/)?(?:emby/)?Items/[^/]+/Images/"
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
            # v2.5.80 海报修复：可信内网且超管未设密码时，Web 本就是
            # 内网自动进入超管；图片无 cookie 不能被当匿名降级到
            # anonymous 命名空间（无模式设置回落常规，午夜海报全 404）。
            # 超管设了密码仍按匿名拦（SEC-04 不变）；_admin 有 60 秒缓存。
            _trusted_img = is_trusted_request(_Req(scope))
            _img_user = None
            _img_super_pw = None
            _img_super_name = None
            _img_trusted_super = False
            if _trusted_img:
                _admin_img = self._admin()
                _img_super_pw = bool(_admin_img.get("has_password"))
                _img_super_name = _admin_img.get("username")
                _img_trusted_super = not _img_super_pw
                if _img_trusted_super:
                    _img_user = _admin_img
            scope = dict(scope)
            scope["vl_auth_ok"] = _img_trusted_super
            scope["vl_auth_source"] = "trusted_super" if _img_trusted_super else "anonymous_image"
            scope["vl_trusted"] = _trusted_img
            scope["vl_trusted_super_available"] = _img_trusted_super
            scope["vl_super_has_password"] = _img_super_pw
            scope["vl_super_username"] = _img_super_name
            scope["vl_user"] = _img_user
            ctx = set_current_user(_img_user)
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


# v2.5.47 性能：管理台单文件 515KB，旧实现每请求由 GZipMiddleware
# 现场压缩（实测 +35ms CPU）且 no-cache 无 ETag、每次全量传输。
# 现启动后首次请求预压缩一份常驻内存，ETag 校验命中回 304；
# 文件 mtime/size 变化自动重读（部署换版即新进程，无陈旧风险）。
_static_cache: dict = {}
_static_lock = threading.Lock()


def _static_page(name: str, request: Request) -> Response:
    fp = STATIC_DIR / name
    st = fp.stat()
    stamp = (st.st_mtime_ns, st.st_size)
    with _static_lock:
        hit = _static_cache.get(name)
        if hit is None or hit[0] != stamp:
            raw = fp.read_bytes()
            # v2.5.63：同目录预压缩 .br（构建时生成，运行时零依赖）优先于 gzip，
            # index.html 146KB→约112KB；无 .br 自动回退 gzip。
            br_fp = fp.with_suffix(fp.suffix + ".br")
            br = br_fp.read_bytes() if br_fp.exists() else None
            hit = (stamp, raw, gzip.compress(raw, compresslevel=6),
                   '"' + hashlib.sha256(raw).hexdigest()[:24] + '"', br)
            _static_cache[name] = hit
    _stamp, raw, gz, etag, br = hit
    headers = {"Cache-Control": "no-cache", "ETag": etag, "Vary": "Accept-Encoding"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    if br and "br" in request.headers.get("accept-encoding", ""):
        return Response(content=br, media_type="text/html",
                        headers={**headers, "Content-Encoding": "br"})
    if "gzip" in request.headers.get("accept-encoding", ""):
        return Response(content=gz, media_type="text/html",
                        headers={**headers, "Content-Encoding": "gzip"})
    return Response(content=raw, media_type="text/html", headers=headers)


@app.get("/setup")
def setup_page(request: Request):
    return _static_page("setup.html", request)


@app.get("/")
def index(request: Request):
    return _static_page("index.html", request)


app.include_router(setup_router)
app.include_router(api_router)
app.include_router(emby_router)
