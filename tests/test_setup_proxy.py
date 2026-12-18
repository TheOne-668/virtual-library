"""v2.4.32 配置向导网络代理步：校验、测试保存、向导顺序。"""
import pathlib
import pytest
from fastapi import HTTPException
from app.api.v1.setup_routes import _norm_proxy

ROOT = pathlib.Path(__file__).resolve().parents[1]

def test_norm_proxy():
    assert _norm_proxy("", "HTTP 代理") == ""
    assert _norm_proxy(" http://192.168.1.10:7899/ ", "HTTP 代理") == "http://192.168.1.10:7899"
    for bad in ("192.168.1.10:7899", "socks5://127.0.0.1:1080", "http://:7899"):
        with pytest.raises(HTTPException):
            _norm_proxy(bad, "HTTP 代理")

def test_wizard_proxy_step_before_tmdb():
    s = (ROOT / "dist-release/build-tools/setup.html").read_text()
    assert "'部署检查','网络代理','连 Emby'" in s
    assert s.index("网络代理") < s.index("TMDB API Key")
    assert "/api/v1/setup/test-proxy" in s
    assert "'http_proxy','https_proxy','no_proxy'" in s

def test_proxy_endpoint_saves_immediately():
    s = (ROOT / "backend/app/api/v1/setup_routes.py").read_text()
    assert '"/test-proxy"' in s and "require_setup_admin" in s
    assert 'save_runtime_config({"http_proxy": http_p' in s
    assert "api.themoviedb.org/3/configuration" in s
