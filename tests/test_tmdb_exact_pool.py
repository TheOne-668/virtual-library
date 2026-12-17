"""源池聚合口径：只认 TMDB ID 精确；未入库=主库没有，橙点只标源池全无缺源（老板 2026-12-15 定）。"""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
from app.services.stream_resolver import is_work_missing_source, is_work_not_in_library, work_source_label

class W:
    def __init__(self, asset, avail=None):
        self.asset_status = asset
        self.meta_json = {"provider_availability": avail} if avail else {}

def test_pool_available_unlib_but_playable():
    # 主库没有仍标未入库；源池有资源可播，不标橙点缺源
    w = W("intent", "available")
    assert is_work_not_in_library(w) and not is_work_missing_source(w)
    assert work_source_label(w) == "未入库"

def test_pool_missing_orange():
    w = W("intent", "missing")
    assert is_work_not_in_library(w) and is_work_missing_source(w)
    assert work_source_label(w) == "未入库"

def test_unprobed_unlib_not_orange():
    w = W("intent")
    assert is_work_not_in_library(w) and not is_work_missing_source(w)
    assert work_source_label(w) == "未入库"

def test_owned_never_orange():
    assert not is_work_missing_source(W("owned", "missing"))
    assert work_source_label(W("owned", "missing")) == "已入库"

def test_no_title_fallback_in_provider_query():
    src = (pathlib.Path(__file__).resolve().parents[1] / "backend/app/services/stream_resolver.py").read_text(encoding="utf-8")
    assert '"SearchTerm": title' not in src
    assert 'pids.get("Tmdb")' in src
    assert "matched_tmdb_id" in src

if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("ok", name)
