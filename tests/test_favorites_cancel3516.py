"""收藏页 CancellationError 回归（v3.5.16）。

根因：人物索引全列全表扫描冷构建约 7 秒且无锁，收藏页并发头像请求
各自重复扫描打满线程池；头像远端抓图失败无负缓存，每次请求先同步
重试（TMDB 超时 12 秒）；未知图片 ID 逐个全表扫描 Genre/Studio。
修复：索引轻查询+单飞+SWR、头像负缓存 24 小时、命名实体缓存。
"""
import time
import uuid

import pytest

from app.db.session import Session, engine
from app.emby_server import router as R
from app.models.schema import Base, Work


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def seeded():
    w1 = Work(work_id=uuid.uuid4(), media_type="movie", canonical_title="收藏测试片",
              primary_category="电影", classification_state="normal",
              review_status="confirmed", genres=["剧情3516"],
              meta_json={"people": [{"Name": "演员甲3516", "Type": "Actor",
                                     "ProfilePath": "/x.jpg"}],
                         "studios": [{"Name": "片商甲3516"}]})
    w2 = Work(work_id=uuid.uuid4(), media_type="movie", canonical_title="AV收藏测试片",
              primary_category="AV", classification_state="av",
              review_status="confirmed", genres=[],
              meta_json={"av_people": [{"Name": "女优乙3516", "role": "女优"}]})
    with Session() as s:
        s.add_all([w1, w2])
        s.commit()
    R._PERSON_INDEX.update(at=0.0, map={}, refreshing=False)
    R._NAMED_ENTITY_CACHE.update(at=0.0, map={})
    yield w1, w2
    with Session() as s:
        for w in (w1, w2):
            row = s.get(Work, w.work_id)
            if row:
                s.delete(row)
        s.commit()
    R._PERSON_INDEX.update(at=0.0, map={}, refreshing=False)
    R._NAMED_ENTITY_CACHE.update(at=0.0, map={})


def test_person_index_light_build(seeded):
    with Session() as s:
        idx = R._person_index(s)
    names = {e["name"] for e in idx.values()}
    assert "演员甲3516" in names and "女优乙3516" in names
    ent = idx[R._det_id("person", "演员甲3516")]
    assert ent["profile_path"] == "/x.jpg"
    assert seeded[0].work_id in ent["work_ids"]


def test_person_index_swr_returns_stale(seeded):
    sentinel = {"x": {"name": "旧索引"}}
    R._PERSON_INDEX.update(at=time.time() - 9999, map=sentinel, refreshing=True)
    with Session() as s:
        t0 = time.time()
        out = R._person_index(s)
    assert out is sentinel
    assert time.time() - t0 < 1.0


def test_named_entity_cached(seeded):
    with Session() as s:
        dto = R._named_entity_dto(s, R._det_id("genre", "剧情3516"), "sid")
        assert dto and dto["Name"] == "剧情3516" and dto["ChildCount"] == 1
        dto2 = R._named_entity_dto(s, R._det_id("studio", "片商甲3516"), "sid")
        assert dto2 and dto2["Type"] == "Studio"
        assert R._named_entity_dto(s, "0" * 32, "sid") is None


def test_avatar_negative_cache(seeded, tmp_path, monkeypatch):
    from app.core import config
    monkeypatch.setattr(config, "POSTER_DIR", tmp_path)
    pdir = tmp_path / "persons"
    pdir.mkdir(parents=True)
    pid = R._det_id("person", "演员甲3516")
    (pdir / f"{pid}_gen.jpg").write_bytes(b"x" * 2048)
    calls = []

    class Boom:
        def __init__(self, *a, **k):
            calls.append(1)
            raise RuntimeError("should not fetch")
    monkeypatch.setattr(R.httpx, "Client", Boom)
    with Session() as s:
        R._person_index(s)
        data = R._person_avatar_bytes(s, pid)
    assert data == b"x" * 2048
    assert calls == []
