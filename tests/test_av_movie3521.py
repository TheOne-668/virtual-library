"""AV 里番算电影回归（v3.5.21，哥哥定）。

AV 单文件 episodic 作品（media_type=tv、无季集）此前播放器侧
Series 空壳、Counts 节目 137 集数 0。修复后 AV 一律 Movie：
Counts 电影含全部 AV、节目 0；DTO Type=Movie 带 MediaSources；
IncludeItemTypes=Movie 含里番、Series 不含；常规/午夜不变。
"""
import uuid

import pytest

from app.db.session import (
    Session, engine, set_emby_mode_override, reset_emby_mode_override,
)
from app.emby_server import router as R
from app.models.schema import Base, Work


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


def _work(title, mt, category, state):
    return Work(work_id=uuid.uuid4(), media_type=mt,
                canonical_title=title, primary_category=category,
                classification_state=state, review_status="confirmed",
                genres=[], meta_json={})


@pytest.fixture()
def works():
    rows = [
        _work("常规电影", "movie", "电影", "regular"),
        _work("常规剧", "tv", "电视剧", "regular"),
        _work("午夜片", "movie", "午夜剧场", "midnight"),
        _work("AV电影", "movie", "AV", "av"),
        _work("AV里番", "tv", "AV", "av"),
    ]
    with Session() as s:
        s.add_all(rows)
        s.commit()
    yield rows
    with Session() as s:
        for w in rows:
            row = s.get(Work, w.work_id)
            if row:
                s.delete(row)
        s.commit()


def _counts(mode):
    tok = set_emby_mode_override(mode)
    try:
        return R.items_counts()
    finally:
        reset_emby_mode_override(tok)


def _q(mode, **kw):
    tok = set_emby_mode_override(mode)
    try:
        with Session() as s:
            rows, total = R._query_works(s, limit=200, **kw)
            return {w.canonical_title for w in rows}, total
    finally:
        reset_emby_mode_override(tok)


def test_av_counts_all_movie(works):
    av = _counts("av_only")
    assert av["MovieCount"] == 2 and av["SeriesCount"] == 0
    assert av["EpisodeCount"] == 0
    reg = _counts("living_room")
    assert reg["MovieCount"] == 1 and reg["SeriesCount"] == 1
    mid = _counts("midnight_only")
    assert mid["MovieCount"] == 1 and mid["SeriesCount"] == 0


def test_av_dto_movie(works):
    av_tv = works[4]
    dto = R._work_dto(av_tv, "sid")
    assert dto["Type"] == "Movie"
    assert dto["IsFolder"] is False
    assert dto["MediaType"] == "Video"
    assert dto.get("MediaSources")
    assert "ChildCount" not in dto
    reg_tv = R._work_dto(works[1], "sid")
    assert reg_tv["Type"] == "Series" and reg_tv["IsFolder"] is True


def test_include_types_av_movie(works):
    assert _q("av_only", include_types="Movie") == ({"AV电影", "AV里番"}, 2)
    assert _q("av_only", include_types="Series") == (set(), 0)
    assert _q("living_room", include_types="Movie") == ({"常规电影"}, 1)
    assert _q("living_room", include_types="Series") == ({"常规剧"}, 1)
