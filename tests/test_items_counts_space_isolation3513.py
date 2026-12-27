"""统计空间隔离回归（v3.5.13）：/Items/Counts 曾 AV 显示全库、常规混 AV。

构造常规/午夜/AV 各含电影+节目+集数，另加墓碑与已合并样本，
三空间分别调用 items_counts 断言数值且三者之和等于全库去重总数；
normal（旧全库）应为常规+午夜、不混 AV。预热模式含 av_only。
"""
import uuid

import pytest

from app.db.session import (
    Session, engine, set_emby_mode_override, reset_emby_mode_override,
)
from app.emby_server import router as R
from app.models.schema import Base, Episode, Tombstone, Work


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


def _work(title, media_type, category, state, **kw):
    return Work(work_id=uuid.uuid4(), media_type=media_type,
                canonical_title=title, primary_category=category,
                classification_state=state, review_status="confirmed", **kw)


@pytest.fixture()
def seeded():
    works = [
        _work("常规电影", "movie", "电影", "normal"),
        _work("常规剧", "tv", "电视剧", "normal"),
        _work("午夜电影", "movie", "午夜剧场", "midnight"),
        _work("午夜剧", "tv", "午夜剧场", "midnight"),
        _work("AV电影", "movie", "AV", "av"),
        _work("AV剧", "tv", "AV", "av"),
        _work("墓碑电影", "movie", "电影", "normal"),
        _work("已合并电影", "movie", "电影", "normal"),
    ]
    works[-1].merged_into_work_id = works[0].work_id
    eps = []
    for w, n in [(works[1], 3), (works[3], 2), (works[5], 4)]:
        for i in range(1, n + 1):
            eps.append(Episode(episode_id=uuid.uuid4(), work_id=w.work_id,
                               season_number=1, episode_number=i))
    tomb = Tombstone(tombstone_id=uuid.uuid4(), work_id=works[6].work_id,
                     scope="work", active=True)
    with Session() as s:
        s.add_all(works + eps + [tomb])
        s.commit()
    yield
    with Session() as s:
        for e in eps:
            row = s.get(Episode, e.episode_id)
            if row:
                s.delete(row)
        row = s.get(Tombstone, tomb.tombstone_id)
        if row:
            s.delete(row)
        for w in works:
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


def test_items_counts_three_spaces(seeded):
    living = _counts("living_room")
    midnight = _counts("midnight_only")
    av = _counts("av_only")
    assert (living["MovieCount"], living["SeriesCount"],
            living["EpisodeCount"]) == (1, 1, 3)
    assert (midnight["MovieCount"], midnight["SeriesCount"],
            midnight["EpisodeCount"]) == (1, 1, 2)
    # 修复前 AV 为全库 (3,3,9)；常规混 AV 为 (2,2,7)
    assert (av["MovieCount"], av["SeriesCount"],
            av["EpisodeCount"]) == (1, 1, 4)
    for k in ("MovieCount", "SeriesCount", "EpisodeCount"):
        assert living[k] + midnight[k] + av[k] == {"MovieCount": 3,
                "SeriesCount": 3, "EpisodeCount": 9}[k]
    assert av["ItemCount"] == 1 + 1 + 4


def test_items_counts_normal_excludes_av(seeded):
    normal = _counts("normal")
    assert (normal["MovieCount"], normal["SeriesCount"],
            normal["EpisodeCount"]) == (2, 2, 5)


def test_warm_modes_include_av():
    import inspect
    src = inspect.getsource(R._warm_emby_views_caches)
    assert "av_only" in src
