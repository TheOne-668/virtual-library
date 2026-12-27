"""每线代理规则单测（v2.4.69）：四种模式 + 冷却恢复切回 + 私网强制直连。"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
# 本地直跑时 backend 不存在则回退到同目录 services 包布局
try:
    from app.services import route_policy as rp
except Exception:  # pragma: no cover
    sys.path.insert(0, os.path.dirname(__file__))
    from services import route_policy as rp

import httpx
import pytest

URL = "https://provider.example.com/emby/System/Info/Public"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7899")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7899")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    rp.reset_route_state()
    yield
    rp.reset_route_state()


def factory(behaviour, calls):
    """behaviour: route -> 'ok' | 'connect_error' | status_code int"""
    def make(route):
        def handler(request):
            calls.append(route)
            b = behaviour[route]
            if b == "connect_error":
                raise httpx.ConnectError("boom", request=request)
            if isinstance(b, int):
                return httpx.Response(b, json={})
            return httpx.Response(200, json={"ok": True})
        return httpx.MockTransport(handler)
    return make


def test_default_and_legacy_is_direct():
    assert rp.normalize_route_mode(None) == "direct"
    assert rp.normalize_route_mode("") == "direct"
    assert rp.normalize_route_mode("bogus") == "direct"
    assert rp.normalize_route_mode("proxy_only") == "proxy"


def test_direct_never_uses_proxy():
    calls = []
    with pytest.raises(httpx.ConnectError):
        rp.routed_request("GET", URL, route_mode="direct", route_key="k1",
                          transport_factory=factory(
                              {"direct": "connect_error", "proxy": "ok"}, calls))
    assert calls == ["direct"]


def test_proxy_only_never_direct():
    calls = []
    with pytest.raises(httpx.ConnectError):
        rp.routed_request("GET", URL, route_mode="proxy", route_key="k2",
                          transport_factory=factory(
                              {"direct": "ok", "proxy": "connect_error"}, calls))
    assert calls == ["proxy"]


def test_direct_first_falls_back_to_proxy_on_connect_error():
    calls = []
    resp, used = rp.routed_request(
        "GET", URL, route_mode="direct_first", route_key="k3",
        transport_factory=factory({"direct": "connect_error", "proxy": "ok"}, calls))
    assert resp.status_code == 200 and calls == ["direct", "proxy"]
    assert used == "直连→代理"


def test_proxy_first_falls_back_to_direct_on_502():
    calls = []
    resp, used = rp.routed_request(
        "GET", URL, route_mode="proxy_first", route_key="k4",
        transport_factory=factory({"proxy": 502, "direct": "ok"}, calls))
    assert resp.status_code == 200 and calls == ["proxy", "direct"]
    assert used == "代理→直连"


def test_401_does_not_switch():
    calls = []
    resp, used = rp.routed_request(
        "GET", URL, route_mode="direct_first", route_key="k5",
        transport_factory=factory({"direct": 401, "proxy": "ok"}, calls))
    assert resp.status_code == 401 and calls == ["direct"] and used == "直连"


def test_post_502_does_not_switch_but_transport_does():
    calls = []
    resp, _ = rp.routed_request(
        "POST", URL, route_mode="direct_first", route_key="k6",
        transport_factory=factory({"direct": 502, "proxy": "ok"}, calls))
    assert resp.status_code == 502 and calls == ["direct"]
    calls.clear(); rp.reset_route_state()
    resp, used = rp.routed_request(
        "POST", URL, route_mode="direct_first", route_key="k6",
        transport_factory=factory({"direct": "connect_error", "proxy": "ok"}, calls))
    assert resp.status_code == 200 and calls == ["direct", "proxy"]


def test_private_forced_direct_even_proxy_mode():
    for url in ("http://192.168.1.100:8096/emby", "http://host.docker.internal:8096/emby",
                "http://100.64.0.10:8096/emby", "http://localhost:8096/emby",
                "http://10.0.0.5:8096/emby", "http://172.16.1.2:8096/emby"):
        assert rp.is_forced_direct(url), url
        assert rp.attempt_order("proxy", url, "kp") == ["direct"]
    assert not rp.is_forced_direct(URL)


def test_cooldown_then_probe_and_cut_back():
    key = "k7"
    # 1) 直连失败切代理，进入冷却
    calls = []
    _, used = rp.routed_request(
        "GET", URL, route_mode="direct_first", route_key=key,
        transport_factory=factory({"direct": "connect_error", "proxy": "ok"}, calls))
    assert used == "直连→代理"
    st = rp.route_state_for(key, URL, "direct_first")
    assert st["route_current"] == "proxy" and st["route_fail_count"] == 1
    assert 0 < st["route_next_probe_in_seconds"] <= 300
    # 2) 冷却期内只走代理，不双打直连（直连已恢复也不探）
    calls.clear()
    _, used = rp.routed_request(
        "GET", URL, route_mode="direct_first", route_key=key,
        transport_factory=factory({"direct": "ok", "proxy": "ok"}, calls))
    assert calls == ["proxy"] and "冷却中" in used
    # 3) 冷却到期：先探直连，成功切回并清计数
    with rp._LOCK:
        rp._STATE[rp._state_key(key, URL, "direct_first")]["cooldown_until"] = time.time() - 1
    calls.clear()
    _, used = rp.routed_request(
        "GET", URL, route_mode="direct_first", route_key=key,
        transport_factory=factory({"direct": "ok", "proxy": "ok"}, calls))
    assert calls == ["direct"] and used == "代理→直连（已切回）"
    st = rp.route_state_for(key, URL, "direct_first")
    assert st["route_current"] == "direct" and st["route_fail_count"] == 0
    assert "route_next_probe_in_seconds" not in st


def test_cooldown_probe_fail_extends_backoff():
    key = "k8"
    rp.routed_request("GET", URL, route_mode="proxy_first", route_key=key,
                      transport_factory=factory(
                          {"proxy": "connect_error", "direct": "ok"}, []))
    with rp._LOCK:
        rp._STATE[rp._state_key(key, URL, "proxy_first")]["cooldown_until"] = time.time() - 1
    calls = []
    _, used = rp.routed_request(
        "GET", URL, route_mode="proxy_first", route_key=key,
        transport_factory=factory({"proxy": "connect_error", "direct": "ok"}, calls))
    assert calls == ["proxy", "direct"] and used == "代理→直连"
    st = rp.route_state_for(key, URL, "proxy_first")
    assert st["route_fail_count"] == 2
    # 第二次冷却退避到约 10 分钟
    assert 300 < st["route_next_probe_in_seconds"] <= 600


def test_proxy_mode_without_proxy_config_raises(monkeypatch):
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)
    with pytest.raises(rp.RouteProxyNotConfigured):
        rp.routed_request("GET", URL, route_mode="proxy", route_key="k9")
    # direct_first 无代理配置退化只直连（不报错）
    calls = []
    resp, used = rp.routed_request(
        "GET", URL, route_mode="direct_first", route_key="k10",
        transport_factory=factory({"direct": "ok", "proxy": "ok"}, calls))
    assert resp.status_code == 200 and calls == ["direct"]
