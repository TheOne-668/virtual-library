"""年份不显示回归（v2.4.51）：Emby 未回 ProductionYear 时用首映日期派生，
已有作品年份为空时同步回填，不覆盖已有年份。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.db.session import Session, init_db
from app.services.sync_engine import _find_or_create_work

init_db()


def test_year_derived_from_premiere_date_on_create():
    with Session() as s:
        w, created = _find_or_create_work(
            s, media_type="movie", title="年份派生测试片", year=None,
            meta_json={"premiere_date": "2016-05-18T00:00:00.0000000Z"},
            tmdb_id="999000001",
        )
        s.commit()
        assert created and w.year == 2016


def test_existing_null_year_backfilled_not_overwritten():
    with Session() as s:
        w, _ = _find_or_create_work(
            s, media_type="movie", title="年份回填测试片", year=None,
            meta_json={}, tmdb_id="999000002",
        )
        s.commit()
        assert w.year is None
        w2, created2 = _find_or_create_work(
            s, media_type="movie", title="年份回填测试片", year=1999,
            meta_json={}, tmdb_id="999000002",
        )
        s.commit()
        assert not created2 and w2.year == 1999
        # 已有年份不被后续同步覆盖
        w3, _ = _find_or_create_work(
            s, media_type="movie", title="年份回填测试片", year=2001,
            meta_json={"premiere_date": "2001-01-01T00:00:00.0000000Z"},
            tmdb_id="999000002",
        )
        s.commit()
        assert w3.year == 1999
