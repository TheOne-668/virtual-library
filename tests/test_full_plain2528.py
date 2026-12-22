"""v2.5.28 明文全量：默认无密钥导出/演练/恢复、旧 enc 兼容、清理分开计数。"""
import json, sys, time
sys.path.insert(0, "backend")
from app.core import config
from app.db.session import init_db
from app.services.full_backup import export_full_backup, prune_full_backups, restore_full_backup, verify_full_backup
from app.worker import _prune_dir, list_backup_files
init_db()

def test_plain_full_default_no_key():
    fp = export_full_backup()  # 默认明文
    name = fp.rsplit("/", 1)[-1]
    assert name.startswith("vl-full-") and name.endswith(".jsonl") and not name.endswith(".enc")
    first = json.loads((config.BACKUP_DIR / name).read_text(encoding="utf-8").splitlines()[0])
    assert first["kind"] == "full_manifest" and first["encrypted"] is False
    assert verify_full_backup(name)["ok"]
    assert restore_full_backup(name)["ok"]
    listed = {x["name"]: x for x in list_backup_files()}
    assert listed[name]["kind"] == "full" and listed[name]["encrypted"] is False

def test_legacy_enc_still_restores():
    fp = export_full_backup(encrypt=True)
    name = fp.rsplit("/", 1)[-1]
    assert name.endswith(".jsonl.enc")
    assert verify_full_backup(name)["ok"] and restore_full_backup(name)["ok"]

def test_prune_separate_counts(tmp_path):
    for i in range(3):
        (tmp_path / f"vl-assets-2026010{i}-000000.jsonl").write_text("x")
        (tmp_path / f"vl-full-2026010{i}-000000.jsonl").write_text("x")
        time.sleep(0.01)
    (tmp_path / "vl-full-20250101-000000.jsonl.enc").write_text("x")
    _prune_dir(tmp_path, 2)
    assert len(list(tmp_path.glob("vl-assets-*.jsonl"))) == 2
    # 全量明文+旧 enc 共 4 份共享名额，留最新 2
    assert len(list(tmp_path.glob("vl-full-*"))) == 2
