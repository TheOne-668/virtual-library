"""Virtual Library 管理与生态 REST API v1。

提供：
- /health（公开健康检查 + Emby 挂载信息）
- /dashboard、/works、/works/{id}（海报墙分页、详情、手动改分类锁定）
- /tombstones（手动删除进墓碑、一键恢复，防下轮同步加回）
- /collections（手动建片单、增删片单条目）
- /intake/batch（统一多源收录 API：供 MP / Trakt / 豆瓣 / IMDb / Gemini / Muse 直接调用）
- /sources、/sync/emby-new（来源开关、手动触发只增不减同步、切换虚拟 MediaSources 模式）
- /lookup/batch（预留给 MpTtdLink Shadow Mode 的只读批量查询接口）
"""
from __future__ import annotations

import hashlib
import time as _time
import httpx
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import asc, desc, func, or_, select, text

from ...connectors.emby import EmbyConnector
from ...connectors.trakt import TraktConnector
from ...core import config
from ...domain.av.classifier import display_av_category
from ...core.security import enforce_web_space_access, extract_emby_token, is_trusted_request, require_admin, require_api_auth
from ...db.session import (
    COLLECTION_ASSIGNMENT_LABELS,
    DEFAULT_DISPLAY_MODES,
    VALID_SUBLIST_CONTAINERS,
    Session,
    engine,
    id_in,
    get_backup_settings,
    get_collection_assignments,
    get_collections_hidden,
    get_collections_order,
    get_emby_views_settings,
    mapping_mode_for_adult,
    prefix_emby_url,
    save_collections_order,
    get_favorite_persons,
    person_fav_scope,
    get_provider_settings,
    get_sync_policy_settings,
    save_sync_policy_settings,
    sync_policy_enabled,
    get_server_id,
    get_smart_playlists,
    get_virtual_media_source_enabled,
    save_collection_assignment,
    save_emby_views_settings_dict,
    save_favorite_persons,
    save_provider_settings,
    save_smart_playlists,
)
from ...models.schema import (
    AppState,
    AuditEvent,
    Collection,
    CollectionItem,
    Episode,
    ExternalId,
    Favorite,
    IntakeRecord,
    ResourceEpisodeLink,
    ResourceVersion,
    Source,
    SourceLibrary,
    SubscriptionIntent,
    SyncRun,
    Tombstone,
    UserWorkState,
    WatchEvent,
    WatchState,
    Work,
    utcnow,
)
from ...services.classifier import (
    apply_assessment,
    category_lock_kind,
    category_lock_label,
    assess_midnight,
    identity_fingerprint,
    is_midnight_visible,
    is_regular_visible,
    MIDNIGHT_SUBCATEGORIES,
    REGION_CODE_LABELS,
    PRIMARY_TOP_GROUPS,
    STANDARD_CATEGORIES,
    TOP_GROUP_TO_CATEGORIES,
    category_top_group,
    classify_work,
    midnight_quality_tier,
    midnight_subcategory,
    work_matches_decade,
    work_region_code,
)
from ...services.stream_resolver import filter_exposed_resources, local_resource_display_name
from ...services.custom_covers import custom_cover_tag as _custom_cover_tag
from ...services.custom_covers import load_custom_cover as _load_custom_cover
from ...services.cover_generator import (
    cover_signature,
    cover_style_public_info,
    get_or_render_collection_cover,
    load_cover_style_settings,
    save_cover_style_settings,
)
from ...services.smart_playlists import (
    SMART_PLAYLIST_TEMPLATES,
    eval_smart_playlist_works,
    eval_smart_playlist_works_batch,
    normalize_smart_rule,
    summarize_smart_rule,
)
from ...services.intake_importers import fetch_and_parse_list_url, parse_text_list
from ...services.stream_resolver import (
    build_remote_direct_url,
    clear_resolve_cache,
    is_work_missing_source,
    list_provider_sources,
    work_source_label,
    normalize_category_scope,
    normalize_source_lines,
    probe_missing_works_batch,
    resolve_streams_for_work,
    run_targeted_watch_probe,
    search_provider_items,
    test_all_providers_latency,
)
from ...services.app_state import merge_state as _merge_state
from ...services.progress_sync import progress_sync_enabled
from ...services.base_filter import disable_base_filter
from ...services.base_sources import (
    delete_initial as _delete_initial_source,
    display_source_name,
    line_source_name,
    provider_sort_key,
    source_custom_name,
    overview as _base_sources_overview,
    set_base_source as _set_base_source,
    set_initial_visible as _set_initial_visible,
)
from ...services.mp_sync import get_mp_subscriptions, cancel_work_mp_subscribe, push_work_to_mp_subscribe, start_async_mp_sync, subscription_calendar, subscription_scope, sync_mp_subscriptions, invalidate_mp_subscriptions_cache
from ...services.runtime_config import public_runtime_config, save_runtime_config
from ...services.watch_queue import (
    apply_watch_queue_action,
    apply_work_favorite,
    bucket_ids,
    clear_want_favorite_on_finished,
    is_loved_favorite,
    compute_watch_queue,
    favorite_intent_of,
    filter_watch_queue_by_mode,
    invalidate_watch_queue_cache,
    maybe_rating_auto_favorite,
    refresh_watch_queue_entry,
    queue_counts,
    sort_queue_items,
)
from ...services.perf_cache import (
    expire_response_keys,
    get_alive_works_snapshot,
    register_warm_hook,
    get_cached_json_response,
    get_history_entries_cached,
    invalidate_all_read_caches,
    invalidate_history_cache,
    invalidate_light_caches,
    invalidate_response_keys,
    invalidate_works_snapshot,
    patch_work_snapshot,
)
from ...services.sync_engine import (
    batch_intake_items,
    emby_webhook_status,
    get_async_sync_state,
    schedule_emby_webhook_sync,
    start_async_sync,
    sync_emby_source,
)
from ...services.tmdb_enricher import _tmdb_get, enrich_missing_works, enrich_work_with_tmdb, get_tmdb_api_key
from ...services.trakt_sync import (
    effective_trakt_credentials,
    get_trakt_public_status,
    get_trakt_settings_raw,
    push_trakt_rating_async,
    push_trakt_rating_remove_async,
    push_trakt_watched_async,
    save_trakt_settings_raw,
    start_async_trakt_sync,
    start_server_device_poll,
)
from ...worker import export_portable_backup, list_backup_files, restore_portable_backup
from ...services import users as _users
from ...models.schema import VlUser

router = APIRouter(prefix="/api/v1")

# 阶段3拆分：子路由模块（无前缀，原位置 include_router）+ 共享小工具。
# 迁出名字在此回导，routes 命名空间与拆分前保持一致，外部 import 不受影响。
from ._works_query import (  # noqa: F401
    _alive_works_list,
    _filter_works_adult_mode,
    work_image_url,
    work_provider_playable_info,
)
from .backup_routes import (  # noqa: F401
    _resolve_backup_path,
    download_backup,
    identity_duplicates,
    import_backup,
    list_backups,
    restore_backup,
    verify_backup,
)
from .backup_routes import router as backup_router
from .persons_routes import (  # noqa: F401
    FavoritePersonReq,
    _person_det_id,
    add_favorite_person,
    delete_favorite_person,
    get_person_avatar,
    list_favorite_persons,
    search_persons,
)
from .persons_routes import router as persons_router
from .ai_routes import router as ai_router
from .trakt_routes import (  # noqa: F401
    TraktConfigReq,
    TraktDevicePollReq,
    save_trakt_config,
    trakt_device_poll,
    trakt_device_start,
    trakt_disconnect,
    trakt_status,
    trigger_trakt_sync,
)
from .trakt_routes import router as trakt_router


def _collection_visible(c) -> bool:
    """片单归属：超级管理员见存量(NULL)+自己；其余用户只见自己的。

    P1-6 fail-closed：无当前用户（匿名/上下文未注入）一律不可见，
    不再把存量 NULL 片单默认暴露给匿名请求。"""
    u = _users.current_user()
    if u is None:
        # 无请求上下文（worker/后台/单测）按超管存量口径；匿名请求 fail-closed
        return c.owner_user_id is None if _users.is_super() else False
    if u.get("role") == "super_admin":
        return c.owner_user_id is None or str(c.owner_user_id) == str(u.get("user_id"))
    return str(c.owner_user_id) == str(u.get("user_id"))


def _json_text_expr(col, key: str, dialect_name: str):
    """JSON 标量取文本：PG 用 ->>，SQLite 用 json_extract（CI 无 PG 时
    ->> 会被 JSON 类型处理器误解码直接炸）。key 为代码内常量。"""
    if dialect_name == "sqlite":
        return func.json_extract(col, f"$.{key}")
    return col.op("->>")(key)


def _json_has_key_expr(col, key: str, dialect_name: str):
    """JSON 键存在判断：PG 用 ?(has_key)，SQLite 用 json_type 非空。
    json_type 对 {"k": null} 返回 'null' 字符串而非 SQL NULL，与
    PG has_key 口径一致。"""
    if dialect_name == "sqlite":
        return func.json_type(col, f"$.{key}").is_not(None)
    return col.has_key(key)  # noqa: W601



class CategoryUpdateReq(BaseModel):
    primary_category: str
    sub_category: Optional[str] = None
    locked: bool = True


class TombstoneCreateReq(BaseModel):
    reason: str = ""


class CollectionCreateReq(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str = ""


class BatchIntakeReq(BaseModel):
    items: List[Dict[str, Any]]
    intake_kind: str = "manual"
    intake_label: str = "手动/AI 收录"
    collection_name: Optional[str] = None
    collection_id: Optional[str] = None
    add_to_watchlist: bool = False


class VirtualMediaSourceToggleReq(BaseModel):
    enabled: bool


class BackupDestinationReq(BaseModel):
    id: str = ""
    name: str = ""
    type: str = "local"
    enabled: bool = True
    target: str = ""
    username: str = ""
    password: str = ""  # 空=不改已存密码（加密存储，不回显）


class BackupSettingsReq(BaseModel):
    enabled: bool
    interval_hours: int = Field(default=24, ge=1, le=720)
    max_keep: int = Field(default=3, ge=1, le=100)
    destinations: Optional[List[BackupDestinationReq]] = None


class WebDavBrowseReq(BaseModel):
    """WebDAV 目录选择（v2.5.30）：dest_id 指向已保存目的地时，
    target/username/password 留空则用已存值（密码只在服务端解密使用、不回显）。"""
    dest_id: str = ""
    target: str = ""
    username: str = ""
    password: str = ""
    name: str = ""  # 新建文件夹名（仅 mkdir 用）


class FlagToggleReq(BaseModel):
    value: bool


class CollectionAddWorkReq(BaseModel):
    work_id: str


class TextImportReq(BaseModel):
    text: str
    collection_name: Optional[str] = None
    collection_id: Optional[str] = None
    default_media_type: str = "movie"
    intake_label: str = "文本片单导入"
    add_to_watchlist: bool = False


class UrlImportReq(BaseModel):
    url: str
    collection_name: Optional[str] = None
    collection_id: Optional[str] = None
    add_to_watchlist: bool = False


class LookupBatchReq(BaseModel):
    tmdb_ids: List[str] = Field(default_factory=list)


class ProviderLineItem(BaseModel):
    id: str = ""
    url: str = ""
    enabled: bool = True
    name: str = ""  # 自定义线路名（同步播放器显示，v2.4.39）
    note: str = ""  # 兼容旧字段，与 name 同步
    # 每线代理规则（v2.4.69 哥哥定稿）：direct 只直连（默认）/ proxy 只走代理 /
    # direct_first 直连优先失败切代理 / proxy_first 代理优先失败切直连
    route_mode: str = "direct"
    route_used: str = ""  # 最近实际路径（保存时不丢，测速/请求回写）
    latency_ms: Optional[int] = None
    test_status: Optional[str] = None
    test_error: Optional[str] = None


class EmbySourceCreateReq(BaseModel):
    name: str
    base_url: str
    username: str
    password: str = ""
    mode: str = "provider_only"  # provider_only | full（旧 favorites_* 兼容映射供源池，v2.5.37 下线仅拉收藏）
    role: Optional[str] = None  # V3.1.2: owned_media (基本盘) | provider_stream (供源池)
    default_sync_domain: Optional[str] = None  # V3.1.2: film (常规/午夜) | av (AV 独立域)
    set_as_default_base: bool = False
    provider_enabled: Optional[bool] = None
    lines: List[ProviderLineItem] = Field(default_factory=list)


class ProviderSettingsReq(BaseModel):
    passthrough_302: Optional[bool] = None
    stream_mode: Optional[str] = None  # smart | proxy | redirect_302
    smart_tailscale_mode: Optional[str] = None  # auto | proxy | redirect_302（智能模式下 Tailscale 来源，auto=按设备局域网在场分在家/外地）
    sort_strategy: Optional[str] = None  # server_first | quality_first | hybrid | custom
    sort_chain: Optional[List[str]] = None
    cache_days: Optional[int] = Field(default=None, ge=1, le=365)
    missing_cache_days: Optional[int] = Field(default=None, ge=1, le=60)
    watch_enabled: Optional[bool] = None
    watch_interval_hours: Optional[int] = Field(default=None, ge=0, le=720)
    watch_scopes: Optional[List[str]] = None
    watch_collection_ids: Optional[List[str]] = None
    auto_mp_subscribe: Optional[bool] = None
    auto_mp_subscribe_include_midnight: Optional[bool] = None
    auto_mp_subscribe_max_per_run: Optional[int] = Field(default=None, ge=1, le=20)


class MpSubscribePushReq(BaseModel):
    season: Optional[int] = Field(default=None, ge=1, le=99)
    adult_mode: Optional[str] = None


class ProviderScopeReq(BaseModel):
    scope: List[str] = Field(default_factory=lambda: ["all"])


class SmartPlaylistCreateReq(BaseModel):
    name: str
    desc: str = ""
    rule: Dict[str, Any] = Field(default_factory=dict)
    map_to_emby: bool = True
    template_key: str = ""


class SmartPlaylistPreviewReq(BaseModel):
    rule: Dict[str, Any] = Field(default_factory=dict)


class QuickRateReq(BaseModel):
    personal_rating: Optional[int] = Field(default=None, ge=0, le=10)
    rewatch_worthy: Optional[bool] = None
    personal_note: Optional[str] = None


class MidnightTierReq(BaseModel):
    tier: str  # art | adult | auto


class ProviderReorderReq(BaseModel):
    order: List[str] = Field(default_factory=list)


class ProviderToggleReq(BaseModel):
    enabled: bool


class BaseSourceVisibleReq(BaseModel):
    visible: bool


class BaseSourceSelectReq(BaseModel):
    kind: str  # emby | trakt_collection | none
    ref_source_id: str = ""


class ProviderPublicUrlReq(BaseModel):
    public_url: str = ""


class ProviderDisplayNameReq(BaseModel):
    display_name: str = ""


class ProviderLinesReq(BaseModel):
    lines: List[ProviderLineItem] = Field(default_factory=list)


class ProviderReloginReq(BaseModel):
    password: str = ""
    username: str = ""


class PreferredStreamReq(BaseModel):
    stream_key: str = ""


class CustomBackupLineReq(BaseModel):
    label: str = ""
    quality: str = "备用直链"
    url: str = ""
    source_id: str = ""
    remote_item_id: str = ""
    remote_media_source_id: str = ""
    container: str = "mkv"


class TmdbSettingsReq(BaseModel):
    api_key: str = ""


class CoverStyleSettingsReq(BaseModel):
    primary: str = "arch"    # arch 月洞 | stack 叠影
    secondary: str = "arch"  # arch 月洞 | stack 叠影


class RuntimeConfigReq(BaseModel):
    values: Dict[str, Any] = Field(default_factory=dict)
    clear: List[str] = Field(default_factory=list)
    expected_rev: Optional[int] = None  # 配置 CAS（v2.5.23）：页面带上读到的 rev


class BatchWorksActionReq(BaseModel):
    work_ids: List[str]
    action: str  # category | collection | played | unplayed | favorite | unfavorite | tombstone
    category: str = ""
    collection_id: str = ""
    reason: str = "批量删除"


class PersonalReviewReq(BaseModel):
    personal_rating: Optional[int] = Field(default=None, ge=0, le=10)
    rewatch_worthy: Optional[bool] = None
    rewatch_count: Optional[int] = Field(default=None, ge=0, le=999)
    personal_tags: Optional[List[str]] = None
    personal_note: Optional[str] = None
    is_pinned: Optional[bool] = None


class EmbyViewsSettingsReq(BaseModel):
    order: Optional[List[str]] = None
    hidden: Optional[List[str]] = None
    midnight_mode: Optional[str] = None  # normal | living_room | midnight_only
    granularity: Optional[str] = None    # fine | coarse
    display_modes: Optional[Dict[str, str]] = None
    promoted_boxsets: Optional[List[str]] = None
    display_names: Optional[Dict[str, str]] = None  # 主映射重命名 {key: 显示名}，空串恢复默认
    adult_mode: Optional[str] = None     # all | exclude | only（用于按当前模式安全合并排序与显隐）
    reset: bool = False


class SublistSaveReq(BaseModel):
    order: List[str] = Field(default_factory=list)
    hidden: List[str] = Field(default_factory=list)
    adult_mode: Optional[str] = None  # all | exclude | only，三模式映射独立


class PromoteBoxsetReq(BaseModel):
    boxset_id: str
    promoted: bool
    adult_mode: Optional[str] = None  # all | exclude | only，三模式映射独立


_health_db_cache = {"at": 0.0, "ok": True}
_health_full_cache = {"at": 0.0, "data": None}

@router.get("/health")
def health(request: Request):
    # v2.6.1 速度优化：DB ping 3 秒缓存，健康检查/探活不再每请求打 DB
    _now = _time.monotonic()
    if _now - _health_db_cache["at"] < 3.0:
        db_ok = _health_db_cache["ok"]
    else:
        db_ok = True
        try:
            with engine.connect() as c:
                c.execute(text("SELECT 1"))
        except Exception:
            db_ok = False
        _health_db_cache.update(at=_now, ok=db_ok)
    # 未登录只回最小健康信息，不露用户名/挂载地址/作品数（v2.5.12 审计中5）
    if not (request.scope.get("vl_auth_ok") or request.scope.get("vl_trusted_super_available")):
        return {"status": "ok" if db_ok else "degraded",
                "project": "Virtual Library", "version": config.VERSION, "db": db_ok}
    if _health_full_cache["data"] is not None and _now - _health_full_cache["at"] < 5.0:
        return _health_full_cache["data"]
    with Session() as s:
        sid = get_server_id(s)
        vms = get_virtual_media_source_enabled(s)
        hb = s.get(AppState, "worker_heartbeat")
        works_cnt = s.scalar(select(func.count(Work.work_id))) or 0
        src = s.scalar(select(Source).where(Source.name == config.SOURCE_NAME))
        super_user = s.scalar(select(VlUser).where(VlUser.role == "super_admin"))
    _full = {
        "status": "ok" if db_ok else "degraded",
        "project": "Virtual Library",
        "version": config.VERSION,
        "schema": config.SCHEMA_VERSION,
        "db": db_ok,
        "works": int(works_cnt),
        "emby_server": {
            "name": config.EMBY_SERVER_NAME,
            "server_id": sid,
            "username": super_user.username if super_user else config.EMBY_USERNAME,
            "has_password": bool((super_user and super_user.password_hash) or config.EMBY_PASSWORD),
            "virtual_media_source": vms,
            "mount_lan_host": config.MOUNT_LAN_HOST,
            "mount_tailscale_host": config.MOUNT_TAILSCALE_HOST,
        },
        "worker_heartbeat": hb.value if hb else None,
        "source": {
            "name": config.SOURCE_NAME,
            "health": src.health_status if src else "unknown",
            "last_success_at": src.last_success_at.isoformat() if src and src.last_success_at else None,
        },
    }
    _health_full_cache.update(at=_now, data=_full)
    return _full




# ---------------- 多用户（v2.4.15；v2.4.17 三级权限） ----------------

class LoginReq(BaseModel):
    username: str = ""
    password: str = ""


class UserCreateReq(BaseModel):
    username: str = ""
    password: str = ""
    display_name: str = ""
    role: str = "user"
    spaces: Optional[List[str]] = None


class UserUpdateReq(BaseModel):
    username: Optional[str] = None
    display_name: Optional[str] = None
    password: Optional[str] = None
    enabled: Optional[bool] = None
    role: Optional[str] = None


@router.post("/auth/login")
def auth_login(body: LoginReq, request: Request):
    _ip = request.client.host if request.client else ''
    key = f"{_ip}:{body.username.strip().lower()}"
    if _users.login_rate_limited(key) or _users.login_rate_limited(f"ip:{_ip}"):
        raise HTTPException(status_code=429, detail="登录失败次数过多，请 10 分钟后再试")
    with Session() as s:
        u = _users.authenticate(s, body.username, body.password,
                                allow_empty_password=is_trusted_request(request))
        if u is None:
            _users.note_login_failure(key)
            _users.note_login_failure(f"ip:{_ip}")
            raise HTTPException(status_code=401, detail="用户名或密码不对")
        _users.clear_login_failures(key)
        token = _users.create_session(s, u, kind="web",
                                      device=request.headers.get("user-agent", ""))
        pub = _users.user_public(u)
        s.commit()
    resp = JSONResponse({"ok": True, "user": pub})
    resp.set_cookie(_users.SESSION_COOKIE, token, max_age=_users.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax", path="/")
    return resp


@router.post("/auth/logout")
def auth_logout(request: Request):
    token = (request.cookies.get(_users.SESSION_COOKIE) or "").strip()
    if token:
        with Session() as s:
            _users.revoke_token(s, token)
            s.commit()
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(_users.SESSION_COOKIE, path="/")
    return resp


@router.get("/auth/me")
def auth_me(request: Request):
    """后台登录页口径（老板定）：超级管理员设了密码，内网也输密码；
    没设密码，内网自动进入。已登录时附带 allowed_spaces（按 user_mode_grants 决定前端可见空间与模块）。"""
    from ...core.security import get_user_allowed_spaces

    u = _users.current_user()
    source = request.scope.get("vl_auth_source")
    trusted_network = bool(request.scope.get("vl_trusted"))
    trusted_super_available = bool(request.scope.get("vl_trusted_super_available"))
    explicit_session = source in ("session", "api_token", "client_session")
    allowed_spaces: list[str] = []
    if u is not None:
        with Session() as s:
            allowed_spaces = get_user_allowed_spaces(s, u.get("user_id"), str(u.get("role") or "user"))
            s.commit()
    is_admin = bool(u and u.get("role") in ("super_admin", "admin"))
    return {"ok": u is not None, "version": config.VERSION, "user": u, "auth_source": source,
            "allowed_spaces": allowed_spaces,
            "is_admin": is_admin,
            "explicit_session": explicit_session,
            "trusted_network": trusted_network,
            "trusted_super_available": trusted_super_available,
            "super_has_password": request.scope.get("vl_super_has_password") if trusted_network else None,
            "super_username": request.scope.get("vl_super_username") if trusted_network else None,
            "login_required": not explicit_session and not trusted_super_available}


@router.get("/users", dependencies=[Depends(require_admin)])
def list_users():
    from ...core.security import get_user_allowed_spaces

    with Session() as s:
        _users.ensure_admin(s)
        s.commit()
        rows = s.scalars(select(VlUser).order_by(VlUser.created_at)).all()
        out = []
        for u in rows:
            pub = _users.user_public(u)
            pub["allowed_spaces"] = get_user_allowed_spaces(s, u.user_id, u.role)
            out.append(pub)
        return {"ok": True, "users": out}


class UserSpaceGrantsIn(BaseModel):
    spaces: List[str] = Field(default_factory=lambda: ["regular"])


@router.post("/users/{user_id}/grants", dependencies=[Depends(require_admin)])
def update_user_space_grants(user_id: str, body: UserSpaceGrantsIn):
    """V3.2 设置指定账号可访问的空间集合（regular / midnight / av），撤销空间即时踢出旧会话。"""
    from ...domain.types import Space
    from ...infra.auth_store import grant_user_mode, revoke_user_mode

    try:
        uid = uuid.UUID(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="bad user_id") from exc

    want: set[Space] = set()
    for raw in body.spaces or []:
        try:
            want.add(Space(str(raw).strip().lower()))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"非法空间: {raw}") from exc

    with Session() as s:
        u = s.get(VlUser, uid)
        if not u:
            raise HTTPException(status_code=404, detail="user not found")
        if u.role == "super_admin":
            want.add(Space.REGULAR)  # 超级管理员不可取消常规空间
        for sp in (Space.REGULAR, Space.MIDNIGHT, Space.AV):
            if sp in want:
                grant_user_mode(s, uid, sp)
            else:
                revoke_user_mode(s, uid, sp)
        s.commit()
        return {
            "ok": True,
            "user_id": str(uid),
            "allowed_spaces": [sp.value for sp in (Space.REGULAR, Space.MIDNIGHT, Space.AV) if sp in want],
        }


@router.post("/users", dependencies=[Depends(require_admin)])
def create_user(body: UserCreateReq):
    name = body.username.strip()
    if not _users.valid_username(name):
        raise HTTPException(status_code=400, detail="用户名只能用字母数字中文._-，最长 64")
    if body.role not in ("admin", "user"):
        raise HTTPException(status_code=400, detail="只能新建管理员 / 普通用户，超级管理员唯一不可新建")
    if body.role == "admin" and not _users.is_super():
        raise HTTPException(status_code=403, detail="只有超级管理员能新建管理员")
    if len(body.password or "") < 4:
        raise HTTPException(status_code=400, detail="密码至少 4 位")
    with Session() as s:
        if _users.find_user(s, name):
            raise HTTPException(status_code=400, detail="用户名已存在")
        u = VlUser(username=name, display_name=(body.display_name or name).strip()[:128],
                   password_hash=_users.hash_password(body.password) if body.password else "",
                   role=body.role, enabled=True)
        s.add(u)
        s.flush()
        # V3.2：新建用户自动授予默认常规空间（或按传入 spaces 授权），避免零权限死锁
        from ...domain.types import Space
        from ...infra.auth_store import grant_user_mode
        init_spaces: list[Space] = []
        for raw_sp in (body.spaces if body.spaces is not None else ["regular"]):
            try:
                sp_enum = Space(str(raw_sp).strip().lower())
                if sp_enum not in init_spaces:
                    init_spaces.append(sp_enum)
            except ValueError:
                pass
        if not init_spaces:
            init_spaces = [Space.REGULAR]
        for sp_enum in init_spaces:
            grant_user_mode(s, u.user_id, sp_enum)
        s.commit()
        pub = _users.user_public(u)
        pub["allowed_spaces"] = [sp.value for sp in init_spaces]
        return {"ok": True, "user": pub}


@router.patch("/users/{user_id}", dependencies=[Depends(require_admin)])
def update_user(user_id: str, body: UserUpdateReq, request: Request):
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad user_id")
    with Session() as s:
        u = s.get(VlUser, uid)
        if not u:
            raise HTTPException(status_code=404, detail="user not found")
        me = _users.current_user()
        is_self = bool(me and str(me.get("user_id")) == str(uid))
        # 三级权限：超级管理员不可停用/降级；管理员只能管普通用户（及改自己密码/显示名）
        if u.role == "super_admin" and not _users.is_super():
            raise HTTPException(status_code=403, detail="不能操作超级管理员")
        if u.role == "admin" and not _users.is_super() and not is_self:
            raise HTTPException(status_code=403, detail="管理员不能操作其他管理员")
        if body.role is not None and body.role != u.role and not _users.is_super():
            raise HTTPException(status_code=403, detail="只有超级管理员能调整角色")
        if u.role == "super_admin" and (body.enabled is False or (body.role is not None and body.role != "super_admin")):
            raise HTTPException(status_code=400, detail="超级管理员唯一，不能停用或降级")
        if body.username is not None:
            if u.role != "super_admin" or not _users.is_super():
                raise HTTPException(status_code=403, detail="只有超级管理员能改自己的用户名")
            try:
                u = _users.sync_super_identity(s, username=body.username)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        if body.display_name is not None:
            u.display_name = body.display_name.strip()[:128] or u.username
        if body.password is not None and (body.password or u.role == "super_admin"):
            if body.password and len(body.password) < 4:
                raise HTTPException(status_code=400, detail="密码至少 4 位")
            if u.role == "super_admin":
                if not _users.is_super():
                    raise HTTPException(status_code=403, detail="不能操作超级管理员")
                try:
                    u = _users.sync_super_identity(s, password=body.password)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
            else:
                u.password_hash = _users.hash_password(body.password)
            keep = request.cookies.get(_users.SESSION_COOKIE, "") or extract_emby_token(request)
            _users.revoke_user_sessions(s, uid, keep_token=keep if is_self else "")
        if body.enabled is not None:
            u.enabled = bool(body.enabled)
            if not u.enabled:
                _users.revoke_user_sessions(s, uid)
        if body.role is not None and body.role != u.role:
            if body.role not in ("admin", "user"):
                raise HTTPException(status_code=400, detail="角色只能调整为管理员 / 普通用户，超级管理员唯一")
            u.role = body.role
        super_identity_changed = u.role == "super_admin" and (
            body.username is not None or body.password is not None)
        s.commit()
        if super_identity_changed:
            _users.bump_admin_cache_epoch()
        return {"ok": True, "user": _users.user_public(u)}


@router.delete("/users/{user_id}", dependencies=[Depends(require_admin)])
def delete_user(user_id: str, confirm: str = Query(default="")):
    """删用户须二次确认（前端 confirm + confirm=用户名），连带清其个人数据。"""
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad user_id")
    with Session() as s:
        u = s.get(VlUser, uid)
        if not u:
            raise HTTPException(status_code=404, detail="user not found")
        if confirm.strip() != u.username:
            raise HTTPException(status_code=400, detail="二次确认不匹配，未删除")
        me = _users.current_user()
        if me and str(me.get("user_id")) == str(uid):
            raise HTTPException(status_code=400, detail="不能删除自己")
        if u.role == "super_admin":
            raise HTTPException(status_code=400, detail="超级管理员唯一，不能删除")
        if u.role == "admin" and not _users.is_super():
            raise HTTPException(status_code=403, detail="只有超级管理员能删除管理员")
        from ...models.schema import UserEpisodeState, UserWorkState

        _users.revoke_user_sessions(s, uid)
        for model in (UserWorkState, UserEpisodeState):
            for row in s.scalars(select(model).where(model.user_id == uid)).all():
                s.delete(row)
        for c in s.scalars(select(Collection).where(Collection.owner_user_id == uid)).all():
            for it in s.scalars(select(CollectionItem).where(
                    CollectionItem.collection_id == c.collection_id)).all():
                s.delete(it)
            s.delete(c)
        for ev in s.scalars(select(WatchEvent).where(WatchEvent.user_id == uid)).all():
            s.delete(ev)
        for row in s.scalars(select(AppState).where(AppState.key.like(f"%:{uid}"))).all():
            s.delete(row)
        s.delete(u)
        s.commit()
    invalidate_all_read_caches(history=True)
    invalidate_history_cache(hard=True)  # 该用户 WatchEvent 已删，历史立即消失
    return {"ok": True, "deleted": user_id}


@router.get("/users/{user_id}/insights", dependencies=[Depends(require_admin)])
def user_insights(user_id: str, request: Request):
    """超级管理员查看其他用户观影数据（v2.4.23，老板定）。

    密码哈希不可查看原文、只能重设；本接口只给收藏/评分/待观看/历史/片单，
    仅超级管理员可调用，管理员与普通用户 403，查看写 AuditEvent 留痕。
    """
    me = _users.current_user()
    if not me or me.get("role") != "super_admin":
        raise HTTPException(status_code=403, detail="仅超级管理员可查看其他用户观影数据")
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad user_id")
    with Session() as s:
        u = s.get(VlUser, uid)
        if not u:
            raise HTTPException(status_code=404, detail="user not found")
        def card(w, extra=None):
            d = {"work_id": str(w.work_id), "title": w.canonical_title, "year": w.year,
                 "media_type": w.media_type, "category": w.primary_category}
            if extra:
                d.update(extra)
            return d
        if u.role == "super_admin":
            favs = s.scalars(select(Work).where(Work.is_favorite.is_(True))
                             .order_by(Work.last_seen_at.desc()).limit(50)).all()
            rated = s.scalars(select(Work).where(Work.personal_rating.is_not(None))
                              .order_by(Work.personal_rating.desc(), Work.last_seen_at.desc()).limit(50)).all()
            watchlist = s.scalars(select(Work).where(Work.is_favorite.is_(True), Work.is_played.is_(False))
                                  .order_by(Work.last_seen_at.desc()).limit(50)).all()
            counts = {
                "favorites": s.scalar(select(func.count(Work.work_id)).where(Work.is_favorite.is_(True))) or 0,
                "ratings": s.scalar(select(func.count(Work.work_id)).where(Work.personal_rating.is_not(None))) or 0,
                "played": s.scalar(select(func.count(Work.work_id)).where(Work.is_played.is_(True))) or 0,
                "watchlist": s.scalar(select(func.count(Work.work_id)).where(
                    Work.is_favorite.is_(True), Work.is_played.is_(False))) or 0,
                "collections": s.scalar(select(func.count(Collection.collection_id)).where(
                    Collection.owner_user_id.is_(None))) or 0,
            }
            fav_list = [card(w) for w in favs]
            rating_list = [card(w, {"personal_rating": w.personal_rating}) for w in rated]
            watch_list = [card(w) for w in watchlist]
            ev_q = select(WatchEvent).where(WatchEvent.user_id.is_(None))
        else:
            from ...models.schema import UserWorkState
            rows = s.execute(select(UserWorkState, Work).join(
                Work, Work.work_id == UserWorkState.work_id).where(
                UserWorkState.user_id == uid)).all()
            fav_rows = [(st, w) for st, w in rows if st.is_favorite]
            rated_rows = sorted([(st, w) for st, w in rows if st.personal_rating is not None],
                                key=lambda x: -(x[0].personal_rating or 0))
            wl_rows = [(st, w) for st, w in rows
                       if (st.is_favorite or st.queue_manual) and not st.is_played
                       and st.queue_override != "dismissed"]
            counts = {
                "favorites": len(fav_rows), "ratings": len(rated_rows),
                "played": sum(1 for st, _w in rows if st.is_played),
                "watchlist": len(wl_rows),
                "collections": s.scalar(select(func.count(Collection.collection_id)).where(
                    Collection.owner_user_id == uid)) or 0,
            }
            fav_list = [card(w) for _st, w in fav_rows[:50]]
            rating_list = [card(w, {"personal_rating": st.personal_rating}) for st, w in rated_rows[:50]]
            watch_list = [card(w) for _st, w in wl_rows[:50]]
            ev_q = select(WatchEvent).where(WatchEvent.user_id == uid)
        events = s.scalars(ev_q.order_by(WatchEvent.created_at.desc()).limit(50)).all()
        counts["history_events"] = s.scalar(
            select(func.count(WatchEvent.id)).where(
                WatchEvent.user_id.is_(None) if u.role == "super_admin"
                else WatchEvent.user_id == uid)) or 0
        titles = {}
        if events:
            for w in s.scalars(select(Work).where(
                    Work.work_id.in_([e.work_id for e in events]))).all():
                titles[w.work_id] = w.canonical_title
        history = [{"title": titles.get(e.work_id, ""), "kind": e.kind,
                    "at": e.created_at.isoformat() if e.created_at else None} for e in events]
        s.add(AuditEvent(kind="super_view_user_insights", actor=me.get("username", ""),
                         detail={"target_user_id": str(uid), "target_username": u.username,
                                 "ip": request.client.host if request.client else ""}))
        s.commit()
        return {"ok": True, "user": _users.user_public(u), "counts": counts,
                "favorites": fav_list, "ratings": rating_list,
                "watchlist": watch_list, "history": history,
                "password_note": "密码哈希不可查看原文，只能重设"}


def _mode_work_conds(amode):
    """v2.5.63：模式作品集 SQL 谓词（与快照 alive+分类过滤等价）。

    旧实现把近 4749 个 UUID 以 ANY 数组传 PG，每次 dashboard 重算
    序列化数组占约 150ms；改 JOIN works 按谓词过滤，计数口径不变。"""
    from sqlalchemy import exists as _exists, or_ as _or
    conds = [Work.merged_into_work_id.is_(None),
             ~_exists(select(Tombstone.tombstone_id).where(
                 Tombstone.work_id == Work.work_id,
                 Tombstone.active.is_(True), Tombstone.scope == "work"))]
    if amode == "av":
        conds.append(_or(Work.classification_state == "av",
                         Work.primary_category == "AV"))
    elif amode == "only":
        conds.append(Work.classification_state != "av")
        conds.append(Work.primary_category != "AV")
        conds.append(_or(Work.classification_state == "midnight",
                         Work.primary_category == "午夜剧场"))
    elif amode == "exclude":
        # v2.5.77 pending 低置信不进常规（全库可见）；V3 AV 绝不进常规
        conds.append(Work.classification_state != "av")
        conds.append(Work.primary_category != "AV")
        conds.append(Work.primary_category != "午夜剧场")
        conds.append(Work.classification_state != "midnight")
        conds.append(Work.review_status != "pending")
    else:
        conds.append(Work.classification_state != "av")
        conds.append(Work.primary_category != "AV")
    return conds


def _home_board_payload(amode, all_mode_works, top_categories, wq_infos, session):
    """虚拟 Emby 服看板（虚拟服口径，三模式隔离）。

    与 TTD Emby 看板区别：这里统计 Virtual Library 登记的作品与融合观看历史
    （Trakt + Emby last_played_at + 本地事件），不是单台真实 Emby 的播放日志；
    数字会与 TTD 看板不同，页面已标注口径。
    """
    cst = timezone(timedelta(hours=8))
    today = datetime.now(cst).date()
    by_id = {w.work_id: w for w in all_mode_works}
    mode_wids = set(by_id)

    cover_prefix = {"exclude": "regular", "all": "full", "only": "midnight", "av": "AV"}.get(amode, "regular")
    cover_mode = {"exclude": "living_room", "all": "normal", "only": "midnight_only", "av": "av_only"}.get(amode, "living_room")

    def _poster(w):
        return f"/{cover_prefix}/emby/Items/{w.work_id.hex}/Images/Primary?raw=1"

    _sub_wids_hb: set = set()
    _av_sub_codes_hb: set = set()
    try:
        if amode == "av":
            from ...services.avdb_sync import get_cached_avdb_subscriptions as _get_avdb_hb
            for _ai in (_get_avdb_hb(session).get("items") or []):
                if not _ai.get("completed") and _ai.get("number"):
                    _av_sub_codes_hb.add(str(_ai.get("number")).strip().upper())
        else:
            _sub_wids_hb = set(session.scalars(
                select(SubscriptionIntent.work_id).where(
                    SubscriptionIntent.status != "ended",
                    SubscriptionIntent.work_id.is_not(None),
                )
            ).all())
    except Exception:
        pass

    def _work_card(w, extra=None):
        _is_sub = (w.work_id in _sub_wids_hb)
        d = {
            "work_id": str(w.work_id), "title": w.canonical_title, "year": w.year,
            "rating": w.rating, "media_type": w.media_type,
            "category": w.primary_category, "poster_url": _poster(w),
            "overview": (w.overview or "")[:140],
            "is_favorite": bool(w.is_favorite), "favorite_intent": favorite_intent_of(w),
            "is_subscribed": _is_sub,
            "personal_rating": w.personal_rating, "is_played": bool(w.is_played),
            "is_finished": bool((wq_infos.get(w.work_id) or {}).get("is_finished")),
            "episode_count": w.episode_count,
        }
        if extra:
            d.update(extra)
        return d

    # 总集数按当前模式作品的已登记集数，并拆已入库/意向（v2.5.44）：
    # KPI 主数只数已入库，意向集数单列，避免意向作品撑大资源统计。
    episodes_owned = 0
    episodes_intent = 0
    if mode_wids:
        for _st, _n in session.execute(
                select(Work.asset_status, func.count(Episode.episode_id))
                .join(Work, Work.work_id == Episode.work_id)
                .where(*_mode_work_conds(amode))
                .group_by(Work.asset_status)).all():
            if _st == "owned":
                episodes_owned = int(_n or 0)
            else:
                episodes_intent += int(_n or 0)
    episodes_total = episodes_owned + episodes_intent

    # 观看历史融合条目（已缓存）按模式过滤：播放次数/时长/趋势/排行榜同源
    try:
        entries_all = get_history_entries_cached(_build_watch_history_entries)
    except Exception:
        entries_all = []
    entries = []
    for e in entries_all:
        cat = str(e.get("category") or "")
        if amode == "av":
            if cat != "AV":
                continue
        else:
            if cat == "AV":
                continue
            if amode == "only" and cat != "午夜剧场":
                continue
            if amode == "exclude" and cat == "午夜剧场":
                continue
        entries.append(e)

    def _plays(e):
        return max(1, int(e.get("episode_count") or 0))

    play_count = sum(_plays(e) for e in entries)
    duration_min = sum(int(e.get("runtime_min") or 0) for e in entries)

    def _entry_date(e):
        raw = str(e.get("watched_at") or "")
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(cst).date()
        except Exception:
            return None

    dated = [(d, _plays(e)) for e in entries if (d := _entry_date(e)) is not None]

    def _trend_daily(days=30):
        buckets = {today - timedelta(days=i): 0 for i in range(days - 1, -1, -1)}
        for d, n in dated:
            if d in buckets:
                buckets[d] += n
        return [{"label": d.strftime("%m-%d"), "value": v} for d, v in buckets.items()]

    def _trend_weekly(weeks=12):
        monday = today - timedelta(days=today.weekday())
        starts = [monday - timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
        buckets = {st: 0 for st in starts}
        for d, n in dated:
            st = d - timedelta(days=d.weekday())
            if st in buckets:
                buckets[st] += n
        return [{"label": d.strftime("%m-%d"), "value": v} for d, v in buckets.items()]

    def _trend_monthly(months=12):
        keys = []
        y, m = today.year, today.month
        for _ in range(months):
            keys.append((y, m))
            m -= 1
            if m == 0:
                y, m = y - 1, 12
        keys.reverse()
        buckets = {k: 0 for k in keys}
        for d, n in dated:
            if (d.year, d.month) in buckets:
                buckets[(d.year, d.month)] += n
        return [{"label": f"{y}-{m:02d}", "value": v} for (y, m), v in buckets.items()]

    # 我的媒体库：一级媒体库宽版封面（自生成一键样式 / 手动上传优先），点击进对应大类
    libraries = []
    cover_style = load_cover_style_settings(session).get("primary", "arch")
    if amode == "av":
        # v3.5.9：AV 看板「我的媒体库」只显示主映射媒体库（一级大类 +
        # 已升主映射的二级），不显示未升主的二级分类；顺序/显隐/改名
        # 与播放器 Views 主映射同口径。
        from ...domain.av.classifier import AV_CATEGORY_TREE, AV_VIRTUAL_LIBRARIES
        from ...db.session import get_emby_views_settings as _gevs_av
        from ...db.session import mapping_display_name as _mdn_av
        from ...infra.av_store import count_av_categories
        _vcfg_av = _gevs_av(session, mode="av_only")
        _hidden_av = set(_vcfg_av.get("hidden") or [])
        _order_av = {n: i for i, n in enumerate(_vcfg_av.get("order") or [])}
        _promoted_av = [str(x) for x in (_vcfg_av.get("promoted_boxsets") or [])]
        _want_av = [g for g, _kids in AV_CATEGORY_TREE]
        for _pid in _promoted_av:
            if _pid.startswith("av_cat_"):
                try:
                    _want_av.append(AV_VIRTUAL_LIBRARIES[int(_pid[len("av_cat_"):])])
                except Exception:
                    pass
        _lib_counts = count_av_categories(session, _want_av)
        _av_libs = []
        for idx, (gname, _kids) in enumerate(AV_CATEGORY_TREE):
            cnt = int(_lib_counts.get(gname) or 0)
            cover_id = f"av_grp_{idx:02d}"
            if cnt <= 0 or gname in _hidden_av or cover_id in _hidden_av:
                continue
            _av_libs.append((_order_av.get(gname, 20 + idx), gname, cnt, cover_id, gname))
        for _pid in _promoted_av:
            if not _pid.startswith("av_cat_") or _pid in _hidden_av:
                continue
            try:
                _cidx = int(_pid[len("av_cat_"):])
                _cname = AV_VIRTUAL_LIBRARIES[_cidx]
            except Exception:
                continue
            cnt = int(_lib_counts.get(_cname) or 0)
            if cnt <= 0:
                continue
            _parent = next((g for g, kids in AV_CATEGORY_TREE if _cname in kids), "")
            _rank = _order_av.get(_pid, _order_av.get(_parent, 20) + 0.5)
            _av_libs.append((_rank, _cname, cnt, _pid, _pid))
        _av_libs.sort(key=lambda x: x[0])
        for _rank, vname, cnt, cover_id, _rename_key in _av_libs:
            custom_tag = _custom_cover_tag(_users.cover_scope(cover_mode), cover_id, "Backdrop", level="primary")
            cover_version = custom_tag or f"{cover_style}-{cnt}"
            libraries.append({
                "name": _mdn_av(_vcfg_av, _rename_key, vname), "category": vname,
                "count": cnt, "cover_id": cover_id,
                "poster_url": f"/AV/emby/Items/{cover_id}/Images/Backdrop?level=primary&v={cover_version}",
                "has_custom": bool(custom_tag),
                "cover_source": "custom" if custom_tag else "generated",
            })
    else:
        for tc in top_categories:
            name = tc.get("name") or ""
            count = int(tc.get("count") or 0)
            if name == "午夜剧场":
                cover_id = f"cat_{STANDARD_CATEGORIES.index(name):02d}"
            elif name in PRIMARY_TOP_GROUPS:
                cover_id = f"top_{PRIMARY_TOP_GROUPS.index(name):02d}"
            else:
                continue
            custom_tag = _custom_cover_tag(_users.cover_scope(cover_mode), cover_id, "Backdrop", level="primary")
            cover_version = custom_tag or f"{cover_style}-{count}"
            libraries.append({
                "name": name, "count": count, "cover_id": cover_id,
                "poster_url": f"/{cover_prefix}/emby/Items/{cover_id}/Images/Backdrop?level=primary&v={cover_version}",
                "has_custom": bool(custom_tag),
                "cover_source": "custom" if custom_tag else "generated",
            })

    # 最近入库：资源真实入库时间（emby_date_created 优先）每部取最新
    recent = []
    if mode_wids:
        rows = session.execute(
            select(ResourceVersion.work_id,
                   func.max(func.coalesce(ResourceVersion.emby_date_created, ResourceVersion.first_seen_at)).label("added_at"))
            .join(Work, Work.work_id == ResourceVersion.work_id)
            .where(*_mode_work_conds(amode))
            .group_by(ResourceVersion.work_id)
            .order_by(desc("added_at"))
            .limit(60)
        ).all()
        for wid, added_at in rows:
            w = by_id.get(wid)
            if not w or w.asset_status != "owned":
                continue
            recent.append(_work_card(w, {"added_at": added_at.isoformat() if added_at else None, "watch_bucket": (wq_infos.get(wid) or {}).get("bucket", "")}))
            if len(recent) >= 12:
                break

    # 继续播放：观看中队列按最近观看倒序
    cont = []
    watching = [(wid, info) for wid, info in (wq_infos or {}).items()
                if info.get("bucket") == "watching" and wid in by_id]
    watching.sort(key=lambda x: str(x[1].get("last_played_at") or ""), reverse=True)
    for wid, info in watching[:12]:
        w = by_id[wid]
        nxt = info.get("next_episode") or {}
        last = info.get("last_watched_episode") or {}
        cont.append(_work_card(w, {
            "progress_pct": info.get("progress_pct"),
            "next_label": nxt.get("label") or "",
            "last_label": last.get("label") or "",
            "last_played_at": info.get("last_played_at"), "watch_bucket": "watching",
        }))

    # v3.4.8 按当前空间分流基本盘服名与口径说明（AV 独立域绝不显示影视基本盘或 Trakt）
    try:
        target_domain = "av" if amode == "av" else "film"
        _cand_sources = session.scalars(
            select(Source).where(
                Source.kind == "emby",
                Source.default_sync_domain == target_domain,
                Source.role == "owned_media",
                Source.enabled.is_(True),
            ).order_by(desc(Source.is_default_base), Source.created_at)
        ).all()
        _base_src = _cand_sources[0] if _cand_sources else None
        if _base_src is None and amode != "av":
            _base_src = session.scalar(select(Source).where(Source.kind == "emby").order_by(Source.created_at))
        _base_name = display_source_name(_base_src) if _base_src else ""
    except Exception:
        _base_name = ""
    mode_label = {"exclude": "常规模式", "all": "全库模式", "only": "午夜模式", "av": "AV 模式"}.get(amode, amode)
    if amode == "av":
        board_note = (
            "作品主数只数 AV 独立基本盘已入库【"
            + (_base_name or "AV 基本盘")
            + "】，与常规/午夜物理隔离；观看历史仅统计 AV 域 Emby 与本地事件（绝不接入 Trakt）。"
        )
        av_zh_sub_cnt = 0
        av_actress_set: set = set()
        try:
            from ...models.schema import AvWorkMeta
            # v3.5.7 只查两列（此前全字段 ORM 加载 1306 行含大 JSON）
            for _has_zh, _actresses in session.execute(
                select(AvWorkMeta.has_zh_sub, AvWorkMeta.actresses)
                .where(AvWorkMeta.work_id.in_(mode_wids))).all() if mode_wids else []:
                if _has_zh:
                    av_zh_sub_cnt += 1
                for _act in (_actresses or []):
                    _ac = str(_act or "").strip()
                    if _ac:
                        av_actress_set.add(_ac)
        except Exception:
            pass
    else:
        board_note = (
            "电影/剧集/总集数主数只数已入库【"
            + (_base_name or "基本盘")
            + "】，意向作品单列；观看历史为融合口径（Trakt + Emby + 本地事件）。"
        )
        av_zh_sub_cnt = 0
        av_actress_set = set()
    return {
        "scope": "virtual",
        "scope_label": "虚拟服口径",
        "mode": amode,
        "mode_label": mode_label,
        "date": today.isoformat(),
        "note": board_note,
        "overview": {
            # v2.5.44：KPI 主数=已入库 owned，意向 intent 单列，总数保留 *_total
            "movies": sum(1 for w in all_mode_works if w.media_type == "movie" and w.asset_status == "owned"),
            "movies_intent": sum(1 for w in all_mode_works if w.media_type == "movie" and w.asset_status != "owned"),
            "movies_total": sum(1 for w in all_mode_works if w.media_type == "movie"),
            "series": sum(1 for w in all_mode_works if w.media_type == "tv" and w.asset_status == "owned"),
            "series_intent": sum(1 for w in all_mode_works if w.media_type == "tv" and w.asset_status != "owned"),
            "series_total": sum(1 for w in all_mode_works if w.media_type == "tv"),
            "episodes": episodes_owned,
            "episodes_intent": episodes_intent,
            "episodes_total": episodes_total,
            "av_owned": sum(1 for w in all_mode_works if w.asset_status == "owned"),
            "av_intent": sum(1 for w in all_mode_works if w.asset_status != "owned"),
            "av_zh_sub": av_zh_sub_cnt,
            "av_actress_count": len(av_actress_set),
            "play_count": int(play_count),
            "active_audience": 1 if entries else 0,
            "duration_hours": int(round(duration_min / 60)) if duration_min else 0,
        },
        "libraries": libraries,
        "recent": recent,
        "continue": cont,
        "trends": {"30d": _trend_daily(), "12w": _trend_weekly(), "12m": _trend_monthly()},
        "ranking": ([{
            "name": config.EMBY_USERNAME or "TheOne",
            "play_count": int(play_count),
            "duration_hours": int(round(duration_min / 60)) if duration_min else 0,
        }] if entries else []),
    }


@router.get("/dashboard", dependencies=[Depends(require_api_auth)])
def dashboard(request: Request, adult_mode: str = Query(default="exclude")):
    from ...core.security import enforce_web_space_access

    amode = (adult_mode or "exclude").strip().lower()
    if amode not in ("exclude", "all", "only", "av"):
        amode = "exclude"
    enforce_web_space_access(amode)
    return get_cached_json_response(f"dashboard:{amode}:{is_trusted_request(request)}", lambda: _dashboard_uncached(amode, request))


def _src_best_latency(r):
    lines = (r.config_json or {}).get("lines") or []
    vals = [int(x["latency_ms"]) for x in lines
            if isinstance(x, dict) and x.get("latency_ms") is not None]
    if vals:
        return min(vals)
    v = (r.config_json or {}).get("last_latency_ms")
    return int(v) if v is not None else None


def _src_next_sync_at(r, _progress_last=None):
    from datetime import timedelta
    if r.kind == "emby" and r.last_success_at:
        return (r.last_success_at + timedelta(
            hours=float(config.SYNC_INTERVAL_HOURS or 24))).isoformat()
    if r.kind != "mp" and progress_sync_enabled(r):
        try:
            if _progress_last is not None:
                _last = _progress_last
            else:
                from ...services.app_state import read_state
                with Session() as _s:
                    _last, _ = read_state(_s, "progress_sync_last_run")
            _fin = _last.get("finished_at")
            if _fin:
                from datetime import datetime as _dt
                return (_dt.fromisoformat(str(_fin).replace("Z", "+00:00"))
                        + timedelta(days=30)).isoformat()
        except Exception:
            pass
    return None


def _dashboard_uncached(amode: str, request: Request):
    from ...services.classifier import is_av_visible, is_midnight_visible, is_regular_visible

    alive_all, _by_id, dead = get_alive_works_snapshot()
    if amode == "av":
        all_mode_works = [w for w in alive_all if is_av_visible(w)]
    elif amode == "only":
        all_mode_works = [w for w in alive_all if is_midnight_visible(w)]
    elif amode == "exclude":
        all_mode_works = [w for w in alive_all if is_regular_visible(w)]
    else:
        all_mode_works = [w for w in alive_all if not is_av_visible(w)]

    total_works = len(all_mode_works)
    movies = 0
    series = 0
    works_owned = 0
    movies_owned = 0
    series_owned = 0
    favorites = 0
    missing_sources_cnt = 0
    unmatched_cnt = 0
    missing_center_ids = set()
    rated_cnt = 0
    unrated_played_cnt = 0
    rewatch = 0
    rw_ten_cnt = 0
    rw_tag_counts: Dict[str, int] = {}
    mode_wids = set()
    for w in all_mode_works:
        mode_wids.add(w.work_id)
        if w.media_type == "movie":
            movies += 1
            if w.asset_status == "owned":
                movies_owned += 1
        elif w.media_type == "tv":
            series += 1
            if w.asset_status == "owned":
                series_owned += 1
        if w.asset_status == "owned":
            works_owned += 1
        if is_loved_favorite(w):  # 计数统一：want 不计影视收藏
            favorites += 1
        if is_work_missing_source(w):
            missing_sources_cnt += 1
            missing_center_ids.add(w.work_id)
        if amode != "av" and _is_unmatched_work(w):
            unmatched_cnt += 1
            missing_center_ids.add(w.work_id)
        pr = int(w.personal_rating or 0)
        if pr > 0:
            rated_cnt += 1
        elif w.is_played:
            unrated_played_cnt += 1
        if w.rewatch_worthy or pr >= 9:
            rewatch += 1
            if pr == 10:
                rw_ten_cnt += 1
            for tg in (w.personal_tags or []):
                tgs = str(tg).strip()
                if tgs:
                    rw_tag_counts[tgs] = rw_tag_counts.get(tgs, 0) + 1
    rewatch_tags = ([{"name": "10分殿堂", "count": rw_ten_cnt}] if rw_ten_cnt > 0 else []) + [
        {"name": k, "count": v} for k, v in sorted(rw_tag_counts.items(), key=lambda x: (-x[1], x[0]))
    ]

    with Session() as s:
        # 待观看/观看中派生判定（支持常规/全库/午夜三态全站一致）
        wq_infos = compute_watch_queue(s, adult_mode=amode)
        wq_counts = queue_counts(wq_infos)
        watchlist = wq_counts["queued"]
        watching_cnt = wq_counts["watching_total"]

        # v2.3.75 老板定：未入库/待观看在分类库全部显示，分类计数含待观看（与待观看队列并存）
        cat_map: Dict[str, int] = {}
        for w in all_mode_works:
            cname = str(w.primary_category or "未分类")
            cat_map[cname] = cat_map.get(cname, 0) + 1
        categories = [{"name": "观看中", "count": int(watching_cnt)}, {"name": "待观看", "count": int(watchlist)}] + [
            {"name": c, "count": cat_map[c]} for c in STANDARD_CATEGORIES if c in cat_map
        ]
        # 8 大一级形态分类聚合计数（与播放器首页 1:1 对齐）
        top_map: Dict[str, int] = {g: 0 for g in PRIMARY_TOP_GROUPS}
        for c_name, c_cnt in cat_map.items():
            tg = category_top_group(c_name)
            top_map[tg] = top_map.get(tg, 0) + c_cnt
        # 智能媒体库二级（地区子片单，与播放器 TOP_REGION_DEFS 同口径；计数按 Web 点击筛选口径：
        # 电影动画电影跨地区单列、地区数不含动画电影，二级之和=一级；空地区不显示）
        _region_children = (("cn", "大陆"), ("hktw", "港台"), ("western", "欧美"),
                            ("kr", "韩国"), ("jp", "日本"), ("sea", "东南亚"), ("other", "其他"))
        _child_counts: Dict[str, Dict[str, int]] = {g: {} for g in PRIMARY_TOP_GROUPS}
        for w in all_mode_works:
            tg = category_top_group(w.primary_category or "", w.media_type)
            cat = str(w.primary_category or "")
            if tg == "午夜剧场":
                key = midnight_subcategory(
                    w.origin_country or [], w.original_title or "",
                    str((w.meta_json or {}).get("official_rating") or ""), work=w)
            elif tg == "动漫":
                key = cat if cat in ("国漫", "日漫", "欧美动漫") else "欧美动漫"
            elif tg == "电影" and cat == "动画电影":
                key = "anim"
            else:
                key = work_region_code(w)
            _child_counts[tg][key] = _child_counts[tg].get(key, 0) + 1

        def _children_for(g: str):
            if g == "午夜剧场":
                defs = [(r, r) for r in MIDNIGHT_SUBCATEGORIES]
            elif g == "动漫":
                defs = [("国漫", "国漫"), ("日漫", "日漫"), ("欧美动漫", "欧美动漫")]
            elif g == "电影":
                defs = list(_region_children) + [("anim", "动画电影")]
            else:
                defs = list(_region_children)
            kids = [{"key": k, "name": lb, "count": int(_child_counts[g].get(k, 0))}
                    for k, lb in defs if _child_counts[g].get(k, 0) > 0]
            # v2.4.81 哥哥定：Web 侧边栏不显示「最近添加」（Web 可直接看全部按入库排序）；
            # 「最近添加」只保留在播放器合集模式（router.py TOP_REGION_DEFS / 午夜子片单）
            return kids

        if amode == "av":
            from ...domain.av.classifier import AV_CATEGORY_TREE
            from ...infra.av_store import count_av_categories, get_av_display_settings
            _av_hide = bool(get_av_display_settings(s).get("hide_censored_after_cracked"))
            # v3.5.7 / v3.5.70：一次扫描算全部一级/二级计数（合集系列均计为 1 部）
            _all_names = [g for g, _ in AV_CATEGORY_TREE] + [k for _, kids in AV_CATEGORY_TREE for k in kids]
            _av_counts = count_av_categories(
                s, _all_names, hide_censored_after_cracked=_av_hide, zh_sub_group="日系 AV", fold_series=True)
            top_categories = []
            for _grp_name, _sub_names in AV_CATEGORY_TREE:
                _kids = []
                for _sn in _sub_names:
                    if _sn == "中文字幕" and _grp_name == "日系 AV":
                        _scnt = int(_av_counts.get("日系 AV|zh") or 0)
                    else:
                        _scnt = int(_av_counts.get(_sn) or 0)
                    _kids.append({"key": _sn, "name": _sn, "count": int(_scnt)})
                top_categories.append({"name": _grp_name,
                                       "count": int(_av_counts.get(_grp_name) or 0),
                                       "children": _kids})
            # v3.5.70 / v3.5.71 方案 A：AV 首页左侧徽标同步按合集计 1 部（PG 走 =ANY 数组绑定避免 1700 参数展开）
            from ...models.schema import AvWorkMeta as _AvDashM
            _av_m_rows = {
                row[0]: (row[1] or [], str(row[2] or ""))
                for row in s.execute(
                    select(_AvDashM.work_id, _AvDashM.av_tags, _AvDashM.primary_av_category)
                    .where(id_in(_AvDashM.work_id, [w.work_id for w in all_mode_works], s))
                ).all()
            } if all_mode_works else {}
            _seen_av_ser: set[str] = set()
            _folded_tot = 0
            for _aw in all_mode_works:
                _t_list, _p_cat = _av_m_rows.get(_aw.work_id, ([], ""))
                _am_stub = type("_S", (), {"av_tags": _t_list, "primary_av_category": _p_cat})()
                _sn_aw = _extract_av_series_name(_aw, _am_stub)
                if _sn_aw:
                    if _sn_aw in _seen_av_ser:
                        continue
                    _seen_av_ser.add(_sn_aw)
                _folded_tot += 1
            total_works = _folded_tot
        else:
            top_categories = [{"name": g, "count": int(top_map.get(g, 0)),
                               "children": _children_for(g)}
                              for g in PRIMARY_TOP_GROUPS if top_map.get(g, 0) > 0]

        # v2.5.44：集数/资源数按当前模式过滤（此前全库数，午夜/常规与看板对不上）
        # v2.5.63：JOIN 谓词替代 ANY(4749 UUID)；资源/失效一次查询两计数
        _mc = _mode_work_conds(amode)
        episodes = s.scalar(select(func.count(Episode.episode_id))
                            .join(Work, Work.work_id == Episode.work_id)
                            .where(*_mc)) or 0
        _res_row = s.execute(
            select(func.count(ResourceVersion.resource_id),
                   func.count(ResourceVersion.resource_id).filter(
                       ResourceVersion.availability.in_(
                           ("suspected_missing", "long_missing"))))
            .join(Work, Work.work_id == ResourceVersion.work_id)
            .where(*_mc)).one()
        resources, stale = int(_res_row[0] or 0), int(_res_row[1] or 0)
        # v3.5.56：侧边栏缺源中心角标与缺源中心「全部问题」完全对齐（缺源 ∪ 待匹配 ∪ 疑似断源去重作品数）
        if stale > 0:
            _stale_wids = set(
                s.scalars(
                    select(ResourceVersion.work_id)
                    .where(
                        ResourceVersion.availability.in_(("suspected_missing", "long_missing")),
                        ResourceVersion.work_id.is_not(None),
                    )
                    .distinct()
                ).all()
            ) & mode_wids
            missing_center_ids |= _stale_wids
        sources = s.scalars(select(Source)).all()
        last_run = s.scalar(select(SyncRun).order_by(SyncRun.started_at.desc()).limit(1))
        from ...emby_server.router import EROTIC_COLLECTION_PREFIX, MOVED_COLLECTION_NAMES
        all_cols = [c for c in s.scalars(select(Collection)).all() if _collection_visible(c)]
        _col_assign = get_collection_assignments(s)
        def _is_mid_col_name(nm: str) -> bool:
            s_nm = nm or ""
            return s_nm.startswith(EROTIC_COLLECTION_PREFIX) or ("午夜" in s_nm) or ("情欲" in s_nm)
        def _is_av_col_obj(c) -> bool:
            s_nm = c.name or ""
            return _col_assign.get(f"col_{c.collection_id.hex}", "") == "av" or s_nm.startswith(("AV", "🔞"))
        def _is_mid_col_obj(c) -> bool:
            # 与片单页 _list_collections_uncached 同口径：归属午夜或名带午夜标记
            return (not _is_av_col_obj(c)) and (
                _col_assign.get(f"col_{c.collection_id.hex}", "") == "midnight"
                or _is_mid_col_name(c.name))
        if amode == "av":
            collections_cnt = sum(1 for c in all_cols if _is_av_col_obj(c))
        elif amode == "only":
            collections_cnt = sum(1 for c in all_cols if _is_mid_col_obj(c))
        elif amode == "all":
            collections_cnt = sum(1 for c in all_cols if not _is_av_col_obj(c) and c.name not in MOVED_COLLECTION_NAMES)
        else:
            collections_cnt = sum(1 for c in all_cols if not _is_av_col_obj(c) and c.name not in MOVED_COLLECTION_NAMES and not _is_mid_col_obj(c))
        vms = get_virtual_media_source_enabled(s)
        sid = get_server_id(s)
        bcfg = get_backup_settings(s)
        tmdb_ok = bool(get_tmdb_api_key(s))
        trakt_st = get_trakt_public_status(s)
        fav_persons_cnt = len(get_favorite_persons(s, amode))  # 人物收藏三空间隔离计数
        sp_all = get_smart_playlists(s)
        if amode == "av":
            sp_list = [sp for sp in sp_all if str((sp.get("rule") or {}).get("top_group") or "") == "AV" or str(sp.get("scope") or "") == "av"]
        elif amode == "only":
            sp_list = [sp for sp in sp_all if str((sp.get("rule") or {}).get("top_group") or "") == "午夜剧场" or bool((sp.get("rule") or {}).get("midnight_tier"))]
        elif amode == "exclude":
            sp_list = [sp for sp in sp_all if str((sp.get("rule") or {}).get("top_group") or "") not in ("午夜剧场", "AV") and not bool((sp.get("rule") or {}).get("midnight_tier")) and str(sp.get("scope") or "") != "av"]
        else:
            sp_list = [sp for sp in sp_all if str((sp.get("rule") or {}).get("top_group") or "") != "AV" and str(sp.get("scope") or "") != "av"]
        # 「我的片单」计数 = 该模式智能片单 + 自定义片单实数（与片单页同口径）
        collections_cnt = int(collections_cnt) + len(sp_list)
        if _users.is_privileged():
            # v2.5.9：侧边栏订阅数与订阅中心同口径，按来源标记分档
            # （旧口径按作品大类，午夜加入的非午夜作品常规多算/午夜少算）
            _sub_rows = s.execute(
                select(SubscriptionIntent.detail, Work.primary_category)
                .outerjoin(Work, Work.work_id == SubscriptionIntent.work_id)
                .where(SubscriptionIntent.status != "ended")).all()
            if amode == "av":
                try:
                    from ...services.avdb_sync import get_cached_avdb_subscriptions
                    _avdb_view = get_cached_avdb_subscriptions(s)
                    subs_cnt = int((_avdb_view.get("counts") or {}).get("active_total") or 0) if _avdb_view.get("configured") else 0
                except Exception:
                    subs_cnt = 0
            else:
                subs_cnt = sum(
                    1 for _d, _cat in _sub_rows
                    if amode == "all"
                    or (subscription_scope(_d or {}, _cat or "") == "midnight") == (amode == "only"))
        else:
            subs_cnt = 0
        # V3.4.1 午夜 / AV 待审核严格分轨，常规空间纯净不显示待审核（为 0 自动隐藏）
        if amode == "exclude":
            _pending_review_cnt = 0
        elif amode == "only":
            _pending_review_cnt = sum(
                1 for w in alive_all
                if getattr(w, "classification_state", "") != "av"
                and getattr(w, "primary_category", "") != "AV"
                and (getattr(w, "review_status", "") or "") == "pending"
            )
        elif amode == "av":
            _pending_review_cnt = sum(
                1 for w in all_mode_works
                if (getattr(w, "review_status", "") or "") == "pending"
            )
        else:
            _pending_review_cnt = sum(
                1 for w in all_mode_works
                if (getattr(w, "review_status", "") or "") == "pending"
            )
        # v3.5.7 / C4 墓碑回收站按模式计数（排除已彻底清除的防复活指纹行）：
        from ...services.tombstone_service import count_active_tombstones_by_space
        tombstones_cnt = count_active_tombstones_by_space(s, amode)
        home_board = _home_board_payload(amode, all_mode_works, top_categories, wq_infos, s)
        # v2.5.63：进度同步上次完成只读一次（旧实现每服开新 Session 重读）
        try:
            from ...services.app_state import read_state as _read_state
            _progress_last, _ = _read_state(s, "progress_sync_last_run")
        except Exception:
            _progress_last = {}
        try:
            from ...services.avdb_sync import get_avdb_public_config as _get_avdb_pub, get_cached_avdb_subscriptions as _get_avdb_st
            _avdb_pub_cfg = _get_avdb_pub(s) or {}
            _avdb_pub_url = str(_avdb_pub_cfg.get("base_url") or "")
            _avdb_st_view = _get_avdb_st(s) if _users.is_privileged() else {}
            _avdb_cnts = (_avdb_st_view.get("counts") or {}) if isinstance(_avdb_st_view, dict) else {}
            _avdb_status_payload = {
                "configured": bool(_avdb_pub_cfg.get("configured")),
                "enabled": bool(_avdb_pub_cfg.get("enabled")),
                "health_status": str(_avdb_pub_cfg.get("health_status") or "unconfigured"),
                "movie_count": int(_avdb_cnts.get("active_total") or 0),
                "actor_count": int(_avdb_cnts.get("actor_total") or 0),
                "warning": str((_avdb_st_view.get("javdb_account") or {}).get("warning") or _avdb_pub_cfg.get("last_error") or ""),
            }
        except Exception:
            _avdb_pub_url = ""
            _avdb_status_payload = {}
        try:
            from ...infra.av_store import get_av_display_settings as _get_av_disp_dash
            _av_disp_cfg = _get_av_disp_dash(s)
        except Exception:
            _av_disp_cfg = {
                "hide_censored_after_cracked": False,
                "poster_layout_mode": "smart",
                "landscape_ratio": "16:9",
                "category_overrides": {},
            }
        try:
            from ...services.ai_assistant import get_gemini_public_status as _get_gemini_pub
            _gemini_pub = _get_gemini_pub(s, include_config=False)
        except Exception:
            _gemini_pub = {"configured": False, "enabled": False, "ready": False, "model": ""}
        _mp_subs_total = len(_sub_rows) if _users.is_privileged() else 0

    return {
        "version": config.VERSION,
        "adult_mode": amode,
        "trusted_network": is_trusted_request(request),
        "tmdb_configured": tmdb_ok,
        "gemini": _gemini_pub,
        "av_display": _av_disp_cfg,
        "avdb_base_url": _avdb_pub_url if amode == "av" else "",
        "mp_subscriptions_total": int(_mp_subs_total),
        "avdb_status": _avdb_status_payload if _users.is_privileged() else {},
        "trakt": trakt_st if _users.is_privileged() else {},
        "sync_state": get_async_sync_state() if _users.is_privileged() else {},
        "backup_files": list_backup_files() if _users.is_privileged() else [],
        "emby_mount": {
            "server_name": config.EMBY_SERVER_NAME,
            "server_id": sid,
            "username": config.EMBY_USERNAME,
            "virtual_media_source": vms,
        },
        "backup_settings": bcfg if _users.is_privileged() else {},
        "totals": {
            "works": int(total_works),
            "works_owned": int(works_owned),
            "works_intent": int(total_works - works_owned),
            "movies": int(movies),
            "movies_owned": int(movies_owned),
            "movies_intent": int(movies - movies_owned),
            "series": int(series),
            "series_owned": int(series_owned),
            "series_intent": int(series - series_owned),
            "episodes": int(episodes),
            "resources": int(resources),
            "favorites": int(favorites),
            "watchlist": int(watchlist),
            "watching": int(watching_cnt),
            "subscriptions": int(subs_cnt),
            "caught_up": int(wq_counts["caught_up"]),
            "watch_queue": wq_counts,
            "rewatch": int(rewatch),
            "rated": int(rated_cnt),
            "unrated_played": int(unrated_played_cnt),
            "tombstones": int(tombstones_cnt),
            "stale_resources": int(stale),
            "missing_sources": int(missing_sources_cnt),
            "unmatched_works": int(unmatched_cnt),
            "missing_center_total": int(len(missing_center_ids)),
            "collections": int(collections_cnt),
            "pending_review": int(_pending_review_cnt),
            "favorite_persons": fav_persons_cnt,
        },
        "categories": categories,
        "top_categories": top_categories,
        "smart_playlists": sp_list,
        "home_board": home_board,
        "rewatch_tags": rewatch_tags,
        # v2.4.58 接入列表排序：MP订阅中心置顶、基本盘次之、其余按设置优先级
        "sources": [
            {
                "source_id": str(r.source_id),
                "name": display_source_name(r),
                "custom_name": source_custom_name(r),
                "kind": r.kind,
                "role": str(getattr(r, "role", "") or ("integration" if r.kind == "mp" else ("owned_media" if r.kind == "emby" else "provider_stream"))),
                "default_sync_domain": str(getattr(r, "default_sync_domain", "film") or "film"),
                "enabled": r.enabled,
                "scan_enabled": bool(getattr(r, "scan_enabled", r.kind == "emby")),
                "playback_enabled": bool(getattr(r, "playback_enabled", r.kind != "mp")),
                "is_default_base": bool(getattr(r, "is_default_base", False)),
                "health": r.health_status,
                "last_success_at": r.last_success_at.isoformat() if r.last_success_at else None,
                "last_error": r.last_error,
                "provider_priority": int((r.config_json or {}).get("provider_priority") or (1 if r.kind == "emby" else 50)),
                "username": str((r.config_json or {}).get("username") or ""),
                "has_saved_password": bool(str((r.config_json or {}).get("password_enc") or "").strip()),
                # v2.5.31 每服播放进度同步开关（基本盘默认开、其余默认关）
                "progress_sync": progress_sync_enabled(r),
                # v2.5.48 外部服卡片：基本盘徽标/测速/下次同步真实口径。
                # last_success_at 仅基本盘全量与进度同步全量轮次写入；
                # 下次：基本盘=上次+全量周期，外部开同步=月度全局
                # 上次完成+30天，未开启/待首次由前端按开关显示。
                "is_base": r.kind == "emby",
                "last_latency_ms": _src_best_latency(r),
                "next_sync_at": _src_next_sync_at(r, _progress_last),
            }
            for r in sorted(sources, key=lambda r: (
                0 if r.kind == "mp" else (1 if r.kind == "emby" else 2),
                int((r.config_json or {}).get("provider_priority") or (1 if r.kind == "emby" else 50)),
                r.name))
        ],
        "last_run": {
            "run_id": str(last_run.run_id),
            "status": last_run.status,
            "complete": last_run.complete,
            "started_at": last_run.started_at.isoformat(),
            "finished_at": last_run.finished_at.isoformat() if last_run.finished_at else None,
            "counts": last_run.counts,
            "error": last_run.error,
        }
        if last_run
        else None,
    }


def _av_meta_matched_categories(am: Any) -> set[str]:
    """返回单部 AV 作品命中的全部一级大类与二级子类名（供动态计数与统一筛选共用）。"""
    from ...domain.av.classifier import AV_CATEGORY_ALIASES, AV_CATEGORY_TREE

    if am is None:
        return set()
    raw_cats: set[str] = set()
    pcat = str(getattr(am, "primary_av_category", "") or "").strip()
    if pcat:
        raw_cats.add(pcat)
    for vc in (getattr(am, "version_categories", None) or []):
        s_vc = str(vc or "").strip()
        if s_vc:
            raw_cats.add(s_vc)
    matched: set[str] = set()
    for grp_name, sub_names in AV_CATEGORY_TREE:
        grp_hit = False
        for sn in sub_names:
            if sn == "中文字幕" and grp_name == "日系 AV":
                continue
            aliases = set(AV_CATEGORY_ALIASES.get(sn, (sn,)))
            if raw_cats & aliases:
                matched.add(sn)
                grp_hit = True
        if grp_hit:
            matched.add(grp_name)
    if bool(getattr(am, "has_zh_sub", False)) and "日系 AV" in matched:
        matched.add("中文字幕")
    return matched


def _count_work_categories(session, works: List[Work], adult_mode: str) -> Dict[str, int]:
    """V3.5.60 统一统计三空间（常规/午夜/AV）当前集合的一级大类与二级子类作品数。"""
    from ...domain.av.classifier import AV_CATEGORY_TREE

    counts: Dict[str, int] = {}
    if not works:
        return counts
    amode = (adult_mode or "exclude").strip().lower()
    if amode == "av":
        from ...models.schema import AvWorkMeta

        for grp_name, sub_names in AV_CATEGORY_TREE:
            counts[grp_name] = 0
            for sn in sub_names:
                counts[sn] = 0
        wids = [w.work_id for w in works]
        am_map = {
            r.work_id: r
            for r in session.scalars(select(AvWorkMeta).where(AvWorkMeta.work_id.in_(wids))).all()
        }
        for w in works:
            for k in _av_meta_matched_categories(am_map.get(w.work_id)):
                counts[k] = counts.get(k, 0) + 1
        return counts

    if amode == "only":
        counts["午夜剧场"] = len(works)
        counts["movie"] = 0
        counts["tv"] = 0
        for rg in ("大陆", "港台", "欧美", "日本", "韩国", "东南亚", "其他"):
            counts[rg] = 0
        for w in works:
            if w.media_type == "movie":
                counts["movie"] += 1
            elif w.media_type == "tv":
                counts["tv"] += 1
            mreg = midnight_subcategory(
                w.origin_country or [],
                w.original_title or "",
                str((w.meta_json or {}).get("official_rating") or ""),
                work=w,
            )
            counts[mreg] = counts.get(mreg, 0) + 1
        return counts

    # 常规 / 全库：同时统计一级大类（含英文 sub_group 别名）与精确二级子类
    _top_to_sg = {
        "电影": "movie", "电视剧": "tv", "动漫": "anime",
        "综艺": "variety", "纪录片": "doc", "儿童片": "kids", "演唱会": "concert",
    }
    for tg, sg in _top_to_sg.items():
        counts[tg] = 0
        counts[sg] = 0
    for w in works:
        pc = str(w.primary_category or "").strip()
        if pc:
            counts[pc] = counts.get(pc, 0) + 1
        tg = category_top_group(pc, w.media_type)
        if tg:
            counts[tg] = counts.get(tg, 0) + 1
            if tg in _top_to_sg:
                counts[_top_to_sg[tg]] = counts.get(_top_to_sg[tg], 0) + 1
    return counts


def _work_matches_cat_filter(
    w: Work,
    cat_want: str,
    adult_mode: str,
    av_meta_map: Optional[Dict[uuid.UUID, Any]] = None,
) -> bool:
    """V3.5.60 三空间统一类别筛选（支持一级大类、精细二级子类与午夜形态/地区）。"""
    want = str(cat_want or "").strip()
    if not want:
        return True
    amode = (adult_mode or "exclude").strip().lower()
    if amode == "av":
        am = (av_meta_map or {}).get(w.work_id)
        return want in _av_meta_matched_categories(am)
    if amode == "only":
        if want == "午夜剧场":
            return True
        if want in ("movie", "电影"):
            return w.media_type == "movie"
        if want in ("tv", "电视剧"):
            return w.media_type == "tv"
        mreg = midnight_subcategory(
            w.origin_country or [],
            w.original_title or "",
            str((w.meta_json or {}).get("official_rating") or ""),
            work=w,
        )
        return mreg == want
    _sg_to_top = {
        "movie": "电影", "tv": "电视剧", "anime": "动漫",
        "variety": "综艺", "doc": "纪录片", "kids": "儿童片", "concert": "演唱会",
    }
    norm = _sg_to_top.get(want, want)
    if norm in TOP_GROUP_TO_CATEGORIES:
        return (w.primary_category or "") in TOP_GROUP_TO_CATEGORIES[norm]
    if norm in ("电影", "电视剧", "动漫", "综艺", "纪录片", "儿童片", "演唱会"):
        return category_top_group(w.primary_category or "", w.media_type) == norm
    return (w.primary_category or "") == norm


# V3.5.67 非标准番号 AV 二级类（不进入 AV 首页默认列表与顶部推荐大海报，保留在各自侧栏与分区 Tab；国产传媒保留在 AV 首页）
_AV_NON_STANDARD_CATS = frozenset({
    "成人短剧", "探花约拍", "网红博主", "国产剧情", "私拍自拍",
    "中文主播", "韩国 BJ", "欧美主播",
    "其他精选",
})
_AV_SERIES_IGNORE = frozenset({
    "", "散片", "未归组", "未知", "默认", "合集", "待归档",
    "03-国内成人", "04-三级写真", "05-主播精选", "06-探花精选", "07-韩国主播",
    "成人短剧", "网红博主", "国产剧情", "私拍自拍", "其他精选",
})


def _extract_av_series_name(w: Work, am: Optional[Any] = None) -> str:
    """从作品 meta_json.raw_tags 或 AvWorkMeta.av_tags 提取有效 AV 系列名（系列:{名}）。
    v3.5.71 门禁：仅对 9 个非番号分类（_AV_NON_STANDARD_CATS）启用系列折叠；
    日系 AV / 欧美成人 / 国产传媒 / 里番动漫 / VR / 院线三级等正规出版物绝不折叠为合集。"""
    meta = w.meta_json if isinstance(w.meta_json, dict) else {}
    raw_tags = list(meta.get("raw_tags") or [])
    pcat = ""
    if am is not None:
        raw_tags.extend(list(getattr(am, "av_tags", None) or []))
        pcat = str(getattr(am, "primary_av_category", "") or "").strip()
    if not pcat:
        for t in raw_tags:
            ts = str(t or "").strip()
            if ts.startswith("VL分类:"):
                pcat = ts.split("VL分类:", 1)[1].strip()
                break
    if pcat not in _AV_NON_STANDARD_CATS:
        return ""
    for t in raw_tags:
        s = str(t or "").strip()
        if s.startswith("系列:"):
            nm = s.split("系列:", 1)[1].strip()
            if nm and nm not in _AV_SERIES_IGNORE and len(nm) <= 24:
                return nm
    return ""


def _av_episode_sort_key(w: Work) -> tuple:
    """AV 系列内按自然集号/标题顺序排序（第01部/01/p2 等自然递增）。"""
    import re as _re_ep
    title = str(w.canonical_title or w.sort_title or "")
    m = _re_ep.search(r"(?:第\s*0*(\d+)\s*[集部话期]|[-_\s]0*(\d+)(?:\s|$)|[pP]0*(\d+)(?:\s|$))", title)
    ep_num = 999999
    if m:
        for g in m.groups():
            if g is not None:
                ep_num = int(g)
                break
    parts = [int(p) if p.isdigit() else p.lower() for p in _re_ep.split(r"(\d+)", title)]
    return (ep_num, parts, str(w.work_id))


@router.get("/works", dependencies=[Depends(require_api_auth)])
def list_works(
    q: str = Query(default=""),
    media_type: str = Query(default=""),
    category: str = Query(default=""),
    sub_group: str = Query(default=""),
    cat_filter: str = Query(default=""),
    region: str = Query(default=""),
    decade: str = Query(default=""),
    year: Optional[int] = Query(default=None),
    midnight_tier: str = Query(default=""),
    midnight_region: str = Query(default=""),
    only_4k: bool = Query(default=False),
    only_zh_sub: bool = Query(default=False),
    quality_tier: str = Query(default=""),
    only_anim: bool = Query(default=False),
    exclude_anim: bool = Query(default=False),
    min_rating: Optional[float] = Query(default=None),
    adult_mode: str = Query(default="exclude"),
    smart_playlist_id: str = Query(default=""),
    personal_tag: str = Query(default=""),
    pinned_only: bool = Query(default=False),
    min_personal_rating: Optional[int] = Query(default=None, ge=1, le=10),
    min_rewatch: Optional[int] = Query(default=None, ge=1),
    favorite_only: bool = Query(default=False),
    played_filter: str = Query(default=""),
    collection_id: str = Query(default=""),
    person_name: str = Query(default=""),
    stale_only: bool = Query(default=False),
    hide_adult: bool = Query(default=False),
    standard_av_only: bool = Query(default=False),
    group_series: bool = Query(default=False),
    sort_by: str = Query(default="recent"),
    sort_order: str = Query(default="desc"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=36, ge=1, le=120),
):
    """作品列表：无搜索词的常规分页走 30s 响应缓存（SWR 单飞，轻操作
    只失效 works: 键）；搜索/随机排序现算。缓存键含全部筛选参数，
    用户维度由响应缓存前缀隔离。"""
    _kw = dict(q=q, media_type=media_type, category=category, sub_group=sub_group,
               cat_filter=cat_filter,
               region=region, decade=decade, year=year, midnight_tier=midnight_tier,
               midnight_region=midnight_region, only_4k=only_4k,
               only_zh_sub=only_zh_sub,
               quality_tier=quality_tier, only_anim=only_anim,
               exclude_anim=exclude_anim, min_rating=min_rating,
               adult_mode=adult_mode, smart_playlist_id=smart_playlist_id,
               personal_tag=personal_tag, pinned_only=pinned_only,
               min_personal_rating=min_personal_rating, min_rewatch=min_rewatch,
               favorite_only=favorite_only, played_filter=played_filter,
               collection_id=collection_id, person_name=person_name,
               stale_only=stale_only, hide_adult=hide_adult,
               standard_av_only=standard_av_only, group_series=group_series,
               sort_by=sort_by,
               sort_order=sort_order, page=page, page_size=page_size)
    if q.strip() or sort_by == "random":
        return _list_works_uncached(**_kw)
    _key = "works:" + "|".join(f"{k}={_kw[k]}" for k in sorted(_kw))
    return get_cached_json_response(_key, lambda: _list_works_uncached(**_kw))


def _list_works_uncached(
    q: str = Query(default=""),
    media_type: str = Query(default=""),
    category: str = Query(default=""),
    sub_group: str = Query(default=""),
    cat_filter: str = Query(default=""),
    region: str = Query(default=""),
    decade: str = Query(default=""),
    year: Optional[int] = Query(default=None),
    midnight_tier: str = Query(default=""),
    midnight_region: str = Query(default=""),
    only_4k: bool = Query(default=False),
    only_zh_sub: bool = Query(default=False),
    quality_tier: str = Query(default=""),  # "" | 4k | hdr_dv | 1080p | low_res
    only_anim: bool = Query(default=False),
    exclude_anim: bool = Query(default=False),
    min_rating: Optional[float] = Query(default=None),
    adult_mode: str = Query(default="exclude"),  # exclude | only | all
    smart_playlist_id: str = Query(default=""),
    personal_tag: str = Query(default=""),
    pinned_only: bool = Query(default=False),
    min_personal_rating: Optional[int] = Query(default=None, ge=1, le=10),
    min_rewatch: Optional[int] = Query(default=None, ge=1),
    favorite_only: bool = Query(default=False),
    played_filter: str = Query(default=""),
    collection_id: str = Query(default=""),
    person_name: str = Query(default=""),
    stale_only: bool = Query(default=False),
    hide_adult: bool = Query(default=False),
    standard_av_only: bool = Query(default=False),
    group_series: bool = Query(default=False),
    sort_by: str = Query(default="recent"),
    sort_order: str = Query(default="desc"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=36, ge=1, le=120),
):
    import random as _random
    # RULE-02（v2.5.21）：adult_mode 缺省/非法一律 exclude，fail-closed；
    # 此前默认空串等于全库，常规视角可泄漏午夜。
    adult_mode = (adult_mode or "exclude").strip().lower()
    from ...core.security import enforce_web_space_access

    if adult_mode not in ("exclude", "only", "all", "av"):
        adult_mode = "exclude"
    enforce_web_space_access(adult_mode)
    from ...services.classifier import is_av_visible, is_midnight_visible, is_regular_visible
    alive_all, _by_id, _dead = get_alive_works_snapshot()

    def _dt_ts(dt: Optional[datetime]) -> float:
        if not dt:
            return 0.0
        try:
            return dt.timestamp()
        except Exception:
            return 0.0

    def _num_k(val: Any, asc_flag: bool):
        return (1, 0.0) if val is None else (0, float(val) if asc_flag else -float(val))

    def _dt_k(val: Optional[datetime], asc_flag: bool, nulls_first: bool = False):
        if val is None:
            return (0 if nulls_first else 1, 0.0)
        ts = _dt_ts(val)
        return (1 if nulls_first else 0, ts if asc_flag else -ts)

    def _added_dt(w: Work) -> Optional[datetime]:
        """v3.5.57 真实入库时间：优先 Emby DateCreated 与 first_seen_at 取较新，绝不混用扫库时间 last_seen_at。"""
        meta = w.meta_json if isinstance(w.meta_json, dict) else None
        dc = str((meta or {}).get("date_created") or "").strip()
        parsed_dc: Optional[datetime] = None
        if len(dc) >= 10:
            try:
                parsed_dc = datetime.fromisoformat(dc.replace("Z", "+00:00"))
                if parsed_dc.tzinfo is None:
                    parsed_dc = parsed_dc.replace(tzinfo=timezone.utc)
            except Exception:
                parsed_dc = None
        base = w.first_seen_at or w.created_at
        if base is not None and base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        if parsed_dc and base:
            return parsed_dc if parsed_dc >= base else base
        return parsed_dc or base or w.created_at

    with Session() as s:
        # 若按智能规则片单浏览，直接由统一 smart_playlists 引擎求值（保证与 Vidora 播放器 100% 同口径）
        sp_rule_active: Optional[Dict[str, Any]] = None
        if smart_playlist_id.strip():
            sp = next((x for x in get_smart_playlists(s) if str(x.get("id") or "") == smart_playlist_id.strip()), None)
            if sp and isinstance(sp.get("rule"), dict):
                sp_rule_active = dict(sp["rule"])
                if not sp_rule_active.get("top_group") and sp_rule_active.get("category"):
                    sp_rule_active["top_group"] = sp_rule_active["category"]

        wq_mode = adult_mode if adult_mode in ("exclude", "all", "only", "av") else "exclude"
        # V3.5.2 性能优化：AV 空间仅计算 AV 队列（跳过影视剧集 2 万+ 单集与 MP 订阅查询），响应速度提升 5~10x
        if wq_mode == "av":
            wq_all = compute_watch_queue(s, adult_mode="av")
            wq_infos = wq_all
        else:
            wq_all = compute_watch_queue(s, adult_mode="all")
            wq_infos = wq_all if wq_mode == "all" else filter_watch_queue_by_mode(wq_all, wq_mode)

        all_rows: List[Work] = list(alive_all)
        # V3 三空间硬边界：AV 仅在 adult_mode=='av' 可见，其余空间严格剔除 AV
        if adult_mode == "av":
            all_rows = [w for w in all_rows if is_av_visible(w)]
        else:
            all_rows = [w for w in all_rows if not is_av_visible(w)]
        if media_type in ("movie", "tv"):
            all_rows = [w for w in all_rows if w.media_type == media_type]

        if category == "待审核":
            # V3.4.1 待审核按空间分轨：常规纯净为空、午夜仅常规/午夜灰区、AV 仅 AV 待复核
            if adult_mode == "exclude":
                all_rows = []
            else:
                all_rows = [w for w in all_rows if (getattr(w, "review_status", "") or "") == "pending"]
        elif category == "待观看":
            ids_set = set(bucket_ids(wq_infos, "queued"))
            all_rows = [w for w in all_rows if w.work_id in ids_set]
        elif category == "观看中":
            ids_set = set(bucket_ids(wq_infos, "watching"))
            all_rows = [w for w in all_rows if w.work_id in ids_set]
        elif category == "百看不厌":
            # 百看不厌四档：av=AV 子集，only=午夜子集，all=常规+午夜全部，常规=隔离午夜（≥9分或标值得重刷）
            # v3.5.45 修 AV 漏档：此前 av 落 else 走 is_regular_visible，AV 作品恒 False，
            # 侧边栏计数（dashboard 按 is_av_visible 数）1 部、列表 0 部；影视收藏同 bug 一并修
            # v3.5.32 两轴判定（此前只看大类，state=midnight/pending
            # 收藏会漏进 Web 常规收藏，与播放器口径不一致）
            all_rows = [
                w for w in all_rows
                if (w.rewatch_worthy or int(w.personal_rating or 0) >= 9)
                and (adult_mode == "all"
                     or (is_av_visible(w) if adult_mode == "av"
                         else is_midnight_visible(w) if adult_mode == "only"
                         else is_regular_visible(w)))
            ]
        elif category == "影视收藏":
            # 影视收藏：已收藏作品，四档隔离口径同百看不厌（av 只看 AV / 常规隔离午夜 / 午夜只看午夜 / 全库全含）
            all_rows = [
                w for w in all_rows
                if is_loved_favorite(w)
                and (adult_mode == "all"
                     or (is_av_visible(w) if adult_mode == "av"
                         else is_midnight_visible(w) if adult_mode == "only"
                         else is_regular_visible(w)))
            ]
        elif adult_mode == "only" and not person_name.strip():
            # v2.3.75：午夜待观看/未入库在午夜大类全部显示（计数同口径）
            # v2.5.7：人物「查看全部作品」不按午夜大类过滤，未入库意向作品
            # 可能未归午夜剧场（如爱情类），全部作品含未入库一并显示；
            # 人物本身的三档隔离由收藏列表控制，不受影响。
            all_rows = [w for w in all_rows if is_midnight_visible(w)]
        elif adult_mode == "av" and category:
            from ...infra.av_store import query_av_by_category
            if category == "中文字幕":
                av_cat_ids = {w_av.work_id for w_av, _m_av in query_av_by_category(s, "日系 AV", only_zh_sub=True)}
            else:
                av_cat_ids = {w_av.work_id for w_av, _m_av in query_av_by_category(s, category, only_zh_sub=only_zh_sub)}
            all_rows = [w for w in all_rows if w.work_id in av_cat_ids or w.primary_category == category]
        elif adult_mode == "av" and only_zh_sub:
            from ...models.schema import AvWorkMeta
            zh_ids = set(s.scalars(select(AvWorkMeta.work_id).where(AvWorkMeta.has_zh_sub.is_(True))).all())
            all_rows = [w for w in all_rows if w.work_id in zh_ids]
        elif category in TOP_GROUP_TO_CATEGORIES:
            cats_set = set(TOP_GROUP_TO_CATEGORIES[category])
            all_rows = [w for w in all_rows if w.primary_category in cats_set]
        elif category:
            all_rows = [w for w in all_rows if w.primary_category == category]
        elif (adult_mode == "exclude" or hide_adult) and not collection_id and not person_name.strip():
            all_rows = [w for w in all_rows if is_regular_visible(w)]

        # 按大类别切片（首页 / 待观看 / 百看不厌 / 片单通用）
        _SUB_GROUP_MAP = {
            "movie": {"华语电影", "日韩电影", "欧美电影", "动画电影", "其他电影"},
            "tv": {"国产剧", "日韩剧", "欧美剧", "其他剧集"},
            "anime": {"国漫", "日漫"},  # 动漫只算国漫/日漫（老板 2026-12-14 定，动画电影归电影）
            "variety": {"综艺"},
            "doc": {"纪录片"},
            "kids": {"儿童片"},
            "concert": {"演唱会"},
            "midnight": {"午夜剧场"},
            "doc_variety": {"纪录片", "综艺", "儿童片", "演唱会"},
        }
        # 状态筛选（收藏/观看/缺源/疑似丢失）延后到计数处统一应用，见下方 status_counts
        col_order_map: Dict[uuid.UUID, int] = {}
        if collection_id:
            try:
                cid = uuid.UUID(collection_id)
                c_rows = s.execute(
                    select(CollectionItem.work_id, CollectionItem.sort_order)
                    .where(CollectionItem.collection_id == cid)
                    .order_by(asc(CollectionItem.sort_order), asc(CollectionItem.created_at))
                ).all()
                col_order_map = {r[0]: idx for idx, r in enumerate(c_rows)}
                all_rows = [w for w in all_rows if w.work_id in col_order_map]
            except ValueError:
                pass
        if q.strip():
            qs = q.strip()
            ql = qs.lower()
            av_match_ids: set[uuid.UUID] = set()
            if adult_mode == "av" and all_rows:
                from ...models.schema import AvWorkMeta
                for am in s.scalars(select(AvWorkMeta).where(AvWorkMeta.work_id.in_([w.work_id for w in all_rows]))).all():
                    hay = " ".join([
                        str(am.canonical_code or ""),
                        str(am.studio or ""),
                        str(am.primary_av_category or ""),
                        " ".join(str(x) for x in (am.actresses or [])),
                        " ".join(str(x) for x in (am.av_tags or [])),
                    ]).lower()
                    if ql in hay:
                        av_match_ids.add(am.work_id)
            all_rows = [
                w for w in all_rows
                if w.work_id in av_match_ids
                or ql in (w.canonical_title or "").lower()
                or ql in (w.original_title or "").lower()
                or (w.tmdb_id or "") == qs
            ]
        if personal_tag == "10分殿堂":
            all_rows = [w for w in all_rows if w.personal_rating == 10]
        if pinned_only:
            all_rows = [w for w in all_rows if w.is_pinned]
        if min_personal_rating is not None:
            all_rows = [w for w in all_rows if (w.personal_rating or 0) >= min_personal_rating]
        if min_rewatch is not None:
            all_rows = [w for w in all_rows if (w.rewatch_count or 0) >= min_rewatch]

        curated_erotic_wids: set = set()
        if midnight_tier.strip() or category == "午夜剧场" or adult_mode == "only":
            ecol = s.scalar(select(Collection).where(Collection.name.startswith("情色高分")))
            if ecol:
                curated_erotic_wids = set(
                    s.scalars(select(CollectionItem.work_id).where(CollectionItem.collection_id == ecol.collection_id)).all()
                )

        if sp_rule_active is not None:
            all_rows = eval_smart_playlist_works(s, all_rows, sp_rule_active)
        if region.strip() and region.strip().lower() != "recent":
            rg = region.strip().lower()
            if rg == "west":
                rg = "western"
            all_rows = [w for w in all_rows if work_region_code(w) == rg]
        if decade.strip():
            all_rows = [w for w in all_rows if work_matches_decade(w.year, decade.strip())]
        if midnight_tier.strip() in ("art", "adult"):
            mt_want = midnight_tier.strip()
            all_rows = [w for w in all_rows if midnight_quality_tier(w, curated_erotic_wids) == mt_want]
        if midnight_region.strip():
            mr_want = midnight_region.strip()
            all_rows = [
                w for w in all_rows
                if midnight_subcategory(w.origin_country or [], w.original_title or "", str((w.meta_json or {}).get("official_rating") or ""), work=w) == mr_want
            ]
        qt = quality_tier.strip().lower() or ("4k" if only_4k else "")
        if qt:
            def _match_qt(w_obj: Work) -> bool:
                bq = f"{w_obj.best_quality or ''} {(w_obj.meta_json or {}).get('provider_best_quality') or ''}".upper()
                is_4k = ("2160" in bq) or ("4K" in bq)
                is_hdr = any(k in bq for k in ("DV", "DOLBY", "HDR", "HLG"))
                is_1080 = "1080" in bq
                if qt == "4k":
                    return is_4k
                if qt == "hdr_dv":
                    return is_hdr
                if qt == "1080p":
                    return (not is_4k) and is_1080
                if qt == "low_res":
                    return not is_4k
                return True
            all_rows = [w for w in all_rows if _match_qt(w)]
        if only_anim:
            all_rows = [w for w in all_rows if w.primary_category in ("动画电影", "国漫", "日漫", "欧美动漫")]
        elif exclude_anim:
            # 电影地区二级口径：动画电影跨地区单列，地区筛选不含动画电影（与侧边栏二级计数一致）
            all_rows = [w for w in all_rows if w.primary_category != "动画电影"]
        if min_rating is not None and min_rating > 0:
            all_rows = [w for w in all_rows if float(w.rating or 0) >= float(min_rating)]
        if personal_tag and personal_tag != "10分殿堂":
            all_rows = [w for w in all_rows if personal_tag in (w.personal_tags or [])]
        if person_name.strip():
            pn_low = person_name.strip().lower()
            matched_p = []
            av_meta_for_person = {}
            if adult_mode == "av" and all_rows:
                from ...models.schema import AvWorkMeta as _AvM_p
                _am_rows = s.scalars(select(_AvM_p).where(_AvM_p.work_id.in_([w.work_id for w in all_rows]))).all()
                av_meta_for_person = {r.work_id: r for r in _am_rows}
            for w in all_rows:
                ppl = (w.meta_json or {}).get("people") or []
                hit = any(isinstance(p, dict) and pn_low == str(p.get("Name") or "").strip().lower() for p in ppl)
                if not hit and adult_mode == "av":
                    am_p = av_meta_for_person.get(w.work_id)
                    if am_p is not None:
                        if any(pn_low == str(a or "").strip().lower() for a in (am_p.actresses or [])):
                            hit = True
                        elif am_p.creator_group and pn_low == str(am_p.creator_group).strip().lower():
                            hit = True
                    if not hit:
                        av_ppl = (w.meta_json or {}).get("av_people") or []
                        hit = any(isinstance(p, dict) and pn_low == str(p.get("name") or "").strip().lower() for p in av_ppl)
                if hit:
                    matched_p.append(w)
            all_rows = matched_p
        if year is not None:
            if year < 0:
                all_rows = [w for w in all_rows if (w.year or 9999) <= abs(year)]
            elif year > 0:
                all_rows = [w for w in all_rows if w.year == year]

        # RULE-02/03/05（v2.5.21）：终局三档过滤，覆盖 category/片单/
        # 人物/智能规则等一切旁路，混合片单在常规只见常规成员、
        # 纯午夜只见午夜成员。
        if category == "待审核":
            pass  # 待审核全库口径，不受三档隔离
        elif adult_mode == "exclude":
            all_rows = [w for w in all_rows if is_regular_visible(w)]
        elif adult_mode == "only":
            all_rows = [w for w in all_rows if is_midnight_visible(w)]

        # 状态计数与大类别计数交叉统计：各自按当前视图全部其他条件统计、
        # 不含自身筛选，供前端两个下拉只显示有数据的项并带数量
        _watching_ids = set(bucket_ids(wq_infos, "watching"))
        _stale_ids = set(
            s.scalars(
                select(ResourceVersion.work_id).where(
                    ResourceVersion.availability.in_(("suspected_missing", "long_missing")),
                    ResourceVersion.work_id.is_not(None),
                )
            ).all()
        )
        def _status_match(w, st_key):
            if st_key == "fav":
                return is_loved_favorite(w)  # want 不算收藏筛选/计数
            if st_key == "played":
                return bool(w.is_played)
            if st_key == "unplayed":
                return not w.is_played
            if st_key == "watching":
                return w.work_id in _watching_ids
            if st_key == "unrated_played":
                return bool(w.is_played) and w.personal_rating is None
            if st_key == "no_source":
                return is_work_missing_source(w)
            if st_key == "stale":
                return w.work_id in _stale_ids
            return True
        _active_status = []
        if favorite_only:
            _active_status.append("fav")
        if played_filter in ("played", "unplayed", "watching", "unrated_played", "no_source"):
            _active_status.append(played_filter)
        if stale_only:
            _active_status.append("stale")
        def _in_sub_group(w, sg_key):
            if w.primary_category in _SUB_GROUP_MAP.get(sg_key, set()):
                return True
            # V3.5.60 午夜空间/百看不厌全放开：午夜作品 primary_category 恒为午夜剧场，
            # 选电影/电视剧按 media_type 精确匹配，不再仅限百看不厌。
            if w.primary_category == "午夜剧场" or getattr(w, "classification_state", "") == "midnight":
                return (
                    (sg_key == "movie" and w.media_type == "movie")
                    or (sg_key == "tv" and w.media_type == "tv")
                )
            return False
        _sg_rows = all_rows
        if sub_group in _SUB_GROUP_MAP:
            _sg_rows = [w for w in all_rows if _in_sub_group(w, sub_group)]
        _cat_av_meta: Dict[uuid.UUID, Any] = {}
        if cat_filter.strip() and adult_mode == "av" and _sg_rows:
            from ...models.schema import AvWorkMeta as _AvM_cf
            _cat_av_meta = {
                r.work_id: r
                for r in s.scalars(select(_AvM_cf).where(_AvM_cf.work_id.in_([w.work_id for w in _sg_rows]))).all()
            }
        _cf_rows = (
            [w for w in _sg_rows if _work_matches_cat_filter(w, cat_filter, adult_mode, _cat_av_meta)]
            if cat_filter.strip()
            else _sg_rows
        )
        # v2.5.63：facets 单遍计数（旧实现 7 状态+多分组各扫全量约 15 遍）
        status_counts = {"all": len(_cf_rows), "fav": 0, "played": 0,
                         "unplayed": 0, "watching": 0, "unrated_played": 0,
                         "no_source": 0, "stale": 0}
        for w in _cf_rows:
            if is_loved_favorite(w):
                status_counts["fav"] += 1
            if w.is_played:
                status_counts["played"] += 1
                if w.personal_rating is None:
                    status_counts["unrated_played"] += 1
            else:
                status_counts["unplayed"] += 1
            if w.work_id in _watching_ids:
                status_counts["watching"] += 1
            if is_work_missing_source(w):
                status_counts["no_source"] += 1
            if w.work_id in _stale_ids:
                status_counts["stale"] += 1
        _st_rows = [w for w in all_rows if all(_status_match(w, _k) for _k in _active_status)]
        sub_group_counts = {k: 0 for k in _SUB_GROUP_MAP if k != "doc_variety"}
        for w in _st_rows:
            for k in sub_group_counts:
                if _in_sub_group(w, k):
                    sub_group_counts[k] += 1
        category_counts = _count_work_categories(s, _st_rows, adult_mode)
        all_rows = [w for w in _cf_rows if all(_status_match(w, _k) for _k in _active_status)]

        is_asc = str(sort_order or "").lower() == "asc"
        use_pin = bool(category)
        def _pin_k(w: Work):
            if not use_pin:
                return (0, 0, 0.0)
            return (0 if w.is_pinned else 1, 0 if w.pinned_at else 1, -_dt_ts(w.pinned_at))

        if sort_by == "collection" and col_order_map:
            all_rows.sort(key=lambda w: col_order_map.get(w.work_id, 999999), reverse=is_asc)
        elif sort_by == "random":
            _random.shuffle(all_rows)
        elif sort_by == "title":
            all_rows.sort(key=lambda w: (w.sort_title or "", w.canonical_title or ""), reverse=not is_asc)
            if use_pin:
                all_rows.sort(key=_pin_k)
        elif sort_by == "featured":
            all_rows.sort(key=lambda w: (_pin_k(w), _num_k(w.year, is_asc), _num_k(w.rating, False), -_dt_ts(w.last_seen_at)))
        elif sort_by == "rating":
            all_rows.sort(key=lambda w: (_pin_k(w), _num_k(w.rating, is_asc), -_dt_ts(w.last_seen_at)))
        elif sort_by == "my_rating":
            all_rows.sort(key=lambda w: (_pin_k(w), _num_k(w.personal_rating, is_asc), -int(w.rewatch_count or 0), _num_k(w.rating, False)))
        elif sort_by == "rewatch":
            all_rows.sort(key=lambda w: (_pin_k(w), int(w.rewatch_count or 0) if is_asc else -int(w.rewatch_count or 0), _num_k(w.personal_rating, False), _num_k(w.rating, False)))
        elif sort_by == "nostalgia":
            all_rows.sort(key=lambda w: (_pin_k(w), _dt_k(w.last_played_at, True, nulls_first=True), _num_k(w.personal_rating, False)))
        elif sort_by == "year":
            all_rows.sort(key=lambda w: (_pin_k(w), _num_k(w.year, is_asc), _num_k(w.rating, False)))
        elif sort_by == "played":
            all_rows.sort(key=lambda w: (_pin_k(w), _dt_k(w.last_played_at, is_asc), -_dt_ts(w.last_seen_at)))
        elif region.strip().lower() == "recent":
            all_rows.sort(key=lambda w: (_pin_k(w), _dt_k(_added_dt(w), False), _dt_k(w.created_at, False)))
        elif sp_rule_active is None:
            all_rows.sort(key=lambda w: (_pin_k(w), _dt_k(_added_dt(w), is_asc), _dt_k(w.created_at, is_asc)))

        # V3.5.67 / v3.5.71：PG 走 id_in (=ANY) 替代千级 IN 绑定参数，避免计划器耗时
        _pre_av_meta_map: Dict[uuid.UUID, Any] = {}
        if adult_mode == "av" and (standard_av_only or group_series) and all_rows:
            from ...models.schema import AvWorkMeta as _AvM_flt
            _all_av_ids = [w.work_id for w in all_rows]
            for _am_f in s.scalars(select(_AvM_flt).where(id_in(_AvM_flt.work_id, _all_av_ids, s))).all():
                _pre_av_meta_map[_am_f.work_id] = _am_f
            if standard_av_only:
                def _is_std_av(w_obj: Work) -> bool:
                    am_f = _pre_av_meta_map.get(w_obj.work_id)
                    if am_f is None:
                        return True
                    cat_d = display_av_category(am_f.primary_av_category or "")
                    return cat_d not in _AV_NON_STANDARD_CATS
                all_rows = [w for w in all_rows if _is_std_av(w)]

        # V3.5.67 方案 C：同系列折叠为剧集卡（成员 >= 2 折叠，按折叠后精确分页零残行）
        series_group_info: Dict[uuid.UUID, Dict[str, Any]] = {}
        if adult_mode == "av" and group_series and all_rows:
            _ser_buckets: Dict[str, List[Work]] = {}
            _row_ser_key: Dict[uuid.UUID, str] = {}
            for w_obj in all_rows:
                sn = _extract_av_series_name(w_obj, _pre_av_meta_map.get(w_obj.work_id))
                if sn:
                    _row_ser_key[w_obj.work_id] = sn
                    _ser_buckets.setdefault(sn, []).append(w_obj)
            folded_rows: List[Work] = []
            seen_ser: set[str] = set()
            for w_obj in all_rows:
                sn = _row_ser_key.get(w_obj.work_id, "")
                if sn and len(_ser_buckets.get(sn, [])) >= 2:
                    if sn in seen_ser:
                        continue
                    seen_ser.add(sn)
                    members = _ser_buckets[sn]
                    ordered_m = sorted(members, key=_av_episode_sort_key)
                    rep = w_obj
                    series_group_info[rep.work_id] = {
                        "name": sn,
                        "count": len(members),
                        "played_count": sum(1 for m in members if m.is_played),
                        "work_ids": [str(m.work_id) for m in ordered_m],
                    }
                    folded_rows.append(rep)
                else:
                    folded_rows.append(w_obj)
            all_rows = folded_rows

        total = len(all_rows)
        rows = all_rows[(page - 1) * page_size : page * page_size]
        av_meta_map: Dict[uuid.UUID, Any] = {}
        av_row_ids = [w.work_id for w in rows if getattr(w, "classification_state", "") == "av" or w.primary_category == "AV"]
        if av_row_ids:
            if _pre_av_meta_map:
                av_meta_map = {wid: _pre_av_meta_map[wid] for wid in av_row_ids if wid in _pre_av_meta_map}
            missing_am_ids = [wid for wid in av_row_ids if wid not in av_meta_map]
            if missing_am_ids:
                from ...models.schema import AvWorkMeta
                for am in s.scalars(select(AvWorkMeta).where(AvWorkMeta.work_id.in_(missing_am_ids))).all():
                    av_meta_map[am.work_id] = am
        # 批量加载当前页订阅态（#2：海报卡片刷新后也能回显已订阅绿勾并支持点击取消）
        row_wids = [w.work_id for w in rows]
        mp_sub_wids: set = set()
        avdb_sub_codes: set = set()
        if row_wids:
            try:
                mp_sub_wids = set(s.scalars(
                    select(SubscriptionIntent.work_id).where(
                        SubscriptionIntent.work_id.in_(row_wids),
                        SubscriptionIntent.status != "ended",
                    )
                ).all())
            except Exception:
                mp_sub_wids = set()
        if av_row_ids:
            try:
                from ...services.avdb_sync import get_cached_avdb_subscriptions as _get_avdb_w
                for _ai in (_get_avdb_w(s).get("items") or []):
                    if not _ai.get("completed") and _ai.get("number"):
                        avdb_sub_codes.add(str(_ai.get("number")).strip().upper())
            except Exception:
                avdb_sub_codes = set()
        items = []
        for w in rows:
            meta = w.meta_json if isinstance(w.meta_json, dict) else {}
            rt = int(meta.get("runtime_ticks") or 0)
            pos = int(w.playback_position_ticks or 0)
            pct = round(min(99.0, pos * 100.0 / rt), 1) if (rt > 0 and pos > 0 and not w.is_played) else (100.0 if w.is_played else 0.0)
            am = av_meta_map.get(w.work_id)
            _av_code_u = str(am.canonical_code or "").strip().upper() if am is not None else ""
            _is_sub_row = (_av_code_u in avdb_sub_codes) if am is not None else (w.work_id in mp_sub_wids)
            _av_people = list(meta.get("av_people") or []) if isinstance(meta, dict) else []
            if not _av_people and am is not None:
                _av_people = [{"name": a, "role": "女优"} for a in (am.actresses or []) if a]
            av_payload = (
                {
                    "canonical_code": am.canonical_code or "",
                    "identity_track": am.identity_track or "strict_code",
                    "primary_av_category": display_av_category(am.primary_av_category or "日本有码"),
                    "version_categories": [display_av_category(c) for c in (am.version_categories or [])],
                    "av_tags": list(am.av_tags or []),
                    "has_zh_sub": bool(am.has_zh_sub),
                    "is_playable": bool(am.is_playable),
                    "actresses": list(am.actresses or []),
                    "people": _av_people,
                    "studio": am.studio or "",
                    "release_date": am.release_date or "",
                    "duration_seconds": int(am.duration_seconds or 0),
                }
                if am is not None
                else None
            )
            _img_pref = "/AV" if (getattr(w, "classification_state", "") == "av" or w.primary_category == "AV") else ("/midnight" if w.primary_category == "午夜剧场" else "/regular")
            items.append(
                {
                    "work_id": str(w.work_id),
                    "emby_id": w.work_id.hex,
                    "media_type": w.media_type,
                    "title": w.canonical_title,
                    "overview": (w.overview or "")[:140],
                    "year": w.year,
                    "rating": w.rating,
                    "category": w.primary_category,
                    "category_locked": w.category_locked,
                    "category_lock_kind": category_lock_kind(w),
                    "category_lock_label": category_lock_label(w),
                    "classification_state": getattr(w, "classification_state", "normal") or "normal",
                    "review_status": getattr(w, "review_status", "confirmed") or "confirmed",
                    "classification_evidence": getattr(w, "classification_evidence", {}) or {},
                    "last_played_source": getattr(w, "last_played_source", "") or "",
                    "is_subscribed": _is_sub_row,
                    "asset_status": w.asset_status,
                    "in_library": w.asset_status == "owned",
                    "provider_playable": bool(work_provider_playable_info(w)[0]),
                    "provider_line_count": int(work_provider_playable_info(w)[1]),
                    "provider_sources": list(work_provider_playable_info(w)[2]),
                    "source_label": work_source_label(w),
                    "provider_availability": str(meta.get("provider_availability") or ""),
                    "provider_line_count": int(work_provider_playable_info(w)[1]),
                    "provider_playable": bool(work_provider_playable_info(w)[0]),
                    "provider_sources": list(work_provider_playable_info(w)[2]),
                    "provider_best_quality": str(meta.get("provider_best_quality") or ""),
                    "best_quality": w.best_quality or str(meta.get("provider_best_quality") or ""),
                    "top_group": category_top_group(w.primary_category or "", w.media_type),
                    "midnight_tier": midnight_quality_tier(w, curated_erotic_wids) if w.primary_category == "午夜剧场" else "",
                    "season_count": w.season_count,
                    "episode_count": w.episode_count,
                    "tmdb_id": w.tmdb_id,
                    "is_favorite": w.is_favorite, "favorite_intent": favorite_intent_of(w),
                    "is_played": w.is_played,
                    "is_finished": bool((wq_all.get(w.work_id) or {}).get("is_finished")),
                    "personal_rating": w.personal_rating,
                    "rewatch_worthy": bool(w.rewatch_worthy),
                    "rewatch_count": int(w.rewatch_count or 0),
                    "personal_tags": list(w.personal_tags or []),
                    "personal_note": w.personal_note or "",
                    "is_pinned": bool(w.is_pinned),
                    "progress_pct": pct,
                    "intake_tags": list(w.intake_tags or []),
                    "poster_url": f"{_img_pref}/emby/Items/{w.work_id.hex}/Images/Primary?raw=1",
                    "backdrop_url": f"{_img_pref}/emby/Items/{w.work_id.hex}/Images/Backdrop?raw=1",
                    "watch": wq_all.get(w.work_id),
                    "av_meta": av_payload,
                    "av_series_name": (series_group_info.get(w.work_id) or {}).get("name") or _extract_av_series_name(w, am),
                    "av_series_count": int((series_group_info.get(w.work_id) or {}).get("count") or 0),
                    "av_series_played": int((series_group_info.get(w.work_id) or {}).get("played_count") or 0),
                    "av_series_work_ids": list((series_group_info.get(w.work_id) or {}).get("work_ids") or []),
                }
            )
    return {
        "items": items,
        "total": int(total),
        "page": page,
        "page_size": page_size,
        "sub_group_counts": sub_group_counts,
        "category_counts": category_counts,
        "status_counts": status_counts,
    }


@router.get("/works/{work_id}", dependencies=[Depends(require_api_auth)])
def get_work(work_id: str):
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    # v2.5.64 哥哥定：点进详情页才针对这部作品拉进度并分发给其他服
    # （全量同步不再分发）；每部 1 小时节流，后台跑不阻塞详情打开。
    try:
        from ...services.progress_sync import trigger_progress_pull_async
        trigger_progress_pull_async(wid)
    except Exception:
        pass
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        from ...core.security import enforce_work_space_access
        enforce_work_space_access(w, session=s)
        eps = s.scalars(
            select(Episode).where(Episode.work_id == wid).order_by(asc(Episode.season_number), asc(Episode.episode_number))
        ).all()
        rvs_rows = s.execute(
            select(ResourceVersion, Source)
            .join(Source, Source.source_id == ResourceVersion.source_id)
            .where(ResourceVersion.work_id == wid)
        ).all()
        rvs = [r for r, _ in rvs_rows]
        if not eps:
            rvs = filter_exposed_resources(rvs)
        src_name = {r.resource_id: line_source_name(src) for r, src in rvs_rows}
        # 每集全部本地资源
        ep_res: Dict[str, list] = {}
        if eps:
            link_rows = s.execute(
                select(ResourceEpisodeLink.episode_id, ResourceVersion, Source)
                .join(ResourceVersion, ResourceVersion.resource_id == ResourceEpisodeLink.resource_id)
                .join(Source, Source.source_id == ResourceVersion.source_id)
                .where(ResourceEpisodeLink.episode_id.in_([e.episode_id for e in eps]))
            ).all()
            _ep_rows: Dict[str, list] = {}
            for eid, rv, src in link_rows:
                _ep_rows.setdefault(str(eid), []).append((rv, src))
            link_rows = [(eid, rv, src) for eid, lst in _ep_rows.items()
                         for rv, src in lst if rv in filter_exposed_resources([r for r, _ in lst])]
            for eid, rv, src in link_rows:
                ep_res.setdefault(str(eid), []).append({
                    "resource_id": str(rv.resource_id),
                    "source_name": line_source_name(src),
                    "display_name": local_resource_display_name(line_source_name(src), rv),
                    "file_name": urllib.parse.unquote(rv.file_name or ""),
                    "height": rv.height, "dynamic_range": rv.dynamic_range,
                    "size_bytes": rv.size_bytes, "availability": rv.availability,
                })
        w = _users.personalize_works(s, [w])[0]
        eps = _users.personalize_episodes(s, eps)
        # v2.5.9 / C6：详情追看状态按作品实际空间取，修复 AV 详情页被 adult_mode="all" 滤空的问题
        from ...services.classifier import is_av_visible as _is_av_det
        _wq_mode_det = "av" if _is_av_det(w) else "all"
        watch_info = compute_watch_queue(s, [wid], adult_mode=_wq_mode_det).get(wid)
        sub_intent = s.scalar(select(SubscriptionIntent).where(SubscriptionIntent.work_id == wid)) if _users.is_privileged() else None
        subscription = None
        if sub_intent:
            subscription = {"status": sub_intent.status, **dict(sub_intent.detail or {})}
        today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
        def _ep_out(e, placeholder=False):
            prem = str((e.meta_json or {}).get("premiere_date") or "")[:10]
            res = ep_res.get(str(e.episode_id), [])
            if prem and prem > today:
                air = "unaired"
            elif prem or res:
                air = "aired"
            else:
                air = "unknown"
            return {
                "episode_id": str(e.episode_id),
                "season": e.season_number,
                "episode": e.episode_number,
                "title": e.title,
                "best_quality": e.best_quality,
                "is_played": e.is_played,
                "premiere_date": prem or None,
                "air_status": air,
                "has_resource": bool(res),
                "is_placeholder": placeholder,
                "resources": res,
            }
        # 整部剧完整集表：已知全留（含未播），从 E1 起编号的季缺号补占位
        episodes_out = []
        by_season: Dict[int, Dict[int, Any]] = {}
        for e in eps:
            by_season.setdefault(e.season_number, {})[e.episode_number] = e
        for snum in sorted(by_season):
            m = by_season[snum]
            nums = sorted(m)
            if nums and nums[0] == 1:
                for n in range(1, nums[-1] + 1):
                    if n in m:
                        episodes_out.append(_ep_out(m[n]))
                    else:
                        episodes_out.append({
                            "episode_id": "", "season": snum, "episode": n,
                            "title": f"第 {n} 集", "best_quality": "", "is_played": False,
                            "premiere_date": None, "air_status": "aired",
                            "has_resource": False, "is_placeholder": True, "resources": [],
                        })
            else:
                episodes_out.extend(_ep_out(m[n]) for n in nums)
        from ...models.schema import AvWorkMeta
        _is_av_w = (getattr(w, "classification_state", "") == "av" or w.primary_category == "AV")
        am = s.get(AvWorkMeta, wid) if _is_av_w else None
        _av_ppl = list((w.meta_json or {}).get("av_people") or []) if isinstance(w.meta_json, dict) else []
        if not _av_ppl and am is not None:
            _av_ppl = [{"name": a, "role": "女优"} for a in (am.actresses or []) if a]
        av_payload = (
            {
                "canonical_code": am.canonical_code or "",
                "identity_track": am.identity_track or "strict_code",
                "primary_av_category": display_av_category(am.primary_av_category or "日本有码"),
                "version_categories": [display_av_category(c) for c in (am.version_categories or [])],
                "av_tags": list(am.av_tags or []),
                "has_zh_sub": bool(am.has_zh_sub),
                "is_playable": bool(am.is_playable),
                "actresses": list(am.actresses or []),
                "people": _av_ppl,
                "studio": am.studio or "",
                "release_date": am.release_date or "",
                "duration_seconds": int(am.duration_seconds or 0),
            }
            if am is not None
            else None
        )
        _avdb_base_url = ""
        _av_series_payload = None
        if _is_av_w:
            try:
                from ...services.avdb_sync import get_avdb_public_config as _get_avdb_pub_w
                _avdb_base_url = str((_get_avdb_pub_w(s) or {}).get("base_url") or "")
            except Exception:
                _avdb_base_url = ""
            # V3.5.68 方案 C：同系列作品（>=2部）以选集形态随详情一并返回（补全批量加载 AvWorkMeta 防止漏匹配）
            _ser_name = _extract_av_series_name(w, am)
            if _ser_name:
                _alive_det, _, _ = get_alive_works_snapshot()
                _av_alive_det = [
                    mw for mw in _alive_det
                    if (getattr(mw, "classification_state", "") == "av" or mw.primary_category == "AV")
                ]
                _all_ser_am = {
                    x.work_id: x
                    for x in s.scalars(select(AvWorkMeta).where(AvWorkMeta.work_id.in_([m.work_id for m in _av_alive_det]))).all()
                } if _av_alive_det else {}
                _ser_members = [
                    mw for mw in _av_alive_det
                    if _extract_av_series_name(mw, _all_ser_am.get(mw.work_id)) == _ser_name
                ]
                if len(_ser_members) >= 2:
                    _ser_members = _users.personalize_works(s, _ser_members)
                    _ser_members.sort(key=_av_episode_sort_key)
                    _ser_am_map = _all_ser_am
                    _ser_eps = []
                    for _eidx, _mw in enumerate(_ser_members, 1):
                        _mmeta = _mw.meta_json if isinstance(_mw.meta_json, dict) else {}
                        _mrt = int(_mmeta.get("runtime_ticks") or 0)
                        _mpos = int(_mw.playback_position_ticks or 0)
                        _mpct = round(min(99.0, _mpos * 100.0 / _mrt), 1) if (_mrt > 0 and _mpos > 0 and not _mw.is_played) else (100.0 if _mw.is_played else 0.0)
                        _mam = _ser_am_map.get(_mw.work_id)
                        _ser_eps.append({
                            "work_id": str(_mw.work_id),
                            "episode_num": _eidx,
                            "title": _mw.canonical_title,
                            "poster_url": f"/AV/emby/Items/{_mw.work_id.hex}/Images/Primary?raw=1",
                            "is_played": bool(_mw.is_played),
                            "is_favorite": bool(_mw.is_favorite),
                            "progress_pct": _mpct,
                            "duration_seconds": int(getattr(_mam, "duration_seconds", 0) or 0),
                            "is_current": _mw.work_id == w.work_id,
                        })
                    _av_series_payload = {
                        "name": _ser_name,
                        "total": len(_ser_eps),
                        "played_count": sum(1 for x in _ser_eps if x["is_played"]),
                        "episodes": _ser_eps,
                    }
        _det_img_pref = "/AV" if _is_av_w else ("/midnight" if w.primary_category == "午夜剧场" else "/regular")
    return {
        "work_id": str(w.work_id),
        "emby_id": w.work_id.hex,
        "classification_state": getattr(w, "classification_state", "normal") or "normal",
        "av_meta": av_payload,
        "av_series": _av_series_payload,
        "media_type": w.media_type,
        "title": w.canonical_title,
        "original_title": w.original_title,
        "year": w.year,
        "overview": w.overview,
        "rating": w.rating,
        "genres": list(w.genres or []),
        "origin_country": list(w.origin_country or []),
        "meta": dict(w.meta_json or {}),
        "category": w.primary_category,
        "sub_category": ((getattr(w, "sub_category", "") or "").strip() if (w.category_locked and w.category_source == "manual") else "") or REGION_CODE_LABELS[work_region_code(w, midnight=w.primary_category == "午夜剧场")],
        "category_source": w.category_source,
        "top_group": category_top_group(w.primary_category or "", w.media_type),
        "midnight_tier": (
            midnight_quality_tier(
                w,
_curated_erotic_wids_route(s),
            )
            if w.primary_category == "午夜剧场"
            else ""
        ),
        "category_locked": w.category_locked,
        "category_lock_kind": category_lock_kind(w),
        "category_lock_label": category_lock_label(w),
        "tmdb_id": w.tmdb_id,
        "imdb_id": w.imdb_id,
        "asset_status": w.asset_status,
        "in_library": w.asset_status == "owned",
        "source_label": work_source_label(w),
        "provider_availability": str((w.meta_json or {}).get("provider_availability") or "") if isinstance(w.meta_json, dict) else "",
        "provider_playable": bool(work_provider_playable_info(w)[0]),
        "provider_line_count": int(work_provider_playable_info(w)[1]),
        "provider_sources": list(work_provider_playable_info(w)[2]),
        "best_quality": w.best_quality,
        "is_favorite": w.is_favorite, "favorite_intent": favorite_intent_of(w),
        "is_played": w.is_played,
        "is_finished": bool((watch_info or {}).get("is_finished")),
        "personal_rating": w.personal_rating,
        "rewatch_worthy": bool(w.rewatch_worthy),
        "rewatch_count": int(w.rewatch_count or 0),
        "personal_tags": list(w.personal_tags or []),
        "personal_note": w.personal_note or "",
        "is_pinned": bool(w.is_pinned),
        "intake_tags": list(w.intake_tags or []),
        "poster_url": f"{_det_img_pref}/emby/Items/{w.work_id.hex}/Images/Primary?raw=1",
        "backdrop_url": f"{_det_img_pref}/emby/Items/{w.work_id.hex}/Images/Backdrop?raw=1",
        "avdb_base_url": _avdb_base_url,
        "watch": watch_info,
        "subscription": subscription,
        "mp_configured": bool(config.MP_BASE_URL and config.MP_API_TOKEN),
        "episodes": episodes_out,
        "resources": [
            {
                "resource_id": str(r.resource_id),
                "source_name": src_name.get(r.resource_id, ""),
                "display_name": local_resource_display_name(src_name.get(r.resource_id, ""), r),
                "file_name": urllib.parse.unquote(r.file_name or ""),
                "container": r.container,
                "size_bytes": r.size_bytes,
                "width": r.width,
                "height": r.height,
                "dynamic_range": r.dynamic_range,
                "source_type": r.source_type,
                "availability": r.availability,
                "missing_streak": r.missing_streak,
                "last_seen_at": r.last_seen_at.isoformat() if r.last_seen_at else None,
            }
            for r in rvs
        ],
    }


@router.patch("/works/{work_id}/review", dependencies=[Depends(require_api_auth)])
def update_personal_review(work_id: str, body: PersonalReviewReq):
    """更新个人 1~10 评分、值得重刷开关、重刷次数、情景短签与一句话短评。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        from ...core.security import enforce_work_space_access
        enforce_work_space_access(w, session=s)
        t = w if _users.is_admin() else _users.get_work_state(s, wid)
        if body.personal_rating is not None:
            t.personal_rating = None if body.personal_rating == 0 else int(body.personal_rating)
            t.personal_rating_updated_at = utcnow()
            if (t.personal_rating or 0) >= 9:
                t.rewatch_worthy = True
            maybe_rating_auto_favorite(s, w)
        if body.rewatch_worthy is not None:
            t.rewatch_worthy = bool(body.rewatch_worthy)
        if body.rewatch_count is not None:
            t.rewatch_count = max(0, int(body.rewatch_count))
        if body.personal_tags is not None:
            t.personal_tags = [str(x).strip() for x in body.personal_tags if str(x).strip()][:8]
        if body.personal_note is not None:
            t.personal_note = body.personal_note.strip()[:500]
        if body.is_pinned is not None:
            t.is_pinned = bool(body.is_pinned)
            t.pinned_at = utcnow() if t.is_pinned else None
        s.commit()
        w = t
        if body.personal_rating is not None and _users.is_admin():
            if t.personal_rating:
                push_trakt_rating_async(wid, int(t.personal_rating), rated_at=t.personal_rating_updated_at)
            else:
                push_trakt_rating_remove_async(wid)
        # 轻操作分级失效：评分/标签/置顶只补丁快照单部 + dashboard/works
        # 轻量键，禁止连带整库快照与观看历史（v2.4.30）
        _fields = {}
        if _users.is_admin():
            _fields = {"personal_rating": t.personal_rating,
                       "rewatch_worthy": bool(t.rewatch_worthy),
                       "rewatch_count": int(t.rewatch_count or 0),
                       "personal_tags": list(t.personal_tags or []),
                       "personal_note": t.personal_note or "",
                       "is_pinned": bool(t.is_pinned),
                       "pinned_at": t.pinned_at,
                       "is_favorite": bool(t.is_favorite),
                       "meta_json": dict(t.meta_json or {})}
        _wq_ok = refresh_watch_queue_entry(s, wid)
        invalidate_light_caches(wid, _fields, watch_queue=not _wq_ok)
        return {
            "ok": True,
            "work_id": work_id,
            "personal_rating": w.personal_rating,
            "rewatch_worthy": bool(w.rewatch_worthy),
            "rewatch_count": int(w.rewatch_count or 0),
            "personal_tags": list(w.personal_tags or []),
            "personal_note": w.personal_note or "",
            "is_pinned": bool(w.is_pinned),
            "is_favorite": bool(w.is_favorite), "favorite_intent": favorite_intent_of(w),
        }


@router.post("/works/{work_id}/midnight-tier", dependencies=[Depends(require_admin)])
def set_work_midnight_tier(work_id: str, body: MidnightTierReq):
    """手动切换午夜剧场作品的质感档位：art(艺术情色) / adult(感官三级) / auto(恢复自动判定)。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    val = str(body.tier or "").strip().lower()
    if val not in ("art", "adult", "auto"):
        raise HTTPException(status_code=400, detail="tier 必须为 art / adult / auto")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        meta = dict(w.meta_json or {})
        if val == "auto":
            meta.pop("midnight_tier", None)
        else:
            meta["midnight_tier"] = val
        w.meta_json = meta
        s.commit()
        _meta = dict(meta)
    patch_work_snapshot(wid, {"meta_json": _meta})
    invalidate_response_keys("dashboard:", "works:")
    expire_response_keys("emby-views:", "mapping-sublists:")
    return {"ok": True, "work_id": work_id, "midnight_tier": val}


@router.get("/smart-playlists", dependencies=[Depends(require_api_auth)])
def list_smart_playlists(adult_mode: str = Query(default="exclude")):
    """列出已启用的智能规则片单，附实时命中数与样例封面（常规/午夜/AV 三空间隔离）。"""
    amode = (adult_mode or "exclude").strip().lower()
    if amode not in ("exclude", "only", "all", "av"):
        amode = "exclude"
    enforce_web_space_access(amode)
    return get_cached_json_response(f"smart-list:{amode}", lambda: _list_smart_playlists_uncached(amode))


def _list_smart_playlists_uncached(amode: str):
    with Session() as s:
        assignments = get_collection_assignments(s)
        items = get_smart_playlists(s)
        works = _filter_works_adult_mode(_alive_works_list(s), amode)
        candidates = []
        for sp in items:
            rule = normalize_smart_rule(sp.get("rule") or {})
            is_av = (rule.get("top_group") == "AV") or (str(sp.get("scope") or "").lower() == "av")
            is_mid = (not is_av) and ((rule.get("top_group") == "午夜剧场") or bool(rule.get("midnight_tier")))
            if amode == "av":
                if not is_av:
                    continue
            else:
                if is_av:
                    continue
                if amode == "exclude" and is_mid:
                    continue
                if amode == "only" and not is_mid:
                    continue
            candidates.append((sp, rule, is_mid))
        matched_list = eval_smart_playlist_works_batch(
            s, works, [rule for _sp, rule, _mid in candidates])
        out = []
        for (sp, rule, is_mid), matched in zip(candidates, matched_list):
            if amode == "exclude":
                matched = [w for w in matched if w.primary_category != "午夜剧场"]
            elif amode == "only":
                matched = [w for w in matched if w.primary_category == "午夜剧场"]
            out.append({
                "id": str(sp.get("id") or ""),
                "name": str(sp.get("name") or ""),
                "desc": str(sp.get("desc") or "") or summarize_smart_rule(rule),
                "rule": rule,
                "map_to_emby": sp.get("map_to_emby", True) is not False,
                "assignment": assignments.get(f"uspl_{sp.get('id') or ''}")
                    or ("midnight" if is_mid else "my"),
                "assignment_label": COLLECTION_ASSIGNMENT_LABELS.get(
                    assignments.get(f"uspl_{sp.get('id') or ''}")
                    or ("midnight" if is_mid else "my"), ""),
                "template_key": str(sp.get("template_key") or ""),
                "count": len(matched),
                "is_midnight": is_mid,
                "samples": [w.canonical_title for w in matched[:4]],
                "member_titles": [w.canonical_title for w in matched],
                "covers": [work_image_url(w) for w in matched[:4]],
                "created_at": sp.get("created_at"),
            })
        return out


@router.get("/smart-playlists/templates", dependencies=[Depends(require_api_auth)])
def list_smart_playlist_templates(adult_mode: str = Query(default="exclude")):
    """智能片单推荐模板：按当前库实时计算命中数、样片与是否已启用。"""
    amode = (adult_mode or "exclude").strip().lower()
    if amode not in ("exclude", "only", "all", "av"):
        amode = "exclude"
    if amode == "av":
        return []
    return get_cached_json_response(f"smart-templates:{amode}", lambda: _list_smart_templates_uncached(amode))


def _list_smart_templates_uncached(amode: str):
    with Session() as s:
        works = _alive_works_list(s)
        existing = get_smart_playlists(s)
        enabled_keys = {str(x.get("template_key") or "") for x in existing if x.get("template_key")}
        enabled_names = {str(x.get("name") or "") for x in existing}
        candidates = []
        for tpl in SMART_PLAYLIST_TEMPLATES:
            is_mid = bool(tpl.get("midnight_only"))
            if amode == "exclude" and is_mid:
                continue
            if amode == "only" and not is_mid:
                continue
            candidates.append((tpl, normalize_smart_rule(tpl.get("rule") or {}), is_mid))
        matched_list = eval_smart_playlist_works_batch(
            s, works, [rule for _tpl, rule, _mid in candidates])
        out = []
        for (tpl, rule, is_mid), matched in zip(candidates, matched_list):
            if len(matched) < 5:
                continue  # 命中太少不推（老板 2026-12-15）
            out.append({
                "template_key": tpl["template_key"],
                "name": tpl["name"],
                "tagline": tpl.get("tagline") or "",
                "desc": summarize_smart_rule(rule),
                "midnight_only": is_mid,
                "rule": rule,
                "count": len(matched),
                "samples": [w.canonical_title for w in matched[:4]],
                "covers": [work_image_url(w) for w in matched[:4]],
                "enabled": (tpl["template_key"] in enabled_keys) or (tpl["name"] in enabled_names),
            })
        return out


@router.post("/smart-playlists/preview", dependencies=[Depends(require_api_auth)])
def preview_smart_playlist(body: SmartPlaylistPreviewReq):
    """编辑智能片单参数时实时计算命中数量与前 6 部样片。"""
    from ...core.security import enforce_web_space_access
    rule = normalize_smart_rule(body.rule)
    _sp_amode = "only" if (rule.get("top_group") == "午夜剧场" or rule.get("midnight_tier")) else "exclude"
    enforce_web_space_access(_sp_amode)
    with Session() as s:
        works = _alive_works_list(s)
        matched = eval_smart_playlist_works(s, works, rule)
        return {
            "count": len(matched),
            "desc": summarize_smart_rule(rule),
            "rule": rule,
            "samples": [
                {
                    "work_id": str(w.work_id),
                    "title": w.canonical_title,
                    "year": w.year,
                    "rating": w.rating,
                    "personal_rating": w.personal_rating,
                    "poster_url": work_image_url(w),
                }
                for w in matched[:6]
            ],
        }



# ---------------- 片单改名（v2.3.100 老板定：片单允许编辑名称） ----------------
# 自定义片单真改名（Web/播放器同源 col.name，封面签名含名自动重绘）；
# 智能片单原有调参数编辑器可改名，本版补显式改名入口 + 同口径重名校验。
# 原名存 AppState collection_original_names，首次改名记原名，可一键恢复。
RESERVED_PLAYLIST_NAMES = {
    "追看", "我的", "订阅中心", "自定义片单", "我的片单", "电影", "电视剧",
    "动漫", "综艺", "纪录片", "演唱会", "儿童片", "午夜剧场", "今日更新",
    "播出日历", "待观看", "观看中", "观看历史", "我的收藏", "百看不厌",
    "评分中心", "影视收藏", "人物收藏",
}


def _validate_playlist_name(session, raw_name, *, current_name="",
                            exclude_collection_id=None, exclude_smart_id=None) -> str:
    """片单名校验：非空/长度/系统保留名/与自定义+智能片单重名（大小写不敏感）。

    与现名相同（仅改参数等场景）直接放行，不因存量重名/保留名卡住。
    """
    from ...emby_server.router import EROTIC_COLLECTION_PREFIX, MOVED_COLLECTION_NAMES
    name = str(raw_name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="请输入片单名称")
    if len(name) > 100:
        raise HTTPException(status_code=400, detail="片单名称太长（最多 100 字）")
    if current_name and name.casefold() == str(current_name).strip().casefold():
        return name
    if name in RESERVED_PLAYLIST_NAMES or name in MOVED_COLLECTION_NAMES \
            or name.startswith(EROTIC_COLLECTION_PREFIX):
        raise HTTPException(status_code=400, detail=f"「{name}」是系统片单名，不能占用")
    _originals = _collection_original_names(session)
    for c in session.scalars(select(Collection)).all():
        if not _collection_visible(c):
            continue
        if exclude_collection_id is not None and c.collection_id == exclude_collection_id:
            continue
        if str(c.name or "").strip().casefold() == name.casefold():
            raise HTTPException(status_code=400, detail=f"已有同名片单「{c.name}」，请换个名称")
        # 原名也是该片单的稳定身份别名，他人不得占用重建（防改名后重复片单）
        if str(_originals.get(c.collection_id.hex) or "").strip().casefold() == name.casefold():
            raise HTTPException(status_code=400, detail=f"「{name}」是片单「{c.name}」的原名，入片单请用其稳定 ID，不要重建")
    for sp in get_smart_playlists(session):
        if exclude_smart_id is not None and str(sp.get("id") or "") == str(exclude_smart_id):
            continue
        if str(sp.get("name") or "").strip().casefold() == name.casefold():
            raise HTTPException(status_code=400, detail=f"已有同名智能片单「{sp.get('name')}」，请换个名称")
    return name


def _collection_original_names(session) -> Dict[str, str]:
    row = session.get(AppState, _users.state_key("collection_original_names"))
    if row and isinstance(row.value, dict) and isinstance(row.value.get("items"), dict):
        return {str(k): str(v) for k, v in row.value["items"].items() if str(v).strip()}
    return {}


def _curated_erotic_wids_route(session):
    from ...services.collection_identity import resolve_collection
    _ec = resolve_collection(session, name_prefix='情色高分')
    if not _ec:
        return set()
    return set(session.scalars(select(CollectionItem.work_id).where(CollectionItem.collection_id == _ec.collection_id)).all())


def _save_collection_original_name(session, col_hex: str, original: str) -> None:
    items = _collection_original_names(session)
    if col_hex in items:
        return
    items[col_hex] = original
    row = session.get(AppState, _users.state_key("collection_original_names"))
    if row:
        row.value = {"items": items}
    else:
        session.add(AppState(key=_users.state_key("collection_original_names"), value={"items": items}))
    session.commit()


def _is_midnight_collection_name(name: str) -> bool:
    from ...emby_server.router import EROTIC_COLLECTION_PREFIX
    nm = name or ""
    return nm.startswith(EROTIC_COLLECTION_PREFIX) or ("午夜" in nm) or ("情欲" in nm)


class SmartPlaylistsReorderReq(BaseModel):
    order: List[str] = Field(default_factory=list)


@router.post("/smart-playlists/reorder", dependencies=[Depends(require_api_auth)])
def reorder_smart_playlists(body: SmartPlaylistsReorderReq):
    """智能片单拖动排序持久化：按 order 重排保存列表，未列出的保持原序排尾。"""
    invalidate_response_keys("smart-list:", "smart-templates:", "dashboard:")
    expire_response_keys("emby-views:", "mapping-sublists:")
    order = [str(x).strip() for x in body.order if str(x).strip()]
    with Session() as s:
        items = get_smart_playlists(s)
        by_id = {str(x.get("id") or ""): x for x in items}
        reordered = [by_id[i] for i in dict.fromkeys(order) if i in by_id]
        reordered += [x for x in items if str(x.get("id") or "") not in set(order)]
        save_smart_playlists(s, reordered)
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True, "order": [str(x.get("id") or "") for x in reordered]}


@router.post("/smart-playlists", dependencies=[Depends(require_api_auth)])
def create_smart_playlist(body: SmartPlaylistCreateReq):
    invalidate_response_keys("smart-list:", "smart-templates:", "dashboard:", "works:")  # 分级失效：只动相关键
    expire_response_keys("emby-views:", "mapping-sublists:")
    """创建动态智能规则片单（支持推荐模板一键启用、片库一键保存、全参数自定义）。"""
    rule = normalize_smart_rule(body.rule)
    sp_id = uuid.uuid4().hex[:10]
    with Session() as _vs:
        name = _validate_playlist_name(_vs, body.name)
    new_item = {
        "id": sp_id,
        "name": name[:60],
        "desc": (body.desc or "").strip()[:160] or summarize_smart_rule(rule),
        "rule": rule,
        "map_to_emby": bool(body.map_to_emby),
        "template_key": (body.template_key or "").strip()[:60],
        "created_at": utcnow().isoformat(),
    }
    with Session() as s:
        items = get_smart_playlists(s)
        items.insert(0, new_item)
        save_smart_playlists(s, items)
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True, "id": sp_id, "playlist": new_item, "items": items}


@router.put("/smart-playlists/{sp_id}", dependencies=[Depends(require_api_auth)])
def update_smart_playlist(sp_id: str, body: SmartPlaylistCreateReq):
    invalidate_response_keys("smart-list:", "smart-templates:", "dashboard:", "works:")  # 分级失效：只动相关键
    expire_response_keys("emby-views:", "mapping-sublists:")
    """手动调整已有智能规则片单的名称、规则参数与播放器映射开关。"""
    rule = normalize_smart_rule(body.rule)
    with Session() as s:
        items = get_smart_playlists(s)
        _cur = next((x for x in items if str(x.get("id") or "") == sp_id), None)
        name = _validate_playlist_name(
            s, body.name, current_name=str((_cur or {}).get("name") or ""),
            exclude_smart_id=sp_id)
        found = None
        for idx, it in enumerate(items):
            if str(it.get("id") or "") == sp_id:
                updated = dict(it)
                updated["name"] = name[:60]
                updated["desc"] = (body.desc or "").strip()[:160] or summarize_smart_rule(rule)
                updated["rule"] = rule
                updated["map_to_emby"] = bool(body.map_to_emby)
                items[idx] = updated
                found = updated
                break
        if found is None:
            raise HTTPException(status_code=404, detail="智能片单不存在")
        save_smart_playlists(s, items)
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True, "playlist": found, "items": items}


@router.delete("/smart-playlists/{sp_id}", dependencies=[Depends(require_api_auth)])
def delete_smart_playlist(sp_id: str):
    invalidate_response_keys("smart-list:", "smart-templates:", "dashboard:", "works:")  # 分级失效：只动相关键
    expire_response_keys("emby-views:", "mapping-sublists:")
    with Session() as s:
        items = [x for x in get_smart_playlists(s) if str(x.get("id") or "") != sp_id]
        save_smart_playlists(s, items)
        save_collection_assignment(s, f"uspl_{sp_id}", "")
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True, "items": items}


# ---------------- 个人评分中心（画像 / 极速补分 / 5 档榜单 / 同档锚点） ----------------

@router.get("/ratings/summary", dependencies=[Depends(require_api_auth)])
def ratings_summary(adult_mode: str = Query(default="exclude")):
    """评分中心顶部画像、1–10 分布柱图与各分数段锚点代表作。"""
    enforce_web_space_access(adult_mode)
    with Session() as s:
        works = _filter_works_adult_mode(_alive_works_list(s), adult_mode)
    rated = [w for w in works if int(w.personal_rating or 0) > 0]
    favorite_count = sum(1 for w in works if is_loved_favorite(w))
    rewatch_count = sum(1 for w in works if w.rewatch_worthy or int(w.personal_rating or 0) >= 9)
    unrated_played = [w for w in works if w.is_played and int(w.personal_rating or 0) <= 0]
    dist = {i: 0 for i in range(1, 11)}
    anchors: Dict[str, List[str]] = {str(i): [] for i in range(1, 11)}
    p_scores: List[float] = []
    pub_scores: List[float] = []
    diffs: List[float] = []
    tier_counts = {"10": 0, "9": 0, "8": 0, "6_7": 0, "1_5": 0}
    rated_sorted = sorted(rated, key=lambda w: (-(w.rewatch_count or 0), -(w.rating or 0), -(w.year or 0)))
    for w in rated_sorted:
        sc = max(1, min(10, int(w.personal_rating or 0)))
        dist[sc] += 1
        p_scores.append(float(sc))
        if w.rating:
            pub_scores.append(float(w.rating))
            diffs.append(float(sc) - float(w.rating))
        if sc == 10:
            tier_counts["10"] += 1
        elif sc == 9:
            tier_counts["9"] += 1
        elif sc == 8:
            tier_counts["8"] += 1
        elif sc >= 6:
            tier_counts["6_7"] += 1
        else:
            tier_counts["1_5"] += 1
        if len(anchors[str(sc)]) < 4:
            anchors[str(sc)].append(w.canonical_title)
    return {
        "adult_mode": adult_mode,
        "rated_count": len(rated),
        "favorite_count": favorite_count,
        "rewatch_count": rewatch_count,
        "unrated_played_count": len(unrated_played),
        "hall_count": dist[10],
        "avg_personal": round(sum(p_scores) / len(p_scores), 2) if p_scores else 0.0,
        "avg_public": round(sum(pub_scores) / len(pub_scores), 2) if pub_scores else 0.0,
        "bias_vs_public": round(sum(diffs) / len(diffs), 2) if diffs else 0.0,
        "distribution": [{"score": i, "count": dist[i]} for i in range(10, 0, -1)],
        "tier_counts": tier_counts,
        "anchors": anchors,
    }


@router.get("/ratings/works", dependencies=[Depends(require_api_auth)])
def ratings_works(
    mode: str = Query(default="rated"),
    tier: str = Query(default="all"),
    score: int = Query(default=0, ge=0, le=10),
    category: str = Query(default=""),
    q: str = Query(default=""),
    sort_by: str = Query(default="my_rating"),
    adult_mode: str = Query(default="exclude"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
):
    """评分中心列表：支持极速补分（unrated）与 5 档榜单 / 分数柱筛选 / 公评反差排序（rated）。"""
    enforce_web_space_access(adult_mode)
    with Session() as s:
        works = _filter_works_adult_mode(_alive_works_list(s), adult_mode)
    if mode == "unrated":
        rows = [w for w in works if w.is_played and int(w.personal_rating or 0) <= 0]
    elif tier == "favorite":
        # v2.5.9 评分中心「收藏」列表：三档按大类隔离，与影视收藏/计数同口径
        rows = [w for w in works if is_loved_favorite(w)]
    elif tier == "rewatch":
        rows = [w for w in works if w.rewatch_worthy or int(w.personal_rating or 0) >= 9]
    else:
        rows = [w for w in works if int(w.personal_rating or 0) > 0]
        if score > 0:
            rows = [w for w in rows if int(w.personal_rating or 0) == score]
        elif tier == "10":
            rows = [w for w in rows if int(w.personal_rating or 0) == 10]
        elif tier == "9":
            rows = [w for w in rows if int(w.personal_rating or 0) == 9]
        elif tier == "8":
            rows = [w for w in rows if int(w.personal_rating or 0) == 8]
        elif tier == "6_7":
            rows = [w for w in rows if 6 <= int(w.personal_rating or 0) <= 7]
        elif tier == "1_5":
            rows = [w for w in rows if 1 <= int(w.personal_rating or 0) <= 5]

    if q.strip():
        ql = q.strip().lower()
        rows = [w for w in rows if ql in (w.canonical_title or "").lower() or ql in (w.original_title or "").lower()]

    # V3.5.60 评分中心统一分组类别动态计数（不含自身 category 筛选）与三空间一级/二级精准筛选
    with Session() as _sc:
        category_counts = _count_work_categories(_sc, rows, adult_mode)
        _r_av_map: Dict[uuid.UUID, Any] = {}
        if category.strip() and adult_mode == "av" and rows:
            from ...models.schema import AvWorkMeta as _AvM_rt
            _r_av_map = {
                r.work_id: r
                for r in _sc.scalars(select(_AvM_rt).where(_AvM_rt.work_id.in_([w.work_id for w in rows]))).all()
            }
    if category.strip():
        cat_want = category.strip()
        rows = [w for w in rows if _work_matches_cat_filter(w, cat_want, adult_mode, _r_av_map)]

    if sort_by == "recent_played" or (mode == "unrated" and sort_by == "my_rating"):
        rows.sort(key=lambda w: (w.last_played_at or w.last_seen_at or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
    elif sort_by == "diff_high":
        rows = [w for w in rows if w.rating]
        rows.sort(key=lambda w: (-((w.personal_rating or 0) - float(w.rating or 0)), -(w.personal_rating or 0)))
    elif sort_by == "diff_low":
        rows = [w for w in rows if w.rating]
        rows.sort(key=lambda w: (((w.personal_rating or 0) - float(w.rating or 0)), (w.personal_rating or 0)))
    elif sort_by == "rating":
        rows.sort(key=lambda w: (-(w.rating or 0), -(w.year or 0)))
    elif sort_by == "year":
        rows.sort(key=lambda w: (-(w.year or 0), -(w.personal_rating or 0)))
    else:
        rows.sort(key=lambda w: (-(w.personal_rating or 0), -(w.rewatch_count or 0), -(w.rating or 0), -(w.year or 0)))

    total = len(rows)
    page_rows = rows[(page - 1) * page_size : page * page_size]
    _rt_av_meta: Dict[uuid.UUID, Any] = {}
    with Session() as s:
        _wq = compute_watch_queue(s, [w.work_id for w in page_rows], adult_mode="all")
        if adult_mode == "av" and page_rows:
            from ...models.schema import AvWorkMeta as _AvM_rt_pg
            for _am in s.scalars(select(_AvM_rt_pg).where(_AvM_rt_pg.work_id.in_([w.work_id for w in page_rows]))).all():
                _rt_av_meta[_am.work_id] = _am
    items = []
    for w in page_rows:
        pr = int(w.personal_rating or 0)
        pub = float(w.rating) if w.rating else None
        diff = round(pr - pub, 1) if (pr > 0 and pub is not None) else None
        _am = _rt_av_meta.get(w.work_id)
        items.append({
            "work_id": str(w.work_id),
            "title": w.canonical_title,
            "original_title": w.original_title,
            "year": w.year,
            "media_type": w.media_type,
            "category": (display_av_category(_am.primary_av_category) if _am is not None else w.primary_category),
            "top_group": (display_av_category(_am.primary_av_category) if _am is not None else category_top_group(w.primary_category or "", w.media_type)),
            "av_meta": (
                {
                    "canonical_code": _am.canonical_code or "",
                    "primary_av_category": display_av_category(_am.primary_av_category or "日本有码"),
                    "has_zh_sub": bool(_am.has_zh_sub),
                    "studio": _am.studio or "",
                }
                if _am is not None
                else None
            ),
            "rating": pub,
            "personal_rating": pr if pr > 0 else None,
            "diff": diff,
            "rewatch_worthy": bool(w.rewatch_worthy),
            "is_favorite": bool(w.is_favorite), "favorite_intent": favorite_intent_of(w),
            "rewatch_count": int(w.rewatch_count or 0),
            "personal_note": w.personal_note or "",
            "last_played_at": w.last_played_at.isoformat() if w.last_played_at else None,
            "poster_url": work_image_url(w),
            "watch_bucket": (_wq.get(w.work_id) or {}).get("bucket", ""),
            "is_played": bool(w.is_played),
            "is_finished": bool((_wq.get(w.work_id) or {}).get("is_finished")),
        })
    return {"total": total, "page": page, "page_size": page_size, "items": items, "category_counts": category_counts}


@router.post("/works/{work_id}/quick-rate", dependencies=[Depends(require_api_auth)])
def quick_rate_work(work_id: str, body: QuickRateReq):
    """极速行内打分：0.5 秒出分，9 分及以上自动进百看不厌，异步静默回写 Trakt。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    pushed_score: Optional[int] = None
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        from ...core.security import enforce_work_space_access
        enforce_work_space_access(w, session=s)
        t = w if _users.is_admin() else _users.get_work_state(s, wid)
        if body.personal_rating is not None:
            t.personal_rating_updated_at = utcnow()
            if body.personal_rating == 0:
                t.personal_rating = None
                if _users.is_admin():
                    push_trakt_rating_remove_async(wid)
            else:
                t.personal_rating = int(body.personal_rating)
                pushed_score = t.personal_rating if _users.is_admin() else None
                if (t.personal_rating or 0) >= 9:
                    t.rewatch_worthy = True
                maybe_rating_auto_favorite(s, w)
        if body.rewatch_worthy is not None:
            t.rewatch_worthy = bool(body.rewatch_worthy)
        if body.personal_note is not None:
            t.personal_note = body.personal_note.strip()[:300]
        s.commit()
        res = {
            "ok": True,
            "work_id": str(w.work_id),
            "personal_rating": t.personal_rating,
            "rewatch_worthy": bool(t.rewatch_worthy),
            "personal_note": t.personal_note or "",
            "is_favorite": bool(t.is_favorite), "favorite_intent": favorite_intent_of(t),
        }
        _fields = {}
        if _users.is_admin():
            _fields = {"personal_rating": t.personal_rating,
                       "rewatch_worthy": bool(t.rewatch_worthy),
                       "personal_note": t.personal_note or "",
                       "is_favorite": bool(t.is_favorite),
                       "meta_json": dict(t.meta_json or {})}
        _wq_ok = refresh_watch_queue_entry(s, wid)
    if pushed_score is not None:
        push_trakt_rating_async(wid, pushed_score)
    invalidate_light_caches(wid, _fields, watch_queue=not _wq_ok)
    return res


@router.patch("/works/{work_id}/category", dependencies=[Depends(require_admin)])
def update_work_category(work_id: str, body: CategoryUpdateReq):
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    if body.primary_category not in STANDARD_CATEGORIES:
        raise HTTPException(status_code=400, detail="unknown category")
    sub = (body.sub_category or "").strip()
    if sub and sub not in MIDNIGHT_SUBCATEGORIES:
        raise HTTPException(status_code=400, detail="unknown sub_category")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        w.primary_category = body.primary_category
        if body.sub_category is not None:
            w.sub_category = sub
        w.category_source = "manual"
        w.category_locked = body.locked
        # v2.5.71：单部手动改分类是明确人工决定，午夜强信号同步不覆盖；
        # 改回午夜剧场则清标记。
        _m = dict(w.meta_json or {})
        _m["lock_trust"] = "single_manual"
        if body.primary_category == "午夜剧场":
            _m.pop("manual_category_override", None)
            w.classification_state = "midnight"
        else:
            _m["manual_category_override"] = True
            w.classification_state = "normal"
        w.review_status = "confirmed"
        w.classification_evidence = {"manual_single": True,
                                     "primary_category": body.primary_category}
        w.meta_json = _m
        s.commit()
        _wq_ok = refresh_watch_queue_entry(s, wid)
    # 单部改分类：补丁快照 + 相关响应键，不整库失效、不动历史
    patch_work_snapshot(wid, {"primary_category": body.primary_category,
                              "sub_category": sub,
                              "category_source": "manual",
                              "category_locked": body.locked,
                              "classification_state": "midnight" if body.primary_category == "午夜剧场" else "normal",
                              "review_status": "confirmed",
                              "classification_evidence": {"manual_single": True,
                                                          "primary_category": body.primary_category}})
    if not _wq_ok:
        invalidate_watch_queue_cache()
    invalidate_response_keys("dashboard:", "works:", "smart-list:", "smart-templates:",
                             "collections:", "emby-views:", "mapping-sublists:",
                             "missing-center:")
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True, "work_id": work_id, "category": body.primary_category, "locked": body.locked}


@router.post("/works/{work_id}/tombstone", dependencies=[Depends(require_admin)])
def delete_work_to_tombstone(work_id: str, body: TombstoneCreateReq):
    """手动删除进墓碑：隐藏作品并防下轮同步加回，随时可恢复。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        from ...models.schema import AvWorkMeta as _AvMetaTb
        from ...services.tombstone_service import build_tombstone_fingerprint as _build_tb_fp
        _avm_tb = s.get(_AvMetaTb, w.work_id)
        tb = Tombstone(scope="work", work_id=wid, reason=body.reason or "手动删除", actor="owner", active=True,
                       media_type="av" if _tombstone_work_space(w) == "av" else w.media_type,
                       title_snapshot=w.canonical_title,
                       year_snapshot=w.year, tmdb_snapshot=w.tmdb_id or "",
                       imdb_snapshot=w.imdb_id or "",
                       identity_fingerprint=_build_tb_fp(w, _avm_tb))
        s.add(tb)
        s.add(AuditEvent(kind="tombstone_create", actor="owner", detail={"work_id": work_id, "title": w.canonical_title}))
        s.commit()
        tid = str(tb.tombstone_id)
    invalidate_all_read_caches()
    return {"ok": True, "tombstone_id": tid}


def _build_watch_history_entries() -> List[Dict[str, Any]]:
    alive_all, by_id, dead = get_alive_works_snapshot()
    # 无 TMDB 且无 IMDb 直接过滤（v2.5.42 哥哥定）；
    # v3.5.50：AV 独立域作品以番号身份为准，不再因无 TMDB/IMDb 被观看历史拦截
    def _has_ext_id(w) -> bool:
        if (str(getattr(w, "classification_state", "") or "").lower() == "av"
                or str(getattr(w, "primary_category", "") or "") == "AV"):
            return True
        return bool(str(getattr(w, "tmdb_id", "") or "").strip()
                    or str(getattr(w, "imdb_id", "") or "").strip())
    alive_all = [w for w in alive_all if _has_ext_id(w)]
    by_id = {k: w for k, w in by_id.items() if _has_ext_id(w)}
    cst = timezone(timedelta(hours=8))
    merged_by_key: Dict[tuple, Dict[str, Any]] = {}
    work_day_keys = set()

    def _local_day(dt: Optional[datetime]) -> str:
        if not dt:
            return ""
        try:
            d = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
            return d.astimezone(cst).strftime("%Y-%m-%d")
        except Exception:
            return dt.strftime("%Y-%m-%d")

    def _clean_src(s_raw: str) -> str:
        s_val = str(s_raw or "").strip()
        for suf in (" · 已看完", " · 在看中"):
            if s_val.endswith(suf):
                s_val = s_val[: -len(suf)].strip()
        return s_val

    def _ep_key_of(item: Dict[str, Any]):
        if item.get("season") is not None and item.get("episode") is not None:
            return (int(item["season"]), int(item["episode"]))
        return None

    def _upsert_entry(day_k: tuple, item: Dict[str, Any]) -> None:
        # 同一部作品同日只留一条：跨来源、跨集都合并（连看多集显示集数区间），
        # 不同日期仍分开。集数按 (季,集) 去重，片长只对新集累加，来源合并去重。
        ex = merged_by_key.get(day_k)
        if ex is None:
            item["_ep_set"] = set()
            ek = _ep_key_of(item)
            if ek:
                item["_ep_set"].add(ek)
            merged_by_key[day_k] = item
            return
        ek = _ep_key_of(item)
        is_new_ep = bool(ek and ek not in ex["_ep_set"])
        if ek:
            ex["_ep_set"].add(ek)
            # season/episode 保留最新一集，兼容旧前端/接口消费者
            if (item.get("watched_at") or "") >= (ex.get("watched_at") or ""):
                ex["season"], ex["episode"] = ek
        if (item.get("watched_at") or "") > (ex.get("watched_at") or ""):
            ex["watched_at"] = item["watched_at"]
        if item.get("status") == "在看中":
            ex["status"] = "在看中"
            if item.get("progress_pct") is not None:
                ex["progress_pct"] = item["progress_pct"]
        elif item.get("status") == "已看完" and ex.get("status") != "在看中":
            ex["status"] = "已看完"
            ex["progress_pct"] = None
        if is_new_ep and item.get("runtime_min"):
            ex["runtime_min"] = int(ex.get("runtime_min") or 0) + int(item["runtime_min"])
        elif not ex.get("runtime_min") and item.get("runtime_min"):
            ex["runtime_min"] = item["runtime_min"]
        for _f in ("title", "year", "media_type", "category", "genres", "poster_url",
                   "personal_rating", "rating", "rewatch_count", "is_favorite"):
            if not ex.get(_f) and item.get(_f):
                ex[_f] = item[_f]
        ex_srcs = ex.get("_src_list")
        if ex_srcs is None:
            ex_srcs = [x.strip() for x in str(ex.get("source") or "").split(" · ") if x.strip()]
            ex["_src_list"] = ex_srcs
        new_src = _clean_src(item.get("source") or "")
        # 来源本身可能是多服合并串，逐个去重并入
        for _tok in [t.strip() for t in new_src.split(" · ") if t.strip()]:
            if _tok not in ex_srcs:
                ex_srcs.append(_tok)
        if ex_srcs:
            ex["source"] = " · ".join(ex_srcs)

    def _prog(obj) -> Any:
        _rt_text = getattr(obj, "runtime_ticks_text", None)
        if _rt_text is not None:
            try:
                rt = int(float(_rt_text))
            except Exception:
                rt = 0
        else:
            meta = obj.meta_json if isinstance(getattr(obj, "meta_json", None), dict) else {}
            rt = int(meta.get("runtime_ticks") or 0)
        pos = int(getattr(obj, "playback_position_ticks", 0) or 0)
        pct = round(pos * 100 / rt) if rt and pos else None
        return (min(pct, 99) if pct else None), (round(rt / 600_000_000) if rt else None)

    _GENRE_ALIASES = {
        "comedy": "喜剧", "drama": "剧情", "reality": "真人秀",
        "sci-fi & fantasy": "科幻奇幻", "war & politics": "战争政治",
        "action & adventure": "动作冒险", "documentary": "纪录",
        "animation": "动画", "kids": "儿童", "talk": "脱口秀",
        "news": "新闻", "soap": "肥皂剧", "family": "家庭",
    }

    def _norm_genres(w) -> List[str]:
        out: List[str] = []
        for g in (getattr(w, "genres", None) or []):
            name = str(g or "").strip()
            if not name:
                continue
            name = _GENRE_ALIASES.get(name.lower(), name)
            if name not in out:
                out.append(name)
        return out

    with Session() as s:
        # 来源写具体 Emby 服名（v2.5.36 哥哥定）：多服都有资源时按供源排序
        # （provider_priority，与供源池/线路排序同口径）取首位服名，
        # 不再只写笼统的「Emby」，也不任意取第一条资源。
        _all_src_rows = s.scalars(select(Source).where(
            Source.kind.in_(("emby", "emby_favorites", "emby_provider")))).all()
        # v2.5.77 哥哥定：关了同步的服历史仍显示服名（有记录就显，
        # 不再变来源未知）；排序仍开同步服优先（provider_sort_key）。
        _enabled_src_names = set()
        for _r in _all_src_rows:
            _enabled_src_names.add(_r.name)
            _enabled_src_names.add(line_source_name(_r).strip())
        _src_by_id = {r.source_id: r for r in _all_src_rows}
        _cands_by_work: Dict[uuid.UUID, Dict[uuid.UUID, Source]] = {}
        for wid_r, sid_r in s.execute(
            select(ResourceVersion.work_id, ResourceVersion.source_id)
            .where(ResourceVersion.work_id.is_not(None),
                   ResourceVersion.source_id.in_(list(_src_by_id) or [uuid.uuid4()]))
            .distinct()
        ).all():
            if wid_r and sid_r in _src_by_id:
                _cands_by_work.setdefault(wid_r, {})[sid_r] = _src_by_id[sid_r]
        emby_src_by_work: Dict[uuid.UUID, str] = {}
        for wid_r, per in _cands_by_work.items():
            ordered = sorted(per.values(), key=provider_sort_key)
            for src_r in ordered:
                sname = line_source_name(src_r).strip()
                if sname and sname != "Emby":
                    emby_src_by_work[wid_r] = sname
                    break
        # 个人数据来源归属（v2.5.38）：供源池无 ResourceVersion 映射，
        # 只看资源映射会把其他服历史全算到基本盘（facets 其他服 0 条）。
        # 同步时记录的 personal_sync_sources（played）优先逐服显示，
        # 无记录的存量才回退资源映射/基本盘。
        _order_by_name = {}
        for _r in sorted(_src_by_id.values(), key=provider_sort_key):
            _order_by_name.setdefault(_r.name, len(_order_by_name))
            _order_by_name.setdefault(line_source_name(_r).strip(),
                                      len(_order_by_name))
        _personal_by_work: Dict[uuid.UUID, List[str]] = {}
        _dialect = s.bind.dialect.name if s.bind is not None else ""
        try:
            for wid_r, per_r in s.execute(
                select(Work.work_id,
                       Work.meta_json["personal_sync_sources"]).where(
                    _json_has_key_expr(Work.meta_json,
                                       "personal_sync_sources", _dialect))
            ).all():
                names = [n for n, rec in (per_r or {}).items()
                         if isinstance(rec, dict) and rec.get("played")
                         and n in _enabled_src_names]
                if names:
                    names.sort(key=lambda n: _order_by_name.get(n, 999))
                    _personal_by_work[wid_r] = names
        except Exception:
            # 查询失败后 session 处于待回滚态，不 rollback 后续查询全炸
            try:
                s.rollback()
            except Exception:
                pass
            _personal_by_work = {}

        # v2.5.75 存量兜底：personal_sync_sources 漏记时，用收录记录
        # IntakeRecord 的 emby_history/emby_favorite 标签（「<服名> 收藏/历史」）
        # 还原来源（如菊豆等 17 部 UHD 在看中）；关同步的服也显示（v2.5.77）。
        _intake_by_work: Dict[uuid.UUID, List[str]] = {}
        try:
            for wid_r, label_r in s.execute(
                select(IntakeRecord.work_id, IntakeRecord.label).where(
                    IntakeRecord.intake_kind.in_(
                        ("emby_history", "emby_favorite")))).all():
                _lab = str(label_r or "").strip()
                if _lab.endswith(" 收藏/历史"):
                    _nm = _lab[: -len(" 收藏/历史")].strip()
                    if _nm and _nm in _enabled_src_names:
                        _lst = _intake_by_work.setdefault(wid_r, [])
                        if _nm not in _lst:
                            _lst.append(_nm)
            for _lst in _intake_by_work.values():
                _lst.sort(key=lambda n: _order_by_name.get(n, 999))
        except Exception:
            try:
                s.rollback()
            except Exception:
                pass
            _intake_by_work = {}

        def _emby_src_label(wid_val: uuid.UUID) -> str:
            names = _personal_by_work.get(wid_val)
            if names:
                return " · ".join(f"Emby({n})" for n in names)
            sname = emby_src_by_work.get(wid_val)
            if sname:
                return f"Emby({sname})"
            inames = _intake_by_work.get(wid_val)
            if inames:
                return " · ".join(f"Emby({n})" for n in inames)
            # 无开同步服归属/资源：不再回退基本盘冒充来源（v2.5.43）
            return ""

        # 1. 精确观影事件（Trakt 历史日志 + Vidora/Emby 实时标已看事件）
        # detail 只取 source/season/episode 三个标量（PG ->> /
        # SQLite json_extract），免 3 万+ JSON 全量反序列化（v2.5.43 性能）
        _ev_stmt = select(
            WatchEvent.work_id, WatchEvent.episode_id, WatchEvent.kind,
            WatchEvent.created_at,
            _json_text_expr(WatchEvent.detail, "source", _dialect).label("ev_source"),
            _json_text_expr(WatchEvent.detail, "season", _dialect).label("ev_season"),
            _json_text_expr(WatchEvent.detail, "episode", _dialect).label("ev_episode")).where(
            WatchEvent.kind.in_(("trakt_watched", "played")))
        if _users.is_admin():
            _ev_stmt = _ev_stmt.where(WatchEvent.user_id.is_(None))
        else:
            _ev_stmt = _ev_stmt.where(WatchEvent.user_id == _users.current_user_id())
        evs = s.execute(_ev_stmt.order_by(desc(WatchEvent.created_at)).limit(60000)).all()
        need_eids = list({
            ev.episode_id for ev in evs
            if ev.episode_id and (ev.ev_season is None or ev.ev_episode is None)
        })
        e_cache: Dict[uuid.UUID, Episode] = {}
        if need_eids:
            for _eid, _sn, _en in s.execute(select(
                    Episode.episode_id, Episode.season_number,
                    Episode.episode_number).where(
                    Episode.episode_id.in_(need_eids))).all():
                e_cache[_eid] = (_sn, _en)

        for ev in evs:
            if ev.work_id in dead:
                continue
            w = by_id.get(ev.work_id)
            if not w:
                continue
            snum = int(ev.ev_season) if str(ev.ev_season or "").lstrip("-").isdigit() else None
            enum = int(ev.ev_episode) if str(ev.ev_episode or "").lstrip("-").isdigit() else None
            if ev.episode_id and (snum is None or enum is None):
                ep = e_cache.get(ev.episode_id)
                if ep:
                    snum, enum = ep
            day_str = _local_day(ev.created_at)
            day_k = (str(w.work_id), day_str)
            work_day_keys.add((str(w.work_id), day_str))
            _pct, _rt = _prog(w)
            _upsert_entry(
                day_k,
                {
                    "work_id": str(w.work_id),
                    "title": w.canonical_title,
                    "year": w.year,
                    "media_type": w.media_type,
                    "category": w.primary_category,
                    "genres": _norm_genres(w),
                    "season": snum,
                    "status": "已看完",
                    "progress_pct": None,
                    "runtime_min": _rt,
                    "rewatch_count": int(w.rewatch_count or 0),
                    "episode": enum,
                    "watched_at": ev.created_at.isoformat() if ev.created_at else None,
                    "source": _clean_src(str(ev.ev_source or ("Trakt" if ev.kind == "trakt_watched" else "Vidora/本地"))),
                    "personal_rating": w.personal_rating,
                    "rating": w.rating,
                    "is_favorite": bool(w.is_favorite), "favorite_intent": favorite_intent_of(w),
                    "poster_url": work_image_url(w),
                },
            )

        # 2. 补充已有 last_played_at 或已观看的电影/剧集（直接走内存快照，零 DB 扫 Works）
        # v3.4.9 诚实时间轴修复（#20）：last_played_source 属于 sync/derived/import（同步补录的非真实观看日期）
        # 不得污染同步当天的具体日期与本月统计，归入末尾「时间未知」分组（若已有真实事件则跳过）。
        _FAKE_TIME_SOURCES = {"sync", "derived", "import"}
        dated_work_ids = {wid for wid, dstr in work_day_keys if dstr and dstr != "unknown"}
        played_works = [
            w for w in alive_all
            if w.last_played_at is not None
            or w.is_played
            or int(getattr(w, "playback_position_ticks", 0) or 0) > 0
        ]
        played_works.sort(
            key=lambda w: (
                w.last_played_at.timestamp() if w.last_played_at else -1.0,
                w.last_seen_at.timestamp() if w.last_seen_at else 0.0,
            ),
            reverse=True,
        )
        for w in played_works:
            lp_src = str(getattr(w, "last_played_source", "") or "").strip().lower()
            has_real_dt = w.last_played_at is not None and lp_src not in _FAKE_TIME_SOURCES
            real_dt = w.last_played_at if has_real_dt else None
            if not has_real_dt and str(w.work_id) in dated_work_ids:
                continue
            dt_str = _local_day(real_dt)
            day_k = (str(w.work_id), dt_str)
            emby_lbl = _emby_src_label(w.work_id)
            if day_k in merged_by_key or (str(w.work_id), dt_str) in work_day_keys:
                if day_k in merged_by_key:
                    _upsert_entry(day_k, {
                        "watched_at": real_dt.isoformat() if real_dt else None,
                        "status": "已看完" if w.is_played else "在看中",
                        "source": emby_lbl,
                    })
                continue
            _pct, _rt = _prog(w)
            _upsert_entry(
                day_k,
                {
                    "work_id": str(w.work_id),
                    "title": w.canonical_title,
                    "year": w.year,
                    "media_type": w.media_type,
                    "category": w.primary_category,
                    "genres": _norm_genres(w),
                    "season": None,
                    "episode": None,
                    "status": "已看完" if w.is_played else "在看中",
                    "progress_pct": None if w.is_played else _pct,
                    "runtime_min": _rt,
                    "rewatch_count": int(w.rewatch_count or 0),
                    "watched_at": real_dt.isoformat() if real_dt else None,
                    "source": emby_lbl,
                    "personal_rating": w.personal_rating,
                    "rating": w.rating,
                    "is_favorite": bool(w.is_favorite), "favorite_intent": favorite_intent_of(w),
                    "poster_url": work_image_url(w),
                },
            )

        played_eps = s.execute(
            select(Episode.work_id, Episode.season_number,
                   Episode.episode_number, Episode.last_played_at,
                   Episode.playback_position_ticks,
                   _json_text_expr(Episode.meta_json, "runtime_ticks", _dialect)
                   .label("runtime_ticks_text"))
            .where(Episode.is_played.is_(True), Episode.last_played_at.is_not(None))
            .order_by(desc(Episode.last_played_at))
            .limit(20000)
        ).all()
        for ep in played_eps:
            if ep.work_id in dead:
                continue
            w = by_id.get(ep.work_id)
            if not w:
                continue
            dt_str = _local_day(ep.last_played_at)
            day_k = (str(w.work_id), dt_str)
            work_day_keys.add((str(w.work_id), dt_str))
            _pct, _rt = _prog(ep)
            _upsert_entry(
                day_k,
                {
                    "work_id": str(w.work_id),
                    "title": w.canonical_title,
                    "year": w.year,
                    "media_type": "tv",
                    "status": "已看完",
                    "progress_pct": None,
                    "runtime_min": _rt,
                    "rewatch_count": int(w.rewatch_count or 0),
                    "category": w.primary_category,
                    "genres": _norm_genres(w),
                    "season": ep.season_number,
                    "episode": ep.episode_number,
                    "watched_at": ep.last_played_at.isoformat(),
                    "source": _emby_src_label(w.work_id),
                    "personal_rating": w.personal_rating,
                    "rating": w.rating,
                    "is_favorite": bool(w.is_favorite), "favorite_intent": favorite_intent_of(w),
                    "poster_url": work_image_url(w),
                },
            )
    entries = list(merged_by_key.values())
    # V3.5.60 为观看历史条目补充 AV 细分类集合与午夜地区，供历史页统一分组下拉筛选与动态计数
    _av_hist_wids = [
        uuid.UUID(e["work_id"])
        for e in entries
        if e.get("category") == "AV" and e.get("work_id")
    ]
    _av_hist_cats: Dict[str, List[str]] = {}
    _av_hist_primary: Dict[str, str] = {}
    if _av_hist_wids:
        from ...models.schema import AvWorkMeta as _AvM_hist
        with Session() as _sh:
            for _am in _sh.scalars(select(_AvM_hist).where(_AvM_hist.work_id.in_(list(set(_av_hist_wids))))).all():
                _av_hist_cats[str(_am.work_id)] = sorted(_av_meta_matched_categories(_am))
                _av_hist_primary[str(_am.work_id)] = display_av_category(_am.primary_av_category)
    for _e in entries:
        if _e.get("category") == "AV":
            _e["av_categories"] = _av_hist_cats.get(str(_e.get("work_id") or ""), [])
            _e["av_primary_category"] = _av_hist_primary.get(str(_e.get("work_id") or ""), "")
        elif _e.get("category") == "午夜剧场":
            _w_m = by_id.get(uuid.UUID(_e["work_id"])) if _e.get("work_id") else None
            _e["midnight_region"] = (
                midnight_subcategory(
                    _w_m.origin_country or [],
                    _w_m.original_title or "",
                    str((_w_m.meta_json or {}).get("official_rating") or ""),
                    work=_w_m,
                )
                if _w_m is not None
                else "其他"
            )
        # v2.5.77：无任何来源证据才显式「来源未知」（关同步仍显服名），
        # 历史卡不再空白，也绝不冒充基本盘。
        if not str(_e.get("source") or "").strip():
            _e["source"] = "来源未知"
        _e.pop("_src_list", None)
        _eps = sorted(_e.pop("_ep_set", set()))
        _e["episodes"] = [{"season": a, "episode": b} for a, b in _eps]
        _e["episode_count"] = len(_eps)
        if _eps:
            _parts = []
            _by_season: Dict[int, List[int]] = {}
            for _sn, _en in _eps:
                _by_season.setdefault(_sn, []).append(_en)
            for _sn in sorted(_by_season):
                _nums = sorted(set(_by_season[_sn]))
                _ranges = []
                _start = _prev = _nums[0]
                for _n in _nums[1:]:
                    if _n == _prev + 1:
                        _prev = _n
                    else:
                        _ranges.append((_start, _prev)); _start = _prev = _n
                _ranges.append((_start, _prev))
                _segs = [f"E{a}" if a == b else f"E{a}–E{b}" for a, b in _ranges]
                _parts.append(f"S{_sn:02d}" + "、".join(_segs))
            _label = "；".join(_parts)
            if len(_label) > 28:
                # 批量导入同日上百集时徽标只显首尾，集数由 episode_count 标明，避免撑爆卡片
                _label = f"S{_eps[0][0]:02d}E{_eps[0][1]}…S{_eps[-1][0]:02d}E{_eps[-1][1]}"
            _e["episode_label"] = _label
            _e["season"], _e["episode"] = _eps[-1]
        else:
            _e["episode_label"] = None
    entries.sort(key=lambda x: x["watched_at"] or "", reverse=True)
    return entries


@router.get("/history", dependencies=[Depends(require_api_auth)])
def list_watch_history(
    q: str = Query(default=""),
    media_type: str = Query(default=""),
    category: str = Query(default=""),
    genre: str = Query(default=""),
    hide_adult: bool = Query(default=False),
    adult_mode: str = Query(default=""),  # exclude | only | all
    status: str = Query(default=""),
    source: str = Query(default=""),
    year: int = Query(default=0),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=40, ge=1, le=120),
):
    """统一观看历史（融合 Trakt 历史日志 + Vidora 观看事件 + Emby 历史 last_played_at），按时间倒序展示「啥时候看了啥」。"""
    enforce_web_space_access(adult_mode or ("exclude" if hide_adult else "exclude"))
    entries = get_history_entries_cached(_build_watch_history_entries)

    # 过滤与按时间倒序分页（类型三维：形态 media_type / 类别 category / 题材 genre，可叠加）
    q_low = q.strip().lower()
    cat_want = category.strip()
    genre_want = genre.strip().lower()

    def _match(it, use_type: bool = True, use_source: bool = True) -> bool:
        if adult_mode == "av":
            if it["category"] != "AV":
                return False
        else:
            if it["category"] == "AV":
                return False
            if adult_mode == "only" and it["category"] != "午夜剧场":
                return False
            if (adult_mode == "exclude" or (hide_adult and adult_mode != "only")) and it["category"] == "午夜剧场":
                return False
        if q_low and q_low not in str(it["title"] or "").lower():
            return False
        if status == "watching" and it.get("status") != "在看中":
            return False
        if status == "finished" and it.get("status") != "已看完":
            return False
        if status == "unrated" and it.get("personal_rating"):
            return False
        if use_source and source and source.lower() not in str(it.get("source") or "").lower():
            return False
        if year and not str(it.get("watched_at") or "").startswith(str(year)):
            return False
        if use_type:
            if media_type in ("movie", "tv") and it["media_type"] != media_type:
                return False
            if cat_want:
                if adult_mode == "av":
                    if cat_want != "AV" and cat_want not in (it.get("av_categories") or []):
                        return False
                elif adult_mode == "only":
                    if cat_want in ("movie", "电影"):
                        if it["media_type"] != "movie":
                            return False
                    elif cat_want in ("tv", "电视剧"):
                        if it["media_type"] != "tv":
                            return False
                    elif cat_want != "午夜剧场" and it.get("midnight_region") != cat_want:
                        return False
                else:
                    _sg_map = {
                        "movie": "电影", "tv": "电视剧", "anime": "动漫",
                        "variety": "综艺", "doc": "纪录片", "kids": "儿童片", "concert": "演唱会",
                    }
                    _norm_cat = _sg_map.get(cat_want, cat_want)
                    if _norm_cat in TOP_GROUP_TO_CATEGORIES:
                        if it["category"] not in TOP_GROUP_TO_CATEGORIES[_norm_cat]:
                            return False
                    elif _norm_cat in ("电影", "电视剧", "动漫", "综艺", "纪录片", "儿童片", "演唱会"):
                        if category_top_group(it["category"] or "", it["media_type"]) != _norm_cat:
                            return False
                    elif it["category"] != _norm_cat:
                        return False
            if genre_want and genre_want not in [g.lower() for g in (it.get("genres") or [])]:
                return False
        return True

    filtered = [it for it in entries if _match(it)]
    # 筛选项计数：以「除类型三维外其余筛选已生效」的集合为基数，单选某项时计数=结果总数
    facet_base = [it for it in entries if _match(it, use_type=False)]
    _cat_counts: Dict[str, int] = {}
    _cat_group_counts: Dict[str, int] = {}
    _genre_counts: Dict[str, int] = {}
    for it in facet_base:
        _cat_counts[it["category"]] = _cat_counts.get(it["category"], 0) + 1
        if adult_mode == "av":
            for _ac in (it.get("av_categories") or []):
                _cat_group_counts[_ac] = _cat_group_counts.get(_ac, 0) + 1
        elif adult_mode == "only":
            _cat_group_counts["午夜剧场"] = _cat_group_counts.get("午夜剧场", 0) + 1
            if it.get("media_type") in ("movie", "tv"):
                _cat_group_counts[it["media_type"]] = _cat_group_counts.get(it["media_type"], 0) + 1
            _mr = str(it.get("midnight_region") or "其他")
            _cat_group_counts[_mr] = _cat_group_counts.get(_mr, 0) + 1
        else:
            _pc = str(it.get("category") or "")
            if _pc:
                _cat_group_counts[_pc] = _cat_group_counts.get(_pc, 0) + 1
            _tg = category_top_group(_pc, it.get("media_type") or "movie")
            if _tg:
                _cat_group_counts[_tg] = _cat_group_counts.get(_tg, 0) + 1
        for g in it.get("genres") or []:
            _genre_counts[g] = _genre_counts.get(g, 0) + 1
    # 来源筛选项：Trakt / Vidora·本地在前，Emby 逐服写具体服名，
    # 按供源排序（provider_priority）排列（v2.5.36 哥哥定），带条数。
    _src_base = [it for it in entries if _match(it, use_type=False, use_source=False)]
    _src_counts: Dict[str, int] = {}
    for it in _src_base:
        for tok in str(it.get("source") or "").split(" · "):
            tok = tok.strip()
            if tok:
                _src_counts[tok] = _src_counts.get(tok, 0) + 1
    # v2.5.78 哥哥定：来源下拉未开同步服加「未同步」标志，排在
    # 已开同步服下方；未开同步组内按最后一次同步时间倒序
    # （last_success_at，空值最后，同刻按供源排序）。
    _emby_meta: Dict[str, Dict[str, Any]] = {}
    try:
        with Session() as _s:
            _rows = _s.scalars(select(Source).where(
                Source.kind.in_(("emby", "emby_favorites", "emby_provider")))).all()
            for _r in _rows:
                _nm = line_source_name(_r).strip()
                if not _nm or _nm == "Emby":
                    continue
                _lbl = f"Emby({_nm})"
                _meta = _emby_meta.setdefault(_lbl, {
                    "sync_enabled": False,
                    "last_success_at": None,
                    "_sort": provider_sort_key(_r),
                })
                # 同名多源聚合：任一开同步即算已开，最后同步取最新
                _meta["sync_enabled"] = bool(
                    _meta["sync_enabled"] or progress_sync_enabled(_r))
                if _r.last_success_at and (
                        _meta["last_success_at"] is None
                        or _r.last_success_at > _meta["last_success_at"]):
                    _meta["last_success_at"] = _r.last_success_at
                _meta["_sort"] = min(_meta["_sort"], provider_sort_key(_r))
    except Exception:
        _emby_meta = {}

    def _last_ts(_v: Any) -> float:
        try:
            return _v.timestamp() if _v else 0.0
        except Exception:
            return 0.0

    _enabled_labels = [
        _lbl for _lbl, _m in sorted(
            ((k, v) for k, v in _emby_meta.items() if v["sync_enabled"]),
            key=lambda kv: kv[1]["_sort"])
    ]
    _disabled_labels = [
        _lbl for _lbl, _m in sorted(
            ((k, v) for k, v in _emby_meta.items() if not v["sync_enabled"]),
            key=lambda kv: (
                kv[1]["last_success_at"] is None,
                -_last_ts(kv[1]["last_success_at"]),
                kv[1]["_sort"],
            ))
    ]
    _ordered_src = (["Trakt", "Vidora/本地"] + _enabled_labels
                    + _disabled_labels)
    _source_facets = []
    for _n in _ordered_src:
        if _n not in _src_counts:
            continue
        _item: Dict[str, Any] = {"name": _n, "count": _src_counts[_n]}
        _m = _emby_meta.get(_n)
        if _m is not None:
            _item["sync_enabled"] = bool(_m["sync_enabled"])
            _item["last_success_at"] = (
                _m["last_success_at"].isoformat()
                if _m["last_success_at"] else None)
        _source_facets.append(_item)
    _source_facets += [
        {"name": n, "count": c}
        for n, c in sorted(_src_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if n not in _ordered_src and n != "来源未知"
    ]
    if "来源未知" in _src_counts:
        _source_facets.append(
            {"name": "来源未知", "count": _src_counts["来源未知"]})
    facets = {
        "sources": _source_facets,
        "media": [
            {"name": "movie", "count": sum(1 for i in facet_base if i["media_type"] == "movie")},
            {"name": "tv", "count": sum(1 for i in facet_base if i["media_type"] == "tv")},
        ],
        "categories": (
            [{"name": c, "count": _cat_counts[c]} for c in STANDARD_CATEGORIES if c in _cat_counts]
            + [
                {"name": c, "count": n}
                for c, n in sorted(_cat_counts.items(), key=lambda kv: -kv[1])
                if c not in STANDARD_CATEGORIES
            ]
        ),
        "category_counts": _cat_group_counts,
        "genres": [
            {"name": g, "count": n}
            for g, n in sorted(_genre_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
    }
    filtered.sort(key=lambda x: x["watched_at"] or "", reverse=True)
    total = len(filtered)
    sliced = filtered[(page - 1) * page_size : page * page_size]
    from datetime import datetime, timedelta, timezone

    _tz8 = timezone(timedelta(hours=8))
    _now_cn = datetime.now(_tz8)
    _ym_cn = _now_cn.strftime("%Y-%m")
    day_counts: Dict[str, int] = {}
    this_month_cnt = 0
    for _fi in filtered:
        _raw_w = _fi.get("watched_at")
        if not _raw_w:
            day_counts["none"] = day_counts.get("none", 0) + 1
            continue
        try:
            _dt_f = datetime.fromisoformat(str(_raw_w).replace("Z", "+00:00"))
            if _dt_f.tzinfo is None:
                _dt_f = _dt_f.replace(tzinfo=timezone.utc)
            _dt_cn = _dt_f.astimezone(_tz8)
            _dk = f"{_dt_cn.year}-{_dt_cn.month}-{_dt_cn.day}"
            day_counts[_dk] = day_counts.get(_dk, 0) + 1
            if _dt_cn.strftime("%Y-%m") == _ym_cn:
                this_month_cnt += 1
        except Exception:
            day_counts["none"] = day_counts.get("none", 0) + 1

    stats = {
        "total": total,
        "works": len({i["work_id"] for i in filtered}),
        "movies": sum(1 for i in filtered if i["media_type"] == "movie"),
        "tv": sum(1 for i in filtered if i["media_type"] == "tv"),
        "unrated": len({i["work_id"] for i in filtered if not i.get("personal_rating")}),
        "this_month": this_month_cnt,
        "day_counts": day_counts,
        "years": sorted({str(i["watched_at"])[:4] for i in entries if i.get("watched_at")}, reverse=True),
        "facets": facets,
    }
    return {"items": sliced, "total": total, "page": page, "page_size": page_size, "stats": stats}



def _tombstone_work_space(w, tb=None) -> str:
    """墓碑作品所属空间判定（列表与看板计数共用同一口径）。"""
    from ...services.tombstone_service import tombstone_work_space
    return tombstone_work_space(w, tb)


class TombstonePurgeReq(BaseModel):
    tombstone_ids: List[str] = Field(default_factory=list)
    purge_filter: Optional[Dict[str, Any]] = None
    allow_reimport: bool = False


class TombstoneRestoreBatchReq(BaseModel):
    tombstone_ids: List[str] = Field(default_factory=list)


@router.get("/tombstones", dependencies=[Depends(require_admin)])
def list_tombstones(
    limit: int = Query(default=2000, ge=1, le=5000),
    adult_mode: str = Query(default="all"),
    reason_kind: str = Query(default=""),
    category: str = Query(default=""),
    q: str = Query(default=""),
    include_purged: bool = Query(default=False),
):
    from ...services.tombstone_service import list_tombstones_enriched
    with Session() as s:
        res = list_tombstones_enriched(
            s,
            adult_mode=adult_mode,
            limit=limit,
            reason_kind=reason_kind,
            category=category,
            q=q,
            include_purged=include_purged,
        )
        return res["items"]


@router.get("/tombstones/enriched", dependencies=[Depends(require_admin)])
def list_tombstones_with_facets(
    limit: int = Query(default=2000, ge=1, le=5000),
    adult_mode: str = Query(default="all"),
    reason_kind: str = Query(default=""),
    category: str = Query(default=""),
    q: str = Query(default=""),
    include_purged: bool = Query(default=False),
):
    """C4 契约：返回按空间先过滤的墓碑列表 + 原因/分类双维度计数 + 已彻底清除防复活指纹计数。"""
    from ...services.tombstone_service import list_tombstones_enriched
    with Session() as s:
        return list_tombstones_enriched(
            s,
            adult_mode=adult_mode,
            limit=limit,
            reason_kind=reason_kind,
            category=category,
            q=q,
            include_purged=include_purged,
        )


@router.post("/tombstones/purge", dependencies=[Depends(require_admin)])
def purge_tombstones_route(body: TombstonePurgeReq):
    """C4 契约：单条/批量手动彻底清除墓碑作品（安全级联删除 24 张子表与海报缓存）。"""
    from ...services.tombstone_service import purge_tombstones
    with Session() as s:
        res = purge_tombstones(
            s,
            tombstone_ids=body.tombstone_ids or None,
            purge_filter=body.purge_filter,
            allow_reimport=bool(body.allow_reimport),
        )
        s.commit()
    invalidate_all_read_caches()
    return res


@router.post("/tombstones/restore-batch", dependencies=[Depends(require_admin)])
def restore_tombstones_batch_route(body: TombstoneRestoreBatchReq):
    """C4 契约：批量无损恢复墓碑条目。"""
    from ...services.tombstone_service import restore_tombstones_batch
    with Session() as s:
        res = restore_tombstones_batch(s, body.tombstone_ids or [])
        s.commit()
    invalidate_all_read_caches()
    return res


@router.post("/tombstones/{tombstone_id}/restore", dependencies=[Depends(require_admin)])
def restore_tombstone(tombstone_id: str):
    try:
        tid = uuid.UUID(tombstone_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad tombstone_id")
    with Session() as s:
        tb = s.get(Tombstone, tid)
        if not tb:
            raise HTTPException(status_code=404, detail="tombstone not found")
        if tb.scope == "fingerprint" or tb.work_id is None:
            raise HTTPException(status_code=409, detail="该条目已彻底清除仅留防复活指纹，无法恢复主档（可选择解除防复活后重新同步）")
        tb.active = False
        tb.restored_at = utcnow()
        tb.restored_by = "owner"
        s.commit()
    invalidate_all_read_caches()
    return {"ok": True}


@router.get("/collections", dependencies=[Depends(require_api_auth)])
def list_collections(adult_mode: str = Query(default="")):
    from ...core.security import enforce_web_space_access

    enforce_web_space_access(adult_mode or "exclude")
    return get_cached_json_response(
        f"collections:{(adult_mode or '').strip().lower()}",
        lambda: _list_collections_uncached(adult_mode))


def _list_collections_uncached(adult_mode: str = ""):
    with Session() as s:
        rows = s.execute(
            select(Collection, func.count(CollectionItem.id))
            .outerjoin(CollectionItem, Collection.collection_id == CollectionItem.collection_id)
            .group_by(Collection.collection_id)
            .order_by(desc(Collection.updated_at))
        ).all()
        rows = [(c, cnt) for c, cnt in rows if _collection_visible(c)]
        assignments = get_collection_assignments(s)
        custom_order = get_collections_order(s, mode=adult_mode)
        order_idx: Dict[str, int] = {}
        for i, raw_k in enumerate(custom_order):
            order_idx[raw_k] = i
            clean_hex = raw_k.replace("-", "")
            if len(clean_hex) == 32:
                order_idx[f"col_{clean_hex}"] = i
        from ...emby_server.router import MOVED_COLLECTION_NAMES
        def _is_av_col(c) -> bool:
            return assignments.get(f"col_{c.collection_id.hex}", "") == "av" \
                or (c.name or "").startswith(("AV", "🔞"))
        def _is_midnight_col(c) -> bool:
            # 归属午夜或名带午夜标记都算午夜片单（改名去掉标记不丢隔离）
            return (not _is_av_col(c)) and (
                assignments.get(f"col_{c.collection_id.hex}", "") == "midnight"
                or _is_midnight_collection_name(c.name)
            )
        if adult_mode == "av":
            rows = [(c, cnt) for c, cnt in rows if _is_av_col(c)]
        elif adult_mode == "only":
            rows = [(c, cnt) for c, cnt in rows if _is_midnight_col(c)]
        elif adult_mode == "all":
            rows = [(c, cnt) for c, cnt in rows if not _is_av_col(c) and c.name not in MOVED_COLLECTION_NAMES]
        else:
            rows = [(c, cnt) for c, cnt in rows
                    if not _is_av_col(c)
                    and c.name not in MOVED_COLLECTION_NAMES
                    and not _is_midnight_col(c)]
        original_names = _collection_original_names(s)
        out = []
        for c, cnt in rows:
            # RULE-05（v2.5.21 / V3.1.1）：混合片单成员按常规/午夜/AV 三空间严格过滤
            _mem_stmt = (
                select(CollectionItem.work_id, Work.canonical_title)
                .join(Work, Work.work_id == CollectionItem.work_id)
                .where(CollectionItem.collection_id == c.collection_id)
                .order_by(asc(CollectionItem.sort_order), asc(CollectionItem.created_at))
            )
            if adult_mode == "av":
                _mem_stmt = _mem_stmt.where(Work.classification_state == "av")
            elif adult_mode == "only":
                _mem_stmt = _mem_stmt.where(Work.classification_state != "av", Work.primary_category == "午夜剧场")
            elif adult_mode != "all":
                _mem_stmt = _mem_stmt.where(Work.classification_state != "av", Work.primary_category != "午夜剧场")
            else:
                _mem_stmt = _mem_stmt.where(Work.classification_state != "av")
            _mem = s.execute(_mem_stmt).all()
            cov_wids = [r[0] for r in _mem[:4]]
            member_titles = [r[1] for r in _mem]
            if adult_mode != "all":
                cnt = len(_mem)
            sig_w = cover_signature(c.name, int(cnt), [wid.hex[:8] for wid in cov_wids], smart_key=f"col_{c.collection_id.hex}", level="primary")
            sig_p = cover_signature(c.name, int(cnt), [wid.hex[:8] for wid in cov_wids], smart_key=f"col_{c.collection_id.hex}", level="secondary")
            emby_cid = f"col_{c.collection_id.hex}"
            out.append(
                {
                    "collection_id": str(c.collection_id),
                    "emby_id": emby_cid,
                    "name": c.name,
                    "description": c.description,
                    "count": int(cnt),
                    "cover_url": f"/api/v1/collections/{c.collection_id}/cover?v={sig_w}",
                    "poster_url": f"/api/v1/collections/{c.collection_id}/cover?variant=poster&v={sig_p}",
                    "covers": [f"/{'AV' if adult_mode == 'av' else ('midnight' if _is_midnight_col(c) else 'regular')}/emby/Items/{wid.hex}/Images/Primary" for wid in cov_wids],
                    "member_titles": list(member_titles),
                    "created_at": c.created_at.isoformat(),
                    # v2.5.19：午夜片单无显式归属时默认午夜剧场，下拉不再误显仅我的片单
                    "assignment": assignments.get(emby_cid) or ("midnight" if _is_midnight_col(c) else "my"),
                    "assignment_label": COLLECTION_ASSIGNMENT_LABELS.get(
                        assignments.get(emby_cid) or ("midnight" if _is_midnight_col(c) else "my"), ""),
                    "is_midnight": _is_midnight_col(c),
                    "original_name": original_names.get(c.collection_id.hex, ""),
                    "is_renamed": bool(original_names.get(c.collection_id.hex))
                    and original_names.get(c.collection_id.hex) != c.name,
                }
            )
        if order_idx:
            out.sort(key=lambda it: (order_idx.get(it["emby_id"], order_idx.get(it["collection_id"], 999999)), 0))
        return out


@router.get("/collections/{collection_id}/cover")
def get_collection_cover(collection_id: str, variant: str = Query(default="wide"),
                         level: str = Query(default="")):
    """片单封面：宽版供 Web 卡片/升主一级位置，竖版供合集内二级位置。

    层级跟当前位置走：level 显式优先，否则 variant=wide 按一级横版
    1600×900、variant=poster 按二级竖版 900×1350；该层级有上传图优先。
    """
    try:
        cid = uuid.UUID(collection_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad uuid")
    v = "poster" if variant == "poster" else "wide"
    lv = level if level in ("primary", "secondary") else ("secondary" if v == "poster" else "primary")
    # 可见性检查提前：不可见片单的自定义封面也不能凭 UUID 拿到
    with Session() as s:
        col = s.get(Collection, cid)
        if not col or not _collection_visible(col):
            raise HTTPException(status_code=404, detail="collection not found")
        col_name, col_desc = col.name, col.description
    _custom = _load_custom_cover(_users.cover_scope("normal"), f"col_{cid.hex}", "Primary", level=lv)
    if _custom:
        _data, _ctype, _tag = _custom
        return Response(content=_data, media_type=_ctype,
                        headers={"Cache-Control": "public, max-age=86400", "ETag": _tag})
    with Session() as s:
        cnt = s.scalar(select(func.count(CollectionItem.id)).where(CollectionItem.collection_id == cid)) or 0
        sample_wids = s.scalars(
            select(CollectionItem.work_id)
            .where(CollectionItem.collection_id == cid)
            .order_by(asc(CollectionItem.sort_order), asc(CollectionItem.created_at))
            .limit(8)
        ).all()
        sample_works = [w_obj for wid in sample_wids if (w_obj := s.get(Work, wid)) is not None]
        content, content_type = get_or_render_collection_cover(
            s,
            title=col_name,
            count=int(cnt),
            sample_works=sample_works,
            subtitle=col_desc or "",
            smart_key=f"col_{cid.hex}",
            variant=v,
            level=lv,
        )
    return Response(content=content, media_type=content_type, headers={"Cache-Control": "public, max-age=86400"})


class CollectionsReorderReq(BaseModel):
    order: List[str] = Field(default_factory=list)
    hidden: Optional[List[str]] = None
    adult_mode: Optional[str] = None  # all | exclude | only，三模式映射独立


@router.get("/collections/boxsets-order", dependencies=[Depends(require_api_auth)])
def get_boxsets_order(adult_mode: str = Query(default="")):
    """获取生效模式下 Vidora「我的片单」子片单排序与显隐（只含自定义）。"""
    from ...db.session import get_collections_hidden
    from ...emby_server.router import USER_SMART_PREFIX, _root_boxsets_all_my

    _alive, _by_id, dead = get_alive_works_snapshot()
    from ...db.session import mapping_mode_for_adult, reset_emby_mode_override, set_emby_mode_override
    _token = set_emby_mode_override(mapping_mode_for_adult(adult_mode))
    try:
     with Session() as s:
        sid = get_server_id(s)
        hidden_set = set(get_collections_hidden(s, mode=adult_mode))
        items = []
        for it in _root_boxsets_all_my(s, sid, dead) or []:
            iid = str(it["Id"])
            if iid.startswith("col_"):
                kind, deletable = "custom", True
            elif iid.startswith(USER_SMART_PREFIX):
                kind, deletable = "smart_rule", True
            else:
                kind, deletable = "smart", False
            items.append({
                "id": iid,
                "name": it["Name"],
                "kind": kind,
                "count": int(it.get("ChildCount") or 0),
                "visible": iid not in hidden_set,
                "deletable": deletable,
            })
        return {"items": items, "hidden": sorted(hidden_set)}
    finally:
        reset_emby_mode_override(_token)


@router.post("/collections/reorder", dependencies=[Depends(require_api_auth)])
def reorder_collections(body: CollectionsReorderReq):
    invalidate_response_keys("collections:", "dashboard:")  # 分级失效：只动相关键
    expire_response_keys("emby-views:", "mapping-sublists:")
    """保存「我的片单」（只含自定义片单）排序与显隐，同时生效于 Web 管理台与 Vidora 播放器。"""
    from ...db.session import get_collections_hidden
    clean_order: List[str] = []
    seen = set()
    for raw in body.order:
        val = str(raw).strip()
        if not val or val in seen:
            continue
        seen.add(val)
        clean_order.append(val)
    with Session() as s:
        if body.hidden is None:
            clean_hidden = get_collections_hidden(s, mode=body.adult_mode)
        else:
            clean_hidden = list(dict.fromkeys(str(x).strip() for x in body.hidden if str(x).strip()))
        save_collections_order(s, clean_order, clean_hidden, mode=body.adult_mode)
    from ...emby_server.router import clear_root_boxsets_cache
    clear_root_boxsets_cache()
    return {"ok": True, "order": clean_order, "hidden": clean_hidden}


# 人物收藏/搜索/头像路由已拆至 persons_routes.py（阶段3），原位置挂载保顺序
router.include_router(persons_router)


class CollectionAssignmentReq(BaseModel):
    boxset_id: str
    container_key: str = ""
    adult_mode: Optional[str] = None  # all | exclude | only，管理页当前视角


@router.post("/collections/assignment", dependencies=[Depends(require_api_auth)])
def set_collection_assignment(body: CollectionAssignmentReq):
    invalidate_response_keys("collections:", "dashboard:")  # 分级失效：只动相关键
    expire_response_keys("emby-views:", "mapping-sublists:")
    """给自定义片单单独设归属：同时在归属合集里显示，仍保留在我的片单。

    container_key 空 = 取消归属（仅我的片单）；可选午夜剧场 / 订阅中心 /
    播出日历 / 华语电影 / 外语电影（华语/外语需切「片单合集」形态才在播放器显示）。
    """
    box_id = str(body.boxset_id or "").strip()
    ckey = str(body.container_key or "").strip()
    if ckey and ckey not in COLLECTION_ASSIGNMENT_LABELS:
        raise HTTPException(status_code=400, detail=f"unknown container_key: {ckey}")
    from ...emby_server.router import MOVED_COLLECTION_NAMES
    with Session() as s:
        if box_id.startswith("col_"):
            cid = None
            try:
                cid = uuid.UUID(box_id[4:])
            except ValueError:
                cid = None
            col = s.get(Collection, cid) if cid else None
            # v2.5.19：情色高分可改归属，不再按系统片单拒绝
            if not col or not _collection_visible(col) or col.name in MOVED_COLLECTION_NAMES:
                raise HTTPException(status_code=404, detail="custom collection not found")
        elif box_id.startswith("uspl_"):
            sp_id = box_id[5:]
            _sp = next((x for x in get_smart_playlists(s)
                        if str(x.get("id") or "") == sp_id), None)
            if not _sp:
                raise HTTPException(status_code=404, detail="smart playlist not found")
            _rule = _sp.get("rule") or {}
            col = None
            _is_midnight = (str(_rule.get("top_group") or "") == "午夜剧场"
                            or bool(_rule.get("midnight_tier")))
        else:
            raise HTTPException(status_code=400, detail="boxset_id must be a custom collection")
        if box_id.startswith("col_"):
            _is_midnight = (_is_midnight_collection_name(col.name)
                            or get_collection_assignments(s).get(box_id) == "midnight")
        # v2.5.20：管理页可选归属与播放器显示分开。午夜管理视角不提供
        # 当前模式不存在的华语/外语入口；全库视角可挂靠，播放器常规隔离不泄漏。
        if (_is_midnight and str(body.adult_mode or "").strip().lower() == "only"
                and ckey in ("chinese_movies", "foreign_movies")):
            raise HTTPException(status_code=400,
                                detail="午夜模式下不能归属华语电影或外语电影")
        items = save_collection_assignment(s, box_id, ckey)
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True, "boxset_id": box_id, "container_key": ckey,
            "assignment_label": COLLECTION_ASSIGNMENT_LABELS.get(ckey, ""), "assignments": items}


@router.post("/collections", dependencies=[Depends(require_api_auth)])
def create_collection(body: CollectionCreateReq):
    invalidate_response_keys("collections:", "dashboard:")  # 分级失效：只动相关键
    expire_response_keys("emby-views:", "mapping-sublists:")
    with Session() as s:
        col = Collection(name=_validate_playlist_name(s, body.name),
                         description=body.description.strip(),
                         owner_user_id=None if _users.is_admin() else _users.current_user_id())
        s.add(col)
        s.commit()
        cid, cname = str(col.collection_id), col.name
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"collection_id": cid, "name": cname}


@router.post("/collections/{collection_id}/items", dependencies=[Depends(require_api_auth)])
def add_work_to_collection(collection_id: str, body: CollectionAddWorkReq):
    invalidate_response_keys("collections:", "dashboard:", "works:")  # 分级失效：只动相关键
    expire_response_keys("emby-views:", "mapping-sublists:")
    try:
        cid = uuid.UUID(collection_id)
        wid = uuid.UUID(body.work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad uuid")
    with Session() as s:
        _col = s.get(Collection, cid)
        if not _col or not _collection_visible(_col) or not s.get(Work, wid):
            raise HTTPException(status_code=404, detail="collection or work not found")
        ex = s.scalar(select(CollectionItem).where(CollectionItem.collection_id == cid, CollectionItem.work_id == wid))
        if not ex:
            s.add(CollectionItem(collection_id=cid, work_id=wid))
            s.commit()
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True}


@router.delete("/collections/{collection_id}/items/{work_id}", dependencies=[Depends(require_api_auth)])
def remove_work_from_collection(collection_id: str, work_id: str):
    invalidate_response_keys("collections:", "dashboard:", "works:")  # 分级失效：只动相关键
    expire_response_keys("emby-views:", "mapping-sublists:")
    try:
        cid = uuid.UUID(collection_id)
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad uuid")
    with Session() as s:
        _col = s.get(Collection, cid)
        if not _col or not _collection_visible(_col):
            raise HTTPException(status_code=404, detail="collection not found")
        row = s.scalar(select(CollectionItem).where(CollectionItem.collection_id == cid, CollectionItem.work_id == wid))
        if row:
            s.delete(row)
            s.commit()
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True}


class CollectionRenameReq(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None


@router.put("/collections/{collection_id}", dependencies=[Depends(require_api_auth)])
def rename_collection(collection_id: str, body: CollectionRenameReq):
    """自定义片单改名：Web 与播放器同源同步，封面按新名重绘。

    首次改名记原名（可一键恢复）；午夜片单改名去掉午夜标记时自动补
    归属午夜剧场，隔离不丢；重名/系统保留名拦截。
    """
    invalidate_response_keys("collections:", "dashboard:")  # 分级失效：只动相关键
    expire_response_keys("emby-views:", "mapping-sublists:")
    try:
        cid = uuid.UUID(collection_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad uuid")
    with Session() as s:
        col = s.get(Collection, cid)
        if not col or not _collection_visible(col):
            raise HTTPException(status_code=404, detail="collection not found")
        old_name = col.name
        new_name = _validate_playlist_name(
            s, body.name, current_name=old_name, exclude_collection_id=cid)
        if new_name != old_name:
            _save_collection_original_name(s, cid.hex, old_name)
            col.name = new_name
        if body.description is not None:
            col.description = body.description.strip()
        s.commit()
        original_name = _collection_original_names(s).get(cid.hex, "")
        # 午夜隔离保全：原名带午夜标记、新名不带且无归属时补归属午夜
        if _is_midnight_collection_name(old_name) \
                and not _is_midnight_collection_name(new_name) \
                and not get_collection_assignments(s).get(f"col_{cid.hex}"):
            save_collection_assignment(s, f"col_{cid.hex}", "midnight")
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True, "collection_id": str(cid), "name": new_name,
            "original_name": original_name,
            "is_renamed": bool(original_name) and original_name != new_name}


@router.delete("/collections/{collection_id}", dependencies=[Depends(require_api_auth)])
def delete_collection(collection_id: str):
    invalidate_response_keys("collections:", "dashboard:", "works:")  # 分级失效：只动相关键
    expire_response_keys("emby-views:", "mapping-sublists:")
    """仅删除片单本身，绝不删除虚拟库中的任何作品。"""
    try:
        cid = uuid.UUID(collection_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad uuid")
    with Session() as s:
        col = s.get(Collection, cid)
        if not col or not _collection_visible(col):
            raise HTTPException(status_code=404, detail="collection not found")
        for it in s.scalars(select(CollectionItem).where(CollectionItem.collection_id == cid)).all():
            s.delete(it)
        s.delete(col)
        s.commit()
        save_collection_assignment(s, f"col_{cid.hex}", "")
        _orig = _collection_original_names(s)
        if cid.hex in _orig:
            del _orig[cid.hex]
            _row = s.get(AppState, _users.state_key("collection_original_names"))
            if _row:
                _row.value = {"items": _orig}
                s.commit()
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True}


@router.post("/intake/import-text", dependencies=[Depends(require_admin)])
def intake_import_text(body: TextImportReq):
    parsed = parse_text_list(body.text, default_media_type=body.default_media_type)
    if not parsed:
        return {"ok": False, "error": "未解析出有效片名，请每行一条（如：银翼杀手2049 2017）", "total": 0}
    res = batch_intake_items(
        items=parsed,
        intake_kind="text_list",
        intake_label=body.intake_label or "文本片单导入",
        collection_name=body.collection_name,
        collection_id=body.collection_id,
        add_to_watchlist=body.add_to_watchlist,
    )
    res["ok"] = True
    return res


@router.post("/intake/import-url", dependencies=[Depends(require_admin)])
def intake_import_url(body: UrlImportReq):
    fetched = fetch_and_parse_list_url(body.url)
    if not fetched["ok"]:
        return fetched
    col_name = (body.collection_name or "").strip() or fetched.get("title") or "链接导入片单"
    res = batch_intake_items(
        items=fetched["items"],
        intake_kind="list_url",
        intake_label=f"片单链接：{col_name}",
        collection_name=col_name,
        collection_id=body.collection_id,
        add_to_watchlist=body.add_to_watchlist,
    )
    res["ok"] = True
    return res


@router.post("/intake/batch", dependencies=[Depends(require_admin)])
def intake_batch(body: BatchIntakeReq):
    """多源/AI/Muse 统一批量收录接口。"""
    return batch_intake_items(
        items=body.items,
        intake_kind=body.intake_kind,
        intake_label=body.intake_label,
        collection_name=body.collection_name,
        collection_id=body.collection_id,
        add_to_watchlist=body.add_to_watchlist,
    )


@router.post("/works/reclassify", dependencies=[Depends(require_admin)])
def reclassify_all_works():
    """按独立通用分类规则重算全部未锁定作品的二级分类（不参考任何 Emby 媒体库名）。"""
    updated = 0
    dist: Dict[str, int] = {}
    with Session() as s:
        # 仅提取成人/午夜分区特征（常规分类完全不参考 Emby 媒体库名）
        adult_wids = set(
            s.scalars(
                select(ResourceVersion.work_id)
                .join(SourceLibrary, SourceLibrary.id == ResourceVersion.source_library_id)
                .where(
                    or_(
                        SourceLibrary.name.ilike("%午夜%"),
                        SourceLibrary.name.ilike("%情色%"),
                        SourceLibrary.name.ilike("%伦理%"),
                        SourceLibrary.name.ilike("%成人%"),
                    )
                )
            ).all()
        )
        erotic_col_wids = set(s.scalars(
            select(CollectionItem.work_id).join(
                Collection, Collection.collection_id == CollectionItem.collection_id
            ).where(Collection.name.startswith("情色高分"))).all())
        # v3.5.29：AV 域作品不进影视全量重分类（此前会把带 TMDB 体裁的
        # AV 作品翻回常规，如初中出し解禁混进纪录片）。
        from ..models.schema import AvWorkMeta as _AvMeta
        _av_wids = set(s.scalars(select(_AvMeta.work_id)).all())
        rows = s.scalars(select(Work).where(Work.merged_into_work_id.is_(None))).all()
        for w in rows:
            if (getattr(w, "classification_state", "") == "av"
                    or w.primary_category == "AV" or w.work_id in _av_wids):
                dist["AV"] = dist.get("AV", 0) + 1
                continue
            meta = w.meta_json if isinstance(w.meta_json, dict) else {}
            strong_midnight = (
                w.work_id in adult_wids or w.work_id in erotic_col_wids
                or bool(meta.get("source_midnight"))
                or bool(meta.get("nude_curated"))
                or bool(meta.get("midnight_intake"))
            )
            # v2.5.77 单部手动锁定绝对优先；批量未核实锁定强信号可纠正
            if meta.get("manual_category_override"):
                dist[w.primary_category] = dist.get(w.primary_category, 0) + 1
                continue
            cat, src = classify_work(
                media_type=w.media_type,
                title=w.canonical_title or "",
                genres=w.genres or [],
                origin_country=w.origin_country or [],
                original_title=w.original_title or w.canonical_title or "",
                official_rating=str(meta.get("official_rating") or ""),
                tags=list(meta.get("tags") or []),
                is_erotic=strong_midnight,
            )
            _a = assess_midnight(
                genres=w.genres or [], tags=list(meta.get("tags") or []),
                official_rating=str(meta.get("official_rating") or ""),
                curated_midnight=strong_midnight)
            if _a["classification_state"] == "midnight" or _a["review_status"] == "pending":
                apply_assessment(w, _a, bulk_lock=bool(w.category_locked))
                if _a["classification_state"] != "midnight" and cat != "午夜剧场" \
                        and not w.category_locked:
                    w.primary_category = cat
                    w.category_source = src
            elif not w.category_locked:
                if w.primary_category != cat or w.category_source != src:
                    updated += 1
                w.primary_category = cat
                w.category_source = src
                w.classification_state = "normal"
                w.review_status = "confirmed"
                w.classification_evidence = _a
            dist[w.primary_category] = dist.get(w.primary_category, 0) + 1
        s.commit()
    invalidate_all_read_caches()
    return {"ok": True, "updated": updated, "distribution": dist}


@router.post("/sync/emby-new", dependencies=[Depends(require_admin)])
def trigger_sync_emby_new():
    return sync_emby_source(source_name=config.SOURCE_NAME, trigger="manual")


@router.post("/sync/emby-new/async", dependencies=[Depends(require_admin)])
def trigger_sync_emby_new_async():
    return start_async_sync(source_name=config.SOURCE_NAME, kind="emby")


@router.get("/sync/status", dependencies=[Depends(require_admin)])
def sync_status():
    return get_async_sync_state()


@router.get("/mp-subscriptions", dependencies=[Depends(require_admin)])
def list_mp_subscriptions(adult_mode: str = Query(default="exclude")):
    """MP 订阅中心列表：30s 响应缓存（SWR 单飞），严格三空间隔离（AV 独立域绝不混入 MP 常规订阅）。"""
    amode = (adult_mode or "exclude").strip().lower()
    if amode not in ("exclude", "all", "only", "av"):
        amode = "exclude"
    enforce_web_space_access(amode)
    return get_cached_json_response(
        f"mp-subs:{amode}", lambda: _list_mp_subscriptions_uncached(amode))


def _list_mp_subscriptions_uncached(amode: str):
    """MP 订阅中心同步状态与订阅列表（只读），附追看状态，严格遵循常规/午夜/AV 三空间硬隔离。"""
    data = dict(get_mp_subscriptions() or {})
    if amode == "av":
        # AV 独立域永久隔离 MoviePilot 常规/午夜影视订阅（未来单独联动 AVDB）
        data["items"] = []
        data["counts"] = {"total": 0, "today": 0, "missing": 0, "movie": 0, "tv": 0, "paused": 0, "ended": 0}
        data["note"] = "AV 独立域不混入 MoviePilot 常规影视订阅（后续将独立联动 AVDB 订阅源）"
        return data
    try:
        _alive, by_id, _dead = get_alive_works_snapshot()
        with Session() as s:
            infos = compute_watch_queue(s, adult_mode="all")
        filtered_items = []
        for row in data.get("items") or []:
            wid_obj = None
            try:
                wid_obj = uuid.UUID(row.get("work_id") or "")
            except Exception:
                wid_obj = None
            w_obj = by_id.get(wid_obj) if wid_obj else None
            # v2.5.9：来源标记优先于大类（常规标记的午夜大类作品只进常规/全库）
            is_mid = (subscription_scope(row, getattr(w_obj, "primary_category", "") or "") == "midnight"
                      or getattr(w_obj, "classification_state", "") == "midnight")
            if amode == "only" and not is_mid:
                continue
            if amode == "exclude" and is_mid:
                continue
            cp = dict(row)
            # v2.5.96 评分全局统一：订阅墙/MP 列表补个人评分与已看（前端左上绿勾+右上评分列）
            cp["personal_rating"] = getattr(w_obj, "personal_rating", None)
            cp["is_played"] = bool(getattr(w_obj, "is_played", False))
            info = infos.get(wid_obj) if wid_obj else None
            cp["is_finished"] = bool((info or {}).get("is_finished"))
            if info:
                cp["watch_bucket"] = info["bucket"]
                cp["watch_group"] = info["group"]
                cp["watch_label"] = info["watch_label"]
                cp["watch"] = info
            filtered_items.append(cp)
        data["items"] = filtered_items
    except Exception:
        pass
    return data


class WatchQueueActionReq(BaseModel):
    action: str


@router.get("/watch-queue", dependencies=[Depends(require_api_auth)])
def get_watch_queue(
    bucket: str = Query(default="queued"),
    q: str = Query(default=""),
    media_type: str = Query(default=""),
    source: str = Query(default=""),
    adult_mode: str = Query(default="exclude"),
    include_items: bool = Query(default=False),
):
    """待观看/观看中队列（派生判定，分组返回，支持常规/全库/午夜三态）。bucket=queued|watching。"""
    if bucket not in ("queued", "watching"):
        raise HTTPException(status_code=400, detail="bucket must be queued|watching")
    amode = (adult_mode or "exclude").strip().lower()
    enforce_web_space_access(amode)
    _alive, by_id, _dead = get_alive_works_snapshot()
    _wq_av_meta: Dict[uuid.UUID, Any] = {}
    with Session() as s:
        infos = compute_watch_queue(s, adult_mode=amode)
        if amode == "av" and infos:
            from ...models.schema import AvWorkMeta as _AvM_wq
            for _am in s.scalars(select(_AvM_wq).where(_AvM_wq.work_id.in_(list(infos.keys())))).all():
                _wq_av_meta[_am.work_id] = _am
    counts = queue_counts(infos)
    ids = bucket_ids(infos, bucket)
    items = []
    ql = q.strip().lower()
    for wid in ids:
        w = by_id.get(wid)
        if not w:
            continue
        info = infos[wid]
        if media_type in ("movie", "tv") and w.media_type != media_type:
            continue
        if source and source not in info["sources"]:
            continue
        if ql and ql not in (w.canonical_title or "").lower():
            continue
        meta = w.meta_json if isinstance(w.meta_json, dict) else {}
        _wq_pp_ok, _wq_pp_cnt, _wq_pp_srcs = work_provider_playable_info(w)
        _am = _wq_av_meta.get(w.work_id)
        _av_payload = (
            {
                "canonical_code": _am.canonical_code or "",
                "identity_track": _am.identity_track or "strict_code",
                "primary_av_category": display_av_category(_am.primary_av_category or "日本有码"),
                "version_categories": [display_av_category(c) for c in (_am.version_categories or [])],
                "av_tags": list(_am.av_tags or []),
                "has_zh_sub": bool(_am.has_zh_sub),
                "is_playable": bool(_am.is_playable),
                "actresses": list(_am.actresses or []),
                "studio": _am.studio or "",
                "release_date": _am.release_date or "",
            }
            if _am is not None
            else None
        )
        items.append({
            "work_id": str(w.work_id), "emby_id": w.work_id.hex,
            "media_type": w.media_type, "title": w.canonical_title,
            "overview": (w.overview or "")[:140],
            "year": w.year, "rating": w.rating,
            "category": (display_av_category(_am.primary_av_category) if _am is not None else w.primary_category),
            "av_meta": _av_payload,
            "asset_status": w.asset_status, "in_library": w.asset_status == "owned",
            "provider_playable": _wq_pp_ok, "provider_line_count": _wq_pp_cnt, "provider_sources": _wq_pp_srcs,
            "best_quality": w.best_quality,
            "season_count": w.season_count, "episode_count": w.episode_count,
            "tmdb_id": w.tmdb_id, "is_favorite": w.is_favorite, "favorite_intent": favorite_intent_of(w), "is_played": w.is_played, "is_finished": False,
            "personal_rating": w.personal_rating, "rewatch_worthy": bool(w.rewatch_worthy),
            "rewatch_count": int(w.rewatch_count or 0),
            "release_date": str(meta.get("premiere_date") or "")[:10], "genres": list(w.genres or []),
            "poster_url": work_image_url(w, fallback_mode=amode),
            "backdrop_url": work_image_url(w, kind="Backdrop", raw=False, fallback_mode=amode),
            "watch": info,
        })
    items = sort_queue_items(items, bucket)
    group_order = ["ready", "not_in_library", "paused"] if bucket == "queued" else ["new", "continue", "waiting", "stale"]
    groups = []
    for g in group_order:
        gl = [x for x in items if x["watch"]["group"] == g]
        if gl:
            groups.append({"group": g, "label": gl[0]["watch"]["group_label"], "count": len(gl), "items": gl})
    # v2.4.30 去冗余：前端只消费 groups/total/counts，默认不再把同一批
    # 作品在 items 里重复序列化一遍（响应约减半）；旧调用方显式
    # include_items=true 仍可拿到平铺 items。
    out = {"bucket": bucket, "total": len(items), "counts": counts, "groups": groups}
    if include_items:
        out["items"] = items
    return out


@router.post("/works/{work_id}/watch-queue", dependencies=[Depends(require_api_auth)])
def post_watch_queue_action(work_id: str, body: WatchQueueActionReq):
    """人工加入/移出/搁置/恢复。移出永久抑制自动加回，不删作品不取消订阅。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        try:
            info = apply_watch_queue_action(s, w, (body.action or "").strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        s.commit()
        _wq_ok = refresh_watch_queue_entry(s, wid)
    invalidate_light_caches(wid, {}, watch_queue=not _wq_ok)
    return {"ok": True, "work_id": work_id, "action": body.action, "watch": info}


@router.post("/mp-subscriptions/sync", dependencies=[Depends(require_admin)])
def trigger_mp_sync():
    """管理台手动立即同步 MP 订阅。"""
    return sync_mp_subscriptions(trigger="manual")


@router.post("/mp-subscriptions/webhook", dependencies=[Depends(require_admin)])
def mp_event_webhook(body: Dict[str, Any] = None):
    """事件触发及时同步：MpTtdLink 监听 MP 订阅/整理事件后调用，后台合并执行。"""
    event = str((body or {}).get("event") or "unknown")
    return {**start_async_mp_sync(trigger="event"), "event": event}


def _emby_webhook_secret() -> str:
    try:
        return config.EMBY_WEBHOOK_SECRET_FILE.read_text().strip()
    except Exception:
        return ""


@router.post("/emby-webhook")
async def emby_event_webhook(request: Request):
    """Emby Webhooks 插件事件接收（library.new/deleted，v2.4.55）。

    鉴权：URL ?token= 与密钥文件常量时间比对；无密钥文件则拒绝（防裸奔）。
    防抖合并后只增量 upsert 事件条目，24h 全量兜底。
    """
    import hmac as _hmac
    secret = _emby_webhook_secret()
    given = str(request.query_params.get("token") or request.headers.get("x-vl-webhook-token") or "")
    if not secret or not _hmac.compare_digest(given, secret):
        raise HTTPException(status_code=401, detail="invalid webhook token")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    event = str(body.get("Event") or body.get("event") or "")
    if event not in ("library.new", "library.deleted"):
        return {"ok": True, "ignored": event or "unknown"}
    item = body.get("Item") if isinstance(body.get("Item"), dict) else {}
    item_id = str(item.get("Id") or body.get("ItemId") or "")
    if not item_id:
        return {"ok": True, "ignored": "no item id", "event": event}
    # v2.4.56 事件通知开关（看板统计卡「同步与请求设置」）：关时只确认接收不触发增量，
    # 基本盘全量同步周期兜底照常。
    if not sync_policy_enabled("event_notify_enabled"):
        return {"ok": True, "ignored": "event notify disabled", "event": event}
    return {**schedule_emby_webhook_sync([item_id], event), "event": event}


@router.get("/emby-webhook/status", dependencies=[Depends(require_admin)])
def emby_webhook_status_route():
    return {"ok": True, "secret_configured": bool(_emby_webhook_secret()),
            "sync_interval_hours": config.SYNC_INTERVAL_HOURS, **emby_webhook_status()}


@router.post("/sources/emby", dependencies=[Depends(require_admin)])
def add_emby_source(body: EmbySourceCreateReq):
    """新增外部 Emby 源：「纯供源池（0污染）」或「全量归档」；收藏/历史由每服同步开关单向拉入（v2.5.37 删仅拉收藏角色，旧 mode 兼容映射供源池）。"""
    name = body.name.strip()
    base_url = body.base_url.strip().rstrip("/")
    username = body.username.strip()
    if not name or not base_url or not username:
        raise HTTPException(status_code=400, detail="请填写名称、服务器地址和用户名")
    try:
        tok, uid, sname = EmbyConnector.authenticate_by_name(base_url, username, body.password)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"连接或登录外部 Emby 失败：{exc}")

    from ...domain.types import SourceRole, SyncDomain
    from ...infra.av_store import swap_av_base_source
    from ...services.provider_credentials import encrypt_access_token, encrypt_password

    mode = (body.mode or "provider_only").strip().lower()
    raw_role = str(body.role or "").strip().lower()
    raw_dom = str(body.default_sync_domain or "").strip().lower()
    eff_domain = SyncDomain.AV.value if raw_dom == "av" else SyncDomain.FILM.value

    if raw_role == SourceRole.OWNED_MEDIA.value or mode == "full":
        kind = "emby"
        eff_role = SourceRole.OWNED_MEDIA.value
        scan_en = True
        prov_en = True if body.provider_enabled is None else bool(body.provider_enabled)
    elif mode in ("favorites_only", "favorites_and_provider"):
        kind = "emby_provider"
        eff_role = SourceRole.PROVIDER_STREAM.value
        scan_en = False
        prov_en = (mode == "favorites_and_provider") if body.provider_enabled is None else bool(body.provider_enabled)
    else:
        kind = "emby_provider"
        eff_role = SourceRole.PROVIDER_STREAM.value
        scan_en = False
        prov_en = True if body.provider_enabled is None else bool(body.provider_enabled)

    with Session() as s:
        if s.scalar(select(Source).where(Source.name == name)):
            raise HTTPException(status_code=400, detail=f"来源名称「{name}」已存在")
        existing_provs = list_provider_sources(s)
        next_prio = (max((int(p["provider_priority"]) for p in existing_provs), default=10) // 10 + 1) * 10
        src = Source(
            kind=kind,
            role=eff_role,
            default_sync_domain=eff_domain,
            name=name,
            base_url=base_url,
            secret_ref="db:user_token",
            enabled=True,
            scan_enabled=scan_en,
            playback_enabled=bool(prov_en),
            is_default_base=False,
            config_json={
                # access_token 与密码统一 Fernet 加密存库（密钥与密文分离，读取兼容旧明文）
                "access_token_enc": encrypt_access_token(tok),
                # v2.4.54 密码加密存储（密钥与密文分离），401 自动重登用；明文不回显
                "password_enc": encrypt_password(body.password),
                "user_id": uid,
                "username": username,
                "remote_server_name": sname,
                "provider_enabled": prov_en,
                "provider_priority": next_prio,
                "lines": normalize_source_lines(
                    {"lines": [{"url": base_url, "enabled": True, "note": "主线路"}]
                     + [x.model_dump() for x in (body.lines or [])]},
                    base_url,
                ),
            },
            health_status="ok",
        )
        s.add(src)
        s.flush()
        swap_info = None
        if eff_role == SourceRole.OWNED_MEDIA.value and body.set_as_default_base:
            if eff_domain == SyncDomain.AV.value:
                swap_info = swap_av_base_source(s, new_source_id=src.source_id)
            else:
                for other in s.scalars(
                    select(Source).where(
                        Source.default_sync_domain == SyncDomain.FILM.value,
                        Source.role == SourceRole.OWNED_MEDIA.value,
                        Source.is_default_base.is_(True),
                    )
                ).all():
                    if other.source_id != src.source_id:
                        other.is_default_base = False
                src.is_default_base = True
        s.commit()
        sid = str(src.source_id)
    clear_resolve_cache()
    invalidate_response_keys("dashboard:")
    # 纯供源池接入不拉取任何影片；基本盘可通过「同步」按钮或定时周期全量扫描入账
    return {
        "ok": True,
        "source_id": sid,
        "name": name,
        "kind": kind,
        "role": eff_role,
        "default_sync_domain": eff_domain,
        "is_default_base": bool(body.set_as_default_base and eff_role == SourceRole.OWNED_MEDIA.value),
        "swap_info": swap_info,
        "provider_enabled": prov_en,
        "sync": None,
    }


@router.post("/sources/{source_id}/sync", dependencies=[Depends(require_admin)])
def sync_single_source(source_id: str):
    try:
        sid = uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad source_id")
    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            raise HTTPException(status_code=404, detail="source not found")
        kind, sname = src.kind, src.name
        sync_on = progress_sync_enabled(src)
    if kind in ("emby_provider", "emby_favorites"):
        # v2.5.37 旧「同步」按钮改走新同步：收藏/历史单向进 VL、进度双向；
        # 开关没开不擅自拉取，提示先开开关。已有轮次在跑则排队补跑。
        if not sync_on:
            return {"ok": True, "started": False, "queued": False,
                    "message": f"「{sname}」同步开关未开启，请先打开最右侧同步开关"}
        from ...services.progress_sync import trigger_progress_sync_async
        state = trigger_progress_sync_async(trigger="manual-source",
                                            only_source_id=str(sid))
        return {"ok": True, "started": state == "started",
                "queued": state == "queued",
                "message": "已启动同步" if state == "started" else "同步正在运行，已排队补跑"}
    return start_async_sync(source_name=sname, source_id=source_id, kind=kind)


@router.get("/sources/progress-sync/status", dependencies=[Depends(require_admin)])
def progress_sync_status_route():
    """外部 Emby 页同步进度轮询（v2.5.49）：真实阶段步数/百分比，
    无真实进度 percent=None，前端显转圈+已用时不假报。"""
    from ...services.progress_sync import progress_sync_status
    return progress_sync_status()


@router.post("/sources/progress-sync/run", dependencies=[Depends(require_admin)])
def run_progress_sync_now():
    """标题栏「立即同步」（v2.5.36 哥哥定）：对全部开同步开关的服立即跑一轮
    ——收藏/历史单向进 VL 不推出、播放进度双向分发。后台运行不阻塞页面；
    已有轮次在跑时排队补跑不丢弃（v2.5.37）。"""
    from ...services.progress_sync import (
        enabled_progress_sources, progress_sync_running,
        trigger_progress_sync_async)
    with Session() as s:
        names = [display_source_name(r) for r in sorted(
            enabled_progress_sources(s), key=provider_sort_key)]
    if not names:
        return {"ok": True, "started": False, "running": False,
                "enabled_sources": [], "message": "没有开启同步的服务器"}
    state = trigger_progress_sync_async(trigger="manual")
    return {"ok": True, "started": state == "started",
            "queued": state == "queued",
            "running": True,
            "enabled_sources": names,
            "message": "已启动立即同步" if state == "started" else "同步正在运行，已排队补跑"}


@router.post("/sources/{source_id}/progress-sync/run", dependencies=[Depends(require_admin)])
def run_single_source_progress_sync(source_id: str):
    """V3.5.58 单服独立进度同步（C27）：支持基本盘与供源池、常规/午夜/AV，
    且不受播片线路停用影响（C10）；已有轮次在跑自动排队补跑不丢弃。"""
    try:
        sid = uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad source_id")
    from ...services.progress_sync import EMBY_KINDS, trigger_progress_sync_async

    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            raise HTTPException(status_code=404, detail="source not found")
        if src.kind not in EMBY_KINDS:
            raise HTTPException(status_code=400, detail="仅 Emby 媒体源支持进度同步")
        sname = display_source_name(src)
        sync_on = progress_sync_enabled(src)
    if not sync_on:
        return {
            "ok": True,
            "started": False,
            "queued": False,
            "running": False,
            "source_id": str(sid),
            "source_name": sname,
            "message": f"「{sname}」进度同步开关未开启，请先点击「进度:关」开启",
        }
    state = trigger_progress_sync_async(trigger="manual-source", only_source_id=str(sid))
    return {
        "ok": True,
        "started": state == "started",
        "queued": state == "queued",
        "running": True,
        "source_id": str(sid),
        "source_name": sname,
        "message": f"已启动「{sname}」单独进度同步" if state == "started" else f"同步正在运行，「{sname}」已加入排队补跑",
    }


@router.post("/sources/{source_id}/progress-sync", dependencies=[Depends(require_admin)])
def toggle_source_progress_sync(source_id: str, body: ProviderToggleReq):
    """每服同步开关（v2.5.31，v2.5.34 改定）：收藏/历史全部单向进 VL 不推出，进度双向，
    收藏/历史各服独立不聚合。开启后立即后台对账一次。"""
    try:
        sid = uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad source_id")
    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            raise HTTPException(status_code=404, detail="source not found")
        if src.kind not in ("emby", "emby_favorites", "emby_provider"):
            raise HTTPException(status_code=400, detail="只有 Emby 服务器可开关进度同步")
        # v2.5.35 原子 jsonb_set 只改 progress_sync 一键，防整表 config_json
        # 并发回写（token/测速/同步线程）把开关覆盖丢失；提交后新会话回读校验。
        if s.bind is not None and s.bind.dialect.name == "postgresql":
            s.execute(text(
                "UPDATE sources SET config_json = jsonb_set("
                "COALESCE(config_json, '{}'::jsonb), '{progress_sync}', "
                "to_jsonb(CAST(:v AS boolean)), true) WHERE source_id = :sid"),
                {"v": bool(body.enabled), "sid": str(sid)})
        else:
            s.expire(src)
            cfg = dict(src.config_json or {})
            cfg["progress_sync"] = bool(body.enabled)
            src.config_json = cfg
        s.commit()
        name = display_source_name(src)
    invalidate_response_keys("dashboard:")
    with Session() as s:
        chk = s.get(Source, sid)
        saved = progress_sync_enabled(chk) if chk else None
        if saved is not bool(body.enabled):
            raise HTTPException(status_code=500, detail="同步开关保存后回读不一致，请重试")
    invalidate_history_cache()  # 开/关同步后历史来源显示立即刷新（v2.5.43）
    sync_state = None
    if body.enabled:
        # v2.5.64：走统一触发拿 started/queued，前端区分同步中/排队中
        from ...services.progress_sync import trigger_progress_sync_async
        sync_state = trigger_progress_sync_async(trigger="enable",
                                                 only_source_id=str(sid))
    return {"ok": True, "name": name, "progress_sync": bool(body.enabled),
            "sync_state": sync_state}


@router.get("/base-sources", dependencies=[Depends(require_admin)])
def get_base_sources():
    """基本盘构成总览：初始源 + 基本盘源叠加（v2.3.106）。
    v2.5.81 走读缓存（原每次全算 0.6-1.4s，设置页首开慢）；写操作已全量失效。"""
    def _load():
        with Session() as s, disable_base_filter():
            return _base_sources_overview(s)
    return get_cached_json_response("base-sources", _load)


@router.post("/base-sources/initial/visibility", dependencies=[Depends(require_admin)])
def set_initial_source_visibility(body: BaseSourceVisibleReq):
    """初始源显示/隐藏开关：隐藏后只属初始源的作品全站消失（含播放），可逆。"""
    try:
        with Session() as s, disable_base_filter():
            result = _set_initial_visible(s, body.visible)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    invalidate_all_read_caches()
    return result


@router.delete("/base-sources/initial", dependencies=[Depends(require_admin)])
def delete_initial_source():
    """删除初始源（前端二次确认）：留墓碑，只属它且无个人数据软删除，有个人数据保留隐藏。"""
    try:
        with Session() as s, disable_base_filter():
            result = _delete_initial_source(s)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    invalidate_all_read_caches()
    return result


@router.post("/base-sources/base", dependencies=[Depends(require_admin)])
def select_base_source(body: BaseSourceSelectReq):
    """设置基本盘源：Trakt Collection 或一台已设置 Emby 服（先登记成员再切换）。"""
    try:
        with Session() as s, disable_base_filter():
            result = _set_base_source(s, body.kind, body.ref_source_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    invalidate_all_read_caches()
    return result


@router.post("/base-sources/base/sync", dependencies=[Depends(require_admin)])
def sync_base_source():
    """立即同步基本盘源成员：Emby 按资源线路刷新，Trakt 先全量同步再刷 Collection 成员。"""
    from ...services.trakt_sync import sync_trakt_account

    with Session() as s, disable_base_filter():
        current = _base_sources_overview(s)
    kind = (current.get("base") or {}).get("kind")
    trakt_result = None
    emby_result = None
    if kind == "trakt_collection":
        trakt_result = sync_trakt_account()
    elif kind == "emby":
        # 立即同步 = 真跑 Emby 全量同步（此前只刷成员，首次未同步恒 0 部）；
        # 同步前先探测真实服名并登记，名称自动变、连不上把原因带回前端。
        from ...core import config as _cfg
        from ...services.base_sources import probe_emby_status, register_configured_emby_base

        server_name, probe_error = probe_emby_status(_cfg.EMBY_NEW_HOST, _cfg.EMBY_NEW_APIKEY)
        if server_name:
            with Session() as s, disable_base_filter():
                register_configured_emby_base(s, server_name=server_name, force=True)
                s.commit()
        if probe_error:
            emby_result = {"started": False, "running": False, "error": probe_error}
        else:
            emby_result = start_async_sync(source_name=_cfg.SOURCE_NAME, kind="emby")
    with Session() as s, disable_base_filter():
        result = _base_sources_overview(s, force_refresh=True)
    invalidate_all_read_caches()
    if trakt_result is not None:
        result["trakt_sync"] = trakt_result
    if emby_result is not None:
        result["emby_sync"] = emby_result
    return result


@router.get("/providers/stats", dependencies=[Depends(require_admin)])
def get_providers_stats(hours: int = Query(default=24, ge=1, le=720), fresh: int = Query(default=0)):
    """供源 Emby 请求统计看板（v2.4.53）：每源请求/成功/401/错误率/峰值时段/趋势/熔断/告警。

    每日监控读 alerts：critical=token 失效已熔断，warning=24h 401 多或错误率过高。
    """
    from ...services.provider_stats import provider_stats_overview_cached

    return provider_stats_overview_cached(hours=hours, fresh=bool(fresh))


@router.post("/providers/{source_id}/circuit/reset", dependencies=[Depends(require_admin)])
def reset_provider_circuit(source_id: str):
    """手动重置供源熔断（换好 token 后立即恢复探测，不等退避到期）。"""
    from ...services.provider_stats import provider_stats_overview, reset_circuit
    from ...services.stream_resolver import clear_provider_cooldown

    if not reset_circuit(source_id):
        raise HTTPException(status_code=404, detail="source not found")
    clear_provider_cooldown(source_id)
    clear_resolve_cache()
    return {"ok": True, "stats": provider_stats_overview(hours=24)}  # reset 已失效缓存


@router.post("/providers/{source_id}/relogin", dependencies=[Depends(require_admin)])
def relogin_provider(source_id: str, body: ProviderReloginReq):
    """重新登录换 token（v2.4.54）：输密码登录成功才覆盖 token 并加密存密码，
    保留线路/优先级/角色，成功自动重置熔断并测速验证；失败不覆盖旧 token。"""
    from ...services.provider_credentials import ReloginError, relogin_source

    try:
        res = relogin_source(source_id, body.password, username=body.username.strip() or None)
    except ReloginError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    test = test_provider_connectivity(source_id)
    with Session() as s:
        providers = list_provider_sources(s)
    return {"ok": True, "name": res.get("name"), "password_saved": True,
            "test": test, "providers": providers}


@router.post("/providers/{source_id}/password/clear", dependencies=[Depends(require_admin)])
def clear_provider_password(source_id: str):
    """清除已存密码（v2.4.54）：清后 401 不再自动重登，走熔断告警。"""
    from ...services.provider_credentials import clear_saved_password

    if not clear_saved_password(source_id):
        raise HTTPException(status_code=404, detail="source not found")
    with Session() as s:
        providers = list_provider_sources(s)
    return {"ok": True, "providers": providers}


@router.get("/providers", dependencies=[Depends(require_admin)])
def get_providers_overview():
    """获取多 Emby 供源池列表（按线路优先级排序）与全局策略配置。"""
    with Session() as s:
        return {
            "settings": get_provider_settings(s),
            "providers": list_provider_sources(s),
        }


@router.post("/providers/settings", dependencies=[Depends(require_admin)])
def update_providers_settings(body: ProviderSettingsReq):
    with Session() as s:
        cfg = save_provider_settings(
            s,
            {k: v for k, v in body.model_dump().items() if v is not None},
        )
    clear_resolve_cache()
    return {"ok": True, "settings": cfg}


@router.post("/providers/reorder", dependencies=[Depends(require_admin)])
def reorder_providers(body: ProviderReorderReq):
    """按服务器顺序保存线路优先级（从 10, 20, 30... 依次递增）。"""
    with Session() as s:
        for idx, raw_id in enumerate(body.order, start=1):
            try:
                sid = uuid.UUID(str(raw_id).strip())
            except ValueError:
                continue
            src = s.get(Source, sid)
            if not src:
                continue
            s.expire(src)  # SYNC-13 回写前重读，防覆盖新 token
            cfg = dict(src.config_json or {})
            cfg["provider_priority"] = idx * 10
            src.config_json = cfg
        s.commit()
        res = list_provider_sources(s)
    clear_resolve_cache()
    return {"ok": True, "providers": res}


@router.post("/providers/{source_id}/toggle", dependencies=[Depends(require_admin)])
def toggle_provider_enabled(source_id: str, body: ProviderToggleReq):
    """独立开关某个 Emby 服务器是否加入播放线路供源池（不影响其收藏采集设置）。"""
    try:
        sid = uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad source_id")
    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            raise HTTPException(status_code=404, detail="source not found")
        s.expire(src)  # SYNC-13 回写前重读，防覆盖新 token
        cfg = dict(src.config_json or {})
        cfg["provider_enabled"] = bool(body.enabled)
        src.config_json = cfg
        s.commit()
        res = list_provider_sources(s)
    clear_resolve_cache()
    return {"ok": True, "providers": res}


@router.post("/providers/{source_id}/test", dependencies=[Depends(require_admin)])
def test_provider_connectivity(source_id: str):
    """单服测速：逐条启用线路探测，每线延迟/异常写回 lines 供展开区显示。"""
    from ...services.stream_resolver import clear_provider_cooldown, test_all_providers_latency
    try:
        sid = uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad source_id")
    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            raise HTTPException(status_code=404, detail="source not found")
        clear_provider_cooldown(str(sid))
        r = test_all_providers_latency(s, only_source_id=str(sid))
        prov = (r.get("providers") or [{}])
        me = next((x for x in prov if x.get("source_id")==str(sid)), {})
        lines = me.get("lines") or []
        ok_lines = [x for x in lines if x.get("test_status")=="ok"]
        best = min([x["latency_ms"] for x in ok_lines if x.get("latency_ms") is not None], default=None)
        return {"ok": bool(ok_lines), "latency_ms": best,
                "error": "" if ok_lines else (src.last_error or "全部启用线路不可达"),
                "lines": lines}


@router.post("/providers/{source_id}/public-url", dependencies=[Depends(require_admin)])
def update_provider_public_url(source_id: str, body: ProviderPublicUrlReq):
    """设置供源服的客户端可达直链地址（例如将 host.docker.internal 映射为局域网/Tailscale IP 供 Vidora 302 跳转）。"""
    try:
        sid = uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad source_id")
    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            raise HTTPException(status_code=404, detail="source not found")
        s.expire(src)  # SYNC-13 回写前重读，防覆盖新 token
        cfg = dict(src.config_json or {})
        cfg["public_url"] = body.public_url.strip().rstrip("/")
        src.config_json = cfg
        s.commit()
        res = list_provider_sources(s)
    clear_resolve_cache()
    return {"ok": True, "providers": res}



@router.post("/providers/{source_id}/display-name", dependencies=[Depends(require_admin)])
@router.post("/sources/{source_id}/display-name", dependencies=[Depends(require_admin)])
def update_provider_display_name(source_id: str, body: ProviderDisplayNameReq):
    """自定义这台 Emby 服的名称（v2.4.39 线路名、v2.4.40 服名统一）：
    存 config_json['display_name']，Web 外部 Emby 列表/基本盘卡/供源池与
    Vidora/SenPlayer/Infuse 的 MediaSource 服名同步显示；留空恢复默认
    （真实服名/源名）。不改源名本身，同步与凭据不受影响。"""
    try:
        sid = uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad source_id")
    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            raise HTTPException(status_code=404, detail="source not found")
        s.expire(src)  # SYNC-13 回写前重读，防覆盖新 token
        cfg = dict(src.config_json or {})
        name = str(body.display_name or "").strip()[:80]
        if name:
            cfg["display_name"] = name
        else:
            cfg.pop("display_name", None)
        src.config_json = cfg
        s.commit()
        res = list_provider_sources(s)
        shown = display_source_name(src)
    clear_resolve_cache()
    return {"ok": True, "name": shown, "providers": res}


@router.post("/providers/{source_id}/lines", dependencies=[Depends(require_admin)])
def update_provider_lines(source_id: str, body: ProviderLinesReq):
    """保存某台服的全部线路（可多条、逐条启用/禁用、自定义线路名同步播放器）。
    不改表结构，存 config_json。"""
    try:
        sid = uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad source_id")
    lines = normalize_source_lines({"lines": [x.model_dump() for x in (body.lines or [])]})
    if not lines:
        raise HTTPException(status_code=400, detail="至少保留一条线路（可禁用）")
    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            raise HTTPException(status_code=404, detail="source not found")
        s.expire(src)  # SYNC-13 回写前重读，防覆盖新 token
        cfg = dict(src.config_json or {})
        # 保存不丢最近实际路径/测速结果（v2.4.69）：前端未带回时按 URL 合并旧值
        _old_by_url = {ln["url"]: ln for ln in normalize_source_lines(cfg, src.base_url or "")}
        for ln in lines:
            old = _old_by_url.get(ln["url"]) or {}
            for k in ("route_used", "latency_ms", "test_status", "test_error"):
                if not ln.get(k) and old.get(k):
                    ln[k] = old[k]
        cfg["lines"] = lines
        enabled = [x["url"] for x in lines if x["enabled"]]
        cfg["backup_endpoints"] = enabled[1:]
        if enabled:
            src.base_url = enabled[0]
        src.config_json = cfg
        s.commit()
        res = list_provider_sources(s)
    clear_resolve_cache()
    return {"ok": True, "providers": res}

@router.post("/providers/probe-missing", dependencies=[Depends(require_admin)])
def run_probe_missing_works(limit: int = Query(default=120, ge=1, le=300), force: bool = Query(default=False)):
    """批量探测非主库自有或已标缺源作品在全服供源池中的可用性，无资源自动标橙点。"""
    with Session() as s:
        return probe_missing_works_batch(s, limit=limit, force=force)


@router.post("/providers/test-all", dependencies=[Depends(require_admin)])
def run_test_all_providers():
    """全服一键并发测速（探测全部供源服的所有启用 lines 延迟并回写）。"""
    with Session() as s:
        return test_all_providers_latency(s)


@router.post("/providers/{source_id}/lines/promote-fastest", dependencies=[Depends(require_admin)])
def promote_fastest_provider_line(source_id: str):
    """单服多线路一键择优：将测速延迟最低的启用节点置顶为主线路。"""
    try:
        sid = uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad source_id")
    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            raise HTTPException(status_code=404, detail="source not found")
        s.expire(src)  # SYNC-13 回写前重读，防覆盖新 token
        cfg = dict(src.config_json or {})
        lines = normalize_source_lines(cfg, src.base_url or "")
        enabled = [x for x in lines if x.get("enabled") and x.get("latency_ms") is not None]
        if not enabled:
            raise HTTPException(status_code=400, detail="请先执行一次全服测速获取节点延迟")
        fastest = min(enabled, key=lambda x: int(x["latency_ms"]))
        new_lines = [fastest] + [x for x in lines if x["id"] != fastest["id"]]
        cfg["lines"] = new_lines
        cfg["backup_endpoints"] = [x["url"] for x in new_lines if x["enabled"]][1:]
        src.base_url = fastest["url"]
        src.config_json = cfg
        s.commit()
        res = list_provider_sources(s)
    clear_resolve_cache()
    return {"ok": True, "fastest": fastest, "providers": res}


@router.post("/providers/{source_id}/scope", dependencies=[Depends(require_admin)])
def update_provider_scope(source_id: str, body: ProviderScopeReq):
    """设置供源服适用大类范围（默认 ['all']，可手动勾选电影/剧集/动漫/综艺纪录/午夜剧场）。"""
    try:
        sid = uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad source_id")
    norm = normalize_category_scope(body.scope)
    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            raise HTTPException(status_code=404, detail="source not found")
        s.expire(src)  # SYNC-13 回写前重读，防覆盖新 token
        cfg = dict(src.config_json or {})
        cfg["category_scope"] = norm
        src.config_json = cfg
        s.commit()
        res = list_provider_sources(s)
    clear_resolve_cache()
    return {"ok": True, "scope": norm, "providers": res}


@router.post("/providers/watch-probe", dependencies=[Depends(require_admin)])
def run_watch_probe_now(max_items: int = Query(default=80, ge=1, le=300), force: bool = Query(default=False)):
    """立即执行一次定向「活跃盯源」轻巡检（待观看 / 观看中 / 订阅未入库 / 缺源橙点 / 勾选片单）。"""
    with Session() as s:
        return run_targeted_watch_probe(s, max_items=max_items, force=force)


def _is_unmatched_work(work: Work) -> bool:
    """待匹配口径（老板 2026-12-15 修订）：无 TMDB 且无 IMDb 才待匹配，有 IMDb 算已匹配。"""
    return not str(getattr(work, "tmdb_id", "") or "").strip() and not str(getattr(work, "imdb_id", "") or "").strip()


def _missing_issue_types(work: Work, missing_ids, stale_ids) -> List[str]:
    out = []
    if work.work_id in missing_ids:
        out.append("missing")
    if _is_unmatched_work(work):
        out.append("unmatched")
    if work.work_id in stale_ids:
        out.append("stale")
    return out


@router.get("/missing-center", dependencies=[Depends(require_admin)])
def get_missing_center(adult_mode: str = Query(default="exclude")):
    """缺源中心统一入口：全服缺源 + 无 TMDB/IMDb 待匹配 + 主服疑似断源，分类筛选，支持三态。"""
    amode = (adult_mode or "exclude").strip().lower()
    return get_cached_json_response(f"missing-center:{amode}", lambda: _missing_center_uncached(amode))


def _missing_center_uncached(amode: str):
    alive_all, _by_id, _dead = get_alive_works_snapshot()
    works = _filter_works_adult_mode(alive_all, amode)
    mode_wids = {w.work_id for w in works}
    missing_works = [w for w in works if is_work_missing_source(w)]
    # AV 独立域绝不依赖 TMDB/IMDb，严禁将 AV 作品归为「无 TMDB 待匹配」
    unmatched_works = [] if amode == "av" else [w for w in works if _is_unmatched_work(w)]
    with Session() as s:
        ps = get_provider_settings(s)
        stale_wids = set(
            s.scalars(
                select(ResourceVersion.work_id).where(
                    ResourceVersion.availability.in_(("suspected_missing", "long_missing")),
                    ResourceVersion.work_id.is_not(None),
                )
            ).all()
        ) & mode_wids
        stale_works = [w for w in works if w.work_id in stale_wids]
        sub_wids = set(
            s.scalars(
                select(SubscriptionIntent.work_id).where(
                    SubscriptionIntent.status != "ended",
                    SubscriptionIntent.work_id.is_not(None),
                )
            ).all()
        )
        all_target_ids = list({w.work_id for w in missing_works} | {w.work_id for w in unmatched_works} | {w.work_id for w in stale_works})
        col_map: Dict[uuid.UUID, List[str]] = {}
        if all_target_ids:
            crows = s.execute(
                select(CollectionItem.work_id, Collection.name)
                .join(Collection, Collection.collection_id == CollectionItem.collection_id)
                .where(CollectionItem.work_id.in_(all_target_ids))
            ).all()
            for wid, cname in crows:
                col_map.setdefault(wid, []).append(cname)
        resource_map: Dict[uuid.UUID, Dict[str, Any]] = {}
        if all_target_ids:
            rrows = s.execute(
                select(ResourceVersion.work_id, ResourceVersion.availability, ResourceVersion.file_name)
                .where(ResourceVersion.work_id.in_(all_target_ids))
            ).all()
            for wid, availability, file_name in rrows:
                st = resource_map.setdefault(wid, {"current": 0, "total": 0, "files": []})
                st["total"] += 1
                if availability == "current":
                    st["current"] += 1
                # v3.5.7：文件名可能是 URL 编码存量（%E5%B8%88…），显示前解码
                _fn = urllib.parse.unquote(str(file_name)) if file_name else file_name
                if _fn and len(st["files"]) < 3 and _fn not in st["files"]:
                    st["files"].append(_fn)
        missing_ids = {w.work_id for w in missing_works}
        _wq_mc = compute_watch_queue(s, all_target_ids, adult_mode="all") if all_target_ids else {}
        _av_meta_mc: Dict[uuid.UUID, Any] = {}
        if amode == "av" and all_target_ids:
            from ...models.schema import AvWorkMeta
            for _am in s.scalars(select(AvWorkMeta).where(AvWorkMeta.work_id.in_(all_target_ids))).all():
                _av_meta_mc[_am.work_id] = _am
        _mc_pref = {"exclude": "regular", "all": "full", "only": "midnight", "av": "AV"}.get(amode, "regular")

        def _pack(w_list: List[Work]) -> List[Dict[str, Any]]:
            w_list.sort(key=lambda w: (w.rating or 0, w.year or 0), reverse=True)
            out_l = []
            for w in w_list:
                meta = w.meta_json if isinstance(w.meta_json, dict) else {}
                _am = _av_meta_mc.get(w.work_id)
                _issues = [x for x in _missing_issue_types(w, missing_ids, stale_wids) if not (amode == "av" and x == "unmatched")]
                out_l.append({
                    "work_id": str(w.work_id),
                    "emby_id": w.work_id.hex,
                    "title": w.canonical_title,
                    "original_title": w.original_title,
                    "year": w.year,
                    "rating": w.rating,
                    "category": (display_av_category(_am.primary_av_category) if _am else w.primary_category),
                    "top_group": (display_av_category(_am.primary_av_category) if _am else category_top_group(w.primary_category or "", w.media_type)),
                    "media_type": w.media_type,
                    "tmdb_id": "" if amode == "av" else w.tmdb_id,
                    "imdb_id": "" if amode == "av" else w.imdb_id,
                    "canonical_code": (_am.canonical_code if _am else ""),
                    "asset_status": w.asset_status,
                    "in_library": w.asset_status == "owned",
                    "provider_playable": bool(work_provider_playable_info(w)[0]),
                    "provider_line_count": int(work_provider_playable_info(w)[1]),
                    "provider_sources": list(work_provider_playable_info(w)[2]),
                    "source_label": work_source_label(w),
                    "identity_status": w.identity_status,
                    "issue_types": _issues,
                    "local_resource_count": int((resource_map.get(w.work_id) or {}).get("current") or 0),
                    "local_resource_total": int((resource_map.get(w.work_id) or {}).get("total") or 0),
                    "local_playable": bool((resource_map.get(w.work_id) or {}).get("current")),
                    "resource_files": (resource_map.get(w.work_id) or {}).get("files") or [],
                    "checked_at": meta.get("provider_checked_at"),
                    "collections": col_map.get(w.work_id, []),
                    "mp_subscribed": w.work_id in sub_wids,
                    "is_favorite": bool(w.is_favorite), "favorite_intent": favorite_intent_of(w),
                    "is_played": bool(w.is_played),
                    "is_finished": bool((_wq_mc.get(w.work_id) or {}).get("is_finished")),
                    "poster_url": f"/{_mc_pref}/emby/Items/{w.work_id.hex}/Images/Primary?raw=1",
                })
            return out_l

        items = _pack(missing_works)
        unmatched_items = _pack(unmatched_works)
        stale_items = _pack(stale_works)
        provider_playable_works = [
            w for w in works
            if w.asset_status != "owned" and work_provider_playable_info(w)[0]
        ]
        provider_playable_items = _pack(provider_playable_works)
        all_works_map = {w.work_id: w for w in missing_works + unmatched_works + stale_works}
        all_items = _pack(list(all_works_map.values()))
        return {
            "total_count": len(all_items),
            "missing_count": len(items),
            "provider_playable_count": len(provider_playable_items),
            "provider_playable_items": provider_playable_items,
            "unmatched_count": len(unmatched_items),
            "stale_count": len(stale_items),
            "mp_configured": bool(config.MP_BASE_URL and config.MP_API_TOKEN),
            "watch_settings": {
                "watch_enabled": ps.get("watch_enabled", True),
                "watch_interval_hours": ps.get("watch_interval_hours", 24),
                "watch_scopes": ps.get("watch_scopes", []),
                "watch_collection_ids": ps.get("watch_collection_ids", []),
                "auto_mp_subscribe": bool(ps.get("auto_mp_subscribe", False)),
                "auto_mp_subscribe_include_midnight": bool(ps.get("auto_mp_subscribe_include_midnight", False)),
                "auto_mp_subscribe_max_per_run": int(ps.get("auto_mp_subscribe_max_per_run", 3) or 3),
                "last_watch_probe_at": ps.get("last_watch_probe_at"),
                "last_watch_summary": ps.get("last_watch_summary") or {},
            },
            "items": items,
            "all_items": all_items,
            "unmatched_items": unmatched_items,
            "stale_items": stale_items,
        }



class BindTmdbReq(BaseModel):
    tmdb_id: str


def _clean_match_title(title: str) -> str:
    t = str(title or "").strip()
    t = re.sub(r"[（(]\s*(?:19|20)\d{2}\s*[）)]", " ", t)
    t = re.sub(r"[（(][^）)]*(?:更清晰|高清|修复|未删减|完整版)[^）)]*[）)]", " ", t)
    t = re.sub(r"\b(?:19|20)\d{2}\b", " ", t)
    return re.sub(r"\s+", " ", t).strip(" -_·")


@router.get("/works/{work_id}/tmdb-candidates", dependencies=[Depends(require_admin)])
def tmdb_match_candidates(work_id: str, q: str = Query(default=""), year: int = Query(default=0)):
    """待匹配候选推荐：IMDb 精确反查优先 + 片名/年份搜索，只推荐不自动绑定，人工确认。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w or w.merged_into_work_id:
            raise HTTPException(status_code=404, detail="work not found")
        if is_av_visible(w):
            raise HTTPException(status_code=400, detail="AV 独立域作品严禁查询或绑定 TMDB")
        api_key = get_tmdb_api_key(s)
        if not api_key:
            raise HTTPException(status_code=400, detail="尚未配置 TMDB API Key")
        mt = "movie" if w.media_type == "movie" else "tv"
        query = _clean_match_title(q or w.canonical_title)
        title_year = year or w.year or 0
        if not title_year:
            m = re.search(r"(?:19|20)\d{2}", str(w.canonical_title or ""))
            title_year = int(m.group(0)) if m else 0
        import httpx
        found: Dict[str, Dict[str, Any]] = {}
        with httpx.Client(timeout=15.0, headers={"Accept": "application/json"}) as cli:
            if (w.imdb_id or "").strip():
                data = _tmdb_get(cli, f"/find/{w.imdb_id.strip()}", api_key, external_source="imdb_id") or {}
                for bucket in ("movie_results", "tv_results"):
                    for r in data.get(bucket) or []:
                        if r.get("id"):
                            found[str(r["id"])] = {**r, "_match_source": "imdb", "_media_type": "movie" if bucket == "movie_results" else "tv"}
            searches = []
            if query:
                p: Dict[str, Any] = {"query": query}
                if title_year:
                    p["year" if mt == "movie" else "first_air_date_year"] = int(title_year)
                searches.append(p)
                if title_year:
                    searches.append({"query": query})
            orig = _clean_match_title(w.original_title or "")
            if orig and orig != query:
                searches.append({"query": orig})
            for p in searches:
                data = _tmdb_get(cli, f"/search/{mt}", api_key, **p) or {}
                for r in data.get("results") or []:
                    if r.get("id") and str(r["id"]) not in found:
                        found[str(r["id"])] = {**r, "_match_source": "search", "_media_type": mt}
        out = []
        for tid, r in found.items():
            title = str(r.get("title") or r.get("name") or "")
            orig = str(r.get("original_title") or r.get("original_name") or "")
            rel = str(r.get("release_date") or r.get("first_air_date") or "")
            cyear = int(rel[:4]) if len(rel) >= 4 and rel[:4].isdigit() else None
            score = 0
            reasons = []
            if r.get("_match_source") == "imdb":
                score += 100; reasons.append("IMDb 精确")
            if query and title == query:
                score += 40; reasons.append("片名一致")
            if orig and orig == _clean_match_title(w.original_title or ""):
                score += 25; reasons.append("原名一致")
            if title_year and cyear == int(title_year):
                score += 30; reasons.append("年份一致")
            elif title_year and cyear:
                score -= min(30, abs(cyear - int(title_year)) * 3)
            conflict = s.scalar(select(Work).where(
                Work.tmdb_id == tid, Work.media_type == w.media_type,
                Work.merged_into_work_id.is_(None), Work.work_id != w.work_id))
            out.append({
                "tmdb_id": tid, "media_type": r.get("_media_type") or mt,
                "title": title, "original_title": orig, "year": cyear,
                "overview": str(r.get("overview") or "")[:300],
                "poster_path": r.get("poster_path") or "",
                "rating": r.get("vote_average"), "score": score, "reasons": reasons,
                "conflict_title": conflict.canonical_title if conflict else "",
            })
        out.sort(key=lambda x: (-x["score"], -(x["rating"] or 0)))
        # 库内同名/同 IMDb 已绑定作品：多为重复版本，人工确认后合并资源而非重复绑 ID
        local = []
        seen_local = set()
        cand_works = s.scalars(select(Work).where(
            Work.merged_into_work_id.is_(None), Work.work_id != w.work_id,
            Work.media_type == w.media_type)).all()
        for cw in cand_works:
            reasons = []
            if w.imdb_id and cw.imdb_id == w.imdb_id:
                reasons.append("IMDb 一致")
            if query and _clean_match_title(cw.canonical_title) == query:
                reasons.append("库内同名")
            if title_year and cw.year == int(title_year) and reasons:
                reasons.append("年份一致")
            if not reasons or cw.work_id in seen_local:
                continue
            seen_local.add(cw.work_id)
            rcnt = s.scalar(select(func.count(ResourceVersion.resource_id)).where(
                ResourceVersion.work_id == cw.work_id, ResourceVersion.availability == "current")) or 0
            local.append({"work_id": str(cw.work_id), "title": cw.canonical_title, "year": cw.year,
                          "tmdb_id": cw.tmdb_id, "imdb_id": cw.imdb_id, "reasons": reasons,
                          "local_resource_count": int(rcnt),
                          "poster_url": work_image_url(cw)})
        local.sort(key=lambda x: (-len(x["reasons"]), x["title"]))
        return {"ok": True, "query": query, "year": title_year or None,
                "candidates": out[:12], "local_candidates": local[:8]}


@router.post("/works/{work_id}/bind-tmdb", dependencies=[Depends(require_admin)])
def bind_work_tmdb(work_id: str, body: BindTmdbReq):
    """人工确认绑定 TMDB：校验存在与冲突，写 external_ids，保留本地资源与收藏历史。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    tid = str(body.tmdb_id or "").strip()
    if not tid.isdigit():
        raise HTTPException(status_code=400, detail="TMDB ID 必须是数字")
    with Session() as s:
        w = s.get(Work, wid)
        if not w or w.merged_into_work_id:
            raise HTTPException(status_code=404, detail="work not found")
        if is_av_visible(w):
            raise HTTPException(status_code=400, detail="AV 独立域作品严禁绑定 TMDB")
        conflict = s.scalar(select(Work).where(
            Work.tmdb_id == tid, Work.media_type == w.media_type,
            Work.merged_into_work_id.is_(None), Work.work_id != w.work_id))
        if conflict:
            raise HTTPException(status_code=409, detail=f"该 TMDB ID 已绑定《{conflict.canonical_title}》，不能重复绑定")
        api_key = get_tmdb_api_key(s)
        if api_key:
            import httpx
            mt = "movie" if w.media_type == "movie" else "tv"
            with httpx.Client(timeout=15.0, headers={"Accept": "application/json"}) as cli:
                detail = _tmdb_get(cli, f"/{mt}/{tid}", api_key)
            if not detail:
                raise HTTPException(status_code=400, detail="TMDB 查不到该 ID，请核对类型与数字")
        old = w.tmdb_id or ""
        # 改绑时清旧 TMDB 外部 ID 行，防一作多 TMDB 残留
        for _old_ex in s.scalars(select(ExternalId).where(
                ExternalId.work_id == w.work_id, ExternalId.provider == "tmdb",
                ExternalId.external_id != tid)).all():
            s.delete(_old_ex)
        w.tmdb_id = tid
        w.identity_status = "confirmed"
        ex = s.scalar(select(ExternalId).where(
            ExternalId.provider == "tmdb", ExternalId.provider_scope == w.media_type,
            ExternalId.external_id == tid, ExternalId.source_key == ""))
        if ex:
            ex.work_id = w.work_id
        else:
            s.add(ExternalId(work_id=w.work_id, provider="tmdb", provider_scope=w.media_type,
                             external_id=tid, source_key="", confidence=1.0))
        s.add(AuditEvent(kind="identity_bind_tmdb", actor="owner",
                         detail={"work_id": work_id, "old_tmdb_id": old, "tmdb_id": tid}))
        enriched = False
        if api_key:
            try:
                enriched = bool(enrich_work_with_tmdb(s, w, api_key))
            except Exception:
                enriched = False
        s.commit()
        result = {"ok": True, "work_id": work_id, "tmdb_id": w.tmdb_id,
                  "identity_status": w.identity_status, "enriched": enriched, "title": w.canonical_title}
    invalidate_works_snapshot()
    invalidate_all_read_caches()
    return result


class MergeIntoReq(BaseModel):
    into_work_id: str
    # v3.5.48：TMDB 本身有重复条目（同一作品两个 ID）时，人工核实后
    # 显式确认同一作品才允许跨 TMDB ID 合并；源 ID 留作别名防再拆。
    confirm_same_work: bool = False


@router.post("/works/{work_id}/merge-into", dependencies=[Depends(require_admin)])
def merge_work_into(work_id: str, body: MergeIntoReq):
    """待匹配重复版本人工合并：资源/片单/收藏/历史/订阅迁到已绑定作品，不丢本地文件。"""
    try:
        wid = uuid.UUID(work_id); into = uuid.UUID(body.into_work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad uuid")
    if wid == into:
        raise HTTPException(status_code=400, detail="不能合并到自己")
    with Session() as s:
        src = s.get(Work, wid); dst = s.get(Work, into)
        if not src or not dst or src.merged_into_work_id or dst.merged_into_work_id:
            raise HTTPException(status_code=404, detail="work not found")
        if src.media_type != dst.media_type:
            raise HTTPException(status_code=400, detail="电影与剧集不能合并")
        # v2.5.48 合并口径：官方 ID 不同必须分开，人工合并也拦截
        # （存量多 TMDB 作品正是这样并出来的）。
        if src.tmdb_id and dst.tmdb_id and str(src.tmdb_id) != str(dst.tmdb_id) \
                and not body.confirm_same_work:
            raise HTTPException(status_code=409, detail=f"两部 TMDB ID 不同（{src.tmdb_id} / {dst.tmdb_id}），是不同作品不能合并")
        if src.imdb_id and dst.imdb_id and str(src.imdb_id).lower() != str(dst.imdb_id).lower():
            raise HTTPException(status_code=409, detail=f"两部 IMDb ID 不同（{src.imdb_id} / {dst.imdb_id}），是不同作品不能合并")
        moved = {}
        for model, label in ((ResourceVersion, "resources"), (WatchEvent, "watch_events"),
                             (SubscriptionIntent, "subscriptions")):
            rows = s.scalars(select(model).where(model.work_id == wid)).all()
            for r in rows:
                r.work_id = into
            moved[label] = len(rows)
        # intake 唯一键 (work_id,kind,key)：目标已有同键删源行，否则迁
        moved["intake"] = 0
        for r in s.scalars(select(IntakeRecord).where(IntakeRecord.work_id == wid)).all():
            exists = s.scalar(select(IntakeRecord).where(
                IntakeRecord.work_id == into,
                IntakeRecord.intake_kind == r.intake_kind,
                IntakeRecord.intake_key == r.intake_key))
            if exists:
                s.delete(r)
            else:
                r.work_id = into; moved["intake"] += 1
        s.flush()
        src_fav = s.get(Favorite, wid)
        moved["favorites"] = 0
        if src_fav:
            if s.get(Favorite, into):
                s.delete(src_fav)
            else:
                src_fav.work_id = into; moved["favorites"] = 1
        # 片单去重迁移
        moved["collections"] = 0
        for ci in s.scalars(select(CollectionItem).where(CollectionItem.work_id == wid)).all():
            exists = s.scalar(select(CollectionItem).where(
                CollectionItem.collection_id == ci.collection_id, CollectionItem.work_id == into))
            if exists:
                s.delete(ci)
            else:
                ci.work_id = into; moved["collections"] += 1
        # 观看状态：目标无则迁，有则保留目标
        src_ws = s.get(WatchState, wid)
        if src_ws:
            if s.get(WatchState, into):
                s.delete(src_ws)
            else:
                src_ws.work_id = into
        # 外部 ID：目标已有同 provider/scope/external_id 则删源行，否则迁
        moved["external_ids"] = 0
        for ex in s.scalars(select(ExternalId).where(ExternalId.work_id == wid)).all():
            exists = s.scalar(select(ExternalId).where(
                ExternalId.provider == ex.provider, ExternalId.provider_scope == ex.provider_scope,
                ExternalId.external_id == ex.external_id, ExternalId.source_key == ex.source_key,
                ExternalId.work_id == into))
            if exists:
                s.delete(ex)
            else:
                ex.work_id = into; moved["external_ids"] += 1
                if ex.provider == "tmdb" and src.tmdb_id \
                        and str(ex.external_id) == str(src.tmdb_id) \
                        and str(src.tmdb_id) != str(dst.tmdb_id or ""):
                    ex.is_primary = False  # 别名行，同步按此命中主档
        # 个人状态无损迁移（同用户已有则合并标记，不覆盖手动记录）
        moved["user_work_state"] = 0
        for uws in s.scalars(select(UserWorkState).where(UserWorkState.work_id == wid)).all():
            dst_uws = s.scalar(select(UserWorkState).where(
                UserWorkState.user_id == uws.user_id, UserWorkState.work_id == into))
            if dst_uws is None:
                uws.work_id = into; moved["user_work_state"] += 1
            else:
                dst_uws.is_favorite = dst_uws.is_favorite or uws.is_favorite
                dst_uws.is_played = dst_uws.is_played or uws.is_played
                dst_uws.rewatch_worthy = dst_uws.rewatch_worthy or uws.rewatch_worthy
                if dst_uws.personal_rating is None and uws.personal_rating is not None:
                    dst_uws.personal_rating = uws.personal_rating
                s.delete(uws)
        # 集记录迁移（同季集已有保留目标，不重复）
        moved["episodes"] = 0
        for ep in s.scalars(select(Episode).where(Episode.work_id == wid)).all():
            exists = s.scalar(select(Episode).where(
                Episode.work_id == into,
                Episode.season_number == ep.season_number,
                Episode.episode_number == ep.episode_number))
            if exists:
                s.delete(ep)
            else:
                ep.work_id = into; moved["episodes"] += 1
        if body.confirm_same_work and src.tmdb_id and str(src.tmdb_id) != str(dst.tmdb_id or ""):
            _meta = dict(dst.meta_json or {})
            _aliases = list(_meta.get("tmdb_alias_ids") or [])
            if str(src.tmdb_id) not in _aliases:
                _aliases.append(str(src.tmdb_id))
            _meta["tmdb_alias_ids"] = _aliases
            dst.meta_json = _meta
        dst.is_favorite = dst.is_favorite or src.is_favorite
        dst.is_played = dst.is_played or src.is_played
        if src.personal_rating is not None and dst.personal_rating is None:
            dst.personal_rating = src.personal_rating
            dst.personal_rating_updated_at = src.personal_rating_updated_at
        tags = list(dst.personal_tags or [])
        for t in src.personal_tags or []:
            if t not in tags:
                tags.append(t)
        dst.personal_tags = tags
        if src.asset_status == "owned":
            dst.asset_status = "owned"
        src.merged_into_work_id = into
        s.add(AuditEvent(kind="work_merge_into", actor="owner",
                         detail={"from": work_id, "into": body.into_work_id, "moved": moved}))
        s.commit()
        result = {"ok": True, "merged_into": body.into_work_id, "into_title": dst.canonical_title, "moved": moved}
    invalidate_works_snapshot(); invalidate_all_read_caches()
    return result

@router.post("/works/{work_id}/mp-subscribe", dependencies=[Depends(require_admin)])
def push_work_mp_subscribe(work_id: str, body: Optional[MpSubscribePushReq] = None):
    """手动将指定缺源/断源作品推送至 MoviePilot 订阅中心（需用户主动确认触发）。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        try:
            return push_work_to_mp_subscribe(s, w, season=(body.season if body else None), actor="manual", adult_mode=(body.adult_mode if body else None))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"推送 MoviePilot 订阅失败：{e}")


@router.get("/providers/{source_id}/search", dependencies=[Depends(require_admin)])
def search_single_provider(source_id: str, q: str = Query(default=""), media_type: str = Query(default="movie")):
    """在指定 Emby 供源服按片名搜索条目，用于手动绑定备用线路。"""
    with Session() as s:
        return {"items": search_provider_items(s, source_id, q, media_type=media_type)}


@router.delete("/works/{work_id}/mp-subscribe", dependencies=[Depends(require_admin)])
def cancel_work_mp_subscribe_route(work_id: str):
    """取消指定作品在 MoviePilot 的订阅（前端二次确认后调用）。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        try:
            return cancel_work_mp_subscribe(s, w, actor="manual")
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"取消 MoviePilot 订阅失败：{e}")


class BatchProviderProbeReq(BaseModel):
    work_ids: List[str] = []
    force_refresh: bool = False


@router.post("/works/probe-providers-batch", dependencies=[Depends(require_api_auth)])
def probe_works_providers_batch(body: BatchProviderProbeReq):
    """C25 按需限速探测当前页未入库作品的外部供源可用线路（单次最多 24 部，逐部短事务写回缓存）。"""
    results: Dict[str, Dict[str, Any]] = {}
    targets = [str(x).strip() for x in (body.work_ids or []) if str(x).strip()][:24]
    updated_any = False
    for raw_id in targets:
        try:
            wid = uuid.UUID(raw_id)
        except ValueError:
            continue
        with Session() as s:
            w = s.get(Work, wid)
            if not w or w.merged_into_work_id:
                continue
            res = resolve_streams_for_work(
                s, w, episode=None, force_refresh=bool(body.force_refresh), on_demand=True,
            )
            streams = [st for st in (res.get("streams") or []) if isinstance(st, dict)]
            # 排除基本盘自身后，只要有任意可用供源线路即记外服可播
            srcs: List[str] = []
            for st in streams:
                nm = str(st.get("source_name") or st.get("display_name") or "").strip()
                if nm and nm not in srcs:
                    srcs.append(nm)
            playable = len(streams) > 0
            meta = dict(w.meta_json or {})
            meta["provider_availability"] = "available" if playable else "missing"
            meta["provider_line_count"] = len(streams)
            meta["provider_sources"] = srcs[:6]
            meta["provider_checked_at"] = utcnow().isoformat()
            w.meta_json = meta
            s.commit()
            updated_any = True
            results[raw_id] = {
                "provider_playable": playable,
                "provider_line_count": len(streams),
                "provider_sources": srcs[:6],
            }
    if updated_any:
        invalidate_response_keys("works:", "missing-center:", "dashboard:")
    return {"ok": True, "probed": len(results), "results": results}


@router.get("/works/{work_id}/streams", dependencies=[Depends(require_api_auth)])
def probe_work_streams(
    work_id: str,
    refresh: bool = Query(default=False),
    episode_id: str = Query(default=""),
    include_all: bool = Query(default=False),
):
    """实时探测所有已启用供源服的可用线路（已按服优先级与画质排序，含自定义备用线路，零密钥泄露）。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        ep = None
        if episode_id.strip():
            try:
                ep = s.get(Episode, uuid.UUID(episode_id.strip()))
            except ValueError:
                ep = None
        if ep is None and w.media_type == "tv":
            # 剧集级探测必须带代表集，否则供源服 Series 无 MediaSources 只剩 0/1 条
            eps = s.scalars(select(Episode).where(Episode.work_id == wid)
                            .order_by(asc(Episode.season_number), asc(Episode.episode_number))).all()
            today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
            ep = next((e for e in eps if not e.is_played and
                       (not str((e.meta_json or {}).get("premiere_date") or "")[:10] or
                        str((e.meta_json or {}).get("premiere_date") or "")[:10] <= today)),
                      eps[0] if eps else None)
        res = resolve_streams_for_work(
            s, w, episode=ep, force_refresh=refresh, on_demand=True,
            include_all_av_versions=include_all,
        )
        if ep is not None:
            res["probe_episode"] = {"season": ep.season_number, "episode": ep.episode_number,
                                    "title": ep.title or f"第 {ep.episode_number} 集"}
        res["recommended_count"] = min(5, len(res.get("streams") or []))
        # 剔除冗长 media_streams 原文，保留精简前端视图字段 + 内部 302 播放地址
        emby_target_id = f"ep_{ep.episode_id.hex}" if ep else w.work_id.hex
        _is_av_w = str(getattr(w, "classification_state", "") or "") == "av" or str(w.primary_category or "") == "AV"
        _url_mode = "av_only" if _is_av_w else get_emby_views_settings(s).get("midnight_mode")
        clean_streams = []
        for st in res.get("streams") or []:
            item = {k: v for k, v in st.items() if k != "media_streams"}
            item["play_url"] = prefix_emby_url(
                f"/emby/Videos/{emby_target_id}/stream.{st.get('container') or 'mkv'}?Static=true&MediaSourceId={st['stream_key']}",
                _url_mode)
            clean_streams.append(item)
        res["streams"] = clean_streams
        return res


@router.post("/works/{work_id}/streams/preferred", dependencies=[Depends(require_admin)])
def set_work_preferred_stream(work_id: str, body: PreferredStreamReq):
    """将某条线路设为本片的首选主线路（传空字符串恢复全局优先级排序）。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        meta = dict(w.meta_json or {})
        sk = body.stream_key.strip()
        if sk:
            meta["preferred_stream_key"] = sk
        else:
            meta.pop("preferred_stream_key", None)
        w.meta_json = meta
        s.commit()
    clear_resolve_cache(wid.hex)
    invalidate_works_snapshot()
    return {"ok": True, "preferred_stream_key": sk}


@router.post("/works/{work_id}/streams/backup", dependencies=[Depends(require_admin)])
def add_work_backup_stream(work_id: str, body: CustomBackupLineReq):
    """为指定作品手动添加一条备用线路（支持从外部 Emby 供源服搜索绑定，或直接添加直链 URL）。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        url = body.url.strip()
        label = body.label.strip()
        if not url and body.source_id and body.remote_item_id:
            url = build_remote_direct_url(
                s,
                body.source_id.strip(),
                body.remote_item_id.strip(),
                body.remote_media_source_id.strip(),
                body.container.strip() or "mkv",
            ) or ""
        if not url or not url.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="请从供源服选择有效条目，或填写合法的 http/https 直链地址")
        # P1-1：直链登记前拒云元数据/链路本地/内嵌账号密码
        from ...services.outbound import validate_stream_upstream_url
        try:
            validate_stream_upstream_url(url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        meta = dict(w.meta_json or {})
        backups = list(meta.get("custom_backups") or [])
        bid = uuid.uuid4().hex[:10]
        backups.append(
            {
                "id": bid,
                "label": label or f"备用线路 {len(backups) + 1}",
                "quality": body.quality.strip() or "备用直链",
                "url": url,
                "created_at": utcnow().isoformat(),
            }
        )
        meta["custom_backups"] = backups
        w.meta_json = meta
        s.commit()
    clear_resolve_cache(wid.hex)
    invalidate_works_snapshot()
    return {"ok": True, "backup_id": bid}


@router.delete("/works/{work_id}/streams/backup/{backup_id}", dependencies=[Depends(require_admin)])
def delete_work_backup_stream(work_id: str, backup_id: str):
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        meta = dict(w.meta_json or {})
        backups = [b for b in (meta.get("custom_backups") or []) if str(b.get("id") or "") != backup_id]
        meta["custom_backups"] = backups
        if meta.get("preferred_stream_key") == f"pvs_cb_{backup_id}":
            meta.pop("preferred_stream_key", None)
        w.meta_json = meta
        s.commit()
    clear_resolve_cache(wid.hex)
    invalidate_works_snapshot()
    return {"ok": True}


@router.delete("/sources/{source_id}", dependencies=[Depends(require_admin)])
def delete_source(source_id: str):
    """移除外部采集源配置（绝不删除已同步进虚拟库的任何作品）。"""
    try:
        sid = uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad source_id")
    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            raise HTTPException(status_code=404, detail="source not found")
        if src.name == config.SOURCE_NAME:
            raise HTTPException(status_code=400, detail="默认主源不可删除")
        s.delete(src)
        s.commit()
    return {"ok": True}


@router.post("/works/batch", dependencies=[Depends(require_api_auth)])
def batch_works_action(body: BatchWorksActionReq):
    """批量整理作品：批量改分类锁定 / 加入片单 / 标已看 / 标收藏 / 移入墓碑。"""
    wids: List[uuid.UUID] = []
    for raw in body.work_ids:
        try:
            wids.append(uuid.UUID(raw))
        except ValueError:
            continue
    if not wids:
        return {"ok": False, "affected": 0}
    if body.action in ("category", "tombstone") and not _users.is_privileged():
        raise HTTPException(status_code=403, detail="仅管理员可操作")
    affected = 0
    now = utcnow()
    _fav_wids: List[uuid.UUID] = []
    with Session() as s:
        if body.action == "category" and body.category in STANDARD_CATEGORIES:
            for wid in wids:
                w = s.get(Work, wid)
                if w:
                    if category_lock_kind(w) == "manual_single":
                        continue  # v2.5.83 手动锁最高：批量不覆盖单部手动决定
                    w.primary_category = body.category
                    w.category_source = "manual"
                    w.category_locked = True
                    _m = dict(w.meta_json or {})
                    # 批量改分类不是单部人工决定：lock_trust=bulk_unverified，
                    # 强信号可纠正（v2.5.77 存量锁定清洗口径）
                    _m.pop("manual_category_override", None)
                    _m["lock_trust"] = "bulk_unverified"
                    w.classification_state = "midnight" if body.category == "午夜剧场" else "normal"
                    w.review_status = "confirmed"
                    w.classification_evidence = {"bulk_category": body.category}
                    w.meta_json = _m
                    affected += 1
        elif body.action == "collection" and body.collection_id:
            cid = uuid.UUID(body.collection_id)
            _col = s.get(Collection, cid)
            if _col and _collection_visible(_col):
                for wid in wids:
                    if not s.scalar(select(CollectionItem).where(CollectionItem.collection_id == cid, CollectionItem.work_id == wid)):
                        s.add(CollectionItem(collection_id=cid, work_id=wid))
                        affected += 1
        elif body.action in ("played", "unplayed"):
            val = body.action == "played"
            for wid in wids:
                w = s.get(Work, wid)
                if w:
                    if _users.is_admin():
                        w.is_played = val
                        if val:
                            w.playback_position_ticks = 0
                            w.last_played_at = now
                            clear_want_favorite_on_finished(s, w)
                        if w.media_type == "tv":
                            for ep in s.scalars(select(Episode).where(Episode.work_id == wid)).all():
                                ep.is_played = val
                        s.merge(WatchState(work_id=wid, status="watched" if val else "unwatched", progress_seconds=0))
                        patch_work_snapshot(wid, {"is_played": val,
                                                  "is_favorite": bool(w.is_favorite), "favorite_intent": favorite_intent_of(w),
                                                  "last_played_at": now if val else w.last_played_at,
                                                  "playback_position_ticks": 0 if val else w.playback_position_ticks})
                    else:
                        st = _users.get_work_state(s, wid)
                        st.is_played = val
                        if val:
                            st.playback_position_ticks = 0
                            st.last_played_at = now
                            clear_want_favorite_on_finished(s, w)
                        if w.media_type == "tv":
                            for ep in s.scalars(select(Episode).where(Episode.work_id == wid)).all():
                                _users.get_episode_state(s, ep.episode_id).is_played = val
                    affected += 1
        elif body.action in ("favorite", "unfavorite"):
            val = body.action == "favorite"
            for wid in wids:
                w = s.get(Work, wid)
                if w:
                    apply_work_favorite(s, w, val, note="批量收藏", loved=True)  # VL 内批量收藏=真收藏（2026-12-22 哥哥定）
                    if val:
                        _fav_wids.append(wid)
                    affected += 1
        elif body.action in ("pin", "unpin"):
            val = body.action == "pin"
            for wid in wids:
                w = s.get(Work, wid)
                if w:
                    t = w if _users.is_admin() else _users.get_work_state(s, wid)
                    t.is_pinned = val
                    t.pinned_at = now if val else None
                    if _users.is_admin():
                        patch_work_snapshot(wid, {"is_pinned": val,
                                                  "pinned_at": now if val else None})
                    affected += 1
        elif body.action == "tombstone":
            for wid in wids:
                w = s.get(Work, wid)
                if w and not s.scalar(select(Tombstone).where(
                        Tombstone.work_id == wid, Tombstone.scope == "work",
                        Tombstone.active.is_(True))):
                    s.add(
                        Tombstone(
                            scope="work",
                            work_id=wid,
                            media_type=w.media_type,
                            title_snapshot=w.canonical_title,
                            year_snapshot=w.year,
                            tmdb_snapshot=w.tmdb_id or "",
                            imdb_snapshot=w.imdb_id or "",
                            identity_fingerprint=identity_fingerprint(
                                w.media_type, w.canonical_title, w.year,
                                w.tmdb_id, w.imdb_id),
                            reason=body.reason or "批量删除",
                            active=True,
                        )
                    )
                    affected += 1
        s.commit()
    # v3.5.10 哥哥定：批量收藏 AV 且库里没资源 → 逐部自动加入 AVDB 订阅（已订不重复）
    _auto_subscribed = 0
    _auto_sub_errors: List[str] = []
    if _fav_wids:
        try:
            from ...services.avdb_sync import maybe_auto_subscribe_on_favorite
            with Session() as s2:
                for _wid in _fav_wids:
                    _w2 = s2.get(Work, _wid)
                    if _w2 is None:
                        continue
                    _r = maybe_auto_subscribe_on_favorite(s2, _w2)
                    if _r.get("auto_subscribed"):
                        _auto_subscribed += 1
                    elif _r.get("auto_subscribe_error"):
                        _auto_sub_errors.append(str(_r["auto_subscribe_error"]))
                s2.commit()
            if _auto_subscribed:
                invalidate_response_keys("dashboard:")
        except Exception as exc:
            _auto_sub_errors.append(str(exc))
    if body.action in ("category", "tombstone"):
        invalidate_all_read_caches()  # 结构性批量变更
    elif body.action == "collection":
        invalidate_response_keys("collections:", "dashboard:", "works:",
                                 "emby-views:", "mapping-sublists:")
    else:
        # 批量收藏/已看/置顶为轻操作：快照已逐部补丁，只失效轻量键
        invalidate_light_caches()
    return {"ok": True, "affected": affected,
            "auto_subscribed": _auto_subscribed,
            "auto_subscribe_errors": _auto_sub_errors}


# 备份文件路由已拆至 backup_routes.py（阶段3），原位置挂载保顺序
router.include_router(backup_router)


@router.post("/settings/tmdb", dependencies=[Depends(require_admin)])
def save_tmdb_settings(body: TmdbSettingsReq):
    with Session() as s:
        from ...services.secret_vault import encrypt_value as _enc_key

        _merge_state(s, "tmdb_settings", {"api_key": _enc_key(body.api_key.strip())})
        s.commit()
    return {"ok": True, "tmdb_configured": bool(body.api_key.strip())}



@router.get("/settings/cover-style", dependencies=[Depends(require_api_auth)])
def read_cover_style_settings():
    """封面风格信息：一级/二级当前风格与可选项（默认统一月洞）。"""
    with Session() as s:
        return cover_style_public_info(load_cover_style_settings(s))


@router.post("/settings/cover-style", dependencies=[Depends(require_admin)])
def update_cover_style_settings(body: CoverStyleSettingsReq):
    if body.primary not in ("arch", "stack") or body.secondary not in ("arch", "stack"):
        raise HTTPException(status_code=400, detail="封面风格只支持月洞风 / 叠影风")
    with Session() as s:
        settings = save_cover_style_settings(
            s, {"primary": body.primary, "secondary": body.secondary})
    # 封面风格只影响看板/映射封面键，不整库失效
    invalidate_response_keys("dashboard:", "collections:")
    expire_response_keys("emby-views:", "mapping-sublists:")
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    return {"ok": True, **cover_style_public_info(settings)}



@router.get("/settings/cover-custom/status", dependencies=[Depends(require_api_auth)])
def read_custom_cover_status(scope: str = Query(default="shared"), item_id: str = Query(default=""),
                             level: str = Query(default="")):
    """自定义封面状态：指定范围+层级是否有上传封面（删除后恢复自生成）。"""
    scope_map = {"shared": "shared", "regular": "living_room", "full": "normal",
                 "midnight": "midnight_only", "av": "av", "living_room": "living_room",
                 "normal": "normal", "midnight_only": "midnight_only"}
    if scope not in scope_map or not item_id:
        raise HTTPException(status_code=400, detail="scope / item_id 无效")
    # 只查指定 scope 本身，不把 shared 误报成模式专属；层级跟当前位置走
    from ...services.custom_covers import custom_cover_exists
    lv = level if level in ("primary", "secondary") else ""
    found = custom_cover_exists(_users.cover_scope(scope_map[scope]), item_id, "Primary", level=lv)
    return {"scope": scope, "item_id": item_id, "level": lv, "has_custom": bool(found),
            "tag": _custom_cover_tag(_users.cover_scope(scope_map[scope]), item_id, "Primary", level=lv) if found else ""}

class SyncPolicyReq(BaseModel):
    watch_interval_days: Optional[int] = Field(default=None, ge=0, le=30)
    today_watch_interval_hours: Optional[int] = Field(default=None, ge=0, le=72)
    sync_interval_hours: Optional[int] = Field(default=None, ge=1, le=168)
    event_notify_enabled: Optional[bool] = None
    on_demand_query_enabled: Optional[bool] = None
    auto_relogin_enabled: Optional[bool] = None


def _sync_policy_public() -> Dict[str, Any]:
    with Session() as s:
        ps = get_provider_settings(s)
        sp = get_sync_policy_settings(s)
    wt_hours = int(ps.get("watch_interval_hours") or 0)
    return {
        "watch_interval_hours": wt_hours,
        "watch_interval_days": round(wt_hours / 24, 2) if wt_hours else 0,
        "today_watch_interval_hours": sp["today_watch_interval_hours"],
        "sync_interval_hours": int(config.SYNC_INTERVAL_HOURS),
        "event_notify_enabled": sp["event_notify_enabled"],
        "on_demand_query_enabled": sp["on_demand_query_enabled"],
        "auto_relogin_enabled": sp["auto_relogin_enabled"],
        "cache_days": ps.get("cache_days", 30),
        "missing_cache_days": ps.get("missing_cache_days", 7),
        "last_watch_probe_at": ps.get("last_watch_probe_at"),
        "last_today_watch_probe_at": sp.get("last_today_watch_probe_at"),
        "last_today_watch_summary": sp.get("last_today_watch_summary") or {},
    }


@router.get("/settings/sync-policy", dependencies=[Depends(require_admin)])
def read_sync_policy():
    """同步与请求设置（v2.4.56）：看板统计卡弹窗的数据源。"""
    return _sync_policy_public()


@router.post("/settings/sync-policy", dependencies=[Depends(require_admin)])
def update_sync_policy(body: SyncPolicyReq):
    """保存即生效：巡检周期 worker 每轮读、基本盘周期 runtime 覆盖、开关即时门控。"""
    if body.watch_interval_days is not None:
        with Session() as s:
            save_provider_settings(s, {"watch_interval_hours": int(body.watch_interval_days) * 24})
    sp_cfg = {k: getattr(body, k) for k in
              ("today_watch_interval_hours", "event_notify_enabled",
               "on_demand_query_enabled", "auto_relogin_enabled")
              if getattr(body, k) is not None}
    if sp_cfg:
        with Session() as s:
            save_sync_policy_settings(s, sp_cfg)
    if body.sync_interval_hours is not None:
        save_runtime_config({"sync_interval_hours": int(body.sync_interval_hours)}, [])
    return _sync_policy_public()


@router.get("/settings/runtime-config", dependencies=[Depends(require_admin)])
def read_runtime_config():
    """配置总览：可换配置当前值与来源；密钥只回已配置状态，绝不回明文。"""
    return public_runtime_config()


@router.post("/settings/runtime-config", dependencies=[Depends(require_admin)])
def update_runtime_config(body: RuntimeConfigReq):
    try:
        return save_runtime_config(body.values, body.clear,
                                   expected_rev=body.expected_rev)
    except Exception as exc:
        from ...services.app_state import StateConflict
        if isinstance(exc, StateConflict):
            raise HTTPException(status_code=409, detail=str(exc))
        if isinstance(exc, PermissionError):
            raise HTTPException(status_code=403, detail=str(exc))
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=400, detail=str(exc))
        raise


@router.get("/works/enrich-tmdb/status", dependencies=[Depends(require_admin)])
def tmdb_enrich_status():
    """TMDB 未补全剩余数/自动补全进度/补不上原因分类（v2.5.50）。"""
    from ...services.tmdb_enricher import tmdb_missing_stats
    return tmdb_missing_stats()


@router.post("/works/enrich-tmdb", dependencies=[Depends(require_admin)])
def run_tmdb_enrich():
    """手动兜底：后台自动补齐全部剩余（不再只补 30 部），
    忽略退避立即重试补不上的。"""
    from ...services.tmdb_enricher import trigger_tmdb_enrich_async, tmdb_missing_stats
    state = trigger_tmdb_enrich_async(trigger="manual", force=True)
    return {"ok": True, "started": state == "started",
            "running": True, **tmdb_missing_stats()}


# Trakt 路由已拆至 trakt_routes.py（阶段3），原位置挂载保顺序
router.include_router(trakt_router)
# Gemini AI 影视助手路由（仅常规/午夜影视域，独立子路由）
router.include_router(ai_router)


@router.post("/works/{work_id}/favorite", dependencies=[Depends(require_api_auth)])
def set_work_favorite(work_id: str, body: FlagToggleReq):
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        from ...core.security import enforce_work_space_access
        enforce_work_space_access(w, session=s)
        # v2.5.90 / C7：外服 want 在 VL 再点（前端按已收藏发 False）升级真收藏，再点才取消（兼容非超管 overlay）
        if _users.is_admin():
            _cur_fav = bool(w.is_favorite)
            _cur_intent = favorite_intent_of(w)
        else:
            _st_fav = _users.get_work_state(s, wid)
            _cur_fav = bool(_st_fav.is_favorite)
            _cur_intent = str(_st_fav.favorite_intent or "")
        _val = True if (not body.value and _cur_fav and _cur_intent == "want") else body.value
        intent = apply_work_favorite(s, w, _val, note="管理台收藏", loved=True)
        s.commit()
        _wq_ok = refresh_watch_queue_entry(s, wid)
    # 收藏轻操作：快照已由 apply_work_favorite 补丁，只失效轻量键，
    # 不连带整库快照/历史（v2.4.30 防缓存雪崩）
    invalidate_light_caches(wid, {}, watch_queue=not _wq_ok)
    invalidate_mp_subscriptions_cache()  # v2.5.86 订阅墙爱心状态不吃 60s 旧缓存
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    # v3.5.10 哥哥定：AV 收藏且库里没资源 → 自动加入 AVDB 订阅（取消收藏不连带取消）
    _auto_sub: dict[str, Any] = {}
    if intent:
        try:
            from ...services.avdb_sync import maybe_auto_subscribe_on_favorite
            with Session() as s2:
                _w2 = s2.get(Work, wid)
                if _w2 is not None:
                    _auto_sub = maybe_auto_subscribe_on_favorite(s2, _w2)
                    s2.commit()
            if _auto_sub.get("auto_subscribed"):
                invalidate_response_keys("dashboard:")
        except Exception as exc:
            _auto_sub = {"auto_subscribe_error": str(exc)}
    return {"ok": True, "work_id": work_id, "is_favorite": bool(intent),
            "favorite_intent": intent, **_auto_sub}


@router.post("/works/{work_id}/played", dependencies=[Depends(require_api_auth)])
def set_work_played(work_id: str, body: FlagToggleReq):
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    fav_cleared = False
    with Session() as s:
        w = s.get(Work, wid)
        if not w:
            raise HTTPException(status_code=404, detail="work not found")
        from ...core.security import enforce_work_space_access
        enforce_work_space_access(w, session=s)
        if _users.is_admin():
            w.is_played = body.value
            if body.value:
                # v2.5.71 / C9：手动标已看写真实时刻、来源与事件，与 Trakt 回写同源，
                # 不再因残留 sync 来源继续被归入「时间未知」。
                w.last_played_at = utcnow()
                w.last_played_source = "manual"
                w.playback_position_ticks = 0
            if w.media_type == "tv":
                for ep in s.scalars(select(Episode).where(Episode.work_id == wid)).all():
                    ep.is_played = body.value
                    if body.value:
                        ep.last_played_at = w.last_played_at
            if body.value:
                fav_cleared = clear_want_favorite_on_finished(s, w)
            s.merge(WatchState(work_id=wid, status="watched" if body.value else "unwatched", progress_seconds=0))
            s.add(WatchEvent(work_id=wid, kind="played" if body.value else "unplayed",
                             user_id=_users.current_user_id()))
        else:
            st = _users.get_work_state(s, wid)
            st.is_played = body.value
            st.last_played_at = utcnow() if body.value else st.last_played_at
            if w.media_type == "tv":
                for ep in s.scalars(select(Episode).where(Episode.work_id == wid)).all():
                    es = _users.get_episode_state(s, ep.episode_id)
                    es.is_played = body.value
                    es.last_played_at = utcnow() if body.value else es.last_played_at
            if body.value:
                fav_cleared = clear_want_favorite_on_finished(s, w)
            s.add(WatchEvent(work_id=wid, kind="played" if body.value else "unplayed",
                             user_id=_users.current_user_id()))
        s.commit()
        _wq_ok = refresh_watch_queue_entry(s, wid)
        _fields = {"is_played": bool(body.value),
                   "is_favorite": bool(w.is_favorite), "favorite_intent": favorite_intent_of(w)} if _users.is_admin() else {}
    # 已看轻操作分级失效；仅普通用户路径写了 WatchEvent 才失效历史
    invalidate_light_caches(wid, _fields, watch_queue=not _wq_ok,
                            history=True)
    try:
        from ...emby_server.router import clear_root_boxsets_cache
        clear_root_boxsets_cache()
    except Exception:
        pass
    if body.value and _users.is_admin():
        push_trakt_watched_async(wid)
    return {"ok": True, "work_id": work_id, "is_played": body.value, "want_favorite_cleared": fav_cleared}


@router.get("/settings/backup", dependencies=[Depends(require_admin)])
def read_backup_settings():
    with Session() as s:
        return get_backup_settings(s)


def _webdav_creds(body: WebDavBrowseReq):
    """解析 WebDAV 浏览凭据：前端未保存的新值优先，留空回退已存目的地。"""
    target, username, password = body.target.strip(), body.username.strip(), body.password
    if body.dest_id.strip():
        with Session() as s:
            cur = get_backup_settings(s, public=False)
        for d in cur.get("destinations") or []:
            if d.get("id") == body.dest_id.strip() and d.get("type") == "webdav":
                target = target or str(d.get("target") or "")
                username = username or str(d.get("username") or "")
                if not password and d.get("password_enc"):
                    from ...services.provider_credentials import decrypt_password
                    password = decrypt_password(d["password_enc"])
                break
    if not target:
        raise HTTPException(status_code=400, detail="先填 WebDAV 地址再选择目录")
    return target, username, password


@router.post("/settings/backup/webdav/list", dependencies=[Depends(require_admin)])
def webdav_list_dir(body: WebDavBrowseReq):
    """列 WebDAV 目录供选择保存目录（只读，旧备份不动）。"""
    from ...services.webdav_browse import list_webdav_dir
    target, username, password = _webdav_creds(body)
    try:
        return list_webdav_dir(target, username, password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/settings/backup/webdav/mkdir", dependencies=[Depends(require_admin)])
def webdav_mkdir(body: WebDavBrowseReq):
    """在当前 WebDAV 目录下新建文件夹（只新建，不动已有文件）。"""
    from ...services.webdav_browse import create_webdav_dir
    target, username, password = _webdav_creds(body)
    try:
        return create_webdav_dir(target, username, password, body.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


_BACKUP_PROBE_TIMEOUT_SECONDS = 60  # 后台监测总超时：并发探测，超时目的地记失败不挂页面


def _run_backup_probes_async(generation: str, dests_snapshot: list) -> None:
    """后台并发监测备份目的地连通性，结果写回 last_status/probe_state 供前端轮询。

    generation 防旧一轮覆盖新保存：保存时生成新 generation，写回前比对，
    不一致说明期间又保存过，本轮结果作废。"""
    import threading as _th
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FutTimeout
    from datetime import datetime as _dt, timezone as _tz

    def _work():
        from ...worker import probe_backup_destination
        results = []
        enabled = [d for d in dests_snapshot if d.get("enabled", True)]
        for d in dests_snapshot:
            if not d.get("enabled", True):
                results.append({"id": d.get("id"), "name": d.get("name") or d.get("type"),
                                "ok": None, "detail": "已停用，未监测"})
        if enabled:
            with ThreadPoolExecutor(max_workers=min(5, len(enabled))) as ex:
                futs = {ex.submit(probe_backup_destination, dict(d)): d for d in enabled}
                import time as _time
                _deadline = _time.monotonic() + _BACKUP_PROBE_TIMEOUT_SECONDS
                try:
                    for fut, d in futs.items():
                        try:
                            results.append(fut.result(timeout=max(0.1, _deadline - _time.monotonic())))
                        except _FutTimeout:
                            results.append({"id": d.get("id"), "name": d.get("name") or d.get("type"),
                                            "ok": False,
                                            "detail": f"监测超时（{_BACKUP_PROBE_TIMEOUT_SECONDS} 秒无响应）"})
                        except Exception as e:  # probe 本身已兜底，这里防线程层异常
                            results.append({"id": d.get("id"), "name": d.get("name") or d.get("type"),
                                            "ok": False, "detail": str(e)[:300]})
                finally:
                    ex.shutdown(wait=False, cancel_futures=True)
        order = {d.get("id"): i for i, d in enumerate(dests_snapshot)}
        results.sort(key=lambda r: order.get(r.get("id"), 999))
        now = _dt.now(_tz.utc).isoformat()
        try:
            with Session() as s:
                cur = get_backup_settings(s, public=False)
                if (cur.get("probe_state") or {}).get("generation") != generation:
                    return  # 已被更新一轮保存取代
                by_id = {r.get("id"): r for r in results}
                for d in cur.get("destinations") or []:
                    r = by_id.get(d.get("id"))
                    if not r:
                        continue
                    if r.get("ok") is None:
                        d["last_status"] = "已停用，未监测"
                    elif r.get("ok"):
                        d["last_status"] = "连通正常：" + r["detail"]
                    else:
                        d["last_status"] = "连通失败：" + r["detail"]
                    d["last_at"] = now
                cur["last_probe_results"] = results
                cur["probe_state"] = {"running": False, "generation": generation,
                                      "finished_at": now, "results": results}
                _merge_state(s, "backup_settings", cur)
                s.commit()
            invalidate_response_keys("dashboard:")
        except Exception:
            pass

    _th.Thread(target=_work, daemon=True, name="vl-backup-probe").start()


@router.post("/settings/backup", dependencies=[Depends(require_admin)])
def save_backup_settings(body: BackupSettingsReq):
    from ...db.session import normalize_backup_destinations
    from ...services.provider_credentials import encrypt_password
    with Session() as s:
        cur = get_backup_settings(s, public=False)
        cur["enabled"] = body.enabled
        cur["interval_hours"] = body.interval_hours
        cur["max_keep"] = body.max_keep
        if body.destinations is not None:
            old_by_id = {d["id"]: d for d in cur.get("destinations") or [] if d.get("id")}
            dests = []
            for d in body.destinations:
                if d.type not in ("local", "webdav") or not d.target.strip():
                    continue
                did = d.id.strip() or uuid.uuid4().hex[:12]
                enc = encrypt_password(d.password) if d.password else (old_by_id.get(did) or {}).get("password_enc", "")
                dests.append({"id": did, "name": d.name.strip(), "type": d.type, "enabled": d.enabled,
                              "target": d.target.strip(), "username": d.username.strip(), "password_enc": enc,
                              "last_status": (old_by_id.get(did) or {}).get("last_status", ""),
                              "last_at": (old_by_id.get(did) or {}).get("last_at")})
            cur["destinations"] = normalize_backup_destinations(dests)
            # 保存先落库立即返回，连通性监测放后台并发跑（总超时 60 秒），
            # 结果写回 last_status/probe_state，前端轮询 GET /settings/backup。
            # 旧逻辑在请求内串行探测，多个 WebDAV 不可达时页面可挂数分钟。
            from datetime import datetime as _dt, timezone as _tz
            _now = _dt.now(_tz.utc).isoformat()
            _generation = uuid.uuid4().hex
            for _d in cur["destinations"]:
                _d["last_status"] = "监测中…" if _d.get("enabled", True) else "已停用，未监测"
                _d["last_at"] = _now
            cur["probe_state"] = {"running": True, "generation": _generation,
                                  "started_at": _now, "results": []}
            cur["last_probe_results"] = []
        _merge_state(s, "backup_settings", cur)
        s.commit()
        # v2.4.87：保存设置绝不立即清理快照（曾因 max_keep=1 保存即删到只剩 1 份）；
        # 清理只在生成新快照后执行（export_portable_backup 内 prune，手动/定时同路）。
        # v2.4.91：保存后失效 dashboard 缓存，否则前端刷新拿旧目的地列表，
        # 刚保存的 WebDAV/本地卡会消失或重渲染成展开状态。
        invalidate_response_keys("dashboard:")
        _out = get_backup_settings(s)
        if body.destinations is not None:
            _out["probe_results"] = []
            _out["probe_pending"] = True
            _snapshot = [dict(d) for d in cur["destinations"]]
            _gen = cur["probe_state"]["generation"]
            # 落库后再起后台线程，避免线程读到未提交的旧设置
            s.commit()
            _run_backup_probes_async(_gen, _snapshot)
        return _out


@router.post("/backups/run", dependencies=[Depends(require_admin)])
def run_backup_now(exclude_av: bool = Query(default=False)):
    if exclude_av:
        from ...services.full_backup import export_full_backup
        res = export_full_backup(exclude_av=True)
        fp = res if isinstance(res, str) else (res.get("path") or res.get("file") or "")
    else:
        fp = export_portable_backup()
    # v2.4.88：手动备份后失效 dashboard 缓存，否则快照列表/上次备份时间不刷新，看着像没效果
    invalidate_response_keys("dashboard:")
    with Session() as s:
        return {"ok": True, "file": fp, "exclude_av": bool(exclude_av), "backup_settings": get_backup_settings(s)}


@router.post("/settings/virtual-media-source", dependencies=[Depends(require_admin)])
def toggle_virtual_media_source(body: VirtualMediaSourceToggleReq):
    with Session() as s:
        s.merge(AppState(key="virtual_media_source", value={"enabled": body.enabled}))
        s.commit()
    invalidate_response_keys("dashboard:")
    return {"ok": True, "virtual_media_source": body.enabled}


@router.get("/settings/view-mode", dependencies=[Depends(require_api_auth)])
def read_view_mode(adult_mode: str = Query(default="")):
    """v2.5.85 首屏轻量模式接口：只回 midnight_mode（与旧 boot 拉
    emby-views 读到的口径完全一致），不算整份映射 views。"""
    with Session() as s:
        vcfg = get_emby_views_settings(s, mode=mapping_mode_for_adult(adult_mode))
    return {"midnight_mode": str(vcfg.get("midnight_mode") or "normal")}


@router.get("/settings/emby-views", dependencies=[Depends(require_api_auth)])
def read_emby_views_settings(adult_mode: str = Query(default="")):
    """返回 Vidora / Emby 首页所有可映射媒体库的粒度、呈现形态、片单提升、排序与显隐状态（严格按三态模式隔离）。"""
    enforce_web_space_access(adult_mode or "exclude")
    return get_cached_json_response(
        f"emby-views:{(adult_mode or '').strip().lower()}",
        lambda: _read_emby_views_uncached(adult_mode),
        ttl=120.0,
    )


def _get_emby_views_payload_cached(adult_mode: str = "") -> Dict[str, Any]:
    """复用 emby-views 响应缓存（单飞），避免 mapping/sublists 重复冷算整套主映射。"""
    import json as _json

    resp = get_cached_json_response(
        f"emby-views:{(adult_mode or '').strip().lower()}",
        lambda: _read_emby_views_uncached(adult_mode),
        ttl=120.0,
    )
    return _json.loads(resp.body)


def _read_emby_views_uncached(adult_mode: str = ""):
    from ...emby_server.router import (
        COL_ROOT_ID,
        MINE_ROOT_ID,
        TRACK_ROOT_ID,
        FINE_VIEWS,
        SUB_ROOT_ID,
        TOP_GROUP_CONTAINER_KEYS,
        _cat_id,
        _dyn_works,
        _fine_view_id,
        _history_work_ids,
        _root_boxsets,
        _promoted_boxset_map,
        _sub_groups,
        _top_group_id,
        work_fine_view_name,
    )

    alive_all, _by_id, dead = get_alive_works_snapshot()
    with Session() as s:
        vcfg = get_emby_views_settings(s, mode=mapping_mode_for_adult(adult_mode))
        mm = str(vcfg.get("midnight_mode") or "normal")
        amode = str(adult_mode or "").strip().lower()
        if amode not in ("all", "exclude", "only", "av"):
            amode = "only" if mm == "midnight_only" else ("exclude" if mm == "living_room" else "all")
        if amode == "av":
            # v3.5.76 AV 主映射完整对齐常规：追看 / 我的 / 订阅中心（AVDB 已入库可播）/ 自定义片单 + 6 大分类，
            # 均支持拖序/显隐/改名/平铺-合集/子片单升主。
            from ...domain.av.classifier import AV_CATEGORY_TREE, AV_VIRTUAL_LIBRARIES
            from ...db.session import mapping_display_name as _mdn_av, reset_emby_mode_override, set_emby_mode_override
            from ...infra.av_store import count_av_categories, get_av_display_settings, get_av_kpi_summary
            from ...emby_server.router import (
                _av_sub_work_ids, _promoted_disp_name, _rated_work_ids, _root_boxsets_all_for_container,
            )
            kpi = get_av_kpi_summary(s)
            _av_hide = bool(get_av_display_settings(s).get("hide_censored_after_cracked"))
            _all_av_names = [g for g, _ in AV_CATEGORY_TREE] + [k for _, kids in AV_CATEGORY_TREE for k in kids]
            _av_counts = count_av_categories(
                s, _all_av_names, hide_censored_after_cracked=_av_hide, zh_sub_group="日系 AV", fold_series=True)
            dmodes_av = dict(vcfg.get("display_modes") or {})
            hidden_av = set(vcfg.get("hidden") or [])
            order_av = {n: i for i, n in enumerate(vcfg.get("order") or [])}
            promoted_av = list(vcfg.get("promoted_boxsets") or [])
            _sid_av = get_server_id(s)
            _tok_av = set_emby_mode_override("av_only")
            try:
                _wq_av = compute_watch_queue(s, adult_mode="av")
                _tr_sub_cnt = len(_root_boxsets(s, _sid_av, dead, TRACK_ROOT_ID) or [])
                _mi_sub_cnt = len(_root_boxsets(s, _sid_av, dead, MINE_ROOT_ID) or [])
                _co_sub_cnt = len(_root_boxsets(s, _sid_av, dead, COL_ROOT_ID) or [])
                _tr_work_cnt = len(
                    set(bucket_ids(_wq_av, "queued"))
                    | set(bucket_ids(_wq_av, "watching"))
                    | set(_history_work_ids(s, dead, adult_mode="av"))
                )
                _mi_work_cnt = len(
                    {w.work_id for w in _dyn_works(s, dead, "favorites", adult_mode="av")}
                    | {w.work_id for w in _dyn_works(s, dead, "rewatch", adult_mode="av")}
                    | set(_rated_work_ids(s, dead, adult_mode="av"))
                )
                _sub_work_cnt = len(_av_sub_work_ids(s, dead))
                _non_cat_prom_map = {}
                for _ckey, _pname in (("track", "追看"), ("mine", "我的"), ("my", "自定义片单")):
                    for _bs in _root_boxsets_all_for_container(s, _sid_av, dead, _ckey) or []:
                        _bid = str(_bs.get("Id") or "")
                        if _bid in promoted_av and _bid not in _non_cat_prom_map:
                            _bcopy = dict(_bs)
                            _bcopy["_promoted_parent"] = _pname
                            _non_cat_prom_map[_bid] = _bcopy
            finally:
                reset_emby_mode_override(_tok_av)

            av_items = []
            _tr_dm = dmodes_av.get("追看", "boxsets")
            av_items.append({
                "id": TRACK_ROOT_ID, "name": "追看", "original_name": "追看",
                "rename_key": "追看", "display_name": _mdn_av(vcfg, "追看", "追看"),
                "is_renamed": _mdn_av(vcfg, "追看", "追看") != "追看",
                "group": "追看", "kind": "片单合集" if _tr_dm == "boxsets" else "一级主库",
                "count": int(_tr_work_cnt), "work_count": int(_tr_work_cnt),
                "sub_count": int(_tr_sub_cnt),
                "display_mode": _tr_dm, "supports_dual_mode": True,
                "sublist_key": "track", "is_promoted": False, "promoted_id": "",
                "visible": "追看" not in hidden_av and TRACK_ROOT_ID not in hidden_av,
                "desc": "一级菜单 · 合集内含观看中 / 待观看 / 观看历史，可平铺或任一二级升为主映射",
                "_rank": order_av.get("追看", 1),
            })
            _mi_dm = dmodes_av.get("我的", "boxsets")
            av_items.append({
                "id": MINE_ROOT_ID, "name": "我的", "original_name": "我的",
                "rename_key": "我的", "display_name": _mdn_av(vcfg, "我的", "我的"),
                "is_renamed": _mdn_av(vcfg, "我的", "我的") != "我的",
                "group": "我的", "kind": "片单合集" if _mi_dm == "boxsets" else "一级主库",
                "count": int(_mi_work_cnt), "work_count": int(_mi_work_cnt),
                "sub_count": int(_mi_sub_cnt),
                "display_mode": _mi_dm, "supports_dual_mode": True,
                "sublist_key": "mine", "is_promoted": False, "promoted_id": "",
                "visible": "我的" not in hidden_av and MINE_ROOT_ID not in hidden_av,
                "desc": "一级菜单 · 合集内含作品收藏 / 百看不厌 / 评分中心，可平铺或升主",
                "_rank": order_av.get("我的", 2),
            })
            av_items.append({
                "id": SUB_ROOT_ID, "name": "订阅中心", "original_name": "订阅中心",
                "rename_key": "订阅中心", "display_name": _mdn_av(vcfg, "订阅中心", "订阅中心"),
                "is_renamed": _mdn_av(vcfg, "订阅中心", "订阅中心") != "订阅中心",
                "group": "订阅中心", "kind": "一级主库",
                "count": int(_sub_work_cnt), "work_count": int(_sub_work_cnt),
                "sub_count": 0,
                "display_mode": "flat", "supports_dual_mode": False,
                "sublist_key": "", "is_promoted": False, "promoted_id": "",
                "visible": "订阅中心" not in hidden_av and SUB_ROOT_ID not in hidden_av,
                "desc": "AVDB 订阅已入库可播作品平铺直出（0 部自动隐藏）",
                "_rank": order_av.get("订阅中心", 3),
            })
            _co_dm = dmodes_av.get("自定义片单", "boxsets")
            av_items.append({
                "id": COL_ROOT_ID, "name": "自定义片单", "original_name": "自定义片单",
                "rename_key": "自定义片单", "display_name": _mdn_av(vcfg, "自定义片单", "自定义片单"),
                "is_renamed": _mdn_av(vcfg, "自定义片单", "自定义片单") != "自定义片单",
                "group": "自定义片单", "kind": "片单合集" if _co_dm == "boxsets" else "一级主库",
                "count": int(_co_sub_cnt), "work_count": int(_co_sub_cnt),
                "sub_count": int(_co_sub_cnt),
                "display_mode": _co_dm, "supports_dual_mode": True,
                "sublist_key": "my", "is_promoted": False, "promoted_id": "",
                "visible": "自定义片单" not in hidden_av and COL_ROOT_ID not in hidden_av,
                "desc": "一级菜单 · 存放 AV 自定义/智能片单（0 个自动在播放器隐藏）",
                "_rank": order_av.get("自定义片单", 4),
            })
            for idx, (gname, kids) in enumerate(AV_CATEGORY_TREE):
                cnt = int(_av_counts.get(gname) or 0)
                if cnt <= 0:
                    continue
                dm = dmodes_av.get(gname, "boxsets")
                sub_cnt = sum(
                    1 for k in kids
                    if int(_av_counts.get("日系 AV|zh" if (k == "中文字幕" and gname == "日系 AV") else k) or 0) > 0
                )
                av_items.append({
                    "id": f"av_grp_{idx:02d}", "name": gname, "original_name": gname,
                    "rename_key": gname, "display_name": _mdn_av(vcfg, gname, gname),
                    "is_renamed": _mdn_av(vcfg, gname, gname) != gname,
                    "group": "AV 一级主映射", "kind": "片单合集" if dm == "boxsets" else "一级主库",
                    "count": cnt, "work_count": cnt,
                    "sub_count": sub_cnt,
                    "display_mode": dm, "supports_dual_mode": True,
                    "sublist_key": f"av_grp_{idx:02d}", "is_promoted": False, "promoted_id": "",
                    "visible": gname not in hidden_av and f"av_grp_{idx:02d}" not in hidden_av,
                    "desc": "一级菜单 · 合集内含二级分类，可平铺或任一二级升为主映射",
                    "_rank": order_av.get(gname, 20 + idx),
                })
            _seen_av_disp = {it["name"] for it in av_items}
            for pid in promoted_av:
                pid_s = str(pid)
                if pid_s.startswith("av_cat_"):
                    try:
                        cidx = int(pid_s[len("av_cat_"):])
                        cname = AV_VIRTUAL_LIBRARIES[cidx]
                    except Exception:
                        continue
                    parent = next((g for g, kids in AV_CATEGORY_TREE if cname in kids), "AV")
                    cnt = int(_av_counts.get("日系 AV|zh" if cname == "中文字幕" else cname) or 0)
                    av_items.append({
                        "id": f"av_cat_{cidx:02d}", "name": cname, "original_name": cname,
                        "rename_key": f"av_cat_{cidx:02d}",
                        "display_name": _mdn_av(vcfg, f"av_cat_{cidx:02d}", cname),
                        "is_renamed": _mdn_av(vcfg, f"av_cat_{cidx:02d}", cname) != cname,
                        "group": "已升主映射", "kind": "二级升主", "count": cnt, "work_count": cnt,
                        "sub_count": 0, "display_mode": "flat", "supports_dual_mode": False,
                        "sublist_key": "", "is_promoted": True, "promoted_id": f"av_cat_{cidx:02d}",
                        "promoted_parent": parent,
                        "visible": f"av_cat_{cidx:02d}" not in hidden_av,
                        "desc": f"由「{parent}」二级分类升为主映射（随时可撤回）",
                        "_rank": order_av.get(f"av_cat_{cidx:02d}", order_av.get(parent, 20) + 0.5),
                    })
                elif pid_s in _non_cat_prom_map:
                    _bs = _non_cat_prom_map[pid_s]
                    _par = str(_bs.get("_promoted_parent") or "")
                    _bname = str(_bs.get("Name") or "")
                    _disp, _ = _promoted_disp_name(_par, _bname, _seen_av_disp)
                    _seen_av_disp.add(_disp)
                    _bcnt = int(_bs.get("ChildCount") or 0)
                    av_items.append({
                        "id": pid_s, "name": _disp, "original_name": _disp,
                        "rename_key": pid_s, "display_name": _mdn_av(vcfg, pid_s, _disp),
                        "is_renamed": _mdn_av(vcfg, pid_s, _disp) != _disp,
                        "group": "已升主映射", "kind": "二级升主", "count": _bcnt, "work_count": _bcnt,
                        "sub_count": 0, "display_mode": "flat", "supports_dual_mode": False,
                        "sublist_key": "", "is_promoted": True, "promoted_id": pid_s,
                        "promoted_parent": _par,
                        "visible": pid_s not in hidden_av and _bname not in hidden_av,
                        "desc": f"由「{_par}」合集升为主映射（随时可撤回）",
                        "_rank": order_av.get(pid_s, order_av.get(_bname, order_av.get(_par, 10) + 0.5)),
                    })
            av_items.sort(key=lambda x: x.pop("_rank"))
            for i, it in enumerate(av_items):
                it["position"] = i + 1
            return {
                "adult_mode": "av", "midnight_mode": "av_only", "kpi": kpi,
                "items": av_items, "order": vcfg.get("order") or [],
                "hidden": list(hidden_av), "granularity": str(vcfg.get("granularity") or "fine"),
                "display_modes": dmodes_av, "promoted_boxsets": promoted_av,
                "display_names": dict(vcfg.get("display_names") or {}),
            }
        # v3.5.56：统一与 mapping/sublists 相同的 emby_mode_override 上下文，
        # 让两侧 _root_boxsets 共享同一批热缓存，避免冷算两遍
        from ...db.session import reset_emby_mode_override, set_emby_mode_override
        _emby_mode_tok = set_emby_mode_override(
            {"all": "normal", "exclude": "living_room", "only": "midnight_only"}[amode])
        gran = str(vcfg.get("granularity") or "fine")
        top_sub_counts: Dict[str, int] = {}
        try:
            _wq = compute_watch_queue(s, adult_mode=amode)
            _queued_ids = set(bucket_ids(_wq, "queued"))
            cat_counts: Dict[str, int] = {}
            fine_counts: Dict[str, int] = {}
            for w in alive_all:
                cname = str(w.primary_category or "")
                cat_counts[cname] = cat_counts.get(cname, 0) + 1
                fname = work_fine_view_name(w)
                fine_counts[fname] = fine_counts.get(fname, 0) + 1
            _sid = get_server_id(s)
            my_sub_cnt = len(_root_boxsets(s, _sid, dead, COL_ROOT_ID) or [])
            sub_box_cnt = len(_root_boxsets(s, _sid, dead, SUB_ROOT_ID) or [])
            mid_box_cnt = len(_root_boxsets(s, _sid, dead, _cat_id("午夜剧场")) or [])
            cn_mov_box_cnt = len(_root_boxsets(s, _sid, dead, _fine_view_id("华语电影")) or [])
            for_mov_box_cnt = len(_root_boxsets(s, _sid, dead, _fine_view_id("外语电影")) or [])
            track_sub_cnt = len(_root_boxsets(s, _sid, dead, TRACK_ROOT_ID) or [])
            mine_sub_cnt = len(_root_boxsets(s, _sid, dead, MINE_ROOT_ID) or [])
            _watching_ids = set(bucket_ids(_wq, "watching"))
            _history_ids = set(_history_work_ids(s, dead, adult_mode=amode))
            track_work_cnt = len(_queued_ids | _watching_ids | _history_ids)
            _fav_ids = {w.work_id for w in _dyn_works(s, dead, "favorites", adult_mode=amode)}
            _rewatch_ids = {w.work_id for w in _dyn_works(s, dead, "rewatch", adult_mode=amode)}
            from ...emby_server.router import _rated_work_ids
            _rated_ids = set(_rated_work_ids(s, dead, adult_mode=amode))
            mine_work_cnt = len(_fav_ids | _rewatch_ids | _rated_ids)
            promoted_map = _promoted_boxset_map(s, _sid, dead, list(vcfg.get("promoted_boxsets") or []))
            sub_total = len(_sub_groups(s, adult_mode=amode).get("all") or [])
            if gran == "coarse":
                for grp in PRIMARY_TOP_GROUPS:
                    if grp != "午夜剧场":
                        top_sub_counts[grp] = len(_root_boxsets(s, _sid, dead, _top_group_id(grp)) or [])
        finally:
            reset_emby_mode_override(_emby_mode_tok)

    dmodes = dict(vcfg.get("display_modes") or DEFAULT_DISPLAY_MODES)
    promoted_ids = list(vcfg.get("promoted_boxsets") or [])

    track_dm = dmodes.get("追看", "boxsets")
    mine_dm = dmodes.get("我的", "boxsets")
    custom_dm = dmodes.get("自定义片单", "boxsets")
    sub_dm = dmodes.get("订阅中心", "boxsets")
    mid_dm = dmodes.get("午夜剧场", "boxsets")
    cn_dm = dmodes.get("华语电影", "flat")
    for_dm = dmodes.get("外语电影", "flat")

    # v2.3.53 默认主映射只有左侧一级菜单；二级收在各自一级合集内，可升主
    defaults = [
        {
            "name": "追看", "kind": "片单合集" if track_dm == "boxsets" else "一级主库",
            "count": int(track_work_cnt), "work_count": int(track_work_cnt),
            "sub_count": int(track_sub_cnt),
            "display_mode": track_dm, "supports_dual_mode": True, "sublist_key": "track",
            "is_promoted": False, "promoted_id": "",
            "desc": "一级菜单 · 合集内含观看中 / 待观看 / 观看历史，可平铺或任一二级升为主映射",
        },
        {
            "name": "我的", "kind": "片单合集" if mine_dm == "boxsets" else "一级主库",
            "count": int(mine_work_cnt), "work_count": int(mine_work_cnt),
            "sub_count": int(mine_sub_cnt),
            "display_mode": mine_dm, "supports_dual_mode": True, "sublist_key": "mine",
            "is_promoted": False, "promoted_id": "",
            "desc": "一级菜单 · 合集内含我的收藏 / 百看不厌 / 评分中心（人物收藏播放器隐藏），可平铺或升主",
        },
        {
            "name": "订阅中心", "kind": "片单合集" if sub_dm == "boxsets" else "一级主库",
            "count": int(sub_total), "work_count": int(sub_total), "sub_count": int(sub_box_cnt),
            "display_mode": sub_dm, "supports_dual_mode": True, "sublist_key": "subs",
            "is_promoted": False, "promoted_id": "",
            "desc": "一级菜单 · 合集内含今日更新 / 播出日历 / 状态分组，可切全部订阅平铺",
        },
        {
            "name": "自定义片单", "kind": "片单合集" if custom_dm == "boxsets" else "一级主库",
            "count": int(my_sub_cnt), "work_count": int(my_sub_cnt), "sub_count": int(my_sub_cnt),
            "display_mode": custom_dm, "supports_dual_mode": True, "sublist_key": "my",
            "is_promoted": False, "promoted_id": "",
            "desc": "一级菜单 · 只放自定义片单（智能规则 + 手动自定义），可平铺或任一项升为主映射",
        },
    ]

    # v2.5.83 待审核主映射平铺（0 隐藏）+ 午夜订阅平铺
    if amode == "only":
        for _x in defaults:
            if _x["name"] == "订阅中心":
                _x["display_mode"] = "flat"
                _x["kind"] = "一级主库"
                _x["desc"] = "午夜模式订阅平铺：午夜订阅直接平铺，不进分组/日历合集"
    _pending_cnt = sum(1 for w in alive_all
                       if getattr(w, "review_status", "") == "pending")
    if _pending_cnt > 0 and amode != "exclude":
        defaults.append({
            "name": "待审核", "kind": "一级主库",
            "count": int(_pending_cnt), "work_count": int(_pending_cnt),
            "sub_count": 0, "display_mode": "flat",
            "supports_dual_mode": False, "sublist_key": "",
            "is_promoted": False, "promoted_id": "",
            "desc": "低置信分类待审核平铺（0 部自动隐藏）",
        })
    if gran == "coarse":
        top_counts: Dict[str, int] = {g: 0 for g in PRIMARY_TOP_GROUPS}
        for c_name, c_cnt in cat_counts.items():
            tg = category_top_group(c_name)
            top_counts[tg] = top_counts.get(tg, 0) + c_cnt
        top_descs = {
            "电影": "一级大类 · 可平铺全部电影，或进库按大陆/港台/欧美/韩国/日本/东南亚/动画电影分子片单",
            "电视剧": "一级大类 · 可平铺全部剧集，或进库按大陆/港台/欧美/韩国/日本/东南亚分子片单",
            "动漫": "一级大类 · 可平铺，或进库按国漫/日漫分子片单（只算国漫+日漫）",
            "综艺": "一级大类 · 可平铺，或进库按地区分子片单",
            "纪录片": "一级大类 · 可平铺，或进库按地区分子片单（电影与剧集统一归口）",
            "演唱会": "一级大类 · 可平铺，或进库按地区分子片单",
            "儿童片": "一级大类 · 可平铺，或进库按地区分子片单",
            "午夜剧场": "隔离库（支持在片单合集与平铺大类间切换，下方可调子片单顺序）",
        }
        for grp in PRIMARY_TOP_GROUPS:
            gcnt = int(top_counts.get(grp, 0))
            if gcnt <= 0:
                continue
            is_mid = grp == "午夜剧场"
            dm = mid_dm if is_mid else dmodes.get(grp, "boxsets")
            if is_mid:
                sub_cnt = int(mid_box_cnt)
            else:
                sub_cnt = int(top_sub_counts.get(grp, 0))
            defaults.append({
                "name": grp,
                "kind": "片单合集" if dm == "boxsets" else "一级大类",
                "count": gcnt,
                "work_count": gcnt,
                "sub_count": int(sub_cnt),
                "display_mode": dm,
                "supports_dual_mode": True,
                "sublist_key": "midnight" if is_mid else TOP_GROUP_CONTAINER_KEYS.get(grp, ""),
                "is_promoted": False,
                "promoted_id": "",
                "desc": top_descs.get(grp, "一级分类媒体库"),
            })
    else:
        for _key, fname, _ctype, fdesc in FINE_VIEWS:
            fcnt = int(fine_counts.get(fname, 0))
            if fcnt <= 0:
                continue
            if fname == "午夜剧场":
                dm, dual, sk, sc = mid_dm, True, "midnight", mid_box_cnt
            elif fname == "外语电影":
                dm, dual, sk, sc = for_dm, True, "foreign_movies", for_mov_box_cnt
            elif fname == "华语电影":
                dm, dual, sk, sc = cn_dm, True, "chinese_movies", cn_mov_box_cnt
            else:
                dm, dual, sk, sc = "flat", False, "", 0
            defaults.append({
                "name": fname,
                "kind": "片单合集" if dm == "boxsets" else "一级主库",
                "count": fcnt,
                "work_count": fcnt,
                "sub_count": int(sc),
                "display_mode": dm,
                "supports_dual_mode": dual,
                "sublist_key": sk,
                "is_promoted": False,
                "promoted_id": "",
                "desc": fdesc,
            })

    seen_names = {x["name"] for x in defaults}
    for pid in promoted_ids:
        bs = promoted_map.get(pid)
        if not bs:
            continue
        parent = str(bs.get("_promoted_parent") or "")
        from ...emby_server.router import _promoted_disp_name
        disp_name, old_name = _promoted_disp_name(parent, bs["Name"], seen_names)
        if disp_name in seen_names:
            continue
        seen_names.add(disp_name)
        cnt = int(bs.get("ChildCount") or 0)
        defaults.append({
            "name": disp_name,
            "kind": "二级升主",
            "count": cnt,
            "work_count": cnt,
            "sub_count": 0,
            "display_mode": "flat",
            "supports_dual_mode": False,
            "sublist_key": "",
            "is_promoted": True,
            "promoted_id": pid,
            "promoted_parent": parent,
            "promoted_old_name": old_name,
            "desc": f"由「{parent or '自定义片单'}」二级子片单升为主映射独立展示（原合集内自动隐藏，进库直接平铺，随时可撤回）",
        })

    # 严格按当前三态视角过滤主映射条目：常规只留常规，午夜只留午夜（含午夜待观看/观看中），全库全部包含
    if amode == "exclude":
        defaults = [x for x in defaults if x["name"] != "午夜剧场" and x.get("promoted_parent") != "午夜剧场"]
    elif amode == "only":
        # 追看/我的升主项（百看不厌等午夜子集）与午夜升主项同口径显示，
        # 母一级隐藏不连带（v2.4.1）；订阅中心等非午夜母级升主仍隔离
        from ...emby_server.router import _promoted_in_midnight
        defaults = [x for x in defaults if x["name"] in ("追看", "我的", "订阅中心", "午夜剧场", "待审核")
                    or _promoted_in_midnight(x.get("promoted_parent"))]

    # 按左侧一级菜单分组与默认顺序：追看 → 我的 → 订阅中心 → 自定义片单 → 智能媒体库 → 已升主映射
    _sidebar_rank = {
        "追看": 1, "我的": 2, "订阅中心": 3, "自定义片单": 4,
        "电影": 5, "电视剧": 6, "动漫": 7, "综艺": 8, "纪录片": 9,
        "演唱会": 10, "儿童片": 11, "午夜剧场": 12, "待审核": 13,
    }
    _group_by_name = {
        "追看": "追看", "我的": "我的",
        "订阅中心": "订阅中心", "自定义片单": "自定义片单",
    }
    for _x in defaults:
        _x["group"] = "已升主映射" if _x.get("is_promoted") else _group_by_name.get(_x["name"], "智能媒体库")
    hidden_set = set(vcfg.get("hidden") or [])
    order_rank = {name: i for i, name in enumerate(vcfg.get("order") or [])}
    _default_rank = {x["name"]: _sidebar_rank.get(x["name"], 20 if not x.get("is_promoted") else 25)
                     for x in defaults}
    def _order_key(x):
        # 升主项顺序存稳定 promoted_id（rename_key），兼容旧存本名/旧前缀名；
        # 新升主未进顺序时紧跟母一级之后（v2.4.1）
        from ...emby_server.router import _mapping_order_rank
        _cands = [x.get("promoted_id"), x["name"], x.get("promoted_old_name")]
        return _mapping_order_rank(_cands, x.get("promoted_parent"), order_rank)
    defaults.sort(key=lambda x: (_order_key(x), _default_rank.get(x["name"], 20)))
    from ...db.session import mapping_display_name as _mdn
    for idx, it in enumerate(defaults):
        it["visible"] = not ({it["name"], it.get("promoted_old_name"), it.get("promoted_id")} & hidden_set)
        it["position"] = idx + 1
        it["rename_key"] = it["promoted_id"] if it.get("is_promoted") else it["name"]
        it["original_name"] = it["name"]
        it["display_name"] = _mdn(vcfg, it["rename_key"], it["name"])
        it["is_renamed"] = it["display_name"] != it["name"]
    return {
        "items": defaults,
        "order": vcfg.get("order") or [],
        "hidden": list(hidden_set),
        "midnight_mode": str(vcfg.get("midnight_mode") or "normal"),
        "adult_mode": amode,
        "granularity": gran,
        "display_modes": dmodes,
        "promoted_boxsets": promoted_ids,
        "display_names": dict(vcfg.get("display_names") or {}),
    }


@router.post("/settings/emby-views", dependencies=[Depends(require_api_auth)])
def save_emby_views_settings(body: EmbyViewsSettingsReq):
    # v2.5.48 模式切换提速：仅切 midnight_mode 时不失效响应缓存、不清
    # root_boxsets（旧实现每次切换清全档子片单缓存并重算 views，
    # 实测 1.2–5.2s 且前端 await 后才渲染）；映射本身未变，三档
    # 预热缓存继续可用。返回轻量结果，前端不依赖 items。
    _mode_only = (body.midnight_mode is not None and not body.reset
                  and body.order is None and body.hidden is None
                  and body.granularity is None and body.display_modes is None
                  and body.promoted_boxsets is None and body.display_names is None)
    if _mode_only:
        with Session() as s:
            save_emby_views_settings_dict(s, {
                "midnight_mode": body.midnight_mode,
                "adult_mode": str(body.adult_mode or "").strip().lower()})
        return {"ok": True, "midnight_mode": body.midnight_mode}
    invalidate_response_keys("emby-views:", "mapping-sublists:")  # 分级失效：只动相关键，不打穿 dashboard/历史
    from ...emby_server.router import clear_root_boxsets_cache

    with Session() as s:
        scope_amode = str(body.adult_mode or "").strip().lower()
        if body.reset:
            # v2.3.86 只重置当前模式那份映射，其他模式不动
            save_emby_views_settings_dict(s, {"_reset_mapping": True, "adult_mode": scope_amode})
        else:
            cur = get_emby_views_settings(s, mode=mapping_mode_for_adult(scope_amode))
            patch: Dict[str, Any] = {"adult_mode": scope_amode}
            if body.order is not None:
                patch["order"] = body.order
            if body.hidden is not None:
                patch["hidden"] = body.hidden
            if body.midnight_mode is not None:
                patch["midnight_mode"] = body.midnight_mode
            if body.granularity is not None:
                patch["granularity"] = body.granularity
            if body.display_modes is not None:
                patch["display_modes"] = body.display_modes
            if body.promoted_boxsets is not None:
                patch["promoted_boxsets"] = body.promoted_boxsets
            if body.display_names is not None:
                # 重名校验：按全库视角所有主映射项的最终显示名不得重复
                from ...db.session import mapping_display_name as _mdn2
                _merged = dict(cur.get("display_names") or {})
                for _k, _v in body.display_names.items():
                    if str(_v).strip():
                        _merged[str(_k).strip()] = str(_v).strip()[:40]
                    else:
                        _merged.pop(str(_k).strip(), None)
                _all_items = _read_emby_views_uncached(scope_amode if scope_amode in ("all", "exclude", "only", "av") else "all")["items"]
                _seen = {}
                for _it in _all_items:
                    _disp = _mdn2({"display_names": _merged}, _it["rename_key"], _it["original_name"])
                    if _disp in _seen:
                        raise HTTPException(status_code=400, detail=f"映射名称重复：「{_disp}」已用于「{_seen[_disp]}」，请换一个名称")
                    _seen[_disp] = _it["original_name"]
                patch["display_names"] = body.display_names
            save_emby_views_settings_dict(s, patch)
    clear_root_boxsets_cache()
    return read_emby_views_settings(adult_mode=str(body.adult_mode or ""))


@router.get("/mapping/sublists", dependencies=[Depends(require_api_auth)])
def get_all_mapping_sublists(adult_mode: str = Query(default="")):
    """片单合集容器：120s 响应缓存（SWR 单飞），映射/片单保存时失效对应键。"""
    return get_cached_json_response(
        f"mapping-sublists:{(adult_mode or '').strip().lower()}",
        lambda: _get_all_mapping_sublists_uncached(adult_mode),
        ttl=120.0,
    )


def _get_all_mapping_sublists_uncached(adult_mode: str = ""):
    """统一返回当前视角下生效的片单合集容器（常规排除午夜，午夜只留午夜，全库全部包含）。"""
    from ...emby_server.router import (
        USER_SMART_PREFIX, _parent_id_for_container_key,
        _promoted_parent_displayed, _root_boxsets_all_for_container,
    )

    _alive, _by_id, dead = get_alive_works_snapshot()
    amode_raw = str(adult_mode or "").strip().lower()
    _views_payload: Optional[Dict[str, Any]] = None
    if amode_raw in ("all", "exclude", "only"):
        _views_payload = _get_emby_views_payload_cached(amode_raw)
    with Session() as s:
        sid = get_server_id(s)
        vcfg = get_emby_views_settings(s, mode=mapping_mode_for_adult(adult_mode))
        mm = str(vcfg.get("midnight_mode") or "normal")
        amode = amode_raw
        if amode not in ("all", "exclude", "only", "av"):
            amode = "only" if mm == "midnight_only" else ("exclude" if mm == "living_room" else "all")
        if amode == "av":
            from ...domain.av.classifier import AV_CATEGORY_TREE, AV_VIRTUAL_LIBRARIES
            from ...infra.av_store import count_av_categories, get_av_display_settings
            from ...db.session import reset_emby_mode_override, set_emby_mode_override
            _av_hide = bool(get_av_display_settings(s).get("hide_censored_after_cracked"))
            _all_av_names = [g for g, _ in AV_CATEGORY_TREE] + [k for _, kids in AV_CATEGORY_TREE for k in kids]
            _av_counts = count_av_categories(
                s, _all_av_names, hide_censored_after_cracked=_av_hide, zh_sub_group="日系 AV", fold_series=True)
            promoted_av = set(vcfg.get("promoted_boxsets") or [])
            ss_av = vcfg.get("sublist_settings") or {}
            containers_av = []
            # 1. 追看 / 我的 / 自定义片单子片单容器（与常规同口径，支持显隐/排序/二级升主）
            _tok_sub_av = set_emby_mode_override("av_only")
            try:
                for _ckey, _cname, _cdesc in (
                    ("track", "追看", "追看合集内子片单编排（观看中 / 待观看 / 观看历史）"),
                    ("mine", "我的", "我的合集内子片单编排（作品收藏 / 百看不厌 / 评分中心）"),
                    ("my", "自定义片单", "AV 自定义/智能片单编排"),
                ):
                    _raw_bs = _root_boxsets_all_for_container(s, sid, dead, _ckey) or []
                    _cfg_c = ss_av.get(_ckey) or {}
                    _hset_c = set(_cfg_c.get("hidden") or [])
                    _items_c = []
                    for _bs in _raw_bs:
                        _bid = str(_bs.get("Id") or "")
                        _items_c.append({
                            "id": _bid, "name": str(_bs.get("Name") or ""),
                            "kind": "custom" if _ckey == "my" else "sublist",
                            "count": int(_bs.get("ChildCount") or 0),
                            "visible": _bid not in _hset_c and _bid not in promoted_av,
                            "deletable": False, "can_promote": True,
                            "promoted": _bid in promoted_av,
                        })
                    containers_av.append({
                        "key": _ckey, "name": _cname, "active": True, "visible": True,
                        "desc": _cdesc, "count": len(_items_c),
                        "items": _items_c,
                    })
            finally:
                reset_emby_mode_override(_tok_sub_av)
            # 2. AV 6 大分类子列表容器
            for idx, (gname, kids) in enumerate(AV_CATEGORY_TREE):
                ckey = f"av_grp_{idx:02d}"
                if int(_av_counts.get(gname) or 0) <= 0:
                    continue
                cfg = ss_av.get(ckey) or {}
                hset = set(cfg.get("hidden") or [])
                order_list = list(cfg.get("order") or [])
                rank = {x: i for i, x in enumerate(order_list)}
                items_av = []
                for kname in kids:
                    cnt = int(_av_counts.get("日系 AV|zh" if (kname == "中文字幕" and gname == "日系 AV") else kname) or 0)
                    if cnt <= 0:
                        continue
                    cid = f"av_cat_{AV_VIRTUAL_LIBRARIES.index(kname):02d}"
                    items_av.append({
                        "id": cid, "name": kname, "kind": "sublist", "count": cnt,
                        "visible": cid not in hset and cid not in promoted_av,
                        "deletable": False, "can_promote": True,
                        "promoted": cid in promoted_av,
                        "_rank": rank.get(cid, 99),
                    })
                items_av.sort(key=lambda x: x.pop("_rank"))
                containers_av.append({
                    "key": ckey, "name": gname, "active": True, "visible": True,
                    "desc": "AV 一级合集内二级分类编排", "count": len(items_av),
                    "items": items_av,
                })
            return {"containers": containers_av}
        if _views_payload is None:
            _views_payload = _get_emby_views_payload_cached(amode)
        promoted_set = set(vcfg.get("promoted_boxsets") or [])
        my_hidden = set(get_collections_hidden(s, mode=amode))
        ss_all = vcfg.get("sublist_settings") or {}

        # v2.3.106 老板定：一级菜单按主映射顺序都显示在片单合集编排里，
        # 每一级都可设置子菜单。容器直接按当前模式主映射一级顺序生成
        # （午夜模式含追看/我的/午夜剧场，不再只给午夜剧场一个容器，
        # 否则点追看/我的「子片单」会跳到不存在的容器显示暂无子片单）。
        # 取数临时切到所选模式生效口径：全库编辑时「我的」含收藏/百看
        # 不厌/评分中心，不被当前全局午夜模式过滤只剩百看不厌。
        from ...db.session import reset_emby_mode_override, set_emby_mode_override
        _token = set_emby_mode_override(
            {"all": "normal", "exclude": "living_room", "only": "midnight_only"}[amode])
        try:
            defs = []
            _seen_ckeys = set()
            for _it in (_views_payload or {}).get("items") or []:
                ckey = str(_it.get("sublist_key") or "")
                if not ckey or ckey in _seen_ckeys:
                    continue
                _seen_ckeys.add(ckey)
                defs.append((
                    ckey,
                    str(_it.get("display_name") or _it.get("name") or ckey),
                    str(_it.get("display_mode") or "") == "boxsets",
                    str(_it.get("desc") or ""),
                    bool(_it.get("visible", True)),
                ))
                if ckey == "subs" and "calendar" not in _seen_ckeys:
                    _seen_ckeys.add("calendar")
                    defs.append(("calendar", "播出日历", True,
                                 "周一到周日 7 天追更日历子片单编排", True))

            # v2.3.107 老板定：子片单编排页签按左侧栏顺序显示，
            # 不跟保存的主映射顺序（订阅中心曾被排到追看/我的前面）。
            _sidebar_tab_rank = {
                "track": 1, "mine": 2, "subs": 3, "calendar": 4, "my": 5,
                "chinese_movies": 6, "foreign_movies": 7,
                "top_movie": 6, "top_tv": 7, "top_anime": 8, "top_variety": 9,
                "top_doc": 10, "top_concert": 11, "top_kids": 12, "midnight": 13,
            }
            defs.sort(key=lambda d: _sidebar_tab_rank.get(d[0], 99))

            containers = []
            for ckey, cname, is_active, cdesc, cvisible in defs:
                raw_list = _root_boxsets_all_for_container(s, sid, dead, ckey) or []
                hset = my_hidden if ckey == "my" else set(((ss_all.get(ckey) or {}).get("hidden")) or [])
                promoted_visible = set(((ss_all.get(ckey) or {}).get("promoted_visible")) or [])
                parent_displayed = _promoted_parent_displayed(
                    _parent_id_for_container_key(ckey), vcfg)
                items = []
                for it in raw_list:
                    iid = str(it["Id"])
                    if iid.startswith("col_"):
                        kind, deletable = "custom", ckey == "my"
                    elif iid.startswith(USER_SMART_PREFIX):
                        kind, deletable = "smart_rule", ckey == "my"
                    else:
                        kind, deletable = "sublist", False
                    items.append({
                        "id": iid,
                        "name": it["Name"],
                        "kind": kind,
                        "count": int(it.get("ChildCount") or 0),
                        "visible": iid not in hset and not (
                            iid in promoted_set and parent_displayed
                            and iid not in promoted_visible),
                        "deletable": deletable,
                        "can_promote": True,
                        "promoted": iid in promoted_set,
                    })
                containers.append({
                    "key": ckey,
                    "name": cname,
                    "active": bool(is_active),
                    "visible": bool(cvisible),
                    "desc": cdesc,
                    "count": len(items),
                    "items": items,
                })
        finally:
            reset_emby_mode_override(_token)
    return {"containers": containers}


@router.post("/mapping/sublists/{container_key}", dependencies=[Depends(require_api_auth)])
def save_mapping_sublist(container_key: str, body: SublistSaveReq):
    """保存指定合集容器（我的片单/午夜剧场/订阅中心/播出日历/外语电影/华语电影）的内部子片单排序与显隐。"""
    from ...emby_server.router import clear_root_boxsets_cache

    ckey = str(container_key or "").strip()
    if ckey != "my" and ckey not in VALID_SUBLIST_CONTAINERS and not ckey.startswith("av_grp_"):
        raise HTTPException(status_code=400, detail=f"unknown container_key: {ckey}")
    clean_order = list(dict.fromkeys(str(x).strip() for x in body.order if str(x).strip()))
    clean_hidden = list(dict.fromkeys(str(x).strip() for x in body.hidden if str(x).strip()))
    invalidate_response_keys("mapping-sublists:", "emby-views:")  # 分级失效：只动相关键，不打穿 dashboard/历史
    with Session() as s:
        vcfg = get_emby_views_settings(s, mode=mapping_mode_for_adult(body.adult_mode))
        promoted_set = set(vcfg.get("promoted_boxsets") or [])
        # 编排页手动把升主项设为显示即覆盖默认去重；设隐藏则恢复默认。
        promoted_visible = [x for x in clean_order
                            if x in promoted_set and x not in clean_hidden]
        if ckey == "my":
            save_collections_order(s, clean_order, clean_hidden, mode=body.adult_mode)
        save_emby_views_settings_dict(s, {"sublist_settings": {ckey: {
            "order": clean_order, "hidden": clean_hidden,
            "promoted_visible": promoted_visible, "order_manual": True}},
            "adult_mode": body.adult_mode})
    clear_root_boxsets_cache()
    return {"ok": True, "container_key": ckey, "order": clean_order, "hidden": clean_hidden}


@router.post("/mapping/promote-boxset", dependencies=[Depends(require_api_auth)])
def toggle_promote_boxset(body: PromoteBoxsetReq):
    """将任意合集二级子片单一键升为主映射首页独立入口，或撤回至原合集内。"""
    from ...emby_server.router import clear_root_boxsets_cache

    bid = str(body.boxset_id or "").strip()
    if not bid:
        raise HTTPException(status_code=400, detail="boxset_id required")
    invalidate_response_keys("emby-views:", "mapping-sublists:")  # 分级失效：只动相关键，不打穿 dashboard/历史
    with Session() as s:
        vcfg = get_emby_views_settings(s, mode=mapping_mode_for_adult(body.adult_mode))
        cur = list(vcfg.get("promoted_boxsets") or [])
        if body.promoted:
            if bid not in cur:
                cur.append(bid)
        else:
            cur = [x for x in cur if x != bid]
        _ss = {k: dict(v or {}) for k, v in (vcfg.get("sublist_settings") or {}).items()}
        for _v in _ss.values():
            _v["promoted_visible"] = [x for x in (_v.get("promoted_visible") or []) if x != bid]
        _patch = {"promoted_boxsets": cur, "sublist_settings": _ss,
                  "adult_mode": body.adult_mode}
        if body.promoted:
            # 升主即补进主映射顺序（稳定 ID），保存/刷新不丢位置（v2.4.1）
            _order = list(vcfg.get("order") or [])
            if bid not in _order:
                _order.append(bid)
                _patch["order"] = _order
        save_emby_views_settings_dict(s, _patch)
    clear_root_boxsets_cache()
    # views 必须回 dict（此前回 Response 被序列化成嵌套 body 字符串，前端解析不到
    # items，撤回后列表不刷新、要手动刷新）；算完顺手预热响应缓存免下一次冷重算
    views = _read_emby_views_uncached(str(body.adult_mode or ""))
    try:
        from ...services.perf_cache import prime_cached_json_response
        prime_cached_json_response(
            f"emby-views:{str(body.adult_mode or '').strip().lower()}", views)
    except Exception:
        pass
    return {
        "ok": True,
        "boxset_id": bid,
        "promoted": bool(body.promoted),
        "views": views,
        "sublists": _get_all_mapping_sublists_uncached(adult_mode=str(body.adult_mode or "")),
    }


@router.post("/lookup/batch", dependencies=[Depends(require_admin)])
def lookup_batch(body: LookupBatchReq):
    """预留给 MpTtdLink Shadow Mode 的只读批量存在性查询。"""
    tids = [str(x).strip() for x in body.tmdb_ids if str(x).strip()]
    if not tids:
        return {"found": {}}
    with Session() as s:
        rows = s.scalars(select(Work).where(Work.tmdb_id.in_(tids), Work.merged_into_work_id.is_(None))).all()
        out = {
            w.tmdb_id: {
                "work_id": str(w.work_id),
                "media_type": w.media_type,
                "title": w.canonical_title,
                "asset_status": w.asset_status,
                "episode_count": w.episode_count,
                "best_quality": w.best_quality,
            }
            for w in rows
        }
    return {"found": out}


# v2.5.48 阶段 2：预热回调注册（perf_cache 不再反向 import 本模块）。
class _WarmRequest:
    """预热 dashboard 用的最小请求替身：内网可信标记与真实内网首访一致。"""
    client = type("_C", (), {"host": "127.0.0.1"})()
    headers: Dict[str, str] = {}
    query_params: Dict[str, str] = {}


# 与真实 HTTP 请求解析后一致的 list_works 全参默认值（预热直调用）
_WORKS_WARM_KW = dict(
    q="", media_type="", category="", sub_group="", region="", decade="",
    midnight_tier="", midnight_region="", only_4k=False, quality_tier="",
    only_anim=False, exclude_anim=False, min_rating=None,
    smart_playlist_id="", personal_tag="", pinned_only=False,
    min_personal_rating=None, min_rewatch=None, favorite_only=False,
    played_filter="", collection_id="", person_name="", stale_only=False,
    hide_adult=False)


class _WarmRequestUntrusted:
    """非可信网段首访的 dashboard 缓存键变体（trusted_network=False）。"""
    client = type("_C", (), {"host": "203.0.113.1"})()
    headers: Dict[str, str] = {}
    query_params: Dict[str, str] = {}


def _warm_routes_caches() -> None:
    # v2.5.85 首屏/切模式优先：先把三档 dashboard（可信+非可信两键）
    # 与前端真实首屏 works 参数（featured/48，午夜 adult=only 无分类参）
    # 全部热完，再热映射/订阅/历史。旧实现 works 用默认 recent/36 且
    # 排在三档映射之后（实测整轮约 13s），前端首屏永远命不中预热。
    for _amode in ("exclude", "all", "only", "av"):
        get_cached_json_response(
            f"dashboard:{_amode}:True",
            lambda _a=_amode: _dashboard_uncached(_a, _WarmRequest()))
        get_cached_json_response(
            f"dashboard:{_amode}:False",
            lambda _a=_amode: _dashboard_uncached(_a, _WarmRequestUntrusted()))
        try:
            # 必须传全参：直调时未传参数是 Query 默认对象，缓存键与
            # 真实 HTTP 请求（FastAPI 已解析为实际值）对不上且 q.strip
            # 会抛错被吞——旧预热因此从未真正热过 works（v2.5.85 实测抓到）
            list_works(**_WORKS_WARM_KW, page=1, page_size=48,
                       sort_by="recent", sort_order="desc",
                       adult_mode=_amode)
        except Exception:
            pass
    for _amode in ("exclude", "all", "only", "av"):
        get_cached_json_response(
            f"emby-views:{_amode}",
            lambda _a=_amode: _read_emby_views_uncached(_a),
            ttl=120.0,
        )
        get_all_mapping_sublists(adult_mode=_amode)
        get_cached_json_response(
            f"mp-subs:{_amode}",
            lambda _a=_amode: _list_mp_subscriptions_uncached(_a))
    try:  # 首页焦点横幅候选池（前端 initHomeHero 真实参数）
        list_works(**_WORKS_WARM_KW, page=1, page_size=24,
                   sort_by="rating", sort_order="desc",
                   hide_adult=True, adult_mode="exclude")
    except Exception:
        pass
    get_history_entries_cached(_build_watch_history_entries)


class SpaceLockIn(BaseModel):
    password: Optional[str] = None
    login_alias: Optional[str] = None
    clear_password: bool = False
    clear_alias: bool = False


@router.get("/space-locks", dependencies=[Depends(require_admin)])
def get_space_locks():
    """V3 三空间独立加锁与自定义路径状态（常规 / 午夜 / AV）。"""
    from ...domain.types import Space
    from ...gateway.emby.full_deprecation import load_space_route_config
    from ...infra.auth_store import ensure_super_grants
    from ...models.schema import UserModeGrant
    from ...services.users import ensure_admin

    rcfg = load_space_route_config()
    with Session() as s:
        admin = ensure_admin(s)
        ensure_super_grants(s, admin)
        s.commit()
        items = []
        for sp in (Space.REGULAR, Space.MIDNIGHT, Space.AV):
            g = s.get(UserModeGrant, (admin.user_id, sp.value))
            items.append({
                "space": sp.value,
                "has_grant": bool(g and g.revoked_at is None),
                "has_space_password": bool(g and g.space_password_hash),
                "login_alias": (g.login_alias if g else None),
                "custom_path_slug": rcfg.custom_slugs.get(sp),
                "hide_default_slug": sp in rcfg.hide_default_for,
                "space_permission_version": int(g.space_permission_version or 1) if g else 1,
            })
        return {"username": admin.username, "spaces": items}


@router.post("/space-locks/{space}", dependencies=[Depends(require_admin)])
def update_space_lock(space: str, body: SpaceLockIn):
    """V3 设置/修改/清除指定空间的独立密码与登录别名（改锁只踢本空间旧会话，不踢客厅常规服）。"""
    from ...domain.types import Space
    from ...infra.auth_store import ensure_super_grants, set_space_lock
    from ...services.users import ensure_admin

    try:
        sp = Space(space.strip().lower())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="非法空间，仅支持 regular / midnight / av") from exc
    with Session() as s:
        admin = ensure_admin(s)
        ensure_super_grants(s, admin)
        try:
            g = set_space_lock(
                s,
                admin.user_id,
                sp,
                password=body.password,
                login_alias=body.login_alias,
                clear_password=body.clear_password,
                clear_alias=body.clear_alias,
                revoke_existing=True,
            )
            s.commit()
        except ValueError as exc:
            s.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "space": sp.value,
            "has_space_password": bool(g.space_password_hash),
            "login_alias": g.login_alias,
            "space_permission_version": int(g.space_permission_version or 1),
        }


# ---------------------------------------------------------------------------
# V3.1 多源角色校准、飞牛 AV 可更换基本盘、115 仅记账导入与可撤销复核台 API
# ---------------------------------------------------------------------------
class SourceRoleUpdateIn(BaseModel):
    role: Optional[str] = None
    default_sync_domain: Optional[str] = None
    enabled: Optional[bool] = None
    scan_enabled: Optional[bool] = None
    playback_enabled: Optional[bool] = None
    is_default_base: Optional[bool] = None


class SourceCalibrateIn(BaseModel):
    dry_run: bool = True


class AvBaseSwapIn(BaseModel):
    new_source_id: str
    old_source_id: Optional[str] = None


class AvLedgerImportIn(BaseModel):
    manifest_text: str
    fmt: str = "auto"
    source_name: str = "115 AV 记账索引"
    library_name: str = "115索引"
    dry_run: bool = False


class ReviewConfirmIn(BaseModel):
    space: str  # regular | midnight | av
    category: str = ""
    note: str = ""


@router.get("/sources/roles", dependencies=[Depends(require_api_auth)])
def list_source_roles():
    """V3.1 完整来源能力矩阵（按基本盘 / 供源池 / 记账索引 / 外部集成四角色呈现）。"""
    with Session() as s:
        rows = s.scalars(select(Source).order_by(Source.created_at)).all()
        rows = sorted(rows, key=provider_sort_key)
        items = []
        for r in rows:
            cfg = r.config_json if isinstance(r.config_json, dict) else {}
            items.append({
                "source_id": str(r.source_id),
                "name": str(r.name or ""),
                "custom_name": display_source_name(r),
                "kind": str(r.kind or ""),
                "role": str(r.role or "owned_media"),
                "default_sync_domain": str(r.default_sync_domain or "film"),
                "enabled": bool(r.enabled),
                "scan_enabled": bool(getattr(r, "scan_enabled", True)),
                "playback_enabled": bool(getattr(r, "playback_enabled", True)),
                "is_default_base": bool(getattr(r, "is_default_base", False)),
                "health_status": str(r.health_status or "unknown"),
                "progress_sync": progress_sync_enabled(r),
                "provider_priority": int(cfg.get("provider_priority", 100) or 100),
                "last_success_at": r.last_success_at.isoformat() if r.last_success_at else None,
                "last_error": str(r.last_error or ""),
            })
        return {"total": len(items), "items": items}


@router.post("/sources/{source_id}/role", dependencies=[Depends(require_admin)])
def update_source_role(source_id: str, body: SourceRoleUpdateIn):
    """V3.1 单独配置来源角色、采集大域与扫描/播放能力（强制 MP 与记账索引不可播）。"""
    from ...domain.types import SourceRole, SyncDomain

    try:
        sid = uuid.UUID(source_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="非法 source_id") from exc

    with Session() as s:
        src = s.get(Source, sid)
        if src is None:
            raise HTTPException(status_code=404, detail="来源不存在")
        if body.role is not None:
            try:
                src.role = SourceRole(body.role.strip().lower()).value
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="非法角色，仅支持 owned_media/provider_stream/ledger_index/integration") from exc
        if body.default_sync_domain is not None:
            try:
                src.default_sync_domain = SyncDomain(body.default_sync_domain.strip().lower()).value
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="非法采集大域，仅支持 film/av/ignore") from exc
        if body.enabled is not None:
            src.enabled = bool(body.enabled)
        if body.scan_enabled is not None:
            src.scan_enabled = bool(body.scan_enabled)
        if body.playback_enabled is not None:
            src.playback_enabled = bool(body.playback_enabled)
        if body.is_default_base is not None:
            src.is_default_base = bool(body.is_default_base)

        if body.role is not None or body.default_sync_domain is not None or body.enabled is not None:
            _cfg_lock = dict(src.config_json or {})
            _cfg_lock["manual_role_locked"] = True
            src.config_json = _cfg_lock

        # 同步 Emby 来源 kind 与默认基本盘切换语义（支持卡片行内把任意外部 Emby 切为常规/AV 基本盘或供源池）
        swap_info = None
        if src.role == SourceRole.INTEGRATION.value:
            src.scan_enabled = False
            src.playback_enabled = False
            src.is_default_base = False
        elif src.role == SourceRole.LEDGER_INDEX.value:
            src.playback_enabled = False
            src.is_default_base = False
        elif src.role == SourceRole.PROVIDER_STREAM.value:
            if src.kind == "emby":
                src.kind = "emby_provider"
            src.scan_enabled = False
            src.is_default_base = False
            if body.enabled is not None:
                src.playback_enabled = bool(src.enabled)
                cfg = dict(src.config_json or {})
                cfg["provider_enabled"] = bool(src.enabled)
                if src.enabled and cfg.get("v31_disabled_reason") == "pornemby_phase1_default_off":
                    cfg["pornemby_phase2_explicit_enable"] = True
                src.config_json = cfg
        elif src.role == SourceRole.OWNED_MEDIA.value:
            if src.kind in ("emby_provider", "emby_favorites"):
                src.kind = "emby"
            src.scan_enabled = bool(src.enabled)
            src.playback_enabled = bool(src.enabled)
            if body.is_default_base:
                if src.default_sync_domain == SyncDomain.AV.value:
                    from ...infra.av_store import swap_av_base_source
                    swap_info = swap_av_base_source(s, new_source_id=src.source_id)
                else:
                    for other in s.scalars(
                        select(Source).where(
                            Source.default_sync_domain == SyncDomain.FILM.value,
                            Source.role == SourceRole.OWNED_MEDIA.value,
                            Source.is_default_base.is_(True),
                        )
                    ).all():
                        if other.source_id != src.source_id:
                            other.is_default_base = False
                    src.is_default_base = True

        s.commit()
        clear_resolve_cache()
        invalidate_response_keys("dashboard:")
        return {
            "ok": True,
            "source_id": str(src.source_id),
            "kind": src.kind,
            "role": src.role,
            "default_sync_domain": src.default_sync_domain,
            "enabled": src.enabled,
            "scan_enabled": src.scan_enabled,
            "playback_enabled": src.playback_enabled,
            "is_default_base": src.is_default_base,
            "swap_info": swap_info,
        }


@router.post("/sources/calibrate", dependencies=[Depends(require_admin)])
def run_sources_calibration(body: SourceCalibrateIn):
    """V3.1 来源角色批量校准（支持 dry_run 预览与实写，校准 MP 集成源与默认关闭外部 Porn）。"""
    from ...infra.source_calibrator import calibrate_sources

    with Session() as s:
        res = calibrate_sources(s, dry_run=bool(body.dry_run))
        if not body.dry_run:
            s.commit()
            invalidate_response_keys("dashboard:")
        return res


@router.post("/sources/av-base/swap", dependencies=[Depends(require_admin)])
def swap_av_base(body: AvBaseSwapIn):
    """V3.1 可更换 AV 基本盘（飞牛 AV A -> B 零丢账、零重置个人状态）。"""
    from ...infra.av_store import swap_av_base_source

    try:
        new_id = uuid.UUID(body.new_source_id)
        old_id = uuid.UUID(body.old_source_id) if body.old_source_id else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="非法 source_id") from exc

    with Session() as s:
        try:
            res = swap_av_base_source(s, new_source_id=new_id, old_source_id=old_id)
            s.commit()
        except ValueError as exc:
            s.rollback()
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        invalidate_all_read_caches()
        return {"ok": True, **res}


@router.post("/av/import-ledger", dependencies=[Depends(require_admin)])
def import_av_ledger(body: AvLedgerImportIn):
    """V3.1 115 / 本地清单批量导入 AV 独立账本（只记账标橙，绝不标可播）。"""
    from ...adapters.av_pipeline.ledger_importer import import_av_ledger_manifest

    with Session() as s:
        res = import_av_ledger_manifest(
            s,
            body.manifest_text,
            fmt=body.fmt,
            source_name=body.source_name,
            library_name=body.library_name,
            dry_run=bool(body.dry_run),
        )
        if not body.dry_run:
            s.commit()
            invalidate_all_read_caches()
        return res


@router.get("/review-queue", dependencies=[Depends(require_api_auth)])
def list_review_queue(
    limit: int = Query(default=60, ge=1, le=200),
    adult_mode: str = Query(default=""),
):
    """V3.1/V3.4.1 边界灰区与 AV 分类复核台（支持按空间分轨过滤，常规不泄敏感灰区）。"""
    from ...models.schema import AvWorkMeta, ClassificationDecision

    amode = str(adult_mode or "").strip().lower()
    if amode:
        enforce_web_space_access(amode)

    with Session() as s:
        # 常规空间纯净视角：直接返回空队列与 0 计数，绝不泄露午夜或 AV 待审核敏感信息
        if amode == "exclude":
            return {
                "counts": {"pending_total": 0, "midnight_grey_total": 0, "av_pending_total": 0},
                "items": [],
            }
        # 统一与 dashboard / 侧栏活跃库同口径，不捞出已隐藏初始源的旧数据
        works = _alive_works_list(s)
        works.sort(key=lambda x: x.updated_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        items = []
        counts = {"pending_total": 0, "midnight_grey_total": 0, "av_pending_total": 0}
        for w in works:
            is_av_w = str(w.classification_state or "") == "av" or str(w.primary_category or "") == "AV"
            is_pending = (str(w.review_status or "") == "pending")
            is_mid_grey = (
                (not is_av_w)
                and (str(w.classification_state or "") == "midnight" or str(w.primary_category or "") == "午夜剧场")
                and not (w.tmdb_id or "").strip()
                and not (w.douban_id or "").strip()
                and not bool(w.category_locked)
            )
            if not is_pending and not is_mid_grey:
                continue
            if is_av_w:
                counts["av_pending_total"] += 1
            else:
                counts["midnight_grey_total"] += 1
            counts["pending_total"] += 1
            if amode == "only" and is_av_w:
                continue
            if amode == "av" and not is_av_w:
                continue
            if len(items) < limit:
                avm = s.get(AvWorkMeta, w.work_id)
                last_dec = s.scalar(
                    select(ClassificationDecision)
                    .where(ClassificationDecision.work_id == w.work_id)
                    .order_by(ClassificationDecision.created_at.desc())
                )
                items.append({
                    "work_id": str(w.work_id),
                    "title": w.canonical_title,
                    "year": w.year,
                    "media_type": w.media_type,
                    "classification_state": w.classification_state,
                    "primary_category": w.primary_category,
                    "review_status": w.review_status,
                    "asset_status": w.asset_status,
                    "tmdb_id": w.tmdb_id or "",
                    "douban_id": w.douban_id or "",
                    "reason": "av_low_confidence" if str(w.classification_state or "") == "av" else (
                        "midnight_no_official_id" if is_mid_grey else "legacy_pending_review"
                    ),
                    "av_meta": ({
                        "canonical_code": avm.canonical_code,
                        "primary_av_category": avm.primary_av_category,
                        "av_tags": avm.av_tags or [],
                        "is_playable": bool(avm.is_playable),
                    } if avm else None),
                    "can_undo": bool(last_dec and last_dec.decision_status == "confirmed" and last_dec.previous_space),
                })
        return {"counts": counts, "items": items}


@router.post("/review-queue/{work_id}/confirm", dependencies=[Depends(require_admin)])
def confirm_review_item(work_id: str, body: ReviewConfirmIn):
    """V3.1 复核确认（强制执行 L0 安全域边界：AV 域作品严禁被移入常规/午夜，记录完整可撤销审计）。"""
    from ...domain.av.classifier import resolve_space_and_category
    from ...domain.types import Space, SyncDomain
    from ...models.schema import AvWorkMeta, ClassificationDecision

    try:
        wid = uuid.UUID(work_id)
        target_space = Space(body.space.strip().lower())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="非法 work_id 或 space（仅支持 regular/midnight/av）") from exc

    with Session() as s:
        w = s.get(Work, wid)
        if w is None:
            raise HTTPException(status_code=404, detail="作品不存在")
        avm = s.get(AvWorkMeta, wid)
        src_domain = SyncDomain.AV if (avm is not None or str(w.classification_state or "") == "av") else SyncDomain.FILM
        cur_space = (
            Space.AV if str(w.classification_state or "") == "av"
            else (Space.MIDNIGHT if str(w.classification_state or "") == "midnight" else Space.REGULAR)
        )
        decision = resolve_space_and_category(
            source_sync_domain=src_domain,
            current_space=cur_space,
            auto_space=cur_space,
            auto_category=w.primary_category,
            manual_locked=True,
            locked_space=target_space,
            locked_category=body.category.strip(),
        )
        if decision.conflict_pending:
            s.add(
                ClassificationDecision(
                    work_id=wid,
                    space=Space.AV.value,
                    source_kind="manual_single",
                    category=w.primary_category,
                    confidence=1.0,
                    evidence_json={"attempted_space": target_space.value, "reason": decision.conflict_reason},
                    locked=False,
                    decision_status="conflict_pending",
                    previous_space=cur_space.value,
                    previous_category=w.primary_category,
                    reviewed_by="admin",
                )
            )
            s.commit()
            raise HTTPException(status_code=400, detail="L0 安全域拦截：AV 域作品禁止移入常规或午夜空间")

        prev_space = cur_space.value
        prev_cat = str(w.primary_category or "")
        w.classification_state = "normal" if target_space == Space.REGULAR else target_space.value
        if target_space == Space.MIDNIGHT:
            w.primary_category = body.category.strip() or "午夜剧场"
        elif target_space == Space.AV:
            w.primary_category = "AV"
            if avm is not None and body.category.strip():
                avm.primary_av_category = body.category.strip()
        elif body.category.strip():
            w.primary_category = body.category.strip()
        elif w.primary_category == "午夜剧场":
            w.primary_category = "电影"
        w.category_locked = True
        w.review_status = "confirmed"

        s.add(
            ClassificationDecision(
                work_id=wid,
                space=target_space.value,
                source_kind="manual_single",
                category=body.category.strip() or w.primary_category,
                confidence=1.0,
                evidence_json={"note": body.note.strip()},
                locked=True,
                decision_status="confirmed",
                previous_space=prev_space,
                previous_category=prev_cat,
                reviewed_by="admin",
            )
        )
        s.commit()
        invalidate_all_read_caches()
        return {
            "ok": True,
            "work_id": str(wid),
            "space": target_space.value,
            "primary_category": w.primary_category,
            "previous_space": prev_space,
            "previous_category": prev_cat,
        }


@router.post("/review-queue/{work_id}/undo", dependencies=[Depends(require_admin)])
def undo_review_item(work_id: str):
    """V3.1 撤销最近一次人工复核确认，恢复原空间与分类并回到待复核状态（P2-5）。"""
    from ...models.schema import ClassificationDecision

    try:
        wid = uuid.UUID(work_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="非法 work_id") from exc

    with Session() as s:
        w = s.get(Work, wid)
        if w is None:
            raise HTTPException(status_code=404, detail="作品不存在")
        last_dec = s.scalar(
            select(ClassificationDecision)
            .where(
                ClassificationDecision.work_id == wid,
                ClassificationDecision.decision_status == "confirmed",
            )
            .order_by(ClassificationDecision.created_at.desc())
        )
        if last_dec is None or not last_dec.previous_space:
            raise HTTPException(status_code=404, detail="无可撤销的复核记录")
        w.classification_state = "normal" if last_dec.previous_space == "regular" else last_dec.previous_space
        if last_dec.previous_category:
            w.primary_category = last_dec.previous_category
        w.category_locked = False
        w.review_status = "pending"
        last_dec.decision_status = "undone"
        s.commit()
        invalidate_all_read_caches()
        return {
            "ok": True,
            "work_id": str(wid),
            "restored_space": last_dec.previous_space,
            "restored_category": w.primary_category,
        }


# ---------------------------------------------------------------------------
# V3.2 AVDB 订阅中心 HTTP+OAuth2 集成 API（AV 独立域专属，与 MoviePilot 双轨隔离）
# ---------------------------------------------------------------------------
class AvdbConfigIn(BaseModel):
    base_url: str
    username: str
    password: Optional[str] = None
    enabled: bool = True
    test_login: bool = True


class AvdbPushSubIn(BaseModel):
    number: str
    movie_id: str = ""
    title: str = ""
    require_cnsub: bool = True
    uncensored_mode: Optional[str] = None


class AvdbPushActorSubIn(BaseModel):
    actor_name: str
    actor_id: str = ""
    avatar_url: str = ""
    require_cnsub: bool = True
    uncensored_mode: Optional[str] = "allow"
    mode: str = "priority"


class AvDisplaySettingsIn(BaseModel):
    hide_censored_after_cracked: Optional[bool] = None
    poster_layout_mode: Optional[str] = None
    landscape_ratio: Optional[str] = None
    category_overrides: Optional[Dict[str, str]] = None


@router.get("/settings/av-display", dependencies=[Depends(require_api_auth)])
def get_av_display_cfg():
    from ...infra.av_store import get_av_display_settings
    with Session() as s:
        return get_av_display_settings(s)


@router.post("/settings/av-display", dependencies=[Depends(require_admin)])
def update_av_display_cfg(body: AvDisplaySettingsIn):
    from ...infra.av_store import save_av_display_settings
    with Session() as s:
        res = save_av_display_settings(
            s,
            hide_censored_after_cracked=body.hide_censored_after_cracked,
            poster_layout_mode=body.poster_layout_mode,
            landscape_ratio=body.landscape_ratio,
            category_overrides=body.category_overrides,
        )
        s.commit()
    invalidate_all_read_caches()
    return {"ok": True, **res}


@router.get("/avdb/config", dependencies=[Depends(require_admin)])
def get_avdb_config_route():
    from ...services.avdb_sync import get_avdb_public_config

    with Session() as s:
        return get_avdb_public_config(s)


@router.post("/avdb/config", dependencies=[Depends(require_admin)])
def save_avdb_config_route(body: AvdbConfigIn):
    from ...services.avdb_sync import save_avdb_config

    with Session() as s:
        try:
            res = save_avdb_config(
                s,
                base_url=body.base_url,
                username=body.username,
                password=body.password,
                enabled=body.enabled,
                test_login=body.test_login,
            )
            s.commit()
        except ValueError as exc:
            s.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        invalidate_response_keys("dashboard:")
        return res


@router.get("/avdb/subscriptions", dependencies=[Depends(require_api_auth)])
def list_avdb_subscriptions_route():
    from ...core.security import enforce_web_space_access
    from ...services.avdb_sync import get_cached_avdb_subscriptions

    enforce_web_space_access("av")
    with Session() as s:
        return get_cached_avdb_subscriptions(s)


@router.post("/avdb/subscriptions/sync", dependencies=[Depends(require_admin)])
def sync_avdb_subscriptions_route():
    from ...services.avdb_sync import sync_avdb_subscriptions

    with Session() as s:
        res = sync_avdb_subscriptions(s)
        s.commit()
    invalidate_response_keys("dashboard:")
    return res


@router.post("/avdb/subscriptions/push", dependencies=[Depends(require_admin)])
def push_avdb_subscription_route(body: AvdbPushSubIn):
    from ...services.avdb_sync import push_av_subscription_to_avdb

    with Session() as s:
        try:
            res = push_av_subscription_to_avdb(
                s,
                number=body.number,
                movie_id=body.movie_id,
                title=body.title,
                require_cnsub=body.require_cnsub,
                uncensored_mode=body.uncensored_mode,
            )
            s.commit()
            invalidate_response_keys("dashboard:")
            return res
        except Exception as exc:
            s.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/avdb/subscriptions/{number}", dependencies=[Depends(require_admin)])
def cancel_avdb_subscription_route(number: str):
    from ...services.avdb_sync import delete_av_subscription_from_avdb

    with Session() as s:
        try:
            res = delete_av_subscription_from_avdb(s, number)
            s.commit()
            invalidate_response_keys("dashboard:")
            return res
        except Exception as exc:
            s.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/avdb/actor-subscriptions/push", dependencies=[Depends(require_admin)])
def push_avdb_actor_subscription_route(body: AvdbPushActorSubIn):
    from ...services.avdb_sync import push_av_actor_subscription_to_avdb

    with Session() as s:
        try:
            res = push_av_actor_subscription_to_avdb(
                s,
                actor_name=body.actor_name,
                actor_id=body.actor_id,
                avatar_url=body.avatar_url,
                require_cnsub=body.require_cnsub,
                uncensored_mode=body.uncensored_mode,
                mode=body.mode,
            )
            s.commit()
            invalidate_response_keys("dashboard:")
            return res
        except Exception as exc:
            s.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/avdb/actor-subscriptions/{target}", dependencies=[Depends(require_admin)])
def cancel_avdb_actor_subscription_route(target: str):
    from ...services.avdb_sync import delete_av_actor_subscription_from_avdb

    with Session() as s:
        try:
            res = delete_av_actor_subscription_from_avdb(s, target)
            s.commit()
            invalidate_response_keys("dashboard:")
            return res
        except Exception as exc:
            s.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc


class WorkMetadataPatchReq(BaseModel):
    title: Optional[str] = None
    original_title: Optional[str] = None
    year: Optional[int] = None
    media_type: Optional[str] = None
    tmdb_id: Optional[str] = None
    imdb_id: Optional[str] = None
    overview: Optional[str] = None
    refresh_from_tmdb: bool = True


@router.patch("/works/{work_id}/metadata", dependencies=[Depends(require_admin)])
def patch_work_metadata(work_id: str, body: WorkMetadataPatchReq):
    """V3.5 管理员手动修改作品 TMDB / IMDb / 标题 / 年份 / 形态，并可立即按新 TMDB ID 刷新海报与元数据。"""
    try:
        wid = uuid.UUID(work_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad work_id")
    with Session() as s:
        w = s.get(Work, wid)
        if not w or w.merged_into_work_id:
            raise HTTPException(status_code=404, detail="work not found")
        if body.media_type is not None and body.media_type in ("movie", "tv"):
            w.media_type = body.media_type
        if body.title is not None and body.title.strip():
            w.canonical_title = body.title.strip()[:512]
        if body.original_title is not None:
            w.original_title = body.original_title.strip()[:512]
        if body.year is not None:
            w.year = int(body.year) if int(body.year) > 0 else None
        if body.imdb_id is not None:
            w.imdb_id = body.imdb_id.strip()[:32]
        if body.overview is not None:
            w.overview = body.overview.strip()

        tmdb_changed = False
        if body.tmdb_id is not None:
            tid = body.tmdb_id.strip()
            if tid and not tid.isdigit():
                raise HTTPException(status_code=400, detail="TMDB ID 必须是纯数字")
            if tid and tid != (w.tmdb_id or ""):
                conflict = s.scalar(
                    select(Work).where(
                        Work.tmdb_id == tid,
                        Work.media_type == w.media_type,
                        Work.merged_into_work_id.is_(None),
                        Work.work_id != w.work_id,
                    )
                )
                if conflict:
                    raise HTTPException(status_code=409, detail=f"该 TMDB ID 已绑定《{conflict.canonical_title}》")
            for _old_ex in s.scalars(
                select(ExternalId).where(ExternalId.work_id == w.work_id, ExternalId.provider == "tmdb")
            ).all():
                if _old_ex.external_id != tid:
                    s.delete(_old_ex)
            tmdb_changed = tid != (w.tmdb_id or "")
            w.tmdb_id = tid or None
            if tid:
                w.identity_status = "confirmed"
                ex = s.scalar(
                    select(ExternalId).where(
                        ExternalId.provider == "tmdb",
                        ExternalId.provider_scope == w.media_type,
                        ExternalId.external_id == tid,
                        ExternalId.source_key == "",
                    )
                )
                if ex:
                    ex.work_id = w.work_id
                else:
                    s.add(
                        ExternalId(
                            work_id=w.work_id,
                            provider="tmdb",
                            provider_scope=w.media_type,
                            external_id=tid,
                            source_key="",
                            confidence=1.0,
                        )
                    )
                # 清理旧磁盘缓存海报，让新 TMDB 海报立刻生效
                for sp in ("regular", "midnight", ""):
                    for stem in (str(w.work_id), w.work_id.hex):
                        for kd in ("primary", "backdrop"):
                            fp = (config.POSTER_DIR / sp / f"{stem}_{kd}.jpg") if sp else (config.POSTER_DIR / f"{stem}_{kd}.jpg")
                            try:
                                fp.unlink(missing_ok=True)
                            except OSError:
                                pass
                w.poster_path = ""
                w.backdrop_path = ""

        enriched = False
        if body.refresh_from_tmdb and w.tmdb_id and str(w.tmdb_id).isdigit():
            api_key = get_tmdb_api_key(s)
            if api_key:
                try:
                    enriched = bool(enrich_work_with_tmdb(s, w, api_key))
                except Exception:
                    enriched = False
                # 若管理员本轮明确改了标题或年份，保留管理员输入优先
                if body.title is not None and body.title.strip() and not tmdb_changed:
                    w.canonical_title = body.title.strip()[:512]
                if body.year is not None and int(body.year) > 0 and not tmdb_changed:
                    w.year = int(body.year)

        s.add(
            AuditEvent(
                kind="manual_metadata_edit",
                actor="owner",
                detail={"work_id": work_id, "tmdb_id": w.tmdb_id, "imdb_id": w.imdb_id, "title": w.canonical_title, "enriched": enriched},
            )
        )
        s.commit()
    invalidate_all_read_caches()
    return {"ok": True, "work_id": work_id, "tmdb_id": w.tmdb_id, "enriched": enriched}


@router.post("/av/reclassify", dependencies=[Depends(require_admin)])
def reclassify_av_library_route(clean_empty_shells: bool = Query(default=True)):
    """V3.5 存量 AV 账本安全重算（过滤 Emby 合集空壳 + 新八步漏斗重分类 + 年份与跨服标识回填，严守人工锁）。"""
    from ...infra.av_store import reclassify_av_library

    with Session() as s:
        stats = reclassify_av_library(s, clean_empty_shells=clean_empty_shells)
        s.commit()
    invalidate_all_read_caches()
    return {"ok": True, **stats}


@router.post("/posters/upgrade-hd", dependencies=[Depends(require_admin)])
def start_poster_hd_upgrade_route(
    space: str = Query(default="all"),
    min_width: int = Query(default=650, ge=300, le=1200),
    limit: int = Query(default=0, ge=0, le=20000),
    include_missing: bool = Query(default=True),
):
    """V3.5.2 后台静默将本地低分存量海报升级为方案 A 高清档，并可一并预热落盘缺失海报（绝不覆盖人工锁定海报）。"""
    from ...services.poster_cache import start_poster_hd_upgrade_async

    return start_poster_hd_upgrade_async(space=space, min_width=min_width, limit=limit, include_missing=include_missing)


@router.get("/posters/upgrade-hd/status", dependencies=[Depends(require_admin)])
def poster_hd_upgrade_status_route():
    from ...services.poster_cache import get_poster_hd_upgrade_status

    return get_poster_hd_upgrade_status()


@router.get("/tmdb/image")
def get_tmdb_poster_proxy(path: str = Query(default=""), size: str = Query(default="w500")):
    """代理并缓存 TMDB 站外搜索海报图（防止内网浏览器直连 image.tmdb.org 裂图，方案 A 默认 w500）。"""
    import hashlib as _hl
    import re as _re

    p = str(path or "").strip()
    sz = size if size in ("w185", "w342", "w500", "w780", "original") else "w500"
    if not _re.match(r"^/[A-Za-z0-9_.\-]+\.(jpg|jpeg|png|webp)$", p, _re.I):
        raise HTTPException(status_code=400, detail="invalid image path")
    cache_dir = config.POSTER_DIR / "regular"
    cache_dir.mkdir(parents=True, exist_ok=True)
    fp = cache_dir / f"tmdb_{sz}_{_hl.md5(p.encode('utf-8')).hexdigest()}.jpg"
    if fp.is_file() and fp.stat().st_size > 200:
        return Response(content=fp.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "public, max-age=2592000"})
    try:
        from ...services.outbound import TMDB_HOSTS, fetch_fixed_service
        content, ctype, _final = fetch_fixed_service(
            f"https://image.tmdb.org/t/p/{sz}{p}",
            allowed_hosts=TMDB_HOSTS,
            max_bytes=12 * 1024 * 1024,
            timeout=15.0,
        )
        if content and len(content) > 200:
            fp.write_bytes(content)
            return Response(content=content, media_type=ctype or "image/jpeg", headers={"Cache-Control": "public, max-age=2592000"})
    except Exception:
        pass
    raise HTTPException(status_code=404, detail="image not found")


@router.get("/search/external", dependencies=[Depends(require_api_auth)])
def search_external_catalog(
    q: str = Query(default=""),
    adult_mode: str = Query(default="exclude"),
    limit: int = Query(default=18, ge=1, le=30),
):
    """V3.5 站外联合搜索：常规/午夜实时查 TMDB（附带库内/订阅/收藏状态），AV 实时查本机 AVDB/JavDB。"""
    from ...core.security import enforce_web_space_access

    kw = str(q or "").strip()
    amode = str(adult_mode or "exclude").strip().lower()
    enforce_web_space_access(amode)
    if not kw:
        return {"query": "", "configured": True, "provider": "avdb" if amode == "av" else "tmdb", "items": [], "warning": ""}

    if amode == "av":
        from ...adapters.av_metadata import search_av_external
        with Session() as s:
            res = search_av_external(s, kw, limit=limit)
        return {"query": kw, **res}

    # 常规 / 午夜：查 TMDB /search/multi
    with Session() as s:
        api_key = get_tmdb_api_key(s)
        if not api_key:
            return {"query": kw, "configured": False, "provider": "tmdb", "items": [], "warning": "未配置 TMDB API Key，请前往设置页配置后即可站外搜索全网影视"}
        # 拉本地已存在 TMDB ID 映射与活跃订阅映射
        alive_works = _alive_works_list(s)
        by_tmdb: Dict[tuple[str, str], Work] = {}
        for w in alive_works:
            if w.tmdb_id and getattr(w, "classification_state", "") != "av":
                by_tmdb[(str(w.media_type or "movie"), str(w.tmdb_id))] = w
                by_tmdb[("", str(w.tmdb_id))] = w
        sub_tmdbs: set[str] = set()
        for det, wid in s.execute(select(SubscriptionIntent.detail, SubscriptionIntent.work_id).where(SubscriptionIntent.status != "ended")).all():
            if isinstance(det, dict) and det.get("tmdb_id"):
                sub_tmdbs.add(str(det["tmdb_id"]))
            if wid:
                w_sub = s.get(Work, wid)
                if w_sub and w_sub.tmdb_id:
                    sub_tmdbs.add(str(w_sub.tmdb_id))

    import httpx as _httpx
    items_out: list[dict] = []
    try:
        with _httpx.Client(timeout=12.0, follow_redirects=True) as cli:
            r = cli.get(
                "https://api.themoviedb.org/3/search/multi",
                params={"api_key": api_key, "language": "zh-CN", "query": kw, "include_adult": "true" if amode == "only" else "false", "page": 1},
            )
            if r.status_code != 200:
                return {"query": kw, "configured": True, "provider": "tmdb", "items": [], "warning": f"TMDB 返回 HTTP {r.status_code}"}
            data = r.json()
    except Exception as exc:
        return {"query": kw, "configured": True, "provider": "tmdb", "items": [], "warning": f"连接 TMDB 失败：{exc}"}

    for row in (data.get("results") or []):
        if not isinstance(row, dict):
            continue
        mtype = str(row.get("media_type") or "")
        if mtype not in ("movie", "tv"):
            continue
        tid = str(row.get("id") or "")
        if not tid:
            continue
        title = str(row.get("title") or row.get("name") or "").strip()
        orig = str(row.get("original_title") or row.get("original_name") or "").strip()
        rdate = str(row.get("release_date") or row.get("first_air_date") or "")[:10]
        yr = int(rdate[:4]) if len(rdate) >= 4 and rdate[:4].isdigit() else None
        ppath = str(row.get("poster_path") or "").strip()
        loc = by_tmdb.get((mtype, tid)) or by_tmdb.get(("", tid))
        items_out.append(
            {
                "tmdb_id": tid,
                "media_type": mtype,
                "title": title or orig,
                "original_title": orig,
                "year": yr,
                "release_date": rdate,
                "rating": round(float(row["vote_average"]), 1) if row.get("vote_average") else None,
                "overview": str(row.get("overview") or "")[:180],
                "poster_url": f"/api/v1/tmdb/image?path={urllib.parse.quote(ppath)}&size=w500" if ppath else "",
                "in_library": bool(loc and loc.asset_status == "owned"),
                "work_id": str(loc.work_id) if loc else "",
                "is_favorite": bool(loc and loc.is_favorite),
                "is_subscribed": tid in sub_tmdbs,
                "provider_availability": str((loc.meta_json or {}).get("provider_availability") or "") if (loc and isinstance(loc.meta_json, dict)) else "",
            }
        )
        if len(items_out) >= limit:
            break
    return {"query": kw, "configured": True, "provider": "tmdb", "items": items_out, "warning": ""}


register_warm_hook("routes", _warm_routes_caches)
