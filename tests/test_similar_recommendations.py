"""详情页底部推荐相关性回归：每部片推荐都一样。

根因：Similar 只按 primary_category + last_seen_at 倒序，同大类
每部都是同一批最近入库。修复后按同演职员/同类型/同片商/年代等
打分，且三空间严格隔离、墓碑排除。
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.db.session import (
    Session, engine, set_emby_mode_override, reset_emby_mode_override,
)
from app.emby_server import router as R
from app.models.schema import AvWorkMeta, Base, Tombstone, Work

NOW = datetime.now(timezone.utc)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


def _work(title, category, state, genres=None, people=None, year=2020,
          rating=7.0, seen_days=0, media_type="movie", studios=None):
    meta = {}
    if people:
        meta["people"] = [{"Name": n, "Type": "Actor"} for n in people]
    if studios:
        meta["studios"] = [{"Name": s} for s in studios]
    return Work(work_id=uuid.uuid4(), media_type=media_type,
                canonical_title=title, primary_category=category,
                classification_state=state, review_status="confirmed",
                genres=genres or [], meta_json=meta, year=year,
                rating=rating, last_seen_at=NOW - timedelta(days=seen_days))


@pytest.fixture()
def works():
    rows = [
        # 常规源片 A：爱情剧情，演员甲
        _work("爱情源片", "华语电影", "regular", ["爱情", "剧情"],
              ["演员甲", "导演乙"], year=2020, studios=["甲影业"]),
        # 与 A 同演员+同类型（旧入库）应排第一
        _work("同演员爱情片", "华语电影", "regular", ["爱情"],
              ["演员甲"], year=2021, seen_days=300, studios=["甲影业"]),
        # 与 A 同类型不同演员
        _work("同类型剧情片", "华语电影", "regular", ["剧情"],
              ["演员丁"], year=2019, seen_days=200),
        # 最近入库但与 A 无关：旧实现会霸占所有推荐首位
        _work("最新无关片", "华语电影", "regular", ["战争"],
              ["演员戊"], year=1990, seen_days=0, rating=9.9),
        # 常规源片 B：科幻动作，演员丙 —— 推荐应与 A 不同
        _work("科幻源片", "欧美电影", "regular", ["科幻", "动作"],
              ["演员丙"], year=2022),
        _work("同演员科幻片", "欧美电影", "regular", ["科幻"],
              ["演员丙"], year=2023, seen_days=300),
        _work("欧美最新无关片", "欧美电影", "regular", ["喜剧"],
              ["演员己"], year=1991, seen_days=0, rating=9.9),
        # 午夜/AV 同名演员同类型：不得串进常规推荐
        _work("午夜同演员片", "午夜剧场", "midnight", ["爱情"],
              ["演员甲"], year=2020),
        _work("AV源片", "AV", "av", [], None, year=2024),
        _work("AV同女优片", "AV", "av", [], None, year=2024,
              seen_days=300),
        _work("AV最新无关片", "AV", "av", [], None, year=2010,
              seen_days=0, rating=9.9),
    ]
    metas = [
        AvWorkMeta(work_id=rows[8].work_id, primary_av_category="有码",
                   version_categories=["有码"], av_tags=["中文字幕"],
                   actresses=["女优甲"], studio="Madonna"),
        AvWorkMeta(work_id=rows[9].work_id, primary_av_category="有码",
                   version_categories=["有码"], av_tags=["中文字幕"],
                   actresses=["女优甲"], studio="Madonna"),
        AvWorkMeta(work_id=rows[10].work_id, primary_av_category="无码",
                   version_categories=["无码"], av_tags=[],
                   actresses=["女优乙"], studio="S1"),
    ]
    # A 的 av_people 兜底不涉及；AV 源片演职走 av_people+actresses
    rows[8].meta_json = {"av_people": [{"name": "女优甲", "role": "女优"}]}
    rows[9].meta_json = {"av_people": [{"name": "女优甲", "role": "女优"}]}
    rows[10].meta_json = {"av_people": [{"name": "女优乙", "role": "女优"}]}
    tomb = Tombstone(work_id=rows[2].work_id, scope="work", active=True)
    with Session() as s:
        s.add_all(rows + metas + [tomb])
        s.commit()
    R._PERSON_INDEX["map"] = {}
    R._PERSON_INDEX["at"] = 0.0
    yield rows
    with Session() as s:
        s.delete(s.get(Tombstone, tomb.tombstone_id)) if s.get(Tombstone, tomb.tombstone_id) else None
        for m in metas:
            row = s.get(AvWorkMeta, m.work_id)
            if row:
                s.delete(row)
        for w in rows:
            row = s.get(Work, w.work_id)
            if row:
                s.delete(row)
        s.commit()
    R._PERSON_INDEX["map"] = {}


def _similar(mode, work, limit=12):
    tok = set_emby_mode_override(mode)
    try:
        res = R.similar_items(work.work_id.hex, Limit=limit)
        return [x["Name"] for x in res["Items"]]
    finally:
        reset_emby_mode_override(tok)


def test_similar_related_not_recent(works):
    names = _similar("living_room", works[0])
    # 同演员+同类型+同片商排第一，不是最近入库的无关片
    assert names[0] == "同演员爱情片"
    assert "最新无关片" in names
    assert names.index("最新无关片") > 0
    # 本片不推荐自己；墓碑片不出现；午夜/AV 不串入
    assert "爱情源片" not in names
    assert "同类型剧情片" not in names  # 墓碑
    assert "午夜同演员片" not in names
    assert not any(n.startswith("AV") for n in names)


def test_similar_differs_per_film(works):
    a = _similar("living_room", works[0])
    b = _similar("living_room", works[4])
    assert b[0] == "同演员科幻片"
    assert a != b


def test_similar_av_space(works):
    names = _similar("av_only", works[8])
    assert names[0] == "AV同女优片"
    assert all(n.startswith("AV") for n in names)
    assert "AV源片" not in names


def test_similar_midnight_isolation(works):
    names = _similar("midnight_only", works[7])
    assert "爱情源片" not in names
    assert "同演员爱情片" not in names
