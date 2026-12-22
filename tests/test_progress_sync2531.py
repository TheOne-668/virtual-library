"""v2.5.31 播放进度同步（哥哥 2026-12-22 定稿）。

口径（v2.5.34 改定后收藏/历史单向进 VL，见 test_personal_sync2534）；每服开关（基本盘默认开、其余默认关）；
拉 IsResumable 按 TMDB/IMDb 对齐 VL 已有作品（不新建、不拉收藏/历史/评分）；
最近观看为准、已看不回退；分发写 UserData 保留目标服收藏/已看/评分；
详情/PlaybackInfo 异步触发（5 分钟节流）+ worker 每日对账；防回声台账。
"""
import pathlib
import sys
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def _dt(hour):
    return datetime(2026, 12, 22, hour, tzinfo=timezone.utc)


def test_switch_defaults_and_merge_rules():
    from app.core import config
    from app.models.schema import Source, Work
    from app.services.progress_sync import apply_progress_candidate, progress_sync_enabled

    basic = Source(kind="emby", name=config.SOURCE_NAME, enabled=True, config_json={})
    prov = Source(kind="emby_provider", name="公益服", enabled=True, config_json={})
    fav = Source(kind="emby_favorites", name="收藏服", enabled=True,
                 config_json={"progress_sync": True})
    basic_off = Source(kind="emby", name=config.SOURCE_NAME, enabled=True,
                       config_json={"progress_sync": False})
    mp = Source(kind="mp", name="MoviePilot订阅中心", enabled=True,
                config_json={"progress_sync": True})
    assert progress_sync_enabled(basic) is True       # 基本盘默认开
    assert progress_sync_enabled(prov) is False       # 其余默认关
    assert progress_sync_enabled(fav) is True
    assert progress_sync_enabled(basic_off) is False  # 显式关优先
    assert progress_sync_enabled(mp) is False         # 非 Emby 服无开关

    w = Work(media_type="movie", canonical_title="x", tmdb_id="1",
             playback_position_ticks=500, last_played_at=_dt(3), is_played=True)
    # 旧时间不覆盖；0 进度不清断点、不回退已看
    assert apply_progress_candidate(w, 900, _dt(2)) == "stale"
    assert apply_progress_candidate(w, 0, _dt(4)) == "zero"
    assert w.playback_position_ticks == 500 and w.is_played is True
    # 最近观看为准：新时间较小进度（重看/拖回）也覆盖，已看仍不回退
    assert apply_progress_candidate(w, 120, _dt(4)) == "updated"
    assert w.playback_position_ticks == 120 and w.last_played_at == _dt(4)
    assert w.is_played is True
    # 无时间且 VL 已有进度：无法判新旧，跳过
    assert apply_progress_candidate(w, 999, None) == "unknown_time"
    assert w.playback_position_ticks == 120


class _Resp:
    def __init__(self, code):
        self.status_code = code


class _FakeClient:
    """假 Emby 服：resumable 列表 / 按 ProviderId 搜索 / 单条 / 单集列表 / UserData 写。"""

    def __init__(self, resumable, by_id, search, episodes):
        self.user_id = "u1"
        self.resumable = resumable
        self.by_id = by_id
        self.search = search
        self.episodes = episodes
        self.posts = []
        self.series_cache = {}
        self.episodes_cache = {}

    def get_json(self, path, params=None, endpoint="progress"):
        params = params or {}
        if params.get("Filters") in ("IsFavorite", "IsPlayed"):
            return {"Items": [], "TotalRecordCount": 0}
        if params.get("Filters") == "IsResumable":
            start = int(params.get("StartIndex") or 0)
            limit = int(params.get("Limit") or 200)
            return {"Items": self.resumable[start:start + limit],
                    "TotalRecordCount": len(self.resumable)}
        if params.get("AnyProviderIdEquals"):
            item = self.search.get(params["AnyProviderIdEquals"])
            return {"Items": [item] if item else [], "TotalRecordCount": 1 if item else 0}
        if "/Shows/" in path and path.endswith("/Episodes"):
            sid = path.split("/Shows/")[1].split("/")[0]
            eps = self.episodes.get(sid, [])
            return {"Items": eps, "TotalRecordCount": len(eps)}
        item_id = path.rsplit("/", 1)[-1]
        if item_id in self.by_id:
            return self.by_id[item_id]
        raise RuntimeError("HTTP 404")

    def request(self, method, path, params=None, json_body=None,
                endpoint="progress", _retried=False):
        assert method == "POST" and path.endswith("/UserData")
        item_id = path.split("/Items/")[1].split("/")[0]
        self.posts.append((item_id, dict(json_body or {})))
        ud = self.by_id[item_id].setdefault("UserData", {})
        ud["PlaybackPositionTicks"] = json_body["PlaybackPositionTicks"]
        if json_body.get("LastPlayedDate"):
            ud["LastPlayedDate"] = json_body["LastPlayedDate"]
        return _Resp(204)


def _item(item_id, itype, tmdb, ticks, hour, **extra):
    it = {"Id": item_id, "Type": itype,
          "ProviderIds": {"Tmdb": tmdb} if tmdb else {},
          "UserData": {"PlaybackPositionTicks": ticks,
                       "LastPlayedDate": _dt(hour).isoformat().replace("+00:00", "Z"),
                       "IsFavorite": False, "Played": False, "PlayCount": 0}}
    it.update(extra)
    return it


def test_pull_push_no_create_preserve_and_ledger(monkeypatch):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker

    from app.models.schema import Base, Episode, Source, Work
    from app.services import progress_sync as ps

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine)
    monkeypatch.setattr(ps, "Session", TestSession)

    with TestSession() as s:
        movie = Work(media_type="movie", canonical_title="电影A", tmdb_id="111",
                     playback_position_ticks=100, last_played_at=_dt(2))
        series = Work(media_type="tv", canonical_title="剧S", tmdb_id="222")
        done = Work(media_type="movie", canonical_title="电影D", tmdb_id="333",
                    playback_position_ticks=100, last_played_at=_dt(2))
        s.add_all([movie, series, done])
        s.flush()
        ep = Episode(work_id=series.work_id, season_number=1, episode_number=2,
                     playback_position_ticks=10, last_played_at=_dt(1))
        src_b = Source(kind="emby_provider", name="服B", enabled=True,
                       config_json={"progress_sync": True})
        src_c = Source(kind="emby_provider", name="服C", enabled=True,
                       config_json={"progress_sync": True})
        src_off = Source(kind="emby_provider", name="服关", enabled=True, config_json={})
        s.add_all([ep, src_b, src_c, src_off])
        s.commit()
        movie_id, series_id, done_id, ep_id = (
            movie.work_id, series.work_id, done.work_id, ep.episode_id)

    # 服B：电影A/单集都是最新进度；另有一部 VL 没有的片（不新建）
    b_movie = _item("b-movie", "Movie", "111", 200, 3)
    b_series = _item("b-series", "Series", "222", 0, 3)
    b_ep = _item("b-ep", "Episode", "", 300, 3, SeriesId="b-series",
                 ParentIndexNumber=1, IndexNumber=2)
    b_unknown = _item("b-unknown", "Movie", "999", 400, 3)
    client_b = _FakeClient(
        resumable=[b_movie, b_ep, b_unknown],
        by_id={"b-movie": b_movie, "b-series": b_series, "b-ep": b_ep},
        search={"tmdb.111": b_movie, "tmdb.222": b_series},
        episodes={"b-series": [b_ep]})
    # 服C：进度都旧；电影A 在该服有收藏+评分（分发必须原样保留）；电影D 已看完且更新
    c_movie = _item("c-movie", "Movie", "111", 50, 1)
    c_movie["UserData"].update({"IsFavorite": True, "Rating": 8.0, "PlayCount": 2})
    c_series = _item("c-series", "Series", "222", 0, 1)
    c_ep = _item("c-ep", "Episode", "", 20, 1, SeriesId="c-series",
                 ParentIndexNumber=1, IndexNumber=2)
    c_done = _item("c-done", "Movie", "333", 0, 4)
    c_done["UserData"].update({"Played": True, "IsFavorite": True})
    client_c = _FakeClient(
        resumable=[c_movie, c_ep],
        by_id={"c-movie": c_movie, "c-series": c_series, "c-ep": c_ep, "c-done": c_done},
        search={"tmdb.111": c_movie, "tmdb.222": c_series, "tmdb.333": c_done},
        episodes={"c-series": [c_ep]})
    clients = {"服B": client_b, "服C": client_c}
    monkeypatch.setattr(ps, "_client_for", lambda src: clients.get(src.name))

    result = ps.sync_progress_all(trigger="daily")
    assert result["ok"]
    assert set(result["sources"]) == {"服B", "服C"}  # 关开关服不参与
    assert result["sources"]["服B"]["pull"]["updated"] == 2, result
    assert result["sources"]["服B"]["pull"]["unmatched"] == 1  # VL 没有的不新建
    with TestSession() as s:
        assert len(s.scalars(select(Work)).all()) == 3  # 没新建作品
        m = s.get(Work, movie_id)
        assert m.playback_position_ticks == 200 and m.last_played_at.replace(tzinfo=None) == _dt(3).replace(tzinfo=None)
        e = s.get(Episode, ep_id)
        assert e.playback_position_ticks == 300 and e.last_played_at.replace(tzinfo=None) == _dt(3).replace(tzinfo=None)
        assert s.get(Work, series_id).last_played_at.replace(tzinfo=None) == _dt(3).replace(tzinfo=None)
        d = s.get(Work, done_id)
        assert d.playback_position_ticks == 100  # 目标服已看完不回退 VL
    # 分发：只推给服C（服B 已是最新），保留收藏/评分/次数，只改进度
    assert client_b.posts == []
    posted = dict(client_c.posts)
    assert set(posted) == {"c-movie", "c-ep"}  # 电影D 目标更新不复活
    assert posted["c-movie"]["PlaybackPositionTicks"] == 200
    assert posted["c-movie"]["IsFavorite"] is True
    assert posted["c-movie"]["Rating"] == 8.0
    assert posted["c-movie"]["PlayCount"] == 2
    assert posted["c-movie"]["Played"] is False
    assert posted["c-ep"]["PlaybackPositionTicks"] == 300
    assert result["sources"]["服C"]["push"]["target_newer"] == 1

    # 第二轮对账：台账防回声/重复推送，不再写任何服
    result2 = ps.sync_progress_all(trigger="daily")
    assert client_b.posts == [] and len(client_c.posts) == 2
    assert result2["sources"]["服C"]["push"]["ledger_skip"] >= 2
    with TestSession() as s:
        m = s.get(Work, movie_id)
        assert m.playback_position_ticks == 200 and m.last_played_at.replace(tzinfo=None) == _dt(3).replace(tzinfo=None)


def test_detail_throttle_and_wiring():
    import time as _time

    from app.services import progress_sync as ps

    key = "00000000-0000-0000-0000-000000000001"
    ps._detail_last[key] = _time.monotonic()
    try:
        assert ps.trigger_progress_pull_async(key) is False  # 5 分钟内不重复
    finally:
        ps._detail_last.pop(key, None)
    assert ps.trigger_progress_pull_async("") is False

    router = (ROOT / "backend/app/emby_server/router.py").read_text(encoding="utf-8")
    assert router.count("trigger_progress_pull_async") >= 3  # 详情(集/部)+PlaybackInfo
    worker = (ROOT / "backend/app/worker.py").read_text(encoding="utf-8")
    assert 'sync_progress_all(trigger="monthly")' in worker
    routes = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert "/sources/{source_id}/progress-sync" in routes
    assert '"progress_sync": progress_sync_enabled(r)' in routes
    html = (ROOT / "backend/app/static/index.html").read_text(encoding="utf-8")
    assert "接入外部 Emby 服务器（供源池 / 收藏·历史同步）" in html
    # 开关在每行最右侧：srcList 模板里进度同步排在移除按钮之后
    seg = html.split("document.getElementById('srcList')")[1].split("const bk=")[0]
    assert seg.index("deleteSource") < seg.index("toggleProgressSync")
    assert 'class="ps-toggle"' in seg and 'role="switch"' in seg  # toggle switch 样式（哥哥补充）
    assert ".ps-toggle-input:checked+.ps-toggle{background:#30d158}" in html
    assert '<span class="ps-toggle-text">同步</span>' in seg  # 「同步」两字写进开关里（哥哥定）
    assert "<span>进度同步</span>" not in seg  # 开关外不再有字
    assert "收藏与历史观看全部单向同步进虚拟库" in html
    assert "不推出收藏/历史到其他服" in html
    assert "/progress-sync" in html
