# -*- coding: utf-8 -*-
"""v2.4.27 深度优化单测：响应缓存 SWR/单飞/失效防回填、智能片单批量等价。"""
import sys
import pathlib
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))

from app.services.perf_cache import get_cached_response, invalidate_response_cache
from app.services.smart_playlists import (
    eval_smart_playlist_works,
    eval_smart_playlist_works_batch,
)


def test_response_cache_swr_and_invalidate_no_stale_refill():
    invalidate_response_cache()
    calls = {"n": 0}

    def builder():
        calls["n"] += 1
        return {"n": calls["n"]}

    assert get_cached_response("deepopt", builder, ttl=0.05) == {"n": 1}
    time.sleep(0.07)
    # 过期先回旧值，后台单飞刷新
    assert get_cached_response("deepopt", builder, ttl=0.05) == {"n": 1}
    deadline = time.time() + 2
    while time.time() < deadline and calls["n"] < 2:
        time.sleep(0.01)
    assert calls["n"] == 2
    # builder 计数先增、后台线程回填缓存随后；轮询等回填完成（SWR 语义，
    # NAS 高负载下立即断言会竞态误报，v2.4.36 修）
    deadline = time.time() + 2
    while time.time() < deadline and get_cached_response("deepopt", builder, ttl=60) != {"n": 2}:
        time.sleep(0.01)
    assert get_cached_response("deepopt", builder, ttl=60) == {"n": 2}
    invalidate_response_cache()
    assert get_cached_response("deepopt", builder, ttl=60) == {"n": 3}


def test_response_cache_cold_single_flight():
    invalidate_response_cache()
    calls = {"n": 0}
    lock = threading.Lock()

    def builder():
        with lock:
            calls["n"] += 1
        time.sleep(0.05)
        return {"n": calls["n"]}

    results = []
    threads = [threading.Thread(
        target=lambda: results.append(get_cached_response("cold", builder, ttl=60)))
        for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls["n"] == 1
    assert results == [{"n": 1}] * 8


class _W:
    pass


def _work(title, category, media="movie", year=2020, rating=8.0, origin=None):
    w = _W()
    w.canonical_title = title
    w.primary_category = category
    w.media_type = media
    w.year = year
    w.rating = rating
    w.personal_rating = 0
    w.origin_country = origin or []
    w.original_title = title
    w.overview = ""
    w.tmdb_id = ""
    w.imdb_id = ""
    w.best_quality = "2160p HDR"
    w.meta_json = {}
    w.asset_status = "owned"
    w.is_played = False
    w.playback_position_ticks = 0
    w.is_favorite = False
    w.rewatch_worthy = False
    w.last_seen_at = None
    w.last_played_at = None
    return w


def test_smart_batch_matches_single_eval():
    works = [
        _work("甲", "华语电影", origin=["CN"]),
        _work("乙", "欧美电影", origin=["US"], rating=6.0),
        _work("丙", "午夜剧场", origin=["KR"]),
        _work("丁", "国产剧", media="tv", origin=["CN"], year=2010),
    ]
    rules = [
        {"top_group": "电影", "region": "cn"},
        {"min_rating": 7.5, "quality_tier": "4k", "only_playable": True},
        {"top_group": "午夜剧场", "region": "kr"},
        {"year_max": 2015},
    ]
    batch = eval_smart_playlist_works_batch(None, works, rules)
    single = [eval_smart_playlist_works(None, works, r) for r in rules]
    assert [[w.canonical_title for w in x] for x in batch] == \
        [[w.canonical_title for w in x] for x in single]
