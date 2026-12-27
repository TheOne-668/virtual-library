"""批次2回归（v3.5.25）：AV enrich 全路径 / Latest / 搜索 /
ParentId 语义 / Persons 全量 / Studios / Tags / 计数同源 /
片商 ID 统一 / 集剧照 / 季 ProviderIds。"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.db.session import (
    Session, engine, set_emby_mode_override, reset_emby_mode_override,
)
from app.emby_server import router as R
from app.models.schema import AvWorkMeta, Base, Episode, Tombstone, Work
from app.services.perf_cache import invalidate_all_read_caches

TAG = "3525batch2"
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


def _work(title, cat, state="normal", media="movie", **kw):
    base = dict(
        work_id=uuid.uuid4(), media_type=media,
        canonical_title=f"{TAG}-{title}", original_title=f"{TAG}orig-{title}",
        sort_title=f"{TAG}-{title}", primary_category=cat,
        classification_state=state, review_status="confirmed",
        asset_status="owned", year=2024, genres=[f"{TAG}类型"],
        intake_tags=[f"{TAG}标签"],
        meta_json={
            "people": [{"Name": f"{TAG}演员", "Type": "Actor", "Role": "主演"}],
            "studios": [{"Id": "99999", "Name": f"{TAG}片商"}],
            "official_rating": "PG-13", "runtime_ticks": 3600 * 10_000_000,
            "premiere_date": "2024-05-01",
        },
        first_seen_at=NOW - timedelta(days=30),
        created_at=NOW - timedelta(days=30),
        last_seen_at=NOW,
    )
    base.update(kw)
    return Work(**base)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def seeded():
    reg = _work("常规片", "华语电影", is_pinned=True, pinned_at=NOW, year=1931)
    reg2 = _work("常规片续集", "华语电影")
    av = _work("AV片", "AV", state="av", media="tv", genres=[],
               meta_json={"av_people": [{"name": f"{TAG}女优", "role": "女优"}]})
    series = _work("常规剧", "国产剧", media="tv", season_count=1,
                   episode_count=2, tmdb_id="3525001")
    dead_work = _work("墓碑片", "华语电影")
    works = [reg, reg2, av, series, dead_work]
    meta = AvWorkMeta(
        work_id=av.work_id, identity_track="episodic",
        canonical_code=f"{TAG.upper()}-001", actresses=[f"{TAG}女优"],
        studio=f"{TAG}AV片商", series_name=f"{TAG}系列",
        release_date="2023-03-04", is_episodic=True,
        duration_seconds=5400, primary_av_category="2D 里番",
        version_categories=["中文字幕版"], av_tags=[f"{TAG}AV标签"],
        has_zh_sub=True)
    eps = [
        Episode(episode_id=uuid.uuid4(), work_id=series.work_id,
                season_number=1, episode_number=1, title="第一集",
                meta_json={"still_path": "/still3525.jpg",
                           "premiere_date": "2024-01-01"},
                first_seen_at=NOW - timedelta(days=1)),
        Episode(episode_id=uuid.uuid4(), work_id=series.work_id,
                season_number=1, episode_number=2, title="第二集",
                meta_json={}, first_seen_at=NOW - timedelta(hours=1)),
    ]
    tomb = Tombstone(tombstone_id=uuid.uuid4(), scope="work",
                     work_id=dead_work.work_id, active=True,
                     reason="test", actor="test")
    with Session() as s:
        s.add_all(works)
        s.commit()
        s.add_all([meta, tomb] + eps)
        s.commit()
    R._NAMED_ENTITY_CACHE.update({"map": {}, "at": 0.0})
    R._PERSON_INDEX.update({"map": {}, "at": 0.0})
    invalidate_all_read_caches(history=True)
    yield {"reg": reg, "reg2": reg2, "av": av, "series": series,
           "dead": dead_work, "eps": eps}
    with Session() as s:
        for row in [s.get(Tombstone, tomb.tombstone_id),
                    s.get(AvWorkMeta, av.work_id)] + \
                   [s.get(Episode, e.episode_id) for e in eps] + \
                   [s.get(Work, w.work_id) for w in works]:
            if row:
                s.delete(row)
        s.commit()
    R._NAMED_ENTITY_CACHE.update({"map": {}, "at": 0.0})
    R._PERSON_INDEX.update({"map": {}, "at": 0.0})
    invalidate_all_read_caches(history=True)


def _mode(mode, fn):
    tok = set_emby_mode_override(mode)
    try:
        return fn()
    finally:
        reset_emby_mode_override(tok)


def test_av_enrich_full_fields_and_movie_type(seeded):
    def run():
        with Session() as s:
            w = s.get(Work, seeded["av"].work_id)
            dto = R._work_dto(w, "sid")
            assert dto["Type"] == "Movie"  # 里番 episodic 按 Movie
            assert "ChildCount" not in dto
            items = R._enrich_works_dtos(s, [w], [dto])
            d = items[0]
            assert d["RunTimeTicks"] == 5400 * 10_000_000
            assert d["ProviderIds"]["AvCode"] == f"{TAG.upper()}-001"
            assert d["PremiereDate"].startswith("2023-03-04")
            assert d["ProductionYear"] == 2023
            assert "中文字幕" in d["Tags"] and f"{TAG}AV标签" in d["Tags"]
            assert d["Genres"] and d["Studios"][0]["Name"] == f"{TAG}AV片商"
            assert any(p["Name"] == f"{TAG}女优" for p in d["People"])
    _mode("av_only", run)


def test_studio_id_unified_and_named_counts(seeded):
    def run():
        with Session() as s:
            w = s.get(Work, seeded["reg"].work_id)
            dto = R._work_dto(w, "sid")
            sid_ = dto["Studios"][0]["Id"]
            assert sid_ == R._det_id("studio", f"{TAG}片商")  # 非上游 99999
            ent_dto = R._named_entity_dto(s, sid_, "sid")
            assert ent_dto and ent_dto["ChildCount"] >= 2
            # 墓碑片同类型/片商不计数：类型计数 = 存活常规+剧（墓碑除外）
            g = R._named_entity_dto(s, R._det_id("genre", f"{TAG}类型"), "sid")
            assert g["ChildCount"] == 3  # reg/reg2/series，墓碑不计
            assert g["ImageTags"]["Primary"]
    _mode("living_room", run)
    # AV 空间看不到常规类型
    _mode("av_only", lambda: _assert_named_none())


def _assert_named_none():
    with Session() as s:
        assert R._named_entity_dto(
            s, R._det_id("genre", f"{TAG}类型"), "sid") is None


def test_search_fields_exact_and_wildcard(seeded):
    def q(term):
        with Session() as s:
            rows, total = R._query_works(s, search_term=term, limit=50)
            return [r.canonical_title for r in rows], total
    _mode("living_room", lambda: (
        _assert_in(f"{TAG}-常规片", q(f"{TAG}演员")[0]),   # 演员
        _assert_in(f"{TAG}-常规片", q(f"{TAG}片商")[0]),   # 片商
        _assert_in(f"{TAG}-常规片", q(f"{TAG}类型")[0]),   # 类型
        _assert_eq(q(f"{TAG}_常规片")[1], 0),              # _ 通配转义
        _assert_eq(q("%")[1] < 100, True),                 # % 不返全库
        _assert_eq(q(f"{TAG}-常规片")[0][0], f"{TAG}-常规片"),  # 精确优先
    ))
    _mode("av_only", lambda: (
        _assert_in(f"{TAG}-AV片", q(f"{TAG.upper()}-001")[0]),  # 番号
        _assert_in(f"{TAG}-AV片", q(f"{TAG}女优")[0]),
    ))
    hints = _mode("living_room", lambda: R.search_hints(SearchTerm="  ", Limit=25, ParentId=""))
    assert hints["SearchHints"] == [] and hints["TotalRecordCount"] == 0


def _assert_in(x, lst):
    assert x in lst


def _assert_eq(a, b):
    assert a == b


def test_parent_id_entities(seeded):
    def run():
        with Session() as s:
            for pid, expect in [
                (R._det_id("genre", f"{TAG}类型"), seeded["reg"].work_id),
                (R._det_id("studio", f"{TAG}片商"), seeded["reg"].work_id),
                (R._det_id("tag", f"{TAG}标签"), seeded["reg"].work_id),
                (R._det_id("year", "1931"), seeded["reg"].work_id),
                (R._det_id("person", f"{TAG}演员"), seeded["reg"].work_id),
            ]:
                rows, total = R._query_works(s, parent_id=pid, limit=50)
                assert expect in [r.work_id for r in rows], pid
                assert seeded["dead"].work_id not in [r.work_id for r in rows]
            rows, total = R._query_works(s, parent_id="f" * 32, limit=50)
            assert total == 0 and rows == []
    _mode("living_room", run)


def test_persons_full_studios_tags_filters(seeded):
    def run():
        persons = R.list_persons(SearchTerm=TAG, IsFavorite=None, Filters="", PersonTypes="", StartIndex=0, Limit=10)
        names = [p["Name"] for p in persons["Items"]]
        assert f"{TAG}演员" in names
        assert persons["TotalRecordCount"] >= 1
        page = R.list_persons(SearchTerm="", IsFavorite=None, Filters="", PersonTypes="", StartIndex=0, Limit=5)
        assert page["TotalRecordCount"] > 5 and len(page["Items"]) == 5
        studios = R.list_studios(ParentId="", SearchTerm=TAG, StartIndex=0, Limit=0)
        assert any(x["Name"] == f"{TAG}片商" for x in studios["Items"])
        tags = R.list_tags(ParentId="", SearchTerm=TAG, StartIndex=0, Limit=0)
        assert any(x["Name"] == f"{TAG}标签" for x in tags["Items"])
        flt = R.items_filters(ParentId="")
        assert f"{TAG}标签" in flt["Tags"]
        assert "PG-13" in flt["OfficialRatings"]
        genres = R.list_genres(ParentId="")
        g = next(x for x in genres["Items"] if x["Name"] == f"{TAG}类型")
        assert g["ChildCount"] == 3 and g["ImageTags"]["Primary"]
    _mode("living_room", run)


def test_latest_no_pin_new_episode_floats(seeded):
    def run():
        items = R.latest_items("uid", ParentId="", IncludeItemTypes="", Limit=60)
        titles = [i["Name"] for i in items]
        # 置顶常规片（30 天前）不在首位；新集剧（1 小时前）靠前
        assert titles[0] != f"{TAG}-常规片"
        if f"{TAG}-常规剧" in titles and f"{TAG}-常规片" in titles:
            assert titles.index(f"{TAG}-常规剧") < titles.index(f"{TAG}-常规片")
        series = next((i for i in items if i["Name"] == f"{TAG}-常规剧"), None)
        if series:
            assert series["DateLastContentAdded"] >= "2026-12-25"
    _mode("living_room", run)


def test_episode_still_and_season_dto(seeded):
    with Session() as s:
        w = s.get(Work, seeded["series"].work_id)
        ep = s.get(Episode, seeded["eps"][0].episode_id)
        dto = R._episode_dto(w, ep, "sid", include_virtual_ms=False)
        assert dto["ImageTags"]["Primary"] == R._still_image_tag(ep)
        assert dto["ImageTags"]["Primary"] != R._primary_image_tag(w)
        season = R._season_dto(w, 1, 2, 2, "sid",
                               season_meta={"provider_ids": {"Tmdb": "123"},
                                            "image_tag": "seasonimgtag"})
        assert season["ProviderIds"] == {"Tmdb": "123"}
        assert season["ImageTags"]["Primary"] == "seasonimgtag"
        season2 = R._season_dto(w, 2, 1, 1, "sid")
        assert season2["ImageTags"]["Primary"] != season["ImageTags"]["Primary"]


def test_person_image_tag_fingerprint(tmp_path, monkeypatch):
    from app.core import config
    monkeypatch.setattr(config, "POSTER_DIR", tmp_path)
    (tmp_path / "persons").mkdir()
    pid = "a" * 32
    assert R._person_image_tag(pid).endswith("0")
    fp = tmp_path / "persons" / f"{pid}.jpg"
    fp.write_bytes(b"x" * 2000)
    tag1 = R._person_image_tag(pid)
    assert not tag1.endswith("0") or len(tag1) == 12
    fp.write_bytes(b"y" * 3000)
    assert R._person_image_tag(pid) != tag1
