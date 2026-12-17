"""待观看/观看中派生判定单测（纯函数，不触 DB）。"""
import sys
import unittest
import uuid
from datetime import date
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.services.watch_queue import filter_watch_queue_by_mode, resolve_bucket  # noqa: E402

TODAY = date(2026, 12, 14)


def work(media_type="tv", **kw):
    base = dict(
        media_type=media_type, is_favorite=False, is_played=False,
        playback_position_ticks=0, primary_category="国漫",
        meta_json={}, last_played_at=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def ep(season, num, played=False, ticks=0, premiere="2026-01-01", res=True):
    e = SimpleNamespace(
        episode_id=uuid.uuid4(), season_number=season, episode_number=num,
        is_played=played, playback_position_ticks=ticks,
        meta_json={"premiere_date": premiere, "runtime_ticks": 600_000_000},
        last_played_at=None,
    )
    return e, res


def eps(specs):
    out, res_ids = [], set()
    for spec in specs:
        e, res = ep(*spec[0], **spec[1]) if len(spec) > 1 else ep(*spec[0])
        out.append(e)
        if res:
            res_ids.add(e.episode_id)
    return out, res_ids


class WatchQueueTest(unittest.TestCase):
    def test_subscription_unwatched_queued(self):
        es, r = eps([((1, 1),), ((1, 2),)])
        info = resolve_bucket(work(), es, r, ["subscription"],
                              subscription={"status": "active", "detail": {}},
                              playable=True, today=TODAY)
        self.assertEqual(info["bucket"], "queued")
        self.assertEqual(info["group"], "ready")

    def test_paused_unwatched_queued_bottom(self):
        info = resolve_bucket(work("movie"), [], set(), ["subscription"],
                              subscription={"status": "paused", "detail": {}},
                              playable=False, today=TODAY)
        self.assertEqual((info["bucket"], info["group"]), ("queued", "paused"))

    def test_series_episode_evidence_beats_whole_played(self):
        # 武神主宰型：整剧标已看但只看 2/5 集 => 观看中
        es, r = eps([((1, i), {"played": i <= 2}) for i in range(1, 6)])
        info = resolve_bucket(work(is_played=True), es, r, ["subscription"],
                              subscription={"status": "active", "detail": {}},
                              playable=True, today=TODAY)
        self.assertEqual(info["bucket"], "watching")
        self.assertEqual(info["ep_played"], 2)
        self.assertEqual(info["ep_remaining"], 3)
        self.assertEqual(info["next_episode"]["label"], "S01E03")

    def test_caught_up_waiting_not_finished(self):
        es, r = eps([((1, 1), {"played": True}), ((1, 2), {"played": True}),
                     ((1, 3), {"premiere": "2026-12-21", "res": False})])
        info = resolve_bucket(work(), es, r, ["subscription"],
                              subscription={"status": "active", "detail": {}},
                              playable=True, today=TODAY)
        self.assertEqual(info["bucket"], "caught_up")
        self.assertEqual(info["group"], "waiting")
        self.assertEqual(info["next_episode"]["label"], "S01E03")

    def test_finished_no_subscription(self):
        es, r = eps([((1, 1), {"played": True})])
        info = resolve_bucket(work(), es, r, [], playable=True, today=TODAY)
        self.assertEqual(info["bucket"], "finished")

    def test_started_without_source_auto_watching(self):
        es, r = eps([((1, 1), {"played": True}), ((1, 2),)])
        info = resolve_bucket(work(), es, r, [], playable=True, today=TODAY)
        self.assertEqual(info["bucket"], "watching")

    def test_unwatched_without_source_not_queued(self):
        es, r = eps([((1, 1),)])
        info = resolve_bucket(work(), es, r, [], playable=True, today=TODAY)
        self.assertEqual(info["bucket"], "none")

    def test_movie_progress_watching_and_mistouch(self):
        w = work("movie", playback_position_ticks=3_600 * 10_000_000,
                 meta_json={"runtime_ticks": 7_200 * 10_000_000})
        info = resolve_bucket(w, [], set(), ["favorite"], playable=True, today=TODAY)
        self.assertEqual(info["bucket"], "watching")
        w2 = work("movie", playback_position_ticks=30 * 10_000_000,
                  meta_json={"runtime_ticks": 7_200 * 10_000_000})
        info2 = resolve_bucket(w2, [], set(), ["favorite"], playable=True, today=TODAY)
        self.assertEqual(info2["bucket"], "queued")

    def test_dismissed_override_wins(self):
        es, r = eps([((1, 1),)])
        info = resolve_bucket(work(), es, r, ["subscription"],
                              subscription={"status": "active", "detail": {}},
                              override="dismissed", playable=True, today=TODAY)
        self.assertEqual(info["bucket"], "dismissed")

    def test_special_season_not_started(self):
        es, r = eps([((0, 1), {"played": True}), ((1, 1),)])
        info = resolve_bucket(work(), es, r, ["favorite"], playable=True, today=TODAY)
        self.assertEqual(info["bucket"], "queued")

    def test_midnight_excluded_unless_manual(self):
        # 已开看证据决定分区（watching）；常规模式隔离由 filter 层隐藏为 none
        es, r = eps([((1, 1), {"played": True}), ((1, 2),)])
        info = resolve_bucket(work(primary_category="午夜剧场"), es, r, [],
                              playable=True, today=TODAY)
        self.assertEqual(info["bucket"], "watching")
        import uuid as _uuid
        wid = _uuid.uuid4()
        filtered = filter_watch_queue_by_mode({wid: info}, "exclude")
        self.assertEqual(filtered[wid]["bucket"], "none")


if __name__ == "__main__":
    unittest.main()
