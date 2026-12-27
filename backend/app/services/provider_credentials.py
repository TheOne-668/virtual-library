"""供源 Emby 密码加密存储 + token 失效自动重新登录（v2.4.54）。

口径（哥哥 2026-12-18 改定：存密码方便）：
- 密码 Fernet 加密后存 Source.config_json['password_enc']（密文进 DB），
  加密密钥单独存 VL_SECRET_DIR/provider-password.key（目录 700 / 文件 600），
  密钥与密文分离；明文不回显、不进日志。
- 401/403 时用存的密码自动重新登录换 token 一次（同源并发只登一次、
  失败后 30 分钟内不重复自动登录防狂刷），成功重置熔断，失败走原熔断告警。
- 手动重新登录：输密码登录成功才覆盖 token 并加密存密码；失败不覆盖旧 token、
  不存错密码。后台可改/清已存密码。
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..core import config

AUTO_RELOGIN_COOLDOWN_SECONDS = 1800  # 自动重登失败后 30 分钟内不再自动尝试

_LOCKS_GUARD = threading.Lock()
_SOURCE_LOCKS: Dict[str, threading.Lock] = {}


class ReloginError(RuntimeError):
    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


def _source_lock(source_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _SOURCE_LOCKS.setdefault(str(source_id), threading.Lock())


def _secret_dir() -> Path:
    return Path(os.environ.get("VL_SECRET_DIR") or getattr(config, "SECRET_DIR", "/data/secrets"))


def _fernet():
    from cryptography.fernet import Fernet

    env_key = (os.environ.get("VL_PROVIDER_SECRET_KEY") or "").strip()
    if env_key:
        return Fernet(env_key.encode())
    d = _secret_dir()
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    key_path = d / "provider-password.key"
    if not key_path.exists():
        key = Fernet.generate_key()
        try:
            fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            fd = None  # app/worker 同时首建竞态：对方已建好，读已存在 key 重试
        if fd is not None:
            try:
                os.write(fd, key)
            finally:
                os.close(fd)
    else:
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
    for _ in range(50):  # 竞态对方刚建文件未写完时短暂等待，避免读到空 key
        raw = key_path.read_bytes().strip()
        if raw:
            return Fernet(raw)
        time.sleep(0.02)
    return Fernet(key_path.read_bytes().strip())


def encrypt_password(password: str) -> str:
    return _fernet().encrypt((password or "").encode("utf-8")).decode("ascii")


def decrypt_password(enc: str) -> str:
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(str(enc or "").encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise ReloginError("已存密码解密失败（密钥文件可能丢失或被更换），请重新登录存入") from exc


def has_saved_password(cfg: Dict[str, Any]) -> bool:
    return bool(str((cfg or {}).get("password_enc") or "").strip())


def encrypt_access_token(token: str) -> str:
    """将 Emby 供源 access_token 使用与密码同源的 Fernet 密钥加密存库。"""
    tok = str(token or "").strip()
    return encrypt_password(tok) if tok else ""


def resolve_access_token(cfg: Optional[Dict[str, Any]]) -> str:
    """兼容读取 Emby 源凭据：优先解密 access_token_enc，平滑兼容存量明文 access_token / api_key。"""
    if not isinstance(cfg, dict):
        return ""
    enc = str(cfg.get("access_token_enc") or "").strip()
    if enc:
        try:
            dec = decrypt_password(enc).strip()
            if dec:
                return dec
        except Exception:
            pass
    return str(cfg.get("access_token") or cfg.get("api_key") or "").strip()


def _enabled_lines(cfg: Dict[str, Any], base_url: str) -> list:
    """启用线路 [(url, route_mode)]；无 lines 时回退 base_url 默认直连。"""
    from .stream_resolver import normalize_source_lines

    lines = [(ln["url"], ln.get("route_mode") or "direct")
             for ln in normalize_source_lines(cfg, base_url or "") if ln.get("enabled")]
    return lines or ([(base_url.rstrip("/"), "direct")] if base_url else [])


def _login_over_lines(lines, username: str, password: str,
                      source_id: str = "", on_attempt=None) -> Tuple[str, str, str, str]:
    """逐线登录：401/403 是账号问题立即停（不逐线放大）；网络/5xx 换下一线。
    每线按自身 route_mode 走直连/代理（v2.4.69）。

    v2.4.71：每次逐线尝试经 on_attempt(url, status_code, latency_ms, error)
    各记 1 次 relogin 并带线路（旧版只记 1 次汇总且无 line_url，多线尝试
    漏计、逐线对账差额）。延迟按单次尝试计时，401 停线逻辑不变。
    """
    from ..connectors.emby import EmbyAuthError, EmbyConnector
    from .stream_resolver import line_route_key

    def _report(url, status_code, t0, error=""):
        if on_attempt is None:
            return
        try:
            on_attempt(url, status_code, int((time.monotonic() - t0) * 1000), error)
        except Exception:
            pass  # 记账失败不影响登录本身

    last_exc: Optional[Exception] = None
    for url, mode in lines[:3]:
        t0 = time.monotonic()
        try:
            tok, uid, sname = EmbyConnector.authenticate_by_name(
                url, username, password, route_mode=mode,
                route_key=line_route_key(source_id, url) if source_id else "")
            _report(url, 200, t0)
            return tok, uid, sname, url
        except EmbyAuthError as exc:
            _report(url, exc.status_code, t0,
                    f"HTTP {exc.status_code}" if exc.status_code else type(exc).__name__)
            if exc.status_code in (401, 403):
                raise ReloginError(
                    f"登录被拒（HTTP {exc.status_code}），请核对用户名与密码",
                    status_code=exc.status_code,
                ) from exc
            last_exc = exc
        except Exception as exc:  # 网络/超时/5xx：换线再试
            _report(url, None, t0, type(exc).__name__)
            last_exc = exc
    raise ReloginError(f"连接供源服登录失败：{type(last_exc).__name__ if last_exc else '无可用线路'}")


def relogin_source(
    source_id: str,
    password: Optional[str] = None,
    *,
    username: Optional[str] = None,
    auto: bool = False,
    failed_token: str = "",
) -> Dict[str, Any]:
    """重新登录换 token。password=None 时用已存密码（自动重登）。

    成功：更新 access_token/user_id，输了密码则加密存入，重置熔断。
    失败：抛 ReloginError，旧 token 与已存密码不动。
    """
    from ..db.session import Session
    from ..models.schema import Source
    from . import provider_stats as pstats
    from .stream_resolver import clear_provider_cooldown, clear_resolve_cache

    try:
        sid = uuid.UUID(str(source_id))
    except ValueError as exc:
        raise ReloginError("bad source_id") from exc

    with _source_lock(str(sid)):
        with Session() as s:
            src = s.get(Source, sid)
            if not src:
                raise ReloginError("source not found")
            cfg = dict(src.config_json or {})
            cur_token = resolve_access_token(cfg)
            # 并发 401 时另一个线程可能已换好 token：直接复用，不重复登录
            if auto and failed_token and cur_token and cur_token != failed_token:
                return {"ok": True, "already_renewed": True, "token": cur_token,
                        "user_id": str(cfg.get("user_id") or "")}
            if auto:
                last = float(cfg.get("last_auto_relogin_at") or 0)
                if time.time() - last < AUTO_RELOGIN_COOLDOWN_SECONDS:
                    raise ReloginError("自动重新登录冷却中（30 分钟内已尝试过）")
            uname = (username or str(cfg.get("username") or "")).strip()
            if not uname:
                raise ReloginError("该源未记录用户名，请先在后台重新登录时填写")
            if password is None:
                if not has_saved_password(cfg):
                    raise ReloginError("未存密码，无法自动重新登录")
                password = decrypt_password(str(cfg.get("password_enc")))
            urls = _enabled_lines(cfg, src.base_url or "")
            if not urls:
                raise ReloginError("该源无启用线路")
            # 线路名映射（逐线记账带 line_name，与统计卡线路名一致）
            line_name_by_url = {}
            for _it in (cfg.get("lines") or []):
                if isinstance(_it, dict) and _it.get("url"):
                    line_name_by_url[str(_it["url"]).rstrip("/")] = str(_it.get("name") or _it.get("note") or "")
            for _bu in (cfg.get("backup_endpoints") or []):
                if isinstance(_bu, dict) and _bu.get("url"):
                    line_name_by_url.setdefault(str(_bu["url"]).rstrip("/"),
                                                str(_bu.get("name") or _bu.get("note") or "备用线路"))
            name = src.name
            if auto:
                cfg["last_auto_relogin_at"] = time.time()
                src.config_json = cfg
                s.commit()

        def _on_attempt(url, status_code, latency_ms, error):
            pstats.record_request(str(sid), "relogin", status_code, latency_ms, error,
                                  line_url=url,
                                  line_name=line_name_by_url.get(str(url).rstrip("/"), ""))

        try:
            tok, uid, sname, _used_url = _login_over_lines(
                urls, uname, password, str(sid), on_attempt=_on_attempt)
        except ReloginError as exc:
            with Session() as s:
                src = s.get(Source, sid)
                if src:
                    src.health_status = "degraded"
                    src.last_error = f"重新登录失败：{exc}"[:240]
                    s.commit()
            raise

        with Session() as s:
            src = s.get(Source, sid)
            if not src:
                raise ReloginError("source not found")
            cfg = dict(src.config_json or {})
            cfg["access_token_enc"] = encrypt_access_token(tok)
            cfg.pop("access_token", None)
            cfg["user_id"] = uid
            cfg["username"] = uname
            if sname:
                cfg["remote_server_name"] = sname
            # 输了密码才存（自动重登 password 来自已存密文，不重写）；空密码也存，
            # 表示该账号无密码、401 时可自动重登。
            cfg["password_enc"] = encrypt_password(password)
            cfg["password_saved_at"] = datetime.now(timezone.utc).isoformat()
            # v2.4.74 自动重登成功保留冷却时间戳，防新token立即失效时无限重登循环
            if not auto:
                cfg.pop("last_auto_relogin_at", None)
            src.config_json = cfg
            src.health_status = "ok"
            src.last_error = ""
            s.commit()
        pstats.reset_circuit(str(sid))
        clear_provider_cooldown(str(sid))
        clear_resolve_cache()
        return {"ok": True, "name": name, "token": tok, "user_id": uid,
                "password_saved": True}


def auto_relogin_on_auth(source_id: str, failed_token: str = "") -> Optional[Dict[str, Any]]:
    """401 时自动重登一次；无存密码/冷却中/失败返回 None（走原熔断）。
    v2.4.56：后台「401自动重登」开关关闭时直接返回 None，401 走原熔断不自动重登。"""
    if not source_id or source_id == "custom":
        return None
    try:
        from ..db.session import sync_policy_enabled
        if not sync_policy_enabled("auto_relogin_enabled"):
            return None
    except Exception:
        pass
    try:
        return relogin_source(source_id, None, auto=True, failed_token=failed_token)
    except Exception:
        return None


def clear_saved_password(source_id: str) -> bool:
    from ..db.session import Session
    from ..models.schema import Source

    try:
        sid = uuid.UUID(str(source_id))
    except ValueError:
        return False
    with Session() as s:
        src = s.get(Source, sid)
        if not src:
            return False
        s.expire(src)
        cfg = dict(src.config_json or {})
        cfg.pop("password_enc", None)
        cfg.pop("password_saved_at", None)
        cfg.pop("last_auto_relogin_at", None)
        src.config_json = cfg
        s.commit()
    return True
