# -*- coding: utf-8 -*-
"""地区自动修复保护单测：强证据纠正、弱信号不猜、合拍优先不推翻。"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.services.classifier import midnight_subcategory, region_decision, work_region_code  # noqa: E402


def work(**kw):
    base = dict(origin_country=[], original_title="", overview="", tmdb_id="", imdb_id="",
                canonical_title="", primary_category="", meta_json={})
    base.update(kw)
    return SimpleNamespace(**base)


class RegionGuardTest(unittest.TestCase):
    def test_tianyu_verified_override(self):
        w = work(origin_country=["United States of America"], original_title="天浴",
                 canonical_title="天浴", tmdb_id="33194", imdb_id="tt0115005",
                 overview="文革知青上山下乡，在中国大陆禁映。")
        self.assertEqual(work_region_code(w), "cn")
        self.assertEqual(midnight_subcategory(work=w), "大陆")
        d = region_decision(w)
        self.assertTrue(d["conflict"])
        self.assertEqual(d["source"], "verified_override")

    def test_mainland_theme_strong_signal_without_registry(self):
        w = work(origin_country=["US"], original_title="某知青故事",
                 overview="以文革为背景，讲述知青上山下乡的故事。")
        self.assertEqual(work_region_code(w), "cn")

    def test_explicit_hk_production_no_origin(self):
        w = work(origin_country=[], original_title="1:99 電影行動",
                 overview="香港电影工作者总会发起，邀请多位导演拍摄短片。")
        self.assertEqual(work_region_code(w), "hktw")

    def test_weak_cjk_no_origin_stays_other(self):
        w = work(origin_country=[], original_title="两个小姨子（2016）（更清晰）",
                 overview="unrelated english overview")
        self.assertEqual(work_region_code(w), "other")
        self.assertEqual(midnight_subcategory(work=w), "其他")

    def test_western_cjk_placeholder_no_theme_stays_western(self):
        w = work(origin_country=["US"], original_title="复仇者联盟5", overview="超级英雄集结。")
        self.assertEqual(work_region_code(w), "western")

    def test_hangul_kana_strong_script(self):
        self.assertEqual(work_region_code(work(origin_country=["US"], original_title="마녀")), "kr")
        self.assertEqual(work_region_code(work(origin_country=[], original_title="万引き家族")), "jp")

    def test_coproduction_priority_not_overturned(self):
        w = work(origin_country=["Hong Kong", "South Korea"], original_title="마녀")
        self.assertEqual(work_region_code(w), "hktw")
        w2 = work(origin_country=["Japan", "Taiwan"], original_title="青春18x2 君へと続く道")
        self.assertEqual(work_region_code(w2), "hktw")

    def test_midnight_kr_before_jp_priority_preserved(self):
        w = work(origin_country=["Japan", "South Korea"], original_title="합작")
        self.assertEqual(midnight_subcategory(work=w), "韩国")
        self.assertEqual(work_region_code(w), "jp")
        self.assertEqual(work_region_code(w, midnight=True), "kr")

    def test_no_origin_latin_stays_other(self):
        self.assertEqual(work_region_code(work(origin_country=[], original_title="Some Film")), "other")


if __name__ == "__main__":
    unittest.main()
