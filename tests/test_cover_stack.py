"""v8 自研叠影封面：英文副标配准、主图去重轮换、标题部数去重。"""
import io

from PIL import Image

from app.services.cover_levels import is_secondary_cover_key
from app.services.cover_generator import (
    _clean_main_title, _dedup_rotate, cover_signature, cover_style_for_key,
    cover_style_public_info, en_label_for,
    normalize_cover_style_settings, render_collection_cover_bytes,
    set_cover_style_settings,
)


def _poster_bytes(color):
    im = Image.new("RGB", (400, 600), color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def test_en_labels():
    assert en_label_for("追看", "track_root") == "KEEP WATCHING"
    assert en_label_for("我的", "mine_root") == "MY LIBRARY"
    assert en_label_for("我的片单", "col_root") == "MY COLLECTIONS"
    assert en_label_for("今日更新", "subs_today") == "TODAY UPDATES"
    assert en_label_for("播出日历", "subs_calendar") == "AIRING CALENDAR"
    assert en_label_for("大陆", "topreg_0_cn") == "MOVIES · MAINLAND"
    assert en_label_for("其他", "topreg_1_other") == "TV SHOWS · WORLD"
    assert en_label_for("韩国", "mid_region_kr") == "MIDNIGHT · KOREA"
    assert en_label_for("艺术情色", "mid_tier_art") == "ART HOUSE"
    assert en_label_for("周一", "subs_cal_0") == "AIRING · MONDAY"
    assert en_label_for("午夜 · 大陆风月合集", "col_x") == "MIDNIGHT · MAINLAND CLASSICS"


def test_clean_main_title():
    assert _clean_main_title("情色高分 100 部", 100) == "情色高分"
    assert _clean_main_title("情色高分 100 部", 98) == "情色高分 100 部"


def test_dedup_rotate():
    raws = [_poster_bytes((200, 30, 30))] * 3 + [_poster_bytes((30, 30, 200))]
    imgs = [Image.open(io.BytesIO(r)).convert("RGB") for r in raws]
    out = _dedup_rotate(imgs, raws, seed="top_00|电影")
    assert len(out) == 2


def test_render_primary_always_landscape():
    pool = [_poster_bytes((i * 30 % 255, 80, 160)) for i in range(6)]
    for variant in ("wide", "poster"):
        out = render_collection_cover_bytes("电影", 902, pool, smart_key="top_00", variant=variant)
        assert Image.open(io.BytesIO(out)).size == (1600, 900)


def test_secondary_cover_key():
    # 一级层级判定（横版）
    for k in ("top_00", "cat_07", "track_root", "mine_root", "subs_root",
              "col_root", "tv_ent_root", "fview_cn_movie"):
        assert is_secondary_cover_key(k) is False, k
    # 二级固有位置走竖版（含可升主的二级项与自定义/智能片单）；升主后由 level 决定横版
    for k in ("topreg_0_cn", "mid_region_kr", "mid_tier_art", "subs_cal_0",
              "subs_grp_all", "dyn_person_x", "col_abc", "scol_ten", "ten",
              "cat_watchlist", "subs_today", "subs_calendar", "fav_root", ""):
        assert is_secondary_cover_key(k) is True, k


def test_arch_signature_primary_and_secondary():
    import hashlib
    primary = hashlib.sha1("v9_coverlevel1|arch|primary|landscape|wide|top_00|电影|902|".encode()).hexdigest()[:14]
    assert cover_signature("电影", 902, [], smart_key="top_00", variant="poster") == primary
    assert cover_signature("电影", 902, [], smart_key="top_00", variant="wide") == primary
    assert cover_signature("大陆", 98, [], smart_key="topreg_0_cn") != cover_signature(
        "大陆", 98, [], smart_key="top_00")


def test_render_secondary_always_portrait():
    pool = [_poster_bytes((i * 30 % 255, 80, 160)) for i in range(6)]
    for variant in ("wide", "poster"):
        out = render_collection_cover_bytes("大陆", 98, pool, smart_key="topreg_0_cn", variant=variant)
        assert Image.open(io.BytesIO(out)).size == (900, 1350)
    empty = render_collection_cover_bytes("周三", 0, [], smart_key="subs_cal_2", variant="wide")
    empty_primary = render_collection_cover_bytes("儿童片", 0, [], smart_key="top_06", variant="poster")
    assert Image.open(io.BytesIO(empty_primary)).size == (1600, 900)
    assert Image.open(io.BytesIO(empty)).size == (900, 1350)


def test_cover_style_settings_default_and_switch():
    try:
        assert normalize_cover_style_settings(None) == {"primary": "arch", "secondary": "arch"}
        assert normalize_cover_style_settings({"primary": "bad", "secondary": "stack"}) == {
            "primary": "arch", "secondary": "stack"}
        set_cover_style_settings({"primary": "arch", "secondary": "arch"})
        primary_arch = cover_signature("电影", 902, [], smart_key="top_00")
        secondary_arch = cover_signature("大陆", 98, [], smart_key="topreg_0_cn")
        set_cover_style_settings({"primary": "stack", "secondary": "stack"})
        assert cover_style_for_key("top_00") == "stack"
        assert cover_style_for_key("topreg_0_cn") == "stack"
        assert cover_signature("电影", 902, [], smart_key="top_00") != primary_arch
        assert cover_signature("大陆", 98, [], smart_key="topreg_0_cn") != secondary_arch
        info = cover_style_public_info()
        assert info["primary_label"] == "叠影风" and info["secondary_label"] == "叠影风"
        pool = [_poster_bytes((120, 80, 160))]
        out = render_collection_cover_bytes(
            "电影", 902, pool, smart_key="top_00", variant="poster",
            cover_style={"primary": "stack", "secondary": "arch"})
        assert Image.open(io.BytesIO(out)).size == (1600, 900)
    finally:
        set_cover_style_settings({"primary": "arch", "secondary": "arch"})
