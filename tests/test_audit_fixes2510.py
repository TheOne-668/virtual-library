# v2.5.10 审计五项+cover 可见性修复回归
import pathlib, os, threading
root = pathlib.Path(__file__).resolve().parent.parent
routes = (root/"backend/app/api/v1/routes.py").read_text()
html = (root/"backend/app/static/index.html").read_text()

def test_backup_save_async_probe():
    save = routes.split("def save_backup_settings",1)[1].split("@router.post",1)[0]
    assert "probe_backup_destination" not in save  # 请求内不再串行探测
    assert "probe_pending" in save and "_run_backup_probes_async" in routes
    assert "_BACKUP_PROBE_TIMEOUT_SECONDS = 60" in routes
    assert "probe_pending" in html and "监测连通性中" in html  # 前端轮询

def test_key_race_retry():
    src = (root/"backend/app/services/provider_credentials.py").read_text()
    assert "except FileExistsError" in src

def test_key_concurrent_first_create(tmp_path, monkeypatch):
    monkeypatch.setenv("VL_SECRET_DIR", str(tmp_path/"secrets"))
    monkeypatch.delenv("VL_PROVIDER_SECRET_KEY", raising=False)
    from app.services.provider_credentials import encrypt_password, decrypt_password
    errs, outs = [], []
    def run():
        try: outs.append(encrypt_password("pw"))
        except Exception as e: errs.append(e)
    ts = [threading.Thread(target=run) for _ in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert not errs and len(outs) == 8
    assert all(decrypt_password(o) == "pw" for o in outs)

def test_on_demand_prune():
    from app.services import stream_resolver as sr
    import time
    sr._ON_DEMAND_LAST.clear()
    old = time.time() - sr.ON_DEMAND_DEDUP_SECONDS*3
    for i in range(600): sr._ON_DEMAND_LAST[(f"w{i}",1,1)] = old
    sr._ON_DEMAND_LAST[("fresh",1,1)] = time.time()
    sr._prune_caches()
    assert ("fresh",1,1) in sr._ON_DEMAND_LAST and len(sr._ON_DEMAND_LAST) == 1

def test_flush_on_exit_wired():
    assert "flush_stats()" in (root/"backend/app/main.py").read_text()
    assert "flush_stats()" in (root/"backend/app/worker.py").read_text()

def test_sync_runs_index():
    assert "ix_sync_runs_started_at" in (root/"backend/app/models/schema.py").read_text()
    assert "ix_sync_runs_started_at" in (root/"backend/app/db/session.py").read_text()

def test_cover_visibility_before_custom():
    seg = routes.split("def get_collection_cover",1)[1].split("@router.",1)[0]
    assert seg.index("_collection_visible") < seg.index("_load_custom_cover")
