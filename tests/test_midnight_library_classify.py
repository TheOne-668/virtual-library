"""v2.4.31 午夜分类：源库名信号、同步传参、TMDB 保留。"""
import pathlib
from app.services.classifier import classify_work

ROOT = pathlib.Path(__file__).resolve().parents[1]

def test_midnight_library_name():
    assert classify_work("movie", library_name="午夜剧场-115", genres=["Drama"], origin_country=["KR"])[0] == "午夜剧场"
    assert classify_work("movie", library_name="成人影院", genres=["Drama"])[0] == "午夜剧场"
    assert classify_work("movie", library_name="电影-115", genres=["Drama"], origin_country=["KR"])[0] == "日韩电影"

def test_sync_passes_library_name_and_upgrades():
    s = (ROOT / "backend/app/services/sync_engine.py").read_text()
    assert "library_name=library_name" in s
    assert 'meta_json["source_midnight"] = True' in s
    assert 'or cat == "午夜剧场"' in s

def test_tmdb_preserves_midnight():
    s = (ROOT / "backend/app/services/tmdb_enricher.py").read_text()
    assert "source_midnight" in s and "is_erotic=" in s
