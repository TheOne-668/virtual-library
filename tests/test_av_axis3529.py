"""AV 混进常规纪录片回归（v3.5.29）。

41 部带 av_work_meta 却 classification_state=normal 的作品混进常规服
（初中出し解禁在纪录片）。根因：AV 入账已有作品分支不翻 AV 两轴、
影视全量重分类把 AV 翻回常规。修复：入账翻轴 + 重分类跳过 AV +
影视同步守卫 + 存量回填（手动改空间不动）。
"""
import uuid

import pytest

from app.db.session import Session, engine, _backfill_v3529
from app.models.schema import AppState, AvWorkMeta, Base, Work


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


def _mk(title, state, category, genres, meta=None, avmeta=True):
    w = Work(work_id=uuid.uuid4(), media_type="movie",
             canonical_title=title, primary_category=category,
             classification_state=state, review_status="confirmed",
             genres=genres, meta_json=meta or {})
    with Session() as s:
        s.add(w)
        if avmeta:
            s.add(AvWorkMeta(work_id=w.work_id,
                             primary_av_category="AV未分类（待复核）"))
        s.commit()
    return w.work_id


@pytest.fixture()
def rows():
    ids = [
        _mk("初中出し解禁", "normal", "纪录片", ["纪录"]),
        _mk("手动移到常规的AV", "normal", "日韩电影", ["剧情"],
            meta={"manual_category_override": True}),
        _mk("真纪录片", "normal", "纪录片", ["纪录"], avmeta=False),
    ]
    yield ids
    with Session() as s:
        for wid in ids:
            m = s.get(AvWorkMeta, wid)
            if m:
                s.delete(m)
            w = s.get(Work, wid)
            if w:
                s.delete(w)
        marker = s.get(AppState, "v3529_av_axis_done")
        if marker:
            s.delete(marker)
        s.commit()


def test_backfill_flips_av_axis(rows):
    _backfill_v3529()
    with Session() as s:
        w = s.get(Work, rows[0])
        assert w.classification_state == "av"
        assert w.primary_category == "AV"
        assert w.genres == []
        # 手动改空间不动
        w2 = s.get(Work, rows[1])
        assert w2.classification_state == "normal"
        assert w2.primary_category == "日韩电影"
        # 真纪录片不动
        w3 = s.get(Work, rows[2])
        assert w3.classification_state == "normal"
        assert w3.primary_category == "纪录片"
        assert w3.genres == ["纪录"]
