"""Trakt 账号对接路由（阶段3拆分：自 routes.py 原样迁出，行为不变）。

router 无前缀，由 routes.py 在原位置 include_router，路径/顺序/依赖与拆分前一致。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ...connectors.trakt import TraktConnector
from ...core.security import require_admin
from ...db.session import Session
from ...services.trakt_sync import (
    effective_trakt_credentials,
    get_trakt_public_status,
    get_trakt_settings_raw,
    save_trakt_settings_raw,
    start_async_trakt_sync,
    start_server_device_poll,
)

router = APIRouter()


class TraktConfigReq(BaseModel):
    client_id: str = ""
    client_secret: str = ""
    username: str = ""
    auto_sync: bool = True
    writeback_enabled: Optional[bool] = None
    sync_lists: Optional[bool] = None


class TraktDevicePollReq(BaseModel):
    device_code: str


# ---------------- Trakt 账号对接与全量导入 ----------------

@router.get("/trakt/status", dependencies=[Depends(require_admin)])
def trakt_status():
    with Session() as s:
        return get_trakt_public_status(s)


@router.post("/trakt/config", dependencies=[Depends(require_admin)])
def save_trakt_config(body: TraktConfigReq):
    with Session() as s:
        cur = get_trakt_settings_raw(s)
        if body.client_id.strip():
            cur["client_id"] = body.client_id.strip()
        if body.client_secret.strip():
            cur["client_secret"] = body.client_secret.strip()
        cur["username"] = body.username.strip()
        cur["auto_sync"] = bool(body.auto_sync)
        if body.writeback_enabled is not None:
            cur["writeback_enabled"] = bool(body.writeback_enabled)
        if body.sync_lists is not None:
            cur["sync_lists"] = bool(body.sync_lists)
        save_trakt_settings_raw(s, cur)
        return get_trakt_public_status(s)


@router.post("/trakt/device/start", dependencies=[Depends(require_admin)])
def trakt_device_start():
    with Session() as s:
        cfg = get_trakt_settings_raw(s)
    cid, _csec, _src = effective_trakt_credentials(cfg)
    if not cid:
        raise HTTPException(status_code=400, detail="项目内置 Trakt 应用尚未注入，请在高级选项填写自己的 Client ID/Secret")
    try:
        data = TraktConnector.start_device_auth(cid)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"发起 Trakt 设备授权失败：{exc}")
    import time as _time2
    cfg["pending_device"] = {"device_code": data.get("device_code"), "user_code": data.get("user_code"),
                             "interval": data.get("interval", 5),
                             "expires_at": _time2.time() + float(data.get("expires_in") or 600)}
    with Session() as s:
        save_trakt_settings_raw(s, cfg)
    start_server_device_poll(data.get("device_code"), data.get("interval", 5), data.get("expires_in", 600))
    _vurl = str(data.get("verification_url") or "https://auth.trakt.tv/activate")
    _qr = ""
    try:
        import io as _io
        import segno as _segno
        _buf = _io.BytesIO()
        _segno.make(_vurl, error="m").save(_buf, kind="svg", scale=6, border=2, dark="#111827", light="#ffffff")
        _qr = _buf.getvalue().decode("utf-8", "ignore")
    except Exception:
        _qr = ""
    return {
        "ok": True,
        "qr_svg": _qr,
        "device_code": data.get("device_code"),
        "user_code": data.get("user_code"),
        "verification_url": data.get("verification_url", "https://trakt.tv/activate"),
        "expires_in": data.get("expires_in", 600),
        "interval": data.get("interval", 5),
    }


@router.post("/trakt/device/poll", dependencies=[Depends(require_admin)])
def trakt_device_poll(body: TraktDevicePollReq):
    import time as _time
    with Session() as s:
        cfg = get_trakt_settings_raw(s)
    cid, csec, _src = effective_trakt_credentials(cfg)
    if not cid:
        raise HTTPException(status_code=400, detail="Trakt 凭据不完整（内置应用未注入或自填缺 Client ID）")
    res = TraktConnector.poll_device_token(cid, csec, body.device_code)
    if res.get("status") == "authorized":
        tok = res["token"]
        cfg["access_token"] = str(tok.get("access_token") or "")
        cfg["refresh_token"] = str(tok.get("refresh_token") or "")
        cfg["expires_at"] = _time.time() + float(tok.get("expires_in") or 7776000)
        # 顺便获取 Trakt 用户名
        try:
            conn = TraktConnector(client_id=cid, access_token=cfg["access_token"])
            try:
                me = conn.get_me()
                u = str(((me.get("user") or {}).get("username")) or "").strip()
                if u:
                    cfg["username"] = u
            finally:
                conn.close()
        except Exception:
            pass
        with Session() as s:
            save_trakt_settings_raw(s, cfg)
        _sync = start_async_trakt_sync()  # 一键授权完成即自动全量同步，不用再点导入
        return {"status": "authorized", "username": cfg.get("username", ""), "sync_started": bool(_sync.get("started") or _sync.get("running"))}
    return res


@router.post("/trakt/sync", dependencies=[Depends(require_admin)])
def trigger_trakt_sync():
    return start_async_trakt_sync()


@router.post("/trakt/disconnect", dependencies=[Depends(require_admin)])
def trakt_disconnect():
    """解绑 Trakt 授权（绝不删除已导入的任何虚拟库作品）。"""
    with Session() as s:
        cfg = get_trakt_settings_raw(s)
        for k in ("access_token", "refresh_token", "expires_at"):
            cfg.pop(k, None)
        save_trakt_settings_raw(s, cfg)
        return get_trakt_public_status(s)

