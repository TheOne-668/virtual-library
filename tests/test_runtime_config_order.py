"""配置总览内部顺序（老板 2026-12-15）：数据流向 + 频率，密钥沉底不回显。"""
import pathlib, re

SRC = pathlib.Path(__file__).resolve().parents[1] / "backend/app/services/runtime_config.py"


def _groups_section():
    s = SRC.read_text()
    return s[s.index("groups = ["):]


def test_group_order():
    titles = re.findall(r'\{"title": "([^"]+)"', _groups_section())
    # v2.4.34 基本盘括号动态真实服名/未配置，不再写死
    assert '"title": _emby_title' in _groups_section()
    assert "未配置" in SRC.read_text() and "emby_base_status" in SRC.read_text()
    assert titles == [
        "MoviePilot 订阅中心",
        "外部服务",
        "Vidora 挂载（虚拟服对外身份）",
        "网络代理（出站请求）",
        "部署级（改需动 compose 并重启容器）",
    ]


def test_secret_fields_after_plain_fields():
    g = _groups_section()
    assert g.index("sync_interval_hours") < g.index("emby_new_apikey")
    assert g.index("mp_sync_interval_minutes") < g.index("mp_api_token")
    assert g.index("mount_tailscale_host") < g.index("emby_password")
    assert g.index("legacy_backup") < g.index(chr(34)+"api_token"+chr(34))
