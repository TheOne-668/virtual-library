"""行为化收集（P1）：原脚本式顶层断言包入 test 函数，断言不变。"""


def test_test_smart_stream_mode_script_assertions():
    """v2.3.76 流式代理智能判定单测：容器内 python tests/test_smart_stream_mode.py。

    老板 2026-12-15 指出：局域网地址肯定在家用，Tailscale 地址既可能在家也可能在外地。
    判定改按客户端实际来源 IP；Tailscale 来源按同设备近期局域网在场分在家/外地。
    """
    import pathlib, sys, time
    from types import SimpleNamespace
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
    from app.db.session import get_provider_settings, save_provider_settings
    from app.emby_server import router as R
    from app.emby_server.router import _stream_network_kind, _stream_transport_decision

    def req(host="", client="", device=""):
        headers = {}
        if host:
            headers["host"] = host
        if device:
            headers["authorization"] = f'MediaBrowser Client="Vidora", DeviceId="{device}"'
        return SimpleNamespace(headers=headers,
                               client=SimpleNamespace(host=client) if client else None)

    # 来源 IP 优先于 Host：局域网 IP 在家、Tailscale IP 待分、公网外地
    assert _stream_network_kind(req("100.64.0.10:18097", "192.168.1.50")) == "lan"
    assert _stream_network_kind(req("192.168.1.10:18097", "100.90.1.2")) == "tailscale"
    assert _stream_network_kind(req("192.168.1.10:18097", "203.0.113.9")) == "remote"
    assert _stream_network_kind(req("", "192.168.1.50")) == "lan"
    assert _stream_network_kind(req("", "100.90.1.2")) == "tailscale"
    assert _stream_network_kind(req("", "8.8.8.8")) == "remote"
    # 来源被 Docker 桥网关掩盖（172.16/12）才回退 Host
    assert _stream_network_kind(req("192.168.1.10:18097", "172.21.0.1")) == "lan"
    assert _stream_network_kind(req("100.64.0.10:18097", "172.21.0.1")) == "tailscale"
    assert _stream_network_kind(req("nas.example.com:18097", "172.21.0.1")) == "lan"
    assert _stream_network_kind(None) == "lan"

    smart_auto = {"stream_mode": "smart", "smart_tailscale_mode": "auto"}
    # 局域网来源代理、公网 302
    assert _stream_transport_decision(smart_auto, req(client="192.168.1.50")) == (True, "lan", "smart")
    assert _stream_transport_decision(smart_auto, req(client="203.0.113.9")) == (False, "remote", "smart")
    # Tailscale auto：同设备近期在局域网出现=在家走代理；没出现=外地 302
    R._DEVICE_LAN_SEEN.clear()
    assert _stream_transport_decision(smart_auto, req(client="100.90.1.2", device="phone1")) == (False, "tailscale_away", "smart")
    R.note_device_presence("192.168.1.50", {"authorization": 'MediaBrowser DeviceId="phone1"'})
    assert _stream_transport_decision(smart_auto, req(client="100.90.1.2", device="phone1")) == (True, "tailscale_home", "smart")
    # 在场过期（>30 分钟）回外地口径；别的设备不串
    R._DEVICE_LAN_SEEN["phone1"] = time.time() - 1801
    assert _stream_transport_decision(smart_auto, req(client="100.90.1.2", device="phone1"))[0] is False
    R.note_device_presence("192.168.1.50", {"authorization": 'MediaBrowser DeviceId="phone1"'})
    assert _stream_transport_decision(smart_auto, req(client="100.90.1.2", device="other"))[0] is False
    # Tailscale 来源不记在场（不能自己证明在家）
    R._DEVICE_LAN_SEEN.clear()
    R.note_device_presence("100.90.1.2", {"authorization": 'MediaBrowser DeviceId="phone1"'})
    assert _stream_transport_decision(smart_auto, req(client="100.90.1.2", device="phone1"))[0] is False
    # 手动固定覆盖 auto
    assert _stream_transport_decision({"stream_mode": "smart", "smart_tailscale_mode": "proxy"},
                                      req(client="100.90.1.2"))[0] is True
    assert _stream_transport_decision({"stream_mode": "smart", "smart_tailscale_mode": "redirect_302"},
                                      req(client="100.90.1.2", device="phone1"))[0] is False
    # 显式三档覆盖智能判定
    assert _stream_transport_decision({"stream_mode": "proxy"}, req(client="203.0.113.9"))[0] is True
    assert _stream_transport_decision({"stream_mode": "redirect_302"}, req(client="192.168.1.50"))[0] is False

    class FakeRow:
        def __init__(self, v): self.value = v
    class FakeSession:
        def __init__(self, v): self.v = v; self.merged = None
        def get(self, model, key): return FakeRow(self.v) if self.v is not None else None
        def merge(self, row): self.merged = row
        def commit(self): pass

    # 旧默认迁移：stream proxy->smart、tailscale redirect_302->auto；标记后手动固定不被覆盖
    assert get_provider_settings(FakeSession({"stream_mode": "proxy"}))["stream_mode"] == "smart"
    assert get_provider_settings(FakeSession(
        {"stream_mode": "proxy", "smart_stream_default_applied": True}))["stream_mode"] == "proxy"
    assert get_provider_settings(FakeSession({"smart_tailscale_mode": "redirect_302"}))["smart_tailscale_mode"] == "auto"
    assert get_provider_settings(FakeSession(
        {"smart_tailscale_mode": "redirect_302", "smart_tailscale_auto_applied": True}))["smart_tailscale_mode"] == "redirect_302"
    assert get_provider_settings(FakeSession(None))["stream_mode"] == "smart"
    assert get_provider_settings(FakeSession(None))["smart_tailscale_mode"] == "auto"
    fs = FakeSession({"stream_mode": "proxy"})
    out = save_provider_settings(fs, {"stream_mode": "proxy", "smart_tailscale_mode": "proxy"})
    assert out["stream_mode"] == "proxy" and out["smart_tailscale_mode"] == "proxy"
    assert fs.merged.value["smart_stream_default_applied"] is True
    assert fs.merged.value["smart_tailscale_auto_applied"] is True
    print("test_smart_stream_mode OK")
