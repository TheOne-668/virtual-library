"""每线代理规则（哥哥 2026-12-18 定稿，v2.4.69）。

口径：
- 默认 direct（只直连，不自动切代理）；存量线路无 route_mode 一律 direct。
- 单线四种：direct 只直连 / proxy 只走代理 /
  direct_first 直连优先、失败切代理 / proxy_first 代理优先、失败切直连。
- 无全局默认代理：供源线路请求一律 trust_env=False，代理地址只在该线
  规则需要时从 env/runtime 配置（HTTP(S)_PROXY，页面覆盖会写回 env）读取。
- 私网/localhost/host.docker.internal/Tailscale 100.64/10（及 NO_PROXY
  命中）强制直连，任何模式都不走代理。
- 切换触发：transport 错误（连接/超时/SSL/代理错误等），或 GET/HEAD
  返回 502/503/504。401/403/404 等业务状态不切路（切了也没用）。
- 恢复切回（哥哥补充）：优先路径失败进入冷却（5 分钟起、连续失败
  退避至 30 分钟封顶），冷却期内请求直接走备用路径（不每请求双打）；
  冷却到期后下次请求先探优先路径，成功切回并清失败计数，失败继续
  用备用并延长冷却。备用路径也失败时才顺带探一次优先路径兜底。
- 状态为进程内注册表（app/worker 各自一份）；测速会把 route_used
  写回 lines 配置持久化，列表接口叠加进程内最新状态显示。
"""
from __future__ import annotations

import ipaddress
import os
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

ROUTE_MODES = ("direct", "proxy", "direct_first", "proxy_first")
DEFAULT_ROUTE_MODE = "direct"
ROUTE_LABELS = {"direct": "直连", "proxy": "代理"}
FALLBACK_STATUS = (502, 503, 504)
COOLDOWN_BASE_SECONDS = 300.0     # 优先路径首次失败冷却 5 分钟
COOLDOWN_MAX_SECONDS = 1800.0     # 连续失败退避封顶 30 分钟

_PRIVATE_NETS = [
    ipaddress.ip_network(cidr)
    for cidr in (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "127.0.0.0/8", "169.254.0.0/16", "100.64.0.0/10",
        "::1/128", "fc00::/7", "fe80::/10",
    )
]
_PRIVATE_HOSTS = {"localhost", "host.docker.internal"}


class RouteProxyNotConfigured(httpx.TransportError):
    """该线要求走代理但未配置代理地址（env/runtime 均空）。"""


def normalize_route_mode(raw: Any) -> str:
    mode = str(raw or "").strip().lower()
    # 兼容早期草案命名（若存量/前端误传）
    mode = {"proxy_only": "proxy", "direct_only": "direct"}.get(mode, mode)
    return mode if mode in ROUTE_MODES else DEFAULT_ROUTE_MODE


def proxy_url_for(url: str) -> str:
    """代理地址读 env（runtime 页面覆盖会写回 env）；不硬编码凭据。"""
    scheme = (urllib.parse.urlparse(url or "").scheme or "https").lower()
    keys = ("HTTPS_PROXY", "https_proxy") if scheme == "https" else ("HTTP_PROXY", "http_proxy")
    for key in keys + ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy",
                       "HTTPS_PROXY", "https_proxy"):
        val = str(os.environ.get(key) or "").strip()
        if val:
            return val
    return ""


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url or "").hostname or "").strip().lower()
    except Exception:
        return ""


def _no_proxy_match(host: str) -> bool:
    raw = str(os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "")
    for item in raw.split(","):
        item = item.strip().lower()
        if not item:
            continue
        if item == "*":
            return True
        if "/" in item:  # CIDR
            try:
                if ipaddress.ip_address(host) in ipaddress.ip_network(item, strict=False):
                    return True
            except Exception:
                continue
            continue
        bare = item.lstrip(".").split(":")[0]
        if host == bare or host.endswith("." + bare):
            return True
    return False


def is_forced_direct(url: str) -> bool:
    """私网/localhost/host.docker.internal/Tailscale/NO_PROXY 强制直连。"""
    host = _host_of(url)
    if not host:
        return True
    if host in _PRIVATE_HOSTS or host.endswith(".local") or host.endswith(".internal"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and any(ip in net for net in _PRIVATE_NETS):
        return True
    return _no_proxy_match(host)


# ---------------- 恢复切回状态机（进程内） ----------------
# key -> {mode, fail_count, cooldown_until, current, route_used, updated_at}
_STATE: Dict[str, Dict[str, Any]] = {}
_LOCK = threading.Lock()


def _state_key(route_key: str, url: str, mode: str) -> str:
    if route_key:
        return f"{route_key}|{mode}"
    p = urllib.parse.urlparse(url or "")
    return f"{p.scheme}://{p.netloc}|{mode}"


def _preferred_backup(mode: str) -> Tuple[str, str]:
    return ("direct", "proxy") if mode == "direct_first" else ("proxy", "direct")


def attempt_order(mode: str, url: str, route_key: str = "",
                  now: Optional[float] = None) -> List[str]:
    """本次请求尝试顺序。冷却期内备用在前（优先只在备用也失败时兜底探）。"""
    mode = normalize_route_mode(mode)
    if is_forced_direct(url):
        return ["direct"]
    if mode == "direct":
        return ["direct"]
    if mode == "proxy":
        return ["proxy"]
    preferred, backup = _preferred_backup(mode)
    now = time.time() if now is None else now
    with _LOCK:
        st = _STATE.get(_state_key(route_key, url, mode)) or {}
        cooling = float(st.get("cooldown_until") or 0) > now
    return [backup, preferred] if cooling else [preferred, backup]


def _cooldown_seconds(fail_count: int) -> float:
    return min(COOLDOWN_BASE_SECONDS * (2 ** max(0, fail_count - 1)),
               COOLDOWN_MAX_SECONDS)


def record_attempt_result(mode: str, url: str, route_key: str,
                          attempts: List[Tuple[str, bool]],
                          now: Optional[float] = None) -> str:
    """按本次尝试序列更新状态机，返回 route_used 显示串。

    attempts: [(route, ok), ...] 实际尝试顺序；ok=该路拿到可用响应
    （非 transport 错误且非 GET/HEAD 502/503/504）。
    """
    mode = normalize_route_mode(mode)
    now = time.time() if now is None else now
    labels = [ROUTE_LABELS.get(r, r) for r, _ in attempts]
    ok_route = next((r for r, ok in attempts if ok), "")
    if len(attempts) <= 1:
        route_used = labels[0] if labels else ROUTE_LABELS["direct"]
        if attempts and not attempts[0][1]:
            route_used += "（失败）"
    elif ok_route:
        route_used = "→".join(labels)
    else:
        route_used = "→".join(labels) + "（均失败）"

    if mode in ("direct_first", "proxy_first") and not is_forced_direct(url):
        preferred, backup = _preferred_backup(mode)
        key = _state_key(route_key, url, mode)
        with _LOCK:
            st = dict(_STATE.get(key) or {})
            was_cooling = float(st.get("cooldown_until") or 0) > now
            pref_result = dict(attempts).get(preferred)
            if pref_result is True:
                # 优先路径成功：切回/保持优先，清失败计数与冷却
                if st.get("current") == backup:
                    route_used = (f"{ROUTE_LABELS[backup]}→{ROUTE_LABELS[preferred]}（已切回）"
                                  if len(attempts) == 1 else route_used + "（已切回）")
                st.update(fail_count=0, cooldown_until=0.0, current=preferred)
            elif pref_result is False:
                # 优先路径失败：失败计数+1，进入/延长冷却
                fails = int(st.get("fail_count") or 0) + 1
                st.update(fail_count=fails,
                          cooldown_until=now + _cooldown_seconds(fails),
                          current=backup if ok_route == backup else st.get("current", backup))
            else:
                # 本次没探优先（冷却期备用成功）：保持冷却，显示下次探测
                if ok_route == backup and was_cooling:
                    remain_min = max(1, int((float(st["cooldown_until"]) - now + 59) // 60))
                    route_used = f"{ROUTE_LABELS[backup]}（{ROUTE_LABELS[preferred]}冷却中，约{remain_min}分钟后探测）"
                    st["current"] = backup
            st.update(mode=mode, route_used=route_used, updated_at=now)
            _STATE[key] = st
    else:
        # 单路模式也登记最近实际路径，供列表叠加显示
        key = _state_key(route_key, url, mode)
        with _LOCK:
            _STATE[key] = {"mode": mode, "fail_count": 0, "cooldown_until": 0.0,
                           "current": attempts[0][0] if attempts else "direct",
                           "route_used": route_used, "updated_at": now}
    return route_used


def route_state_for(route_key: str, url: str, mode: str,
                    now: Optional[float] = None) -> Dict[str, Any]:
    """列表显示用：当前路径 + 冷却/下次探测（无状态返回空）。"""
    mode = normalize_route_mode(mode)
    now = time.time() if now is None else now
    with _LOCK:
        st = dict(_STATE.get(_state_key(route_key, url, mode)) or {})
    if not st:
        return {}
    out: Dict[str, Any] = {
        "route_used": st.get("route_used") or "",
        "route_current": st.get("current") or "",
        "route_fail_count": int(st.get("fail_count") or 0),
    }
    cooldown_until = float(st.get("cooldown_until") or 0)
    if cooldown_until > now:
        out["route_cooldown_until"] = cooldown_until
        out["route_next_probe_in_seconds"] = int(cooldown_until - now)
    return out


def reset_route_state() -> None:
    with _LOCK:
        _STATE.clear()


# ---------------- 同步请求 helper ----------------

def _is_retryable_status(method: str, status_code: int) -> bool:
    return method.upper() in ("GET", "HEAD") and status_code in FALLBACK_STATUS


def _make_client(route: str, url: str, timeout: Any,
                 headers: Optional[Dict[str, str]], follow_redirects: bool,
                 transport: Optional[httpx.BaseTransport] = None) -> httpx.Client:
    proxy = None
    if route == "proxy" and transport is None:
        proxy = proxy_url_for(url)
        if not proxy:
            raise RouteProxyNotConfigured("该线路设为走代理，但未配置代理地址（设置页网络代理为空）")
    # 重定向一律手动跟随（见 _request_following_redirects），client 层关掉，
    # 否则 httpx 只剥 Authorization，X-Emby-Token/X-API-KEY 等会跨主机外泄。
    return httpx.Client(timeout=timeout, headers=headers or {},
                        follow_redirects=False,
                        trust_env=False, proxy=proxy, transport=transport)


_CREDENTIAL_HEADERS = {"authorization", "x-emby-token", "x-mediabrowser-token",
                       "x-emby-authorization", "proxy-authorization",
                       "cookie", "x-api-key"}


def strip_cross_host_credentials(headers: dict, from_url: str, to_url: str) -> dict:
    """跨主机重定向剥离凭据头（v2.5.48 下沉 core，outbound 复用）。"""
    pa = urllib.parse.urlparse(from_url); pb = urllib.parse.urlparse(to_url)
    downgrade = pa.scheme.lower() == "https" and pb.scheme.lower() == "http"
    if (pa.hostname or "").lower() == (pb.hostname or "").lower() and not downgrade:
        return dict(headers or {})
    return {k: v for k, v in (headers or {}).items()
            if k.lower() not in _CREDENTIAL_HEADERS}


_REDIRECT_STATUS = (301, 302, 303, 307, 308)
_MAX_REDIRECTS = 10


def _request_following_redirects(cli: httpx.Client, method: str, url: str, *,
                                 headers: Optional[Dict[str, str]] = None,
                                 params: Any = None, json: Any = None,
                                 data: Any = None, content: Any = None,
                                 follow_redirects: bool = True,
                                 max_body_bytes: Optional[int] = None) -> httpx.Response:
    """手动跟随重定向（P1-2）：跨主机/https→http 降级剥离凭据头
    （Authorization/X-Emby-Token/X-Emby-Authorization/X-API-KEY/Cookie 等，
    复用 outbound.strip_cross_host_credentials）；同主机保留。
    303 与 301/302 的非 GET/HEAD 按 RFC 改 GET 并丢弃请求体。"""

    cur_method = str(method or "GET").upper()
    cur_url = url
    cur_headers: Dict[str, str] = dict(headers or {})
    cur_params, cur_json, cur_data, cur_content = params, json, data, content
    for _hop in range(_MAX_REDIRECTS + 1):
        if max_body_bytes is not None:
            # SYNC-16（v2.5.21）：预检类请求流式读并封顶，
            # 服务端忽略 Range 回 200 整片时也不全量入内存。
            with cli.stream(cur_method, cur_url, headers=cur_headers,
                            params=cur_params, json=cur_json,
                            data=cur_data, content=cur_content) as _sr:
                _chunks, _got = [], 0
                for _chunk in _sr.iter_bytes():
                    _chunks.append(_chunk)
                    _got += len(_chunk)
                    if _got >= max_body_bytes:
                        break
                resp = httpx.Response(
                    _sr.status_code, headers=_sr.headers,
                    content=b"".join(_chunks)[:max_body_bytes],
                    request=_sr.request)
        else:
            resp = cli.request(cur_method, cur_url, headers=cur_headers,
                               params=cur_params, json=cur_json,
                               data=cur_data, content=cur_content)
            resp.read()
        if not follow_redirects or resp.status_code not in _REDIRECT_STATUS:
            return resp
        location = resp.headers.get("location") or ""
        if not location:
            return resp
        nxt = urllib.parse.urljoin(cur_url, location)
        cur_headers = strip_cross_host_credentials(cur_headers, cur_url, nxt)
        if resp.status_code == 303 or (
                resp.status_code in (301, 302)
                and cur_method not in ("GET", "HEAD")):
            cur_method = "GET"
            cur_json = cur_data = cur_content = None
            cur_headers = {k: v for k, v in cur_headers.items()
                           if k.lower() not in ("content-length", "content-type")}
        cur_url, cur_params = nxt, None
    raise httpx.TooManyRedirects(
        f"重定向次数超过 {_MAX_REDIRECTS}", request=resp.request)


def routed_request(
    method: str,
    url: str,
    *,
    route_mode: str = DEFAULT_ROUTE_MODE,
    route_key: str = "",
    timeout: Any = 10.0,
    headers: Optional[Dict[str, str]] = None,
    params: Any = None,
    json: Any = None,
    data: Any = None,
    content: Any = None,
    follow_redirects: bool = True,
    transport_factory: Optional[Callable[[str], Optional[httpx.BaseTransport]]] = None,
    max_body_bytes: Optional[int] = None,
) -> Tuple[httpx.Response, str]:
    """按线路规则发请求，返回 (响应, route_used)。

    transport 错误或 GET/HEAD 502/503/504 切另一路（direct/proxy 单路不切）；
    两路都失败时抛最后一次 transport 错误，或返回最后一次 502/503/504 响应。
    transport_factory 仅供单元测试注入 MockTransport。
    """
    mode = normalize_route_mode(route_mode)
    order = attempt_order(mode, url, route_key)
    # 代理未配置时：direct_first 退化为只直连；proxy_first 直接走直连；
    # proxy（只走代理）不静默直连，抛错让上层记异常。
    if "proxy" in order and not proxy_url_for(url) and transport_factory is None:
        if mode == "proxy":
            record_attempt_result(mode, url, route_key, [("proxy", False)])
            raise RouteProxyNotConfigured("该线路设为走代理，但未配置代理地址（设置页网络代理为空）")
        order = [r for r in order if r != "proxy"] or ["direct"]

    attempts: List[Tuple[str, bool]] = []
    last_exc: Optional[Exception] = None
    last_resp: Optional[httpx.Response] = None
    for idx, route in enumerate(order):
        has_next = idx + 1 < len(order)
        transport = transport_factory(route) if transport_factory else None
        try:
            # headers 只走每请求传入：放 client 级会在重定向剥离后被合并回来
            with _make_client(route, url, timeout, None, follow_redirects,
                              transport=transport) as cli:
                resp = _request_following_redirects(
                    cli, method, url, headers=headers, params=params,
                    json=json, data=data, content=content,
                    follow_redirects=follow_redirects,
                    max_body_bytes=max_body_bytes)
        except httpx.TransportError as exc:
            attempts.append((route, False))
            last_exc = exc
            if has_next:
                continue
            route_used = record_attempt_result(mode, url, route_key, attempts)
            exc.route_used = route_used  # type: ignore[attr-defined]
            raise
        if _is_retryable_status(method, resp.status_code) and has_next:
            attempts.append((route, False))
            last_resp = resp
            continue
        attempts.append((route, not _is_retryable_status(method, resp.status_code)))
        route_used = record_attempt_result(mode, url, route_key, attempts)
        resp.route_used = route_used  # type: ignore[attr-defined]
        return resp, route_used
    # 两路都 502/503/504：返回最后一路响应
    route_used = record_attempt_result(mode, url, route_key, attempts)
    if last_resp is not None:
        last_resp.route_used = route_used  # type: ignore[attr-defined]
        return last_resp, route_used
    raise last_exc or RuntimeError("routed_request 无可用路径")  # pragma: no cover
