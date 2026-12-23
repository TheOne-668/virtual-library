"""v2.5.77 六步回归：两轴/信号分级/锁定清洗口径/时间出处/墓碑指纹。"""
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services.classifier import (apply_assessment, assess_midnight,
                                     identity_fingerprint, identity_fingerprints,
                                     is_midnight_visible, is_regular_visible)
from app.services.time_provenance import may_export_last_played, record_last_played


def test_curated_library_strong_midnight():
    a = assess_midnight(library_name="午夜剧场-115")
    assert a["classification_state"] == "midnight" and a["review_status"] == "confirmed"

def test_nude_tag_strong():
    a = assess_midnight(tags=["露点"])
    assert a["classification_state"] == "midnight"

def test_genre_plus_rating_medium_midnight():
    a = assess_midnight(genres=["情色"], official_rating="NC-17")
    assert a["classification_state"] == "midnight" and a["review_status"] == "confirmed"

def test_single_genre_weak_pending_not_midnight():
    a = assess_midnight(genres=["情色"])
    assert a["classification_state"] == "normal" and a["review_status"] == "pending"

def test_porn_source_name_only_weak_pending():
    # Porn 服普通片：服名不一刀切午夜，pending 不进常规、全库可见
    a = assess_midnight(genres=["剧情"], source_name="Porn服（直连）")
    assert a["classification_state"] == "normal" and a["review_status"] == "pending"
    w = SimpleNamespace(primary_category="欧美电影", classification_state="normal",
                        review_status="pending")
    assert not is_regular_visible(w) and not is_midnight_visible(w)

def test_normal_confirmed_regular_visible():
    a = assess_midnight(genres=["剧情"], official_rating="PG-13")
    assert a == {**a, "classification_state": "normal", "review_status": "confirmed"}
    w = SimpleNamespace(primary_category="欧美电影", classification_state="normal",
                        review_status="confirmed")
    assert is_regular_visible(w)

def test_manual_single_not_overwritten():
    w = SimpleNamespace(primary_category="华语电影", classification_state="normal",
                        review_status="confirmed", classification_evidence={},
                        category_source="manual", meta_json={})
    apply_assessment(w, assess_midnight(tags=["露点"]), manual_single=True)
    assert w.primary_category == "华语电影" and w.classification_state == "normal"
    assert "classification_suggestion" in w.meta_json

def test_bulk_lock_corrected_by_strong():
    w = SimpleNamespace(primary_category="华语电影", classification_state="normal",
                        review_status="confirmed", classification_evidence={},
                        category_source="manual", meta_json={})
    apply_assessment(w, assess_midnight(tags=["露点"]), bulk_lock=True)
    assert w.classification_state == "midnight" and w.primary_category == "午夜剧场"

def test_time_unknown_not_filled_and_provenance_upgrade():
    fake_newer = datetime(2026, 12, 22, 23, 13, tzinfo=timezone.utc)
    real_older = datetime(2026, 5, 1, 20, 0, tzinfo=timezone.utc)
    o = SimpleNamespace(last_played_at=fake_newer, last_played_source="", meta_json={})
    assert record_last_played(o, None, "emby") is False
    # 真实出处覆盖无出处假最大值（哪怕更旧）
    assert record_last_played(o, real_older, "trakt") is True
    assert o.last_played_at == real_older and o.last_played_source == "trakt"
    # 低可信不覆盖
    assert record_last_played(o, fake_newer, "derived") is False

def test_blocked_fake_and_export_gate():
    dt = datetime(2026, 12, 22, 23, 13, tzinfo=timezone.utc)
    o = SimpleNamespace(last_played_at=None, last_played_source="",
                        meta_json={"blocked_fake_last_played": [dt.isoformat()]})
    assert record_last_played(o, dt, "emby") is False
    d = SimpleNamespace(last_played_at=dt, last_played_source="derived")
    assert may_export_last_played(d) is False
    m = SimpleNamespace(last_played_at=dt, last_played_source="manual")
    assert may_export_last_played(m) is True

def test_tombstone_fingerprint_new_identity():
    fp = identity_fingerprint("movie", "某 片", 2020, "123", "tt9")
    assert fp == "tmdb:movie:123"
    # 换服无 TMDB、只有 IMDb/标题年份也能命中交集
    fps = identity_fingerprints("movie", "某片", 2020, "", "tt9")
    assert "imdb:movie:tt9" in fps and "title:movie:某片:2020" in fps
