"""常规收藏混午夜存量回归（v3.5.35）。

根因：午夜人物（翁虹 scope=midnight）作品点收藏想看入账时只靠
TMDB adult 标记判分类，港产三级片 adult=false 无信号判
normal/confirmed，《外賣情人》《靈界誘惑》混进常规收藏。
修复：空间决定分类（Web scope/人物 scope、播放器午夜空间），
midnight_intake 强信号归午夜；存量回填翻回。
"""
import pathlib

from app.services.classifier import assess_midnight


def test_midnight_intake_is_strong_midnight():
    a = assess_midnight(genres=["情色"], curated_midnight=True)
    assert a["classification_state"] == "midnight"
    assert a["review_status"] == "confirmed"
    # 对照：无信号（旧口径 adult=false）判 normal，正是混入根源
    b = assess_midnight(genres=[])
    assert b["classification_state"] == "normal"


def test_person_want_uses_scope_not_tmdb_adult():
    src = pathlib.Path("backend/app/api/v1/persons_routes.py").read_text()
    want = src.split("def person_work_want", 1)[1]
    assert "person_fav_scope(fav or {})" in want
    assert '"midnight_intake": True' in want


def test_player_synthetic_favorite_uses_space():
    src = pathlib.Path("backend/app/emby_server/router.py").read_text()
    assert '_o_midnight = bool(_oent.get("adult")) or _ospace == "midnight"' in src
    assert '"midnight_intake": True' in src


def test_stock_backfill_registered():
    src = pathlib.Path("backend/app/db/session.py").read_text()
    assert "_backfill_v3535" in src
    assert "v3535_person_want_midnight_done" in src
    assert "manual_category_override" in src.split("_backfill_v3535", 1)[1].split("def init_db", 1)[0]
