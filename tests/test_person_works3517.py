"""人物作品完整性回归（v3.5.17）：点开演员作品没显示完整。

根因：PersonIds 筛选 / 动态人物 / 人物收藏写入只查 meta.people，
AV 演职员在 av_people（name 小写键）+ av_work_meta.actresses，
实测收藏 7 位女优应有 11-57 部、people 命中全 0。
覆盖：三空间 PersonIds、actresses/creator 兜底、动态人物、
详情演员合并、人物索引计数与列表对账。
"""
import uuid

import pytest

from app.db.session import (
    Session, engine, save_favorite_persons, set_emby_mode_override,
    reset_emby_mode_override,
)
from app.emby_server import router as R
from app.models.schema import AvWorkMeta, Base, Work


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


def _work(title, category, state, meta):
    return Work(work_id=uuid.uuid4(), media_type="movie",
                canonical_title=title, primary_category=category,
                classification_state=state, review_status="confirmed",
                meta_json=meta)


@pytest.fixture()
def works():
    rows = [
        _work("常规片", "电影", "regular",
              {"people": [{"Name": "John Doe", "Type": "Actor"}]}),
        _work("午夜片", "午夜剧场", "midnight",
              {"people": [{"Name": "午夜演员", "Type": "Actor"}]}),
        _work("AV片1", "AV", "av",
              {"av_people": [{"name": "AV女优", "role": "女优"}]}),
        # actresses 兜底：av_people 只有导演，女优只在 av_work_meta
        _work("AV片2", "AV", "av",
              {"av_people": [{"name": "某导演", "role": "导演"}]}),
        # creator 兜底
        _work("AV片3", "AV", "av", {}),
    ]
    metas = [
        AvWorkMeta(work_id=rows[3].work_id, actresses=["AV女优"]),
        AvWorkMeta(work_id=rows[4].work_id, creator_group="主播甲"),
    ]
    with Session() as s:
        s.add_all(rows + metas)
        s.commit()
    R._PERSON_INDEX["map"] = {}
    R._PERSON_INDEX["at"] = 0.0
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
        save_favorite_persons(s, [])
        s.commit()
    R._PERSON_INDEX["map"] = {}


def _query(mode, person_name):
    tok = set_emby_mode_override(mode)
    try:
        with Session() as s:
            rows, total = R._query_works(
                s, person_ids=R._det_id("person", person_name), limit=200)
            return {w.canonical_title for w in rows}, total
    finally:
        reset_emby_mode_override(tok)


def test_person_ids_three_spaces(works):
    assert _query("living_room", "John Doe") == ({"常规片"}, 1)
    assert _query("midnight_only", "午夜演员") == ({"午夜片"}, 1)
    # AV：av_people + actresses 兜底两部都齐（修复前 0 部）
    assert _query("av_only", "AV女优") == ({"AV片1", "AV片2"}, 2)
    assert _query("av_only", "主播甲") == ({"AV片3"}, 1)
    # 跨空间不串
    assert _query("living_room", "AV女优") == (set(), 0)
    assert _query("av_only", "John Doe") == (set(), 0)


def test_dyn_person_works_av(works):
    with Session() as s:
        save_favorite_persons(s, [{"person_id": R._det_id("person", "AV女优"),
                                   "name": "AV女优", "scope": "av"}])
        s.commit()
    tok = set_emby_mode_override("av_only")
    try:
        with Session() as s:
            key = "person_" + R._det_id("person", "AV女优")[:16]
            got = {w.canonical_title for w in R._dyn_works(s, set(), key)}
    finally:
        reset_emby_mode_override(tok)
    assert got == {"AV片1", "AV片2"}


def test_person_index_and_dto_count(works):
    with Session() as s:
        idx = R._build_person_index(s)
    ent = idx[R._det_id("person", "AV女优")]
    assert len(ent["work_ids"]) == 2
    assert R._det_id("person", "主播甲") in idx
    tok = set_emby_mode_override("av_only")
    try:
        with Session() as s:
            dto = R._person_dto(s, R._det_id("person", "AV女优"), "sid")
    finally:
        reset_emby_mode_override(tok)
    assert dto["ChildCount"] == 2  # 与 PersonIds 列表 total 对账


def test_detail_people_merge_actresses(works):
    w = works[3]
    with Session() as s:
        row = s.get(Work, w.work_id)
        dto = R._enrich_detail_dto(s, row, {"People": R._people_dto(row)})
    names = [p["Name"] for p in dto["People"]]
    assert "某导演" in names and "AV女优" in names
