"""v2.5.76 午夜自动分类：不按 Porn 服一刀切，手动锁定优先。"""
from pathlib import Path
from app.services.classifier import classify_work
ROOT=Path(__file__).resolve().parents[1]
def test_porn_server_name_not_signal():
    s=(ROOT/"backend/app/services/progress_sync.py").read_text()
    assert "library_name=src.name" not in s
    assert classify_work("movie", genres=["剧情"], origin_country=["CN"])[0]=="华语电影"
def test_erotic_signals():
    assert classify_work("movie", genres=["情色"])[0]=="午夜剧场"
    assert classify_work("movie", genres=["剧情"], tags=["露点"])[0]=="午夜剧场"
    assert classify_work("movie", genres=["剧情"], official_rating="NC-17")[0]=="午夜剧场"
    assert classify_work("movie", genres=["剧情"], official_rating="CA-18+", origin_country=["CN"])[0]!="午夜剧场"
def test_manual_lock_priority_code():
    for f in ["backend/app/services/sync_engine.py","backend/app/services/tmdb_enricher.py"]:
        assert "category_locked and work.category_source == \"manual\"" in (ROOT/f).read_text()
    assert "if w.category_locked:" in (ROOT/"backend/app/api/v1/routes.py").read_text()
