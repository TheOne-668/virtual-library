"""首次安装配置向导 API（分发版）。

原则（v2.4.34 老板定）：基本盘 Emby 与网络代理都不强制填，可跳过；
没填时明确提示会影响海报墙/资源信息获取，之后在设置页补。
填了 Emby 即自动登记为基本盘源并补成员资格、显示真实服名称。
代理步排在 TMDB/Trakt 前：填了先测试连通并立即保存生效，后续步骤直接走代理。
密钥只收不回显；填错当场返回中文原因，不落库。
"""
from __future__ import annotations

import os
import urllib.parse
from typing import Any, Dict

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select

from ...core import config
from ...core.security import is_trusted_request, require_admin
from ...db.session import Session
from ...models.schema import AppState, Work
from ...services.runtime_config import apply_runtime_config, save_runtime_config
from ...services.sync_engine import get_async_sync_state, start_async_sync

router = APIRouter(prefix="/api/v1/setup", tags=["setup"])
STATE_KEY = "setup_wizard"


class TestReq(BaseModel):
    base_url: str = ""
    api_key: str = ""


class ProxyReq(BaseModel):
    http_proxy: str = ""
    https_proxy: str = ""
    no_proxy: str = ""


class CompleteReq(BaseModel):
    values: Dict[str, Any] = {}
    start_sync: bool = True


def _norm_url(raw: str, label: str) -> str:
    # 统一出站网关（v2.5.23）：内网服务可 http，但拒云元数据/内嵌凭据
    from ...services.outbound import validate_user_service_url
    try:
        return validate_user_service_url(str(raw or "").strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{label}{exc}")


def _norm_proxy(raw: str, label: str) -> str:
    val = str(raw or "").strip().rstrip("/")
    if not val:
        return ""
    p = urllib.parse.urlparse(val)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise HTTPException(status_code=400, detail=f"{label}须是 http://主机:端口 格式（如 http://192.168.1.10:7899）")
    try:
        port = p.port
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{label}端口不正确")
    if port is not None and not (1 <= port <= 65535):
        raise HTTPException(status_code=400, detail=f"{label}端口须在 1–65535 之间")
    return val


def _state() -> Dict[str, Any]:
    with Session() as s:
        row = s.get(AppState, STATE_KEY)
        done = bool(row and isinstance(row.value, dict) and row.value.get("completed"))
        works = int(s.scalar(select(func.count()).select_from(Work)) or 0)
        from ...models.schema import BaseSource, WorkSourceMembership
        _ini = s.scalar(select(BaseSource).where(BaseSource.source_key == "initial-snapshot"))
        initial_works = 0
        if _ini is not None and _ini.visible and _ini.deleted_at is None:
            initial_works = int(s.scalar(
                select(func.count(WorkSourceMembership.id))
                .where(WorkSourceMembership.base_source_id == _ini.id)) or 0)
        tmdb_row = s.get(AppState, "tmdb_settings")
        tmdb_ok = bool(tmdb_row and isinstance(tmdb_row.value, dict) and str(tmdb_row.value.get("api_key") or "").strip())
    apply_runtime_config()
    emby_ok = bool(str(config.EMBY_NEW_HOST or "").strip() and str(config.EMBY_NEW_APIKEY or "").strip()
                   and "host.docker.internal" not in str(config.EMBY_NEW_HOST))
    # v2.4.30 裁剪：/status 登录前也要能判断向导状态，只回布尔/必要
    # 状态，不透服务器名/用户名/间隔等配置详情（向导页只用这些字段）。
    return {
        "completed": done,
        "needs_setup": not done,
        "version": config.VERSION,
        "works": works,
        "initial_works": initial_works,
        "configured": {
            "emby": emby_ok,
            "moviepilot": bool(str(config.MP_API_TOKEN or "").strip()),
            "tmdb": tmdb_ok or bool(str(config.TMDB_API_KEY or "").strip()),
            "api_token_generated": bool(str(config.API_TOKEN or "").strip()),
            "proxy": bool(os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY")),
        },
    }


def _wizard_window_open() -> bool:
    """首次向导窗口：未完成且尚无自有作品（全新安装）。

    v2.4.34 起新装首启自动导入内置初始源，库内有初始源作品不算已上线：
    作品全是初始源成员（或空库）时窗口仍开。已有自有作品的存量实例
    即使从未跑过向导也不开窗口，一律管理员，防内网未登录借向导接口
    改已上线实例的配置。"""
    with Session() as s:
        row = s.get(AppState, STATE_KEY)
        done = bool(row and isinstance(row.value, dict) and row.value.get("completed"))
        if done:
            return False
        works = int(s.scalar(select(func.count()).select_from(Work)) or 0)
        if works == 0:
            return True
        imported = s.get(AppState, "initial_snapshot_imported")
        if not imported:
            return False
        from ...models.schema import BaseSource, WorkSourceMembership
        ini = s.scalar(select(BaseSource).where(BaseSource.source_key == "initial-snapshot"))
        if ini is None:
            return False
        members = int(s.scalar(
            select(func.count(WorkSourceMembership.id))
            .where(WorkSourceMembership.base_source_id == ini.id)) or 0)
        return works <= members


def require_setup_admin(request: Request) -> None:
    """初始化/探测/授权接口权限（v2.4.30 收紧）。

    - 首次向导窗口（未完成且空库）：按既定引导规则放行内网请求（首次安装无账号
      可登、向导页未登录调用），但已登录的普通用户明确 403，防多
      用户模式下普通用户借向导窗口探测/改配置；非内网仍须管理员。
    - 向导完成后：一律 require_admin（超级管理员/管理员/API token），
      普通用户 403、未登录 401。映射设置等个人配置不在此列，仍按
      普通用户各自独立的 require_api_auth 口径。"""
    from ...services.users import current_user

    u = current_user()
    if u is not None and request.scope.get("vl_auth_ok") \
            and u.get("role") not in ("super_admin", "admin"):
        raise HTTPException(status_code=403, detail="仅管理员可操作")
    if _wizard_window_open() and is_trusted_request(request):
        return
    require_admin(request)


def _is_privileged(request: Request) -> bool:
    try:
        require_admin(request)
        return True
    except HTTPException:
        return False



@router.get("/status")
def setup_status():
    return _state()


@router.post("/test-proxy", dependencies=[Depends(require_setup_admin)])
def test_proxy(body: ProxyReq):
    """向导网络代理步：测试连通后立即保存生效（不等向导完成），
    这样后面的 TMDB/Trakt 测试与首次同步直接走代理。两项都空=直连保存。"""
    http_p = _norm_proxy(body.http_proxy, "HTTP 代理")
    https_p = _norm_proxy(body.https_proxy, "HTTPS 代理") or http_p
    no_p = str(body.no_proxy or "").strip()
    probe = https_p or http_p
    status = None
    if probe:
        try:
            with httpx.Client(timeout=10, follow_redirects=True, proxy=probe, trust_env=False) as c:
                # 固定探测 TMDB（无 Key 返回 401 也证明代理通），不接受任意目标防 SSRF
                r = c.get("https://api.themoviedb.org/3/configuration")
                status = r.status_code
                if status == 407:
                    raise HTTPException(status_code=400, detail="代理需要账号密码验证（407），请确认代理地址含正确账号密码")
                if status >= 500:
                    raise HTTPException(status_code=400, detail=f"代理连通但 TMDB 返回 {status}，请换代理节点再试")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"代理连不通：{exc}。请确认代理软件已开启、地址端口正确、容器能访问该主机")
    try:
        save_runtime_config({"http_proxy": http_p, "https_proxy": https_p, "no_proxy": no_p}, [])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "saved": True, "proxy": bool(probe), "probe_status": status}


@router.post("/test-emby", dependencies=[Depends(require_setup_admin)])
def test_emby(body: TestReq):
    base = _norm_url(body.base_url, "Emby 地址")
    key = str(body.api_key or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="请填写 Emby API Key（Emby 后台 → API 密钥新建）")
    try:
        with httpx.Client(timeout=10, follow_redirects=True) as c:
            r = c.get(f"{base}/System/Info", headers={"X-Emby-Token": key})
            if r.status_code in (401, 403):
                raise HTTPException(status_code=400, detail="Emby API Key 无效或权限不足，请重新生成后粘贴")
            r.raise_for_status()
            info = r.json()
            libs = c.get(f"{base}/Library/MediaFolders", headers={"X-Emby-Token": key})
            count = len((libs.json() or {}).get("Items") or []) if libs.status_code == 200 else None
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"连不上 Emby：{exc}。请确认地址在容器内可达（同机可用 host.docker.internal）")
    return {"ok": True, "server_name": info.get("ServerName") or "", "version": info.get("Version") or "", "libraries": count}


@router.post("/test-moviepilot", dependencies=[Depends(require_setup_admin)])
def test_moviepilot(body: TestReq):
    base = _norm_url(body.base_url, "MoviePilot 地址")
    token = str(body.api_key or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="请填写 MoviePilot API Token")
    try:
        with httpx.Client(timeout=10, follow_redirects=True) as c:
            r = c.get(f"{base}/api/v1/subscribe/", headers={"X-API-KEY": token})
            if r.status_code in (401, 403):
                raise HTTPException(status_code=400, detail="MoviePilot Token 无效")
            r.raise_for_status()
            data = r.json()
            items = data.get("data") if isinstance(data, dict) else data
            count = len(items) if isinstance(items, list) else None
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"连不上 MoviePilot：{exc}")
    return {"ok": True, "subscriptions": count}


@router.post("/test-tmdb", dependencies=[Depends(require_setup_admin)])
def test_tmdb(body: TestReq):
    key = str(body.api_key or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="请填写 TMDB API Key")
    try:
        with httpx.Client(timeout=10, follow_redirects=True) as c:
            r = c.get("https://api.themoviedb.org/3/configuration", params={"api_key": key})
            if r.status_code in (401, 403):
                raise HTTPException(status_code=400, detail="TMDB API Key 无效")
            r.raise_for_status()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"TMDB 连通失败（可能需要代理）：{exc}")
    return {"ok": True}


@router.post("/complete", dependencies=[Depends(require_setup_admin)])
def complete(body: CompleteReq):
    """完成向导：基本盘 Emby 与代理都不强制（v2.4.34）。

    Emby 地址+Key 都留空 = 跳过基本盘（靠内置初始源先看资源），明确警告
    海报墙/资源信息获取受影响；只填一项报错请补齐或都留空。
    填齐则保存、探测真实服名称、自动登记基本盘源并补成员资格、启动首次同步。
    """
    values = dict(body.values or {})
    host_in = str(values.get("emby_new_host") or "").strip()
    key_in = str(values.get("emby_new_apikey") or "").strip()
    host = host_in or str(config.EMBY_NEW_HOST or "").strip()
    key = key_in or str(config.EMBY_NEW_APIKEY or "").strip()
    emby_filled = bool(host_in or key_in)
    emby_configured = bool(host and key)
    if emby_filled and not (host_in and key_in) and not emby_configured:
        raise HTTPException(
            status_code=400,
            detail="基本盘 Emby 地址和 API Key 要么都填、要么都留空跳过（跳过后可在设置页补）")
    if emby_configured:
        _norm_url(host, "Emby 地址")
    warnings = []
    if not emby_configured:
        warnings.append(
            "未配置基本盘 Emby：已跳过。当前只能看内置初始源的影视资源，"
            "海报墙与资源信息获取会受影响（无你自己库的海报/线路/新片同步），"
            "之后可在「设置与维护 → 基本盘 Emby」补填，填后自动登记为基本盘源。")
    proxy_filled = bool(str(values.get("http_proxy") or "").strip()
                        or str(values.get("https_proxy") or "").strip()
                        or os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY"))
    if not proxy_filled:
        warnings.append(
            "未配置网络代理：已跳过。TMDB 元数据、海报、Trakt 等外网资源信息获取"
            "可能失败或很慢，海报墙补图会受影响；之后可在「设置与维护 → 网络代理」补填。")
    try:
        save_runtime_config(values, [])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    base_registered = False
    server_name = ""
    if emby_configured:
        from ...services.base_sources import probe_emby_server_name, register_configured_emby_base
        from ...services.base_filter import disable_base_filter
        server_name = probe_emby_server_name(host, key)
        with Session() as s, disable_base_filter():
            base_registered = register_configured_emby_base(
                s, server_name=server_name, force=True)
            s.commit()
    with Session() as s:
        s.merge(AppState(key=STATE_KEY, value={
            "completed": True, "version": config.VERSION,
            "emby_configured": emby_configured, "proxy_configured": proxy_filled,
        }))
        s.commit()
    if emby_configured and body.start_sync:
        sync = start_async_sync(source_name=config.SOURCE_NAME, kind="emby")
    else:
        sync = {"started": False, "reason": "未配置基本盘 Emby，已跳过首次同步" if not emby_configured else "未要求同步"}
    return {"ok": True, "sync": sync, "warnings": warnings,
            "emby_configured": emby_configured, "proxy_configured": proxy_filled,
            "base_registered": base_registered, "server_name": server_name,
            "status": _state()}


@router.get("/sync-status", dependencies=[Depends(require_setup_admin)])
def sync_status():
    return get_async_sync_state()


@router.get("/license/status")
def get_license_status():
    """无激活/试用/降级，全部功能可用。

    保留此接口兼容旧前端/旧客户端的状态查询；激活接口已移除。"""
    return {
        "enforcement": False,
        "edition": "open-source",
        "phase": "active",
        "valid_until": None,
        "note": "Virtual Library 全部功能可用，无需激活。",
    }
