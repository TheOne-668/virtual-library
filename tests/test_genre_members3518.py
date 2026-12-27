"""分类成员回归（v3.5.18）：详情点分类进去没有对应资源。

根因：v3.5.15 详情展示 AV 分类（av_work_meta），但成员查询
Genres= 只查 works.genres（AV 恒空）；GenreIds/StudioIds 未接；
/Genres 列表与命名实体计数同漏 AV。覆盖三空间隔离与同类入口。
"""
import uuid

import pytest

from app.db.session import (
    Session, engine, set_emby_mode_override, reset_emby_mode_override,
)
from app.emby_server import router as R
from app.models.schema import AvWorkMeta, Base, Work


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


def _work(title, category, state, genres=None, meta=None):
    return Work(work_id=uuid.uuid4(), media_type="movie",
                canonical_title=title, primary_category=category,
                classification_state=state, review_status="confirmed",
                genres=genres or [], meta_json=meta or {})


@pytest.fixture()
def works():
    rows = [
        _work("常规爱情片", "电影", "regular", ["爱情"],
              {"studios": [{"Name": "常规影业"}]}),
        _work("午夜片", "午夜剧场", "midnight", ["情色"]),
        _work("AV片1", "AV", "av"),
        _work("AV片2", "AV", "av"),
    ]
    metas = [
        AvWorkMeta(work_id=rows[2].work_id, primary_av_category="有码",
                   version_categories=["有码", "中文字幕"], av_tags=["VR"],
                   studio="Madonna"),
        AvWorkMeta(work_id=rows[3].work_id, primary_av_category="有码",
                   version_categories=["有码"], av_tags=[], studio="S1"),
    ]
    with Session() as s:
        s.add_all(rows + metas)
        s.commit()
    R._NAMED_ENTITY_CACHE["map"] = {}
    R._NAMED_ENTITY_CACHE["at"] = 0.0
    yield rows
    with Session() as s:
        for m in metas:
            row = s.get(AvWorkMeta, m.work_id)
            if row:
                s.delete(row)
        for w in rows:
            row = s.get(Work, w.work_id)
            if row:
                s.delete(row)
        s.commit()
    R._NAMED_ENTITY_CACHE["map"] = {}


def _q(mode, **kw):
    tok = set_emby_mode_override(mode)
    try:
        with Session() as s:
            rows, total = R._query_works(s, limit=200, **kw)
            return {w.canonical_title for w in rows}, total
    finally:
        reset_emby_mode_override(tok)


def test_genres_filter_av_categories(works):
    # 详情点「有码」：修复前 0 部
    assert _q("av_only", genres_filter="有码") == ({"AV片1", "AV片2"}, 2)
    assert _q("av_only", genres_filter="中文字幕") == ({"AV片1"}, 1)
    assert _q("av_only", genres_filter="VR") == ({"AV片1"}, 1)
    # 三空间隔离不串
    assert _q("living_room", genres_filter="有码") == (set(), 0)
    assert _q("av_only", genres_filter="爱情") == (set(), 0)
    assert _q("living_room", genres_filter="爱情") == ({"常规爱情片"}, 1)
    assert _q("midnight_only", genres_filter="情色") == ({"午夜片"}, 1)


def test_genre_and_studio_ids(works):
    assert _q("av_only", genre_ids=R._det_id("genre", "有码")) == ({"AV片1", "AV片2"}, 2)
    assert _q("av_only", studio_ids=R._det_id("studio", "Madonna")) == ({"AV片1"}, 1)
    assert _q("av_only", studios_filter="Madonna") == ({"AV片1"}, 1)
    assert _q("living_room", studio_ids=R._det_id("studio", "常规影业")) == ({"常规爱情片"}, 1)
    # 未知 ID 不误放全库
    assert _q("av_only", genre_ids="0" * 32) == (set(), 0)


def test_list_genres_and_named_entity_av(works):
    tok = set_emby_mode_override("av_only")
    try:
        items = {x["Name"]: x["ChildCount"] for x in R.list_genres(ParentId="")["Items"]}
    finally:
        reset_emby_mode_override(tok)
    assert items.get("有码") == 2
    assert items.get("中文字幕") == 1
    assert "爱情" not in items
    with Session() as s:
        dto = R._named_entity_dto(s, R._det_id("genre", "有码"), "sid")
        sdto = R._named_entity_dto(s, R._det_id("studio", "Madonna"), "sid")
    assert dto and dto["Name"] == "有码" and dto["ChildCount"] >= 2
    assert sdto and sdto["Name"] == "Madonna" and sdto["ChildCount"] >= 1
