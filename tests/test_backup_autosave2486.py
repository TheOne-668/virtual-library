"""v2.4.86：备份间隔/保留份数选择即保存并提示；目的地表单标签/占位/布局。"""
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "backend/app/static/index.html").read_text(encoding="utf-8")


def test_backup_selects_autosave_with_visible_status():
    assert 'id="bkInterval" class="sel" onchange="saveBackupCfg()"' in HTML
    assert 'id="bkMaxKeep" class="sel" onchange="saveBackupCfg()"' in HTML
    assert 'id="bkSaveStatus"' in HTML
    assert "选择即自动保存" in HTML
    assert "保存中…" in HTML
    assert "已保存：" in HTML
    assert "保存失败，已恢复原设置" in HTML
    assert "服务器回读不一致" in HTML


def test_destination_form_labels_and_placeholders():
    for text in ("WebDAV 地址", "目录路径（容器内绝对路径）", "115 网盘备份",
                 "NAS 本地备份", "/data/backups2", "网盘登录账号",
                 "密码已存，留空不改", "bk-dest", "bk-2col"):
        assert text in HTML, text
