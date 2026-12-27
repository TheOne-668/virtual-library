"""运行时可换配置总览与页面覆盖（设置页细化）。

原则：
- 大结构不改：覆盖值存 AppState(key="runtime_config")，不改表。
- 密钥绝不回显明文：接口只返回 configured 布尔与来源，保存时留空=不改。
- 页面覆盖优先于环境变量；清除覆盖即恢复环境变量原值。
- 代理写入进程环境变量，httpx 新建客户端时自动读取（trust_env 默认开）；
  app 启动、worker 每轮、保存后各应用一次，两个进程都能跟上。
"""
from __future__ import annotations

import os
import urllib.parse
from typing import Any, Dict, List

from ..core import config
from ..db.session import Session, get_backup_settings, get_provider_settings, get_virtual_media_source_enabled
from ..models.schema import AppState

STATE_KEY = "runtime_config"
DEFAULT_NO_PROXY = (
    "localhost,127.0.0.1,host.docker.internal,192.168.1.100,100.64.0.10,"
    "192.168.0.0/16,10.0.0.0/8,172.16.0.0/12,100.64.0.0/10"
)

# 环境变量原值快照（首次导入时 config 尚未被覆盖）
_ENV_ORIGINALS: Dict[str, Any] = {
    "emby_server_name": config.EMBY_SERVER_NAME,
    "emby_username": config.EMBY_USERNAME,
    "emby_password": config.EMBY_PASSWORD,
    "mount_lan_host": config.MOUNT_LAN_HOST,
    "mount_tailscale_host": config.MOUNT_TAILSCALE_HOST,
    "emby_new_host": config.EMBY_NEW_HOST,
    "emby_new_apikey": config.EMBY_NEW_APIKEY,
    "mp_base_url": config.MP_BASE_URL,
    "mp_api_token": config.MP_API_TOKEN,
    "sync_interval_hours": config.SYNC_INTERVAL_HOURS,
    "mp_sync_interval_minutes": config.MP_SYNC_INTERVAL_MINUTES,
    "http_proxy": os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or "",
    "https_proxy": os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "",
    "no_proxy": os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "",
}

# key -> (config 属性名或 None, 是否密钥, 类型)
_FIELDS: Dict[str, Dict[str, Any]] = {
    "http_proxy": {"attr": None, "secret": False, "kind": "proxy"},
    "https_proxy": {"attr": None, "secret": False, "kind": "proxy"},
    "no_proxy": {"attr": None, "secret": False, "kind": "text"},
    "mp_base_url": {"attr": "MP_BASE_URL", "secret": False, "kind": "url"},
    "mp_api_token": {"attr": "MP_API_TOKEN", "secret": True, "kind": "secret"},
    "emby_new_host": {"attr": "EMBY_NEW_HOST", "secret": False, "kind": "url"},
    "emby_new_apikey": {"attr": "EMBY_NEW_APIKEY", "secret": True, "kind": "secret"},
    "emby_server_name": {"attr": "EMBY_SERVER_NAME", "secret": False, "kind": "text"},
    "emby_username": {"attr": "EMBY_USERNAME", "secret": False, "kind": "text"},
    "emby_password": {"attr": "EMBY_PASSWORD", "secret": True, "kind": "secret"},
    "mount_lan_host": {"attr": "MOUNT_LAN_HOST", "secret": False, "kind": "host"},
    "mount_tailscale_host": {"attr": "MOUNT_TAILSCALE_HOST", "secret": False, "kind": "host"},
    "sync_interval_hours": {"attr": "SYNC_INTERVAL_HOURS", "secret": False, "kind": "int", "min": 1, "max": 168},
    "mp_sync_interval_minutes": {"attr": "MP_SYNC_INTERVAL_MINUTES", "secret": False, "kind": "int", "min": 5, "max": 1440},
}


def _load_overrides(session) -> Dict[str, Any]:
    row = session.get(AppState, STATE_KEY)
    if row and isinstance(row.value, dict):
        from .secret_vault import decrypt_value

        out = {}
        for k, v in row.value.items():
            if k not in _FIELDS:
                continue
            out[k] = decrypt_value(v) if _FIELDS[k].get("secret") else v
        return out
    return {}


def _stored_overrides(overrides: Dict[str, Any]) -> Dict[str, Any]:
    """落库形态：secret 字段 Fernet 加密（P1 secret 加密）。"""
    from .secret_vault import encrypt_value

    return {k: (encrypt_value(str(v)) if _FIELDS.get(k, {}).get("secret") and v else v)
            for k, v in overrides.items()}


def _effective(overrides: Dict[str, Any], key: str) -> Any:
    if key in overrides and overrides[key] not in (None, ""):
        return overrides[key]
    return _ENV_ORIGINALS.get(key, "")


def _apply_proxy_env(overrides: Dict[str, Any]) -> None:
    http_p = str(_effective(overrides, "http_proxy") or "").strip()
    https_p = str(_effective(overrides, "https_proxy") or "").strip()
    no_p = str(_effective(overrides, "no_proxy") or "").strip()
    if (http_p or https_p) and not no_p:
        no_p = DEFAULT_NO_PROXY
    for names, val in (
        (("HTTP_PROXY", "http_proxy"), http_p),
        (("HTTPS_PROXY", "https_proxy"), https_p),
        (("NO_PROXY", "no_proxy"), no_p),
    ):
        for name in names:
            if val:
                os.environ[name] = val
            else:
                os.environ.pop(name, None)


def apply_runtime_config(session=None) -> Dict[str, Any]:
    """把页面覆盖应用到 config 模块与代理环境变量（幂等）。"""
    own = session is None
    s = session or Session()
    try:
        overrides = _load_overrides(s)
    finally:
        if own:
            s.close()
    for key, spec in _FIELDS.items():
        attr = spec.get("attr")
        if attr:
            setattr(config, attr, _effective(overrides, key))
    _apply_proxy_env(overrides)
    return overrides


def _validate(key: str, raw: Any) -> Any:
    spec = _FIELDS[key]
    kind = spec["kind"]
    if kind == "int":
        try:
            val = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须是整数")
        if not (spec["min"] <= val <= spec["max"]):
            raise ValueError(f"{key} 须在 {spec['min']}–{spec['max']} 之间")
        return val
    val = str(raw or "").strip()
    if kind == "url" and val:
        from .outbound import validate_user_service_url
        val = validate_user_service_url(val)
    if kind == "proxy" and val:
        parsed = urllib.parse.urlparse(val)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"{key} 须是 http(s):// 开头的完整地址")
        val = val.rstrip("/")
    if key in ("emby_server_name", "emby_username") and not val:
        raise ValueError(f"{key} 不能为空")
    if kind == "host" and val:
        import re as _re
        if not _re.fullmatch(r"[A-Za-z0-9.\-]+(:\d{1,5})?", val):
            raise ValueError(f"{key} 须是主机:端口格式（如 192.168.1.100:18097），不要带 http:// 或路径")
        if ":" in val and not (1 <= int(val.rsplit(":", 1)[1]) <= 65535):
            raise ValueError(f"{key} 端口须在 1–65535 之间")
    return val


def save_runtime_config(values: Dict[str, Any], clear: List[str],
                        expected_rev=None) -> Dict[str, Any]:
    # SEC-01（v2.5.21）：登录用户名/密码与超级管理员同源，普通管理员
    # 不得经配置页重置/修改超管（PATCH /users 已拦，此处补齐旁路）。
    # 无上下文（worker/向导可信窗口）与超级管理员本人不受影响。
    if any(k in (values or {}) or k in (clear or [])
           for k in ("emby_username", "emby_password")):
        from .users import current_user as _cu
        _u = _cu()
        if _u is not None and _u.get("role") == "admin":
            raise PermissionError("管理员不能修改超级管理员的登录用户名/密码")
    with Session() as s:
        overrides = _load_overrides(s)
        for key in clear or []:
            overrides.pop(str(key), None)
            if str(key) == "tmdb_api_key":
                from .app_state import merge_state as _ms
                _ms(s, "tmdb_settings", {})
        for key, raw in (values or {}).items():
            if key == "tmdb_api_key":
                if str(raw or "").strip():
                    from .secret_vault import encrypt_value as _enc

                    from .app_state import merge_state as _ms
                    _ms(s, "tmdb_settings", {"api_key": _enc(str(raw).strip())})
                continue
            if key not in _FIELDS:
                continue
            # 密钥留空 = 不改，避免保存整表时把已配置密钥冲掉
            if _FIELDS[key]["secret"] and not str(raw or "").strip():
                continue
            val = _validate(key, raw)
            if val in ("", None):
                overrides.pop(key, None)
            else:
                overrides[key] = val
        from .app_state import merge_state as _merge_state
        _merge_state(s, STATE_KEY, _stored_overrides(overrides),
                     expected_rev=expected_rev)
        s.flush()
        # Vidora 挂载登录名/密码与超级管理员账号同源（v2.4.20）：配置页改了，
        # 播放器登录立刻跟新名/新密码，不再两处各改各的。
        if any(k in (values or {}) or k in (clear or [])
               for k in ("emby_username", "emby_password")):
            from .users import sync_super_identity
            new_name = str(_effective(overrides, "emby_username") or "").strip()
            pw_changed = ("emby_password" in (values or {})
                          and bool(str((values or {}).get("emby_password") or "").strip()))
            new_pw = None
            if pw_changed:
                new_pw = str(values["emby_password"])
            elif "emby_password" in (clear or []):
                new_pw = str(_effective(overrides, "emby_password") or "")
            sync_super_identity(s, username=new_name or None, password=new_pw)
        s.commit()
        if any(k in (values or {}) or k in (clear or [])
               for k in ("emby_username", "emby_password")):
            from .users import bump_admin_cache_epoch
            bump_admin_cache_epoch()
    apply_runtime_config()
    if any(k in (values or {}) or k in (clear or [])
           for k in ("emby_new_host", "emby_new_apikey")):
        # 设置页填基本盘 Emby（v2.4.34）：自动登记为基本盘源并补成员资格，
        # 括号备注自动显示真实 Emby 服名称；探测失败不阻断保存，下次同步补名。
        try:
            from .base_filter import disable_base_filter
            from .base_sources import probe_emby_status, register_configured_emby_base
            # 保存即校验（v2.4.37）：Key 无效当场落 health/last_error，卡片显式报错，
            # 不再只显示「已配置」误导；服名走免认证兜底照样自动变真实名。
            server_name, probe_error = probe_emby_status(
                config.EMBY_NEW_HOST, config.EMBY_NEW_APIKEY)
            with Session() as s, disable_base_filter():
                register_configured_emby_base(s, server_name=server_name, force=True)
                if probe_error:
                    from sqlalchemy import select as _select
                    from ..models.schema import Source as _Source
                    src = s.scalar(_select(_Source).where(
                        _Source.kind == "emby", _Source.name == config.SOURCE_NAME))
                    if src is not None:
                        src.health_status = "error"
                        src.last_error = probe_error
                s.commit()
        except Exception:
            pass
    return public_runtime_config()


def _item(overrides, key, label, note="", placeholder=""):
    spec = _FIELDS[key]
    eff = _effective(overrides, key)
    source = "页面覆盖" if key in overrides else ("环境变量" if str(_ENV_ORIGINALS.get(key) or "") != "" else "未配置")
    return {
        "key": key,
        "label": label,
        "secret": bool(spec["secret"]),
        "editable": True,
        "kind": spec["kind"],
        "value": None if spec["secret"] else eff,
        "configured": bool(str(eff or "").strip()) if isinstance(eff, str) else eff is not None,
        "source": source,
        "note": note,
        "placeholder": placeholder,
    }


def _readonly(key, label, value, note="", configured=None, secret=False):
    return {
        "key": key, "label": label, "secret": secret, "editable": False, "kind": "readonly",
        "value": None if secret else value,
        "configured": bool(value) if configured is None else bool(configured),
        "source": "环境变量 / compose", "note": note, "placeholder": "",
    }


def _db_display() -> str:
    try:
        p = urllib.parse.urlparse(config.DATABASE_URL)
        return f"{p.hostname or ''}:{p.port or ''}{(p.path or '')}".strip(":")
    except Exception:
        return ""


def public_runtime_config() -> Dict[str, Any]:
    with Session() as s:
        overrides = _load_overrides(s)
        tmdb_row = s.get(AppState, "tmdb_settings")
        from .secret_vault import decrypt_value as _dec

        tmdb_db_key = ""
        if tmdb_row and isinstance(tmdb_row.value, dict):
            tmdb_db_key = _dec(tmdb_row.value.get("api_key") or "").strip()
        bk = get_backup_settings(s)
        pv = get_provider_settings(s)
        vms = get_virtual_media_source_enabled(s)
        from .trakt_sync import get_trakt_public_status
        trakt = get_trakt_public_status(s)

    tmdb_item = {
        "key": "tmdb_api_key", "label": "TMDB API Key", "secret": True, "editable": True,
        "kind": "secret", "value": None,
        "configured": bool(tmdb_db_key or str(config.TMDB_API_KEY or "").strip()),
        "source": "页面覆盖" if tmdb_db_key else ("环境变量" if str(config.TMDB_API_KEY or "").strip() else "未配置"),
        "note": "与上方 TMDB 卡片同一处，改一处即可", "placeholder": "",
    }
    # 顺序按数据流向 + 使用频率（老板 2026-12-15 定）：基本盘构成 -> 运行同步 -> 外部数据服务 -> 播放出口 -> 网络基础设施 -> 部署兜底；组内密钥字段沉底、只显已配置不回显。
    # 基本盘括号备注（v2.4.34）：配置后自动显示真实 Emby 服名称，未配置显示「未配置」。
    try:
        from .base_filter import disable_base_filter
        from .base_sources import emby_base_status
        with Session() as _s, disable_base_filter():
            _emby_ok, _emby_name = emby_base_status(_s)
    except Exception:
        _emby_ok, _emby_name = False, ""
    _emby_title = f"基本盘 Emby（{_emby_name or ('已配置' if _emby_ok else '未配置')}）"
    groups = [
        {"title": _emby_title, "items": [
            _item(overrides, "emby_new_host", "Emby 地址", "全量归档同步与播放线路的基本盘"),
            _item(overrides, "sync_interval_hours", "全量同步间隔（小时）", "默认/推荐 24 小时；前端改多少代码按多少跑；新入库走 Emby webhook 即时增量，有人播放自动让路"),
            _item(overrides, "emby_new_apikey", "Emby API Key", "留空不改"),
        ]},
        {"title": "MoviePilot 订阅中心", "items": [
            _item(overrides, "mp_base_url", "MP 地址", "订阅同步与 MpTtdLink 快照都走这个地址"),
            _item(overrides, "mp_sync_interval_minutes", "订阅同步间隔（分钟）", "默认/推荐 60 分钟；前端改多少代码按多少跑；事件触发及时同步不受此间隔影响"),
            _item(overrides, "mp_api_token", "MP API Token", "只读拉订阅用；留空不改"),
        ]},
        {"title": "外部服务", "items": [
            tmdb_item,
            _readonly("trakt", "Trakt", (trakt.get("username") or ("已授权" if trakt.get("authorized") else "已填 Client ID")) if trakt.get("configured") else "未配置",
                      "Client ID / Secret / 授权在下方 Trakt 卡片改（密钥不回显）", configured=trakt.get("configured")),
            _readonly("provider_settings", "供源池排序 / 302 透传",
                      f"策略 {pv.get('sort_strategy', '')} · 传输 {'智能（局域网代理/远程302）' if pv.get('stream_mode') == 'smart' else ('流式代理' if pv.get('stream_mode') == 'proxy' else '302 直连')} · 聚合 {'开' if pv.get('passthrough_302') else '关'}",
                      "各服线路、启用/禁用、备注在下方供源池卡片改"),
            _readonly("backup_settings", "自动备份",
                      f"{'开' if bk.get('enabled') else '关'} · 每 {bk.get('interval_hours')} 小时 · 保留 {bk.get('max_keep')} 份",
                      "在下方防灾备份卡片改"),
        ]},
        {"title": "Vidora 挂载（虚拟服对外身份）", "items": [
            _item(overrides, "emby_server_name", "服务器名称", "Vidora 里显示的服名"),
            _item(overrides, "emby_username", "登录用户名", "Vidora 添加服务器时填的用户名，改后播放器侧也要同步改"),
            _item(overrides, "mount_lan_host", "挂载地址 · 局域网主机", "挂载指南六个地址的数据源：改这里，指南三模式局域网地址全更新（主机:端口）", "192.168.1.100:18097"),
            _item(overrides, "mount_tailscale_host", "挂载地址 · Tailscale 主机", "改这里，指南三模式 Tailscale 地址全更新；留空则指南不显示 Tailscale 行", "100.64.0.10:18097"),
            _item(overrides, "emby_password", "登录密码", "留空不改；当前内网免密时可不设"),
            {"key": "virtual_media_source", "label": "虚拟播放源", "secret": False,
             "editable": True, "kind": "toggle", "value": bool(vms), "configured": True,
             "source": "页面设置", "note": "点按钮直接切换：开启为虚拟条目提供占位流信息，便于播放器触发聚合；关闭仅输出纯元数据与 TMDB ID",
             "placeholder": ""},
            _readonly("supported_players", "目前支持的播放器", "Vidora · SenPlayer · Infuse", "老板真机测试均可挂载播放；标准 Emby 协议播放器亦可尝试"),
        ]},
        {"title": "网络代理（出站请求）", "items": [
            _item(overrides, "http_proxy", "HTTP 代理", "Trakt / TMDB / 海报走此代理；外部 Emby 按每条线路规则（默认直连，线路设为走代理/优先时才用此地址）", "http://192.168.1.66:7899"),
            _item(overrides, "https_proxy", "HTTPS 代理", "通常与 HTTP 代理填同一个", "http://192.168.1.66:7899"),
            _item(overrides, "no_proxy", "不走代理（NO_PROXY）", "填了代理而此项留空时，自动绕过本机/局域网/Tailscale 地址"),
        ]},
        {"title": "部署级（改需动 compose 并重启容器）", "items": [
            _readonly("version", "当前版本", config.VERSION),
            _readonly("database", "数据库", _db_display(), "账号密码只在 compose 里，不在此显示"),
            _readonly("poster_dir", "海报缓存目录", str(config.POSTER_DIR)),
            _readonly("backup_dir", "备份目录", str(config.BACKUP_DIR)),
            _readonly("legacy_backup", "历史冷备路径", str(config.LEGACY_BACKUP_PATH), "永久保留，禁止删除"),
            _readonly("api_token", "管理台 API Token（VL_API_TOKEN）", None, "改它会让现有调用方失效，须改 compose 后重启", configured=bool(str(config.API_TOKEN or "").strip()), secret=True),
        ]},
    ]
    from .app_state import read_state as _read_state
    with Session() as _rs:
        _rev = _read_state(_rs, STATE_KEY)[1]
    return {"groups": groups, "override_keys": sorted(overrides.keys()),
            "rev": _rev}
