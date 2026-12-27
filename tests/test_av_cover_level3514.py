"""AV 海报横版回归（v3.5.14）：AV 一级媒体库曾错成竖版。

av_grp_* 一级大类固有横版；av_cat_* 固有二级竖版，升主位置 primary
横版；合集内 secondary 不变。DTO 比例与 vl1-/vl2- tag 跟位置走。
"""
import sys

sys.path.insert(0, "backend")

from app.services.cover_levels import (
    cover_aspect_ratio_for_key, cover_level_for_key, cover_size_for_key,
    cover_tag_with_level, is_secondary_cover_key,
)


def test_av_grp_primary_wide():
    for k in ("av_grp_00", "av_grp_01", "av_grp_04"):
        assert cover_level_for_key(k) == "primary", k
        assert is_secondary_cover_key(k) is False, k
        assert cover_size_for_key(k) == (1600, 900), k
        assert cover_aspect_ratio_for_key(k) > 1.7, k


def test_av_cat_secondary_inherent_promoted_primary():
    for k in ("av_cat_00", "av_cat_12"):
        # 固有二级：合集内竖版
        assert cover_level_for_key(k) == "secondary", k
        assert cover_level_for_key(k, "secondary") == "secondary", k
        assert cover_size_for_key(k) == (900, 1350), k
        assert cover_aspect_ratio_for_key(k) < 0.7, k
        # 升主位置：横版
        assert cover_level_for_key(k, "primary") == "primary", k
        assert cover_size_for_key(k, "primary") == (1600, 900), k
        assert cover_aspect_ratio_for_key(k, "primary") > 1.7, k


def test_av_view_dto_ratio_and_tag():
    from app.emby_server.router import _view_dto
    grp = _view_dto("日系 AV", 1084, "sid", custom_id="av_grp_00",
                    ctype="boxsets", level="primary")
    assert grp["PrimaryImageAspectRatio"] > 1.7
    assert grp["ImageTags"]["Primary"].startswith("vl1-")
    # 不传 level 也应横版（固有位置兜底）
    grp2 = _view_dto("日系 AV", 1084, "sid", custom_id="av_grp_00", ctype="boxsets")
    assert grp2["PrimaryImageAspectRatio"] > 1.7
    assert grp2["ImageTags"]["Primary"].startswith("vl1-")
    promoted = _view_dto("有码", 485, "sid", custom_id="av_cat_00",
                         ctype="movies", level="primary")
    assert promoted["PrimaryImageAspectRatio"] > 1.7
    assert promoted["ImageTags"]["Primary"].startswith("vl1-")
    inner = _view_dto("有码", 485, "sid", custom_id="av_cat_00",
                      ctype="movies", level="secondary")
    assert inner["PrimaryImageAspectRatio"] < 0.7
    assert inner["ImageTags"]["Primary"].startswith("vl2-")
    assert cover_tag_with_level("abc", "primary") == "vl1-abc"
