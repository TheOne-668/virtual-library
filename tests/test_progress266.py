"""v2.6.6 进度同步补时间+回读校验（哥哥批准）。"""
import pathlib, sys
from datetime import datetime, timezone
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
def _dt(h): return datetime(2026,12,24,h,tzinfo=timezone.utc)

def test_no_time_candidate_fills_sync_time():
    from app.models.schema import Work
    from app.services.progress_sync import apply_progress_candidate
    w = Work(media_type="movie", canonical_title="x", tmdb_id="1")
    assert apply_progress_candidate(w, 14565340000, None) == "updated"
    assert w.playback_position_ticks == 14565340000
    assert w.last_played_at is not None and w.last_played_source == "sync"
    # 同进度无时间存量补时间；不同进度无时间不覆盖
    w2 = Work(media_type="movie", canonical_title="y", tmdb_id="2",
              playback_position_ticks=500)
    assert apply_progress_candidate(w2, 500, None) == "updated"
    assert w2.last_played_at is not None
    w3 = Work(media_type="movie", canonical_title="z", tmdb_id="3",
              playback_position_ticks=500)
    assert apply_progress_candidate(w3, 999, None) == "unknown_time"

class _Resp:
    status_code = 204
class _Client:
    user_id = "u1"; series_cache = {}; episodes_cache = {}
    def __init__(self, item, discard=False):
        self.item = item; self.posts = []; self.discard = discard
    def get_json(self, path, params=None, endpoint="progress"):
        if (params or {}).get("AnyProviderIdEquals"):
            return {"Items": [self.item], "TotalRecordCount": 1}
        return self.item
    def request(self, method, path, params=None, json_body=None, endpoint="progress", _retried=False):
        self.posts.append(dict(json_body or {}))
        if not self.discard:
            ud = self.item.setdefault("UserData", {})
            ud["PlaybackPositionTicks"] = json_body["PlaybackPositionTicks"]
            ud["LastPlayedDate"] = json_body.get("LastPlayedDate")
            ud["Played"] = json_body.get("Played")
        return _Resp()

def _setup(monkeypatch, item, discard=False):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.models.schema import Base, Source, Work
    from app.services import progress_sync as ps
    engine = create_engine("sqlite://"); Base.metadata.create_all(engine)
    TS = sessionmaker(bind=engine); monkeypatch.setattr(ps, "Session", TS)
    with TS() as s:
        w = Work(media_type="movie", canonical_title="雪中", tmdb_id="297921",
                 playback_position_ticks=14565340000)  # 无时间存量
        src = Source(kind="emby_provider", name="服X", enabled=True,
                     config_json={"progress_sync": True})
        s.add_all([w, src]); s.commit(); wid, sid = w.work_id, src.source_id
    client = _Client(item, discard)
    return ps, TS, wid, sid, client

def test_push_fills_time_same_ticks_no_date_and_verifies(monkeypatch):
    from app.models.schema import Source, Work
    item = {"Id": "i1", "Type": "Movie", "ProviderIds": {"Tmdb": "297921"},
            "UserData": {"PlaybackPositionTicks": 14565340000, "Played": True,
                         "IsFavorite": True, "PlayCount": 1}}  # 同ticks无日期+已看
    ps, TS, wid, sid, client = _setup(monkeypatch, item)
    with TS() as s:
        src = s.get(Source, sid)
        counts = ps._push_source(s, src, client, {})
    assert counts["pushed"] == 1 and counts["time_filled"] == 1, counts
    assert client.posts[0]["LastPlayedDate"] and client.posts[0]["Played"] is False
    assert client.posts[0]["IsFavorite"] is True
    with TS() as s:
        w = s.get(Work, wid)
        assert w.last_played_at is not None and w.last_played_source == "sync"

def test_push_verify_failed_clears_ledger(monkeypatch):
    from app.models.schema import Source
    item = {"Id": "i1", "Type": "Movie", "ProviderIds": {"Tmdb": "297921"},
            "UserData": {"PlaybackPositionTicks": 0, "Played": False}}
    ps, TS, wid, sid, client = _setup(monkeypatch, item, discard=True)
    ledger = {}
    with TS() as s:
        counts = ps._push_source(s, s.get(Source, sid), client, ledger)
    assert counts["pushed"] == 0 and counts["verify_failed"] == 1, counts
    assert list((ledger.get(str(sid)) or {}).values())[0]["vl_last"] == "verify_failed"
