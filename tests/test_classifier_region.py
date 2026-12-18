"""地区分类回归（2026-12-18）：港澳 SAR 写法、合拍外国片、东南亚/印度不归欧美、顺序统一。"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services.classifier import (
    MIDNIGHT_SUBCATEGORIES, REGION_CODE_ORDER, classify_work, work_region_code,
)


def _work(origin, original_title="", **kw):
    return SimpleNamespace(origin_country=origin, original_title=original_title,
                           overview="", sub_category="", category_locked=False,
                           category_source="auto", tmdb_id="", imdb_id="", **kw)


def test_region_order_unified():
    # 午夜专用序（2026-12-19 修正）：东南亚在欧美后面
    assert MIDNIGHT_SUBCATEGORIES == ("大陆", "港台", "韩国", "日本", "欧美", "东南亚", "其他")
    assert REGION_CODE_ORDER == ("cn", "hktw", "western", "kr", "jp", "sea", "other")


def test_hk_sar_china_is_hktw():
    assert work_region_code(_work(["Hong Kong SAR China"], "大海盜")) == "hktw"
    assert work_region_code(_work(["China", "Hong Kong SAR China"], "非凡任务")) == "hktw"
    assert work_region_code(_work(["Macau SAR China"], "澳门风云")) == "hktw"


def test_coproduction_western_original_not_mainland():
    # 谍影重重5 / 金刚：骷髅岛：CN 合拍但原名纯英文，归欧美
    assert work_region_code(_work(["China", "United States of America"], "Jason Bourne")) == "western"
    assert work_region_code(_work(["China", "United States"], "Kong: Skull Island")) == "western"
    assert classify_work(media_type="movie", title="谍影重重5", genres=["动作"],
                         origin_country=["China", "United States of America"],
                         original_title="Jason Bourne")[0] == "欧美电影"
    # 中文原名合拍仍归大陆/港台
    assert work_region_code(_work(["China", "France"], "狼图腾")) == "cn"
    assert work_region_code(_work(["China", "Hong Kong SAR China"], "功夫瑜伽")) == "hktw"


def test_sea_and_india_not_western_primary():
    assert classify_work(media_type="movie", title="初恋这件小事", genres=["爱情"],
                         origin_country=["Thailand"], original_title="สิ่งเล็กเล็ก")[0] == "其他电影"
    assert classify_work(media_type="movie", title="巴霍巴利王", genres=["动作"],
                         origin_country=["India"], original_title="Baahubali")[0] == "其他电影"
    assert work_region_code(_work(["Thailand"], "初恋")) == "sea"
    assert work_region_code(_work(["India"], "Baahubali")) == "other"
    assert work_region_code(_work(["Singapore"], "分贝人生")) == "sea"
