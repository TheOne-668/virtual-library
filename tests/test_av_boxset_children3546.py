"""AV 合集按子条目自动分类 v3.5.46。

哥哥定：今后遇到同样情况自动分类。合集无番号恒进待审核，改看
子条目分类+整理路径，一致才归，混合保留待审核，人工锁不覆盖，
已定类不被下轮 ingest/reclassify 打回。
"""
import uuid
from datetime import datetime, timezone

import pytest

from app.db.session import Session, engine
from app.domain.av.classifier import av_path_category_hint, decide_av_boxset_category
from app.infra.av_store import apply_av_boxset_child_classification
from app.models.schema import AvWorkMeta, Base, Work

TAG = "3546boxset"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


def test_decide_unanimous_with_path():
    d = decide_av_boxset_category(
        ["FC2", "FC2"], ["FC2", "FC2"])
    assert d is not None and d.category == "FC2"


def test_decide_cracked_path_compatible_with_leaked():
    # 无码破解目录下子条目 VL 主分类为无码流出（版本下沉），相容
    d = decide_av_boxset_category(["无码流出"], ["无码破解"])
    assert d is not None and d.category == "无码流出"


def test_decide_mixed_stays_pending():
    assert decide_av_boxset_category(
        ["有码", "无码流出"], ["日本有码", "无码破解"]) is None


def test_decide_path_conflict_stays_pending():
    assert decide_av_boxset_category(["有码"], ["FC2"]) is None


def test_decide_path_only_single_mapping():
    d = decide_av_boxset_category([], ["日本有码", "日本有码"])
    assert d is not None and d.category == "有码"
    # 无码破解一对多，不单独定类
    assert decide_av_boxset_category([], ["无码破解"]) is None


def test_path_hint():
    assert av_path_category_hint(
        "/media/02-自动整理/日本有码/女优/MVSD-367/MVSD-367-C.strm") == "日本有码"
    assert av_path_category_hint("/media/FC2/FC2-123.strm") == "FC2"
    assert av_path_category_hint("") == ""


def _seed(session, title, **kw):
    w = Work(
        work_id=uuid.uuid4(), media_type="movie", canonical_title=title,
        original_title=title, sort_title=title, primary_category="AV",
        classification_state="av", review_status="pending",
        asset_status="owned", year=2024, genres=[], meta_json={},
        first_seen_at=NOW, created_at=NOW, last_seen_at=NOW, **kw)
    session.add(w)
    session.flush()
    session.add(AvWorkMeta(
        work_id=w.work_id, identity_track="uncoded_fingerprint",
        primary_av_category="AV未分类（待复核）",
        version_categories=["AV未分类（待复核）"], updated_at=NOW))
    session.flush()
    return w


def test_apply_and_locked_and_mixed():
    with Session() as s:
        w = _seed(s, f"{TAG}-fc2")
        res = apply_av_boxset_child_classification(
            s, w, ["FC2", "FC2"],
            ["/m/FC2/a.strm", "/m/FC2/b.strm"])
        assert res["applied"] and res["category"] == "FC2"
        assert w.review_status == "confirmed"
        assert (w.meta_json or {}).get("av_boxset_child_category") == "FC2"
        meta = s.get(AvWorkMeta, w.work_id)
        assert meta.primary_av_category == "FC2"

        mixed = _seed(s, f"{TAG}-mixed")
        res = apply_av_boxset_child_classification(
            s, mixed, ["有码", "无码流出"],
            ["/m/日本有码/a.strm", "/m/无码破解/b.strm"])
        assert not res["applied"] and mixed.review_status == "pending"

        locked = _seed(s, f"{TAG}-locked", category_locked=True)
        res = apply_av_boxset_child_classification(
            s, locked, ["FC2"], ["/m/FC2/a.strm"])
        assert not res["applied"] and res["reason"] == "locked"
        s.rollback()
