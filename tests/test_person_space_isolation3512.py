"""人物空间隔离回归（v3.5.12）：AV 空间 Vidora 人物收藏曾显示常规+午夜。

覆盖路由映射层（旧 test_person_fav_isolation 只测过滤函数，漏了映射）：
- _person_fav_amode / _person_fav_scope_for_mode 三空间 + 未知 fail-closed
- _fav_persons 三空间只见本空间人物
- /Persons 路由三空间只见本空间人物
- _dyn_works person_ 作品按空间过滤（AV 只见 AV 作品）
"""
import uuid

import pytest

from app.db.session import (
    Session, engine, save_favorite_persons, set_emby_mode_override,
    reset_emby_mode_override,
)
from app.emby_server import router as R
from app.models.schema import Base, Work

PERSONS = [
    {"person_id": "p-regular", "name": "常规演员", "scope": "regular"},
    {"person_id": "p-midnight", "name": "午夜演员", "scope": "midnight"},
    {"person_id": "p-av", "name": "AV女优", "scope": "av"},
    {"person_id": "p-legacy", "name": "存量演员"},
]


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def fav_persons():
    with Session() as s:
        save_favorite_persons(s, [dict(p) for p in PERSONS])
        s.commit()
    yield
    with Session() as s:
        save_favorite_persons(s, [])
        s.commit()


def _names(mode):
    tok = set_emby_mode_override(mode)
    try:
        with Session() as s:
            return sorted(p["name"] for p in R._fav_persons(s))
    finally:
        reset_emby_mode_override(tok)


def test_amode_mapping():
    assert R._person_fav_amode("living_room") == "exclude"
    assert R._person_fav_amode("midnight_only") == "only"
    assert R._person_fav_amode("av_only") == "av"
    assert R._person_fav_amode("normal") == "all"
    assert R._person_fav_amode("bogus") == "exclude"  # fail-closed
    assert R._person_fav_amode("") == "exclude"


def test_scope_mapping():
    assert R._person_fav_scope_for_mode("living_room") == "regular"
    assert R._person_fav_scope_for_mode("midnight_only") == "midnight"
    assert R._person_fav_scope_for_mode("av_only") == "av"
    assert R._person_fav_scope_for_mode("bogus") == "regular"


def test_fav_persons_three_spaces(fav_persons):
    assert _names("living_room") == ["存量演员", "常规演员"]
    assert _names("midnight_only") == ["午夜演员"]
    assert _names("av_only") == ["AV女优"]  # 修复前这里是常规+午夜


def test_persons_route_three_spaces(fav_persons):
    for mode, expect in [("living_room", {"常规演员", "存量演员"}),
                         ("midnight_only", {"午夜演员"}),
                         ("av_only", {"AV女优"})]:
        tok = set_emby_mode_override(mode)
        try:
            out = R.list_persons(SearchTerm="", IsFavorite=None, Filters="")
        finally:
            reset_emby_mode_override(tok)
        assert {i["Name"] for i in out["Items"]} == expect
        assert out["TotalRecordCount"] == len(expect)


def _mk_work(title, category, state):
    return Work(work_id=uuid.uuid4(), media_type="movie", canonical_title=title, primary_category=category,
                classification_state=state, review_status="confirmed",
                meta_json={"people": [{"Name": "跨界演员", "Type": "Actor"}]})


def test_dyn_person_works_space_filter(fav_persons, monkeypatch):
    works = [_mk_work("常规片", "电影", "regular"),
             _mk_work("午夜片", "午夜剧场", "midnight"),
             _mk_work("AV片", "AV", "av")]
    with Session() as s:
        # 人物收藏需含该演员（_dyn_works 按收藏名反查）
        save_favorite_persons(s, [{"person_id": "p-x", "name": "跨界演员",
                                   "scope": "av"}])
        s.add_all(works)
        s.commit()
    monkeypatch.setattr(R, "_alive_works", lambda session, dead: list(works))
    key = "person_" + R._det_id("person", "跨界演员")[:16]
    try:
        for mode, expect in [("av_only", {"AV片"})]:
            tok = set_emby_mode_override(mode)
            try:
                with Session() as s:
                    got = {w.canonical_title for w in R._dyn_works(s, set(), key)}
            finally:
                reset_emby_mode_override(tok)
            assert got == expect
    finally:
        with Session() as s:
            for w in works:
                row = s.get(Work, w.work_id)
                if row:
                    s.delete(row)
            save_favorite_persons(s, [])
            s.commit()
