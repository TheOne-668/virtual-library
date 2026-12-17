"""v2.4.33 封面层级跟当前位置走：升主横版、退回二级竖版，全部可升主项适用。

覆盖：cover_levels 层级判定、生成尺寸/签名独立、首字水印透明度、
上传图一级/二级分文件与旧图迁移、DTO 标签与比例、取图位置判定。
"""
import io
import sys

sys.path.insert(0, "backend")
from PIL import Image

from app.services.cover_levels import (
    cover_aspect_ratio_for_key, cover_level_for_key, cover_level_from_tag,
    cover_orientation_for_key, cover_size_for_key, cover_tag_with_level,
    cover_variant_for_key, is_secondary_cover_key,
)
from app.services.cover_generator import (
    cover_signature, cover_style_for_key, render_collection_cover_bytes,
    set_cover_style_settings,
)

# 全部可升主二级项样本：追看/我的/订阅/日历星期/午夜/地区/华语外语/
# 电视娱乐/自定义/智能规则/动态/智能场景
PROMOTABLE = [
    "cat_watchlist", "cat_watching", "cat_history",
    "fav_root", "cat_rewatch", "cat_ratings",
    "subs_today", "subs_calendar", "subs_grp_all", "subs_cal_0", "subs_cal_6",
    "mid_region_kr", "mid_tier_art", "topreg_0_cn", "cnmov_cn", "formov_western",
    "tvent_01", "col_0123456789abcdef0123456789abcdef", "uspl_rule1",
    "dyn_favorites", "dyn_person_abc", "scol_ten",
]


def _poster(color=(180, 60, 60)):
    buf = io.BytesIO()
    Image.new("RGB", (400, 600), color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def test_level_follows_position_not_key():
    for k in PROMOTABLE:
        # 固有位置二级；升主（primary 位置）横版；退回二级竖版
        assert cover_level_for_key(k) == "secondary", k
        assert cover_level_for_key(k, "primary") == "primary", k
        assert cover_level_for_key(k, "secondary") == "secondary", k
        assert is_secondary_cover_key(k, "primary") is False, k
        assert cover_size_for_key(k, "primary") == (1600, 900), k
        assert cover_size_for_key(k, "secondary") == (900, 1350), k
        assert cover_orientation_for_key(k, "primary") == "landscape", k
        assert cover_variant_for_key(k, "poster", level="primary") == "wide", k
        assert cover_variant_for_key(k, "wide", level="secondary") == "poster", k
        assert cover_aspect_ratio_for_key(k, "primary") > 1.7, k
        assert cover_aspect_ratio_for_key(k, "secondary") < 0.7, k
    # 一级根库/大类固有横版
    for k in ("track_root", "mine_root", "subs_root", "col_root", "top_00", "cat_14", "fview_cn_movie"):
        assert cover_level_for_key(k) == "primary", k
        assert cover_size_for_key(k) == (1600, 900), k


def test_render_promoted_wide_and_secondary_portrait_all_keys():
    pool = [_poster()]
    for k in PROMOTABLE:
        wide = render_collection_cover_bytes("今日更新", 3, pool, smart_key=k, level="primary")
        assert Image.open(io.BytesIO(wide)).size == (1600, 900), k
        port = render_collection_cover_bytes("今日更新", 3, pool, smart_key=k, level="secondary")
        assert Image.open(io.BytesIO(port)).size == (900, 1350), k
        # 独立缓存键：两级签名不同
        assert cover_signature("今日更新", 3, [], smart_key=k, level="primary") != \
            cover_signature("今日更新", 3, [], smart_key=k, level="secondary"), k


def test_style_follows_level():
    try:
        set_cover_style_settings({"primary": "stack", "secondary": "arch"})
        assert cover_style_for_key("subs_today", level="primary") == "stack"
        assert cover_style_for_key("subs_today", level="secondary") == "arch"
        out = render_collection_cover_bytes("今日更新", 0, [], smart_key="subs_today", level="primary")
        assert Image.open(io.BytesIO(out)).size == (1600, 900)
    finally:
        set_cover_style_settings({"primary": "arch", "secondary": "arch"})


def _solid_accent_pixels(img, accent, box):
    crop = img.convert("RGB").crop(box)
    n = 0
    for px in crop.getdata():
        if sum(abs(int(px[i]) - accent[i]) for i in range(3)) < 60:
            n += 1
    return n


def test_empty_cover_glyph_is_faint_watermark_not_solid():
    # 今日更新无海报素材：首字 alpha=42 极淡水印，不得是实心大蓝字
    accent = (96, 165, 250)
    wide = Image.open(io.BytesIO(render_collection_cover_bytes(
        "今日更新", 0, [], smart_key="subs_today", level="primary")))
    assert wide.size == (1600, 900)
    # 拱龛内部（避开强调色描边框）
    assert _solid_accent_pixels(wide, accent, (240, 140, 640, 760)) < 300
    port = Image.open(io.BytesIO(render_collection_cover_bytes(
        "今日更新", 0, [], smart_key="subs_today", level="secondary")))
    assert port.size == (900, 1350)
    assert _solid_accent_pixels(port, accent, (120, 160, 560, 1020)) < 300
    cal = Image.open(io.BytesIO(render_collection_cover_bytes(
        "播出日历", 0, [], smart_key="subs_calendar", level="primary")))
    assert cal.size == (1600, 900)
    assert _solid_accent_pixels(cal, (129, 140, 248), (240, 140, 640, 760)) < 300


def test_tag_level_roundtrip():
    assert cover_tag_with_level("abc", "primary") == "vl1-abc"
    assert cover_tag_with_level("vl2-abc", "primary") == "vl1-abc"
    assert cover_level_from_tag("vl1-abc") == "primary"
    assert cover_level_from_tag("vl2-abc") == "secondary"
    assert cover_level_from_tag("abc") is None


def test_custom_cover_level_isolation_and_legacy_migration():
    from app.services.custom_covers import (
        custom_cover_exists, delete_custom_cover, load_custom_cover, save_custom_cover,
    )
    def png(color):
        buf = io.BytesIO(); Image.new("RGB", (16, 16), color).save(buf, "PNG"); return buf.getvalue()
    def loaded(item, level):
        data, _ct, tag = load_custom_cover("normal", item, "Primary", level=level)
        img = Image.open(io.BytesIO(data)); img.load()
        return img, img.convert("RGB").getpixel((img.width // 2, img.height // 2)), tag

    item = "subs_today"
    # 旧版无层级图：两级共用兜底，尺寸按当前层级
    save_custom_cover("shared", item, "Primary", png((10, 20, 30)))
    img, px, tag = loaded(item, "primary")
    assert img.size == (1600, 900) and tag.startswith("vl1-")
    img, px, tag = loaded(item, "secondary")
    assert img.size == (900, 1350) and tag.startswith("vl2-")
    # 一级新上传：二级保留旧图（迁移），互不影响
    save_custom_cover("shared", item, "Primary", png((200, 0, 0)), level="primary")
    img, px, _ = loaded(item, "primary")
    assert img.size == (1600, 900) and abs(px[0] - 200) <= 3
    img, px, _ = loaded(item, "secondary")
    assert img.size == (900, 1350) and abs(px[2] - 30) <= 3, px
    # 二级新上传：一级不动
    save_custom_cover("shared", item, "Primary", png((0, 200, 0)), level="secondary")
    img, px, _ = loaded(item, "secondary")
    assert img.size == (900, 1350) and abs(px[1] - 200) <= 3
    img, px, _ = loaded(item, "primary")
    assert img.size == (1600, 900) and abs(px[0] - 200) <= 3
    assert custom_cover_exists("shared", item, "Primary", level="primary")
    assert custom_cover_exists("shared", item, "Primary", level="secondary")
    # 删一级恢复自生成，二级保留；删二级后两级皆无
    delete_custom_cover("shared", item, "Primary", level="primary")
    assert load_custom_cover("normal", item, "Primary", level="primary") is None
    assert load_custom_cover("normal", item, "Primary", level="secondary") is not None
    delete_custom_cover("shared", item, "Primary", level="secondary")
    assert load_custom_cover("normal", item, "Primary", level="secondary") is None

    # 只有旧图时删一级：旧图留给二级，一级恢复自生成
    save_custom_cover("shared", "subs_calendar", "Primary", png((1, 2, 3)))
    delete_custom_cover("shared", "subs_calendar", "Primary", level="primary")
    assert load_custom_cover("normal", "subs_calendar", "Primary", level="primary") is None
    img, px, _ = loaded("subs_calendar", "secondary")
    assert img.size == (900, 1350)
    delete_custom_cover("shared", "subs_calendar", "Primary", level="secondary")


def test_dto_and_position_level():
    from app.emby_server import router as R
    # 主映射升主 DTO：横版标签 + 16:9；合集内 DTO：竖版标签 + 2:3
    view = R._view_dto("今日更新", 0, "sid", custom_id="subs_today", ctype="mixed", level="primary")
    assert view["ImageTags"]["Primary"].startswith("vl1-")
    assert view["PrimaryImageAspectRatio"] > 1.7
    box = R._generic_boxset("subs_today", "今日更新", 0, R.SUB_ROOT_ID, "sid")
    assert box["ImageTags"]["Primary"].startswith("vl2-")
    assert box["PrimaryImageAspectRatio"] < 0.7
    assert view["ImageTags"]["Primary"] != box["ImageTags"]["Primary"]
    # 退回二级：详情/固有位置竖版
    back = R._view_dto("今日更新", 0, "sid", custom_id="subs_today", ctype="mixed")
    assert back["ImageTags"]["Primary"].startswith("vl2-")
    # 取图位置判定：显式 level > tag 前缀 > 升主状态 > 固有位置
    assert R._position_level(None, "subs_today", level="primary") == "primary"
    assert R._position_level(None, "subs_today", tag=view["ImageTags"]["Primary"]) == "primary"
    assert R._position_level(None, "subs_today", tag=box["ImageTags"]["Primary"]) == "secondary"
    assert R._position_level(None, "subs_today") == "secondary"
    assert R._position_level(None, "track_root") == "primary"
    orig = R._promoted_ids
    try:
        R._promoted_ids = lambda s: {"subs_calendar"}
        assert R._position_level(object(), "subs_calendar") == "primary"
        assert R._position_level(object(), "subs_today") == "secondary"
    finally:
        R._promoted_ids = orig
