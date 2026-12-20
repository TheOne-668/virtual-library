"""v2.4.91/92：已保存备份目的地默认折叠，保存成功后自动折叠，刷新重渲染保持。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "backend/app/static/index.html").read_text(encoding="utf-8")
ROUTES = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
CONFIG = (ROOT / "backend/app/core/config.py").read_text(encoding="utf-8")


def test_save_success_collapses_destination_cards():
    assert "window._bkExpandedIds" in HTML
    assert "(r.destinations||[]).forEach(d=>{if(d.id)window._bkExpandedIds.delete(d.id);})" in HTML
    assert "bk-dest${collapsed?' collapsed':''}" in HTML
    assert 'onclick="toggleBkDest(this,${i})"' in HTML
    assert "备份目的地保存失败" in HTML


def test_save_backup_settings_invalidates_dashboard_cache():
    assert 'invalidate_response_keys("dashboard:")' in ROUTES
    # v2.5.13 中10：不再钉死具体版本号，改格式校验 + 与 config 单一来源对碰
    import re
    m = re.search(r'^VERSION = "(\d+)\.(\d+)\.(\d+)"$', CONFIG, re.M)
    assert m, "config.py VERSION 格式异常"
    from app.core.config import VERSION
    assert VERSION == ".".join(m.groups())
