"""v2.5.34 收藏/历史全部单向同步进 VL、不推出（哥哥 2026-12-22 改定）。

开开关服：收藏分页拉全记真收藏 loved、历史已看/逐集已看单向进 VL、
VL 没有的新建入库（intent）、墓碑不复活、取消/未看不传播；
分发只推播放进度且保留目标服收藏/已看/评分，绝不推出收藏/历史。
开关里写「同步」两字、开关外无字；说明写清单向不推出。
"""
import pathlib
import sys
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def _dt(hour):
    return datetime(2026, 12, 22, hour, tzinfo=timezone.utc)


def _iso(hour):
    return _dt(hour).isoformat().replace("+00:00", "Z")


class _Resp:
    status_code = 204


class _FakeClient:
    def __init__(self, favs, played_works, played_eps, resumable, by_id):
        self.user_id = "u1"
        self.favs, self.played_works = favs, played_works
        self.played_eps, self.resumable = played_eps, resumable
        self.by_id = by_id
        self.posts = []
        self.series_cache, self.episodes_cache = {}, {}

    def get_json(self, path, params=None, endpoint="progress"):
        params = params or {}
        flt, types = params.get("Filters"), params.get("IncludeItemTypes") or ""
        if flt == "IsFavorite":
            items = self.favs
        elif flt == "IsPlayed" and "Episode" in types:
            items = self.played_eps
        elif flt == "IsPlayed":
            items = self.played_works
        elif flt == "IsResumable":
            items = self.resumable
        elif params.get("AnyProviderIdEquals"):
            return {"Items": [], "TotalRecordCount": 0}
        elif "/Shows/" in path:
            return {"Items": [], "TotalRecordCount": 0}
        else:
            item_id = path.rsplit("/", 1)[-1]
            if item_id in self.by_id:
                return self.by_id[item_id]
            raise RuntimeError("HTTP 404")
        start, limit = int(params.get("StartIndex") or 0), int(params.get("Limit") or 500)
        return {"Items": items[start:start + limit], "TotalRecordCount": len(items)}

    def request(self, method, path, params=None, json_body=None,
                endpoint="progress", _retried=False):
        self.posts.append((path, dict(json_body or {})))
        return _Resp()


def _work_item(iid, itype, tmdb, title, fav=False, played=False, hour=3, ticks=0):
    return {"Id": iid, "Type": itype, "Name": title, "ProductionYear": 2024,
            "ProviderIds": {"Tmdb": tmdb},
            "UserData": {"IsFavorite": fav, "Played": played,
                         "PlaybackPositionTicks": ticks,
                         "LastPlayedDate": _iso(hour), "PlayCount": 1}}


def test_personal_one_way_create_and_no_push(monkeypatch):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker

    from app.models.schema import Base, Episode, Favorite, Source, Tombstone, Work
    from app.services import progress_sync as ps
    from app.services.watch_queue import favorite_intent_of

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine)
    monkeypatch.setattr(ps, "Session", TestSession)

    with TestSession() as s:
        dead = Work(media_type="movie", canonical_title="删过的", tmdb_id="777")
        s.add(dead); s.flush()
        s.add(Tombstone(scope="work", work_id=dead.work_id, active=True))
        src = Source(kind="emby_provider", name="外服", enabled=True,
                     config_json={"progress_sync": True})
        s.add(src); s.commit()

    fav_movie = _work_item("f1", "Movie", "101", "收藏电影", fav=True)
    hist_movie = _work_item("h1", "Movie", "102", "看完电影", played=True, hour=4)
    series = _work_item("s1", "Series", "201", "历史剧", fav=True)
    dead_item = _work_item("d1", "Movie", "777", "删过的", fav=True, played=True)
    ep_item = {"Id": "e1", "Type": "Episode", "Name": "第一集",
               "SeriesId": "s1", "ParentIndexNumber": 1, "IndexNumber": 1,
               "ProviderIds": {},
               "UserData": {"Played": True, "IsFavorite": False,
                            "PlaybackPositionTicks": 0,
                            "LastPlayedDate": _iso(5), "PlayCount": 1}}
    client = _FakeClient(
        favs=[fav_movie, series, dead_item],
        played_works=[hist_movie, dead_item],
        played_eps=[ep_item],
        resumable=[],
        by_id={"s1": series})
    monkeypatch.setattr(ps, "_client_for", lambda src: client)

    result = ps.sync_progress_all(trigger="daily")
    entry = result["sources"]["外服"]
    pp = entry["personal_pull"]
    assert pp["favorites_fetched"] == 3 and pp["history_works_fetched"] == 2
    assert pp["history_episodes_fetched"] == 1
    assert pp["created_works"] == 3, pp          # 收藏/历史/剧新建，墓碑不建
    assert pp["created_episodes"] == 1
    assert pp["tombstone_skipped"] >= 1
    assert entry["push"]["pushed"] == 0           # 无进度可推，更不推收藏/历史
    assert client.posts == []

    with TestSession() as s:
        works = {w.tmdb_id: w for w in s.scalars(select(Work)).all()}
        assert works["101"].is_favorite and favorite_intent_of(works["101"]) == "loved"
        assert works["101"].asset_status == "intent"
        assert s.get(Favorite, works["101"].work_id) is not None
        assert works["102"].is_played and not works["102"].is_favorite
        assert works["201"].is_favorite and favorite_intent_of(works["201"]) == "loved"
        eps = s.scalars(select(Episode)).all()
        assert len(eps) == 1 and eps[0].is_played
        assert works["201"].episode_count == 1
        assert not works["777"].is_favorite       # 墓碑作品不被同步加回/标记

    # 第二轮幂等：不重复新建
    result2 = ps.sync_progress_all(trigger="daily")
    assert result2["sources"]["外服"]["personal_pull"]["created_works"] == 0
    assert result2["sources"]["外服"]["personal_pull"]["created_episodes"] == 0
