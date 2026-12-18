"""v2.4.87：保存备份设置不立即清理快照；api no-store；保存回填守卫；目的地名称与地址同行。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "backend/app/static/index.html").read_text(encoding="utf-8")
ROUTES = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
WORKER = (ROOT / "backend/app/worker.py").read_text(encoding="utf-8")
CONFIG = (ROOT / "backend/app/core/config.py").read_text(encoding="utf-8")


def test_version_2487():
    assert "VERSION = \"2.5.1\"" in CONFIG


def test_save_settings_does_not_prune_but_export_does():
    save = ROUTES.split("def save_backup_settings", 1)[1].split("@router.post", 1)[0]
    assert "prune_old_backups" not in save
    export = WORKER.split("def export_portable_backup", 1)[1].split("def main", 1)[0]
    assert "prune_old_backups(cfg.get(\"max_keep\", 3))" in export


def test_api_no_store_and_save_guard():
    assert "cache:'no-store'" in HTML
    assert "window._bkSavedAt=Date.now()" in HTML
    assert "Date.now()-(window._bkSavedAt||0)>=10000" in HTML
    assert "document.getElementById('bkMaxKeep').value=String(r.max_keep)" in HTML


def test_destination_name_target_same_row():
    assert ".bk-dest-row{display:flex;gap:10px;flex-wrap:wrap}" in HTML
    assert ".bk-dest-row .bk-name{flex:0 0 calc(25% - 5px)" in HTML
    assert ".bk-dest-row .bk-target{flex:1 1 260px" in HTML
    assert HTML.count("bk-field bk-name") == 1
    assert HTML.count("bk-field bk-target") == 2
