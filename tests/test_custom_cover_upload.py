"""v2.3.90 自定义封面上传：三模式隔离 + shared 兜底 + 删除恢复。"""
import io, os, sys, tempfile
os.environ.setdefault("VL_POSTER_DIR", tempfile.mkdtemp(prefix="vl-cover-test-"))
sys.path.insert(0, "backend")
from PIL import Image
from app.services.custom_covers import (custom_cover_tag, delete_custom_cover,
                                        load_custom_cover, save_custom_cover)

def _png(color):
    buf = io.BytesIO(); Image.new("RGB", (8, 12), color).save(buf, "PNG"); return buf.getvalue()

def _loaded(mode, item_id, image_type="Primary"):
    data, content_type, tag = load_custom_cover(mode, item_id, image_type)
    img = Image.open(io.BytesIO(data)); img.load()
    return img, content_type, tag

def _assert_color(img, color):
    px = img.convert("RGB").getpixel((img.width // 2, img.height // 2))
    assert all(abs(a - b) <= 3 for a, b in zip(px, color)), (px, color)

def test_mode_isolation_and_shared():
    shared = _png((10, 20, 30)); midnight = _png((200, 0, 0))
    t1 = save_custom_cover("shared", "cat_1", "Primary", shared)
    img, ctype, tag = _loaded("living_room", "cat_1")
    assert img.size == (1600, 900) and ctype == "image/jpeg" and tag == t1
    _assert_color(img, (10, 20, 30))
    t2 = save_custom_cover("midnight_only", "cat_1", "Primary", midnight)
    assert t1 != t2 and t2.endswith("-landscape2433") and t2.startswith("vl1-")
    img, _, _ = _loaded("midnight_only", "cat_1")
    assert img.size == (1600, 900); _assert_color(img, (200, 0, 0))
    img, _, _ = _loaded("living_room", "cat_1")
    assert img.size == (1600, 900); _assert_color(img, (10, 20, 30))
    assert custom_cover_tag("midnight_only", "cat_1") == t2
    delete_custom_cover("midnight_only", "cat_1")
    img, _, _ = _loaded("midnight_only", "cat_1")
    _assert_color(img, (10, 20, 30))
    delete_custom_cover("shared", "cat_1")
    assert load_custom_cover("normal", "cat_1") is None

def test_backdrop_falls_back_to_uploaded_primary():
    shared_backdrop = _png((1, 2, 3)); mode_primary = _png((90, 80, 70))
    save_custom_cover("shared", "top_00", "Backdrop", shared_backdrop)
    t = save_custom_cover("living_room", "top_00", "Primary", mode_primary)
    # 模式专属手动 Primary 优先于 shared Backdrop；一级取图恒横版
    img, _, _ = _loaded("living_room", "top_00", "Backdrop")
    assert img.size == (1600, 900); _assert_color(img, (90, 80, 70))
    assert custom_cover_tag("living_room", "top_00", "Backdrop") == t
    img, _, _ = _loaded("normal", "top_00", "Backdrop")
    assert img.size == (1600, 900); _assert_color(img, (1, 2, 3))
    delete_custom_cover("living_room", "top_00", "Primary")
    delete_custom_cover("shared", "top_00", "Backdrop")

def test_secondary_custom_cover_always_portrait():
    save_custom_cover("shared", "topreg_0_cn", "Primary", _png((20, 120, 60)))
    img, ctype, tag = _loaded("normal", "topreg_0_cn", "Backdrop")
    assert img.size == (900, 1350) and ctype == "image/jpeg"
    assert tag.endswith("-portrait2433") and tag.startswith("vl2-")
    _assert_color(img, (20, 120, 60))
    delete_custom_cover("shared", "topreg_0_cn", "Primary")


def test_invalid_image_rejected():
    try:
        save_custom_cover("shared", "cat_1", "Primary", b"not-an-image")
    except ValueError:
        return
    raise AssertionError("invalid image accepted")

if __name__ == "__main__":
    test_mode_isolation_and_shared(); test_backdrop_falls_back_to_uploaded_primary(); test_secondary_custom_cover_always_portrait(); test_invalid_image_rejected(); print("ok")
