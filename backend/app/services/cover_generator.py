"""影视库 / 片单子片单封面生成引擎（v9 一级与二级自研月洞，v8 叠影/v7 瓷砖/v5 编辑排版作兜底）。

审美方向（2026-12-14 老板定：深度美化，不必用库里照片）：
摒弃随机海报拼贴扇形——随机海报色彩互相打架、缩略图里只剩一团糊。
改为 Criterion / Apple TV 分类瓷砖式的纯排版封面，整套库一个视觉系统：
1. 每大类独立配色（深邃双色渐变 + 一个强调色），地区子片单继承父类色系微调，
   一眼分清大类、又成套不乱。
2. 巨字水印（标题首字放大裁切、极低透明度）+ 类别纹样（同心弧/光线/波纹/点阵/
   斜纹，极淡）做质感层；库里海报只作 14% 模糊氛围底纹，不抢排版。
3. 左对齐杂志排版：眉标（父类/英文小字）→ 特大粗体标题 → 强调色细线 →
   部数胶囊；底部 VIRTUAL LIBRARY 小字收尾。缩略图尺寸下标题仍可读。
方向口径（2026-12-15 老板定，2026-12-16 升主修正）：一级位置恒横版 1600×900，二级位置恒竖版 900×1350；层级跟当前位置走（升主横版、退回二级竖版），不写死在条目上、不由 Primary/Backdrop 请求类型决定。
缓存按 (标题, 数量, 前4部ID, 样式版本) 哈希，样式版本升级自动全量重绘并刷新 ImageTag。
"""
from __future__ import annotations

import hashlib
import io
import math
import random
import re
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from ..core import config
from ..models.schema import AppState, Work
from .cover_levels import (cover_level_for_key, cover_orientation_for_key,
                           cover_size_for_key, cover_variant_for_key)
from .poster_cache import atomic_write_bytes, get_or_fetch_poster, path_lock

COVER_STYLE_VER = "v9_coverlevel1"
FONT_CANDIDATES = (
    Path(__file__).resolve().parent.parent / "static" / "fonts" / "NotoSansSC.ttf",
    Path("/app/app/static/fonts/NotoSansSC.ttf"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc"),
    Path("/System/Library/Fonts/PingFang.ttc"),
)

RGB = Tuple[int, int, int]
# (强调色, 渐变顶色, 渐变底色, 英文眉标, 纹样)
Theme = Tuple[RGB, RGB, RGB, str, str]

THEMES: Dict[str, Theme] = {
    "电影":     ((232, 197, 109), (38, 34, 66),  (10, 10, 22),  "CINEMA", "arcs"),
    "电视剧":   ((94, 234, 212),  (8, 47, 58),   (4, 18, 26),   "SERIES", "waves"),
    "动漫":     ((244, 164, 250), (52, 22, 78),  (16, 8, 34),   "ANIME", "dots"),
    "综艺":     ((251, 191, 36),  (66, 38, 8),   (26, 14, 4),   "VARIETY", "rays"),
    "纪录片":   ((163, 230, 184), (20, 48, 38),  (7, 20, 16),   "DOCUMENTARY", "waves"),
    "演唱会":   ((251, 113, 182), (70, 16, 54),  (28, 6, 24),   "LIVE MUSIC", "rays"),
    "儿童片":   ((125, 211, 252), (14, 52, 86),  (6, 22, 40),   "FAMILY", "dots"),
    "午夜剧场": ((244, 63, 94),   (58, 10, 26),  (20, 4, 12),   "MIDNIGHT", "arcs"),
    "待观看":   ((103, 232, 249), (10, 50, 70),  (4, 20, 30),   "WATCHLIST", "arcs"),
    "观看中":   ((74, 222, 128),  (10, 52, 34),  (4, 22, 14),   "NOW WATCHING", "waves"),
    "今日更新": ((96, 165, 250),  (16, 40, 84),  (6, 16, 38),   "TODAY", "rays"),
    "播出日历": ((129, 140, 248), (30, 32, 84),  (10, 12, 38),  "CALENDAR", "dots"),
    "订阅中心": ((56, 189, 248),  (10, 44, 78),  (4, 18, 36),   "SUBSCRIPTIONS", "arcs"),
    "我的收藏": ((192, 132, 252), (46, 24, 84),  (18, 10, 38),  "FAVOURITES", "dots"),
    "人物收藏": ((216, 180, 254), (52, 28, 88),  (20, 12, 40),  "PEOPLE", "arcs"),
    "影视收藏": ((192, 132, 252), (46, 24, 84),  (18, 10, 38),  "FAVOURITES", "dots"),
    "百看不厌": ((245, 196, 81),  (64, 44, 10),  (26, 17, 4),   "TIMELESS", "arcs"),
    "观看历史": ((148, 197, 255), (28, 38, 64),  (10, 14, 28),  "HISTORY", "waves"),
    "我的片单": ((167, 139, 250), (40, 28, 80),  (15, 11, 36),  "COLLECTIONS", "dots"),
    "动画电影": ((250, 204, 21),  (58, 40, 10),  (24, 16, 4),   "ANIMATION", "dots"),
    "华语电影": ((232, 197, 109), (52, 30, 30),  (22, 11, 13),  "CHINESE CINEMA", "arcs"),
    "外语电影": ((147, 197, 253), (22, 36, 72),  (8, 14, 32),   "WORLD CINEMA", "arcs"),
    "国产剧":   ((94, 234, 212),  (10, 52, 50),  (4, 22, 22),   "CHINESE SERIES", "waves"),
    "日韩剧":   ((249, 168, 212), (62, 24, 52),  (26, 9, 22),   "JP · KR SERIES", "waves"),
    "欧美剧":   ((147, 197, 253), (20, 38, 76),  (8, 15, 34),   "WESTERN SERIES", "waves"),
    "国漫":     ((244, 164, 250), (58, 24, 70),  (24, 9, 30),   "CHINESE ANIME", "dots"),
    "日漫":     ((165, 180, 252), (34, 30, 88),  (13, 12, 40),  "JAPANESE ANIME", "dots"),
    "情色":     ((244, 63, 94),   (58, 10, 26),  (20, 4, 12),   "MIDNIGHT", "arcs"),
    "追看":     ((45, 212, 191),  (8, 44, 52),   (4, 18, 24),   "KEEP WATCHING", "waves"),
    "我的":     ((167, 139, 250), (40, 28, 80),  (15, 11, 36),  "MY LIBRARY", "dots"),
    "艺术情色": ((251, 113, 133), (62, 14, 32),  (24, 5, 14),   "ART HOUSE", "arcs"),
    "感官三级": ((244, 63, 94),   (66, 12, 30),  (26, 5, 13),   "SENSUAL", "arcs"),
    "情色高分": ((232, 121, 249), (56, 16, 66),  (22, 7, 28),   "TOP 100", "dots"),
    "评分中心": ((129, 140, 248), (30, 32, 84),  (10, 12, 38),  "MY RATINGS", "dots"),
    "大陆风月合集": ((248, 113, 113), (58, 18, 24), (24, 7, 10), "MAINLAND CLASSICS", "arcs"),
}

# 地区子片单：继承父类时按地区微调色相（只换强调色，底色同父类）
REGION_ACCENT: Dict[str, RGB] = {
    "大陆": (248, 113, 113), "港台": (251, 191, 36), "香港": (251, 191, 36),
    "日本": (249, 168, 212), "韩国": (147, 197, 253), "东南亚": (52, 211, 153), "欧美": (125, 211, 252),
    "其他": (203, 213, 225),
}

FALLBACK: Tuple[Theme, ...] = (
    ((96, 165, 250), (16, 36, 76), (6, 14, 34), "COLLECTION", "arcs"),
    ((167, 139, 250), (40, 28, 80), (15, 11, 36), "COLLECTION", "dots"),
    ((52, 211, 153), (10, 48, 38), (4, 20, 16), "COLLECTION", "waves"),
    ((245, 196, 81), (60, 42, 10), (24, 16, 4), "COLLECTION", "rays"),
    ((244, 114, 182), (64, 18, 48), (26, 7, 20), "COLLECTION", "arcs"),
)

SMART_THEMES: Dict[str, Theme] = {
    "ten": THEMES["百看不厌"],
    "person": THEMES["人物收藏"],
    "erotic": THEMES["午夜剧场"],
    "watchlist": THEMES["待观看"],
}


def _split_title(title: str) -> Tuple[str, str]:
    """「父类 · 子类」拆成 (父类, 子类)；无分隔返回 ('', 标题)。"""
    t = (title or "").strip()
    for sep in ("·", "・", "-"):
        if sep in t:
            a, b = t.split(sep, 1)
            if a.strip() and b.strip():
                return a.strip(), b.strip()
    return "", t


def _pick_theme(title: str, smart_key: str = "") -> Theme:
    if smart_key in SMART_THEMES:
        return SMART_THEMES[smart_key]
    parent, main = _split_title(title)
    # 子片单先按父类定色系，地区名换强调色
    for key in (parent, main, title):
        if key in THEMES:
            th = THEMES[key]
            if main in REGION_ACCENT and parent:
                return (REGION_ACCENT[main], th[1], th[2], th[3], th[4])
            return th
    for key, th in THEMES.items():
        if key in (title or ""):
            return th
    h = int(hashlib.md5((title or "").encode("utf-8")).hexdigest()[:8], 16)
    return FALLBACK[h % len(FALLBACK)]


def _load_font(size: int, weight: int = 700) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for fp in FONT_CANDIDATES:
        if fp.is_file():
            try:
                f = ImageFont.truetype(str(fp), size=size)
                try:
                    f.set_variation_by_axes([weight])
                except Exception:
                    pass
                return f
            except Exception:
                continue
    return ImageFont.load_default()


def _fit_crop(img: Image.Image, tw: int, th: int, bias_y: float = 0.3) -> Image.Image:
    img = img.convert("RGB")
    iw, ih = img.size
    if iw <= 0 or ih <= 0:
        return Image.new("RGB", (tw, th), (16, 22, 34))
    scale = max(tw / iw, th / ih)
    nw, nh = max(tw, int(round(iw * scale))), max(th, int(round(ih * scale)))
    res = img.resize((nw, nh), Image.Resampling.LANCZOS)
    x0 = max(0, (nw - tw) // 2)
    y0 = max(0, min(nh - th, int(round((nh - th) * bias_y))))
    return res.crop((x0, y0, x0 + tw, y0 + th))


def _lerp(a: RGB, b: RGB, t: float) -> RGB:
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))  # type: ignore[return-value]


def _background(W: int, H: int, theme: Theme, imgs: List[Image.Image], seed: str) -> Image.Image:
    accent, top, bottom, _en, motif = theme
    base = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(base)
    for y in range(H):
        t = y / max(1, H - 1)
        # 上部带一点强调色光晕感的非线性渐变
        d.line([(0, y), (W, y)], fill=_lerp(top, bottom, t ** 1.15))
    base = base.convert("RGBA")

    # 库里海报只作极淡氛围底纹（14%），给渐变一点真实光影，不拼贴不抢字
    if imgs:
        tex = _fit_crop(imgs[0], W, H).filter(ImageFilter.GaussianBlur(radius=42))
        tex = ImageEnhance.Brightness(tex).enhance(0.85).convert("RGBA")
        tex.putalpha(36)
        base = Image.alpha_composite(base, tex)

    # 右上强调色柔光
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    cx, cy = int(W * 0.86), int(H * 0.10)
    r = int(W * 0.62)
    gd.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(*accent, 52))
    base = Image.alpha_composite(base, glow.filter(ImageFilter.GaussianBlur(radius=80)))

    # 纹样层（极淡，只在上半区呼吸）
    pat = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pat)
    if motif == "arcs":
        for i in range(7):
            rr = 90 + i * 74
            pd.ellipse((W - rr, -rr + 40, W + rr, rr + 40), outline=(*accent, 34 - i * 3), width=2)
    elif motif == "rays":
        ox, oy = W + 40, -60
        for i in range(13):
            ang = math.radians(96 + i * 7)
            pd.line([(ox, oy), (ox + math.cos(ang) * W * 1.5, oy + math.sin(ang) * W * 1.5)],
                    fill=(*accent, 20), width=3)
    elif motif == "waves":
        for row in range(6):
            y0 = 54 + row * 46
            pts = [(x, y0 + math.sin(x / 68.0 + row * 0.9) * 13) for x in range(0, W + 8, 8)]
            pd.line(pts, fill=(*accent, 30 - row * 3), width=2)
    else:  # dots 点阵，右上渐隐
        for gx in range(int(W * 0.42), W - 26, 34):
            for gy in range(38, int(H * 0.42), 34):
                fade = max(0.0, 1.0 - (gy / (H * 0.42)) * 0.8)
                a = int(64 * fade)
                if a > 4:
                    pd.ellipse((gx, gy, gx + 5, gy + 5), fill=(*accent, a))
    base = Image.alpha_composite(base, pat)

    # 胶片颗粒（种子固定，同一封面每次一致）
    rnd = random.Random(hashlib.md5(seed.encode("utf-8")).hexdigest())
    grain = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd2 = ImageDraw.Draw(grain)
    for _ in range(2600):
        x, y = rnd.randrange(W), rnd.randrange(H)
        a = rnd.randrange(6, 22)
        gd2.point((x, y), fill=(255, 255, 255, a) if rnd.random() > 0.5 else (0, 0, 0, a + 8))
    return Image.alpha_composite(base, grain)


def _ghost_glyph(base: Image.Image, glyph: str, accent: RGB, W: int, H: int, wide: bool) -> Image.Image:
    if not glyph:
        return base
    size = int(H * (0.98 if not wide else 1.25))
    font = _load_font(size, weight=900)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    tw = d.textlength(glyph, font=font)
    # 右侧裁切出血，只露大半个字，作质感水印
    x = W - tw * 0.72
    y = H * (0.02 if not wide else -0.22)
    d.text((x, y), glyph, font=font, fill=(*accent, 30))
    d.text((x, y), glyph, font=font, fill=(255, 255, 255, 12))
    return Image.alpha_composite(base, layer)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int, max_lines: int = 2) -> List[str]:
    text = (text or "").strip() or "未命名片单"
    if draw.textlength(text, font=font) <= max_w:
        return [text]
    lines: List[str] = []
    cur = ""
    for ch in text:
        if cur and draw.textlength(cur + ch, font=font) > max_w:
            lines.append(cur)
            cur = ch
            if len(lines) == max_lines:
                break
        else:
            cur += ch
    else:
        if cur and len(lines) < max_lines:
            lines.append(cur)
    if len(lines) == max_lines:
        joined = "".join(lines)
        if len(joined) < len(text):
            last = lines[-1]
            while last and draw.textlength(last + "…", font=font) > max_w:
                last = last[:-1]
            lines[-1] = last + "…"
    return lines[:max_lines]


def _fit_title(draw: ImageDraw.ImageDraw, text: str, max_w: int, sizes: Sequence[int]) -> Tuple[object, List[str], int]:
    for sz in sizes:
        font = _load_font(sz, weight=900)
        lines = _wrap(draw, text, font, max_w, max_lines=2)
        if all(draw.textlength(ln, font=font) <= max_w for ln in lines) and "…" not in "".join(lines):
            return font, lines, sz
    font = _load_font(sizes[-1], weight=900)
    return font, _wrap(draw, text, font, max_w, max_lines=2), sizes[-1]


SERIF_FONT = Path(__file__).resolve().parent.parent / "static" / "fonts" / "NotoSerifSC-Bold-subset.ttf"

REGION_EN: Dict[str, str] = {
    "大陆": "MAINLAND", "港台": "HK & TW", "香港": "HONG KONG", "台湾": "TAIWAN",
    "日本": "JAPAN", "韩国": "KOREA", "东南亚": "SOUTHEAST ASIA", "欧美": "WEST", "其他": "WORLD",
    "动画电影": "ANIMATION", "国漫": "CHINESE ANIME", "日漫": "JAPANESE ANIME",
}


# 字体口径（后续项 4，量化后保留全字体）：NotoSansSC 全字体 17.8MB
# （gzip 后 11.3MB，覆盖 30890 码点）；衬线子集仅 136KB/236 字，标题含
# 子集外字整题回退黑体全字体。子集化测算：GB2312 子集 3.8MB（gzip
# 2.6MB）但玥/祎/璟/龘/麤等影视人名生僻字不在 GB2312 内必出豆腐块；
# GBK 子集 12.6MB（gzip 8.0MB）仍缺䶮等 GBK 外字且不含假名/谚文；
# 双字体（常用子集+生僻余集）合计≈全字体、无体积收益只增复杂度。
# 故保留全字体作唯一回退，镜像多付的约 3–9MB 换生僻字零豆腐块；
# 全字体也无字形的极罕见字（扩展 B 等）由 sanitize_cover_text 换「·」。
_COVERAGE_CACHE: Dict[str, bool] = {}


def _char_covered(ch: str) -> bool:
    """全字体是否有该字字形（与 .notdef 豆腐块掩码比对，结果缓存）。"""
    if not ch.strip() or ord(ch) < 128:
        return True
    hit = _COVERAGE_CACHE.get(ch)
    if hit is not None:
        return hit
    covered = True
    try:
        f = _load_font(32, weight=900)
        covered = bytes(f.getmask(ch)) != bytes(f.getmask("\uffff"))
    except Exception:
        covered = True  # 探测失败不误删标题字
    if len(_COVERAGE_CACHE) > 8192:
        _COVERAGE_CACHE.clear()
    _COVERAGE_CACHE[ch] = covered
    return covered


def sanitize_cover_text(text: str) -> str:
    """封面文字兜底：全字体无字形的字换「·」，绝不渲染豆腐块。"""
    return "".join(ch if _char_covered(ch) else "·" for ch in (text or ""))


def _load_serif(size: int, text: str):
    """衬线子集字体；标题含子集外生僻字时整题回退黑体，避免豆腐块。"""
    if SERIF_FONT.is_file():
        try:
            f = ImageFont.truetype(str(SERIF_FONT), size=size)
            notdef = bytes(f.getmask("\uffff"))
            if all(bytes(f.getmask(c)) != notdef for c in text if c.strip()):
                return f
        except Exception:
            pass
    return _load_font(size, weight=900)


# ---------------- v8 自研叠影风（老板 2026-12-15 定：按动态封面工坊叠影方向自研） ----------------
# 左标题右叠海报；素材只取作品海报（绝不混子片单封面）、主图按库名种子轮换去重、
# 英文副标逐库配准。覆盖一级库/二级子片单/升主/自定义片单，三模式按各自样本独立渲染。
EN_LABELS: Dict[str, str] = {
    "电影": "MOVIES", "电视剧": "TV SHOWS", "动漫": "ANIME", "综艺": "VARIETY SHOWS",
    "纪录片": "DOCUMENTARIES", "演唱会": "CONCERTS & LIVE", "儿童片": "KIDS & FAMILY",
    "午夜剧场": "MIDNIGHT THEATRE", "追看": "KEEP WATCHING", "我的": "MY LIBRARY",
    "我的片单": "MY COLLECTIONS", "自定义片单": "MY COLLECTIONS",
    "今日更新": "TODAY UPDATES", "播出日历": "AIRING CALENDAR",
    "订阅中心": "SUBSCRIPTIONS", "待观看": "WATCHLIST", "观看中": "NOW WATCHING",
    "观看历史": "WATCH HISTORY", "我的收藏": "MY FAVOURITES", "影视收藏": "FAVOURITES",
    "人物收藏": "PEOPLE", "百看不厌": "TIMELESS", "评分中心": "MY RATINGS",
    "艺术情色": "ART HOUSE", "感官三级": "SENSUAL", "情色高分": "TOP RATED",
    "情色高分 100 部": "TOP 100", "大陆风月合集": "MAINLAND CLASSICS",
    "动画电影": "ANIMATED FILMS", "欧美动漫": "WESTERN ANIME",
    "华语电影": "CHINESE CINEMA", "外语电影": "WORLD CINEMA",
    "国产剧": "CHINESE SERIES", "日韩剧": "JP & KR SERIES", "欧美剧": "WESTERN SERIES",
    "国漫": "CHINESE ANIME", "日漫": "JAPANESE ANIME",
    "周一": "MONDAY", "周二": "TUESDAY", "周三": "WEDNESDAY", "周四": "THURSDAY",
    "周五": "FRIDAY", "周六": "SATURDAY", "周日": "SUNDAY",
    "10分殿堂": "PERFECT 10", "电视剧与娱乐": "TV & ENTERTAINMENT",
}
# topreg_<idx>_<bucket> 的 idx 对应一级大类顺序（与 router PRIMARY_TOP_GROUPS 一致）
_TOP_GROUP_NAMES = ("电影", "电视剧", "动漫", "综艺", "纪录片", "演唱会", "儿童片", "午夜剧场")


def en_label_for(title: str, smart_key: str = "") -> str:
    """英文副标逐库配准：已知库名/子片单名精确映射，地区子片单带母类前缀。"""
    parent, main = _split_title(title)
    sk = smart_key or ""
    if sk.startswith("mid_region_"):
        return f"MIDNIGHT · {REGION_EN.get(main, 'WORLD')}"
    if sk.startswith("mid_tier_"):
        return EN_LABELS.get(main, "MIDNIGHT")
    if sk.startswith("topreg_"):
        rest = sk[len("topreg_"):]
        idx_s = rest.partition("_")[0]
        try:
            group = _TOP_GROUP_NAMES[int(idx_s)]
        except (ValueError, IndexError):
            group = ""
        region_en = REGION_EN.get(main) or EN_LABELS.get(main, "")
        if group and region_en:
            return f"{EN_LABELS.get(group, group)} · {region_en}"
        return region_en or "COLLECTION"
    if sk.startswith("subs_cal_"):
        return f"AIRING · {EN_LABELS.get(main, 'CALENDAR')}"
    if main in EN_LABELS:
        if parent and parent in EN_LABELS and parent not in ("午夜",):
            return f"{EN_LABELS[parent]} · {EN_LABELS[main]}" if main in REGION_EN else EN_LABELS[main]
        if parent == "午夜":
            return f"MIDNIGHT · {EN_LABELS[main]}"
        return EN_LABELS[main]
    if main in REGION_EN:
        return REGION_EN[main]
    if parent in EN_LABELS:
        return EN_LABELS[parent]
    return "COLLECTION"


def _clean_main_title(main: str, count: int) -> str:
    """标题尾部「N 部」与部数胶囊重复时去掉（如情色高分 100 部 + 100 部胶囊）。"""
    m = re.search(r"\s*(\d+)\s*部$", main or "")
    if m and int(m.group(1)) == int(count):
        return main[:m.start()].strip() or main
    return main


def _dedup_rotate(imgs: List[Image.Image], raw_list: Sequence[bytes], seed: str) -> List[Image.Image]:
    """海报去重（字节哈希）后按库名种子轮换主图，避免多库共用同一张主海报。"""
    seen = set()
    uniq: List[Image.Image] = []
    for raw, im in zip(raw_list, imgs):
        h = hashlib.sha1(raw).hexdigest()
        if h in seen:
            continue
        seen.add(h)
        uniq.append(im)
    if len(uniq) > 1 and seed:
        start = int(hashlib.md5(seed.encode("utf-8")).hexdigest()[:8], 16) % min(len(uniq), 8)
        uniq = uniq[start:] + uniq[:start]
    return uniq


def _rounded_poster(img: Image.Image, w: int, h: int, radius: int = 18) -> Image.Image:
    card = _fit_crop(img, w, h, bias_y=0.28).convert("RGBA")
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=255)
    card.putalpha(mask)
    border = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(border).rounded_rectangle(
        (1, 1, w - 2, h - 2), radius=radius, outline=(255, 255, 255, 90), width=2)
    return Image.alpha_composite(card, border)


def _paste_stack(base: Image.Image, posters: List[Image.Image],
                 cx: int, cy: int, front_h: int) -> Image.Image:
    """右侧三张海报叠放：后两张错位微旋压暗，前面一张完整露出。"""
    n = min(3, len(posters))
    if n == 0:
        return base
    # (dx, dy, height_ratio, angle, brightness) 自后向前
    slots = [(196, 30, 0.84, 4.0, 0.62), (102, 14, 0.92, 2.0, 0.8), (0, 0, 1.0, -1.6, 1.0)][-n:]
    for (dx, dy, ratio, angle, bright), img in zip(slots, posters[:n][::-1] if n == 3 else posters[:n]):
        ph = int(front_h * ratio)
        pw = int(ph * 2 / 3)
        card = _rounded_poster(img, pw, ph)
        if bright < 1.0:
            card = ImageEnhance.Brightness(card.convert("RGB")).enhance(bright).convert("RGBA")
            mask = Image.new("L", (pw, ph), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, pw - 1, ph - 1), radius=18, fill=255)
            card.putalpha(mask)
        rot = card.rotate(angle, expand=True, resample=Image.Resampling.BICUBIC)
        x = cx + dx - rot.width // 2
        y = cy + dy - rot.height // 2
        shadow = Image.new("RGBA", base.size, (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle(
            (x + 14, y + 22, x + rot.width - 14, y + rot.height - 6),
            radius=24, fill=(0, 0, 0, 150))
        base = Image.alpha_composite(base, shadow.filter(ImageFilter.GaussianBlur(radius=22)))
        base.alpha_composite(rot, (x, y))
    return base


def _draw_tracked(draw: ImageDraw.ImageDraw, xy, text: str, font, fill, tracking: int = 6) -> int:
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill)
        x += int(draw.textlength(ch, font=font)) + tracking
    return x


def _stack_bytes(W: int, H: int, wide: bool, theme: Theme, title: str, smart_key: str,
                 parent: str, main: str, subtitle: str, count: int,
                 posters: List[Image.Image]) -> bytes:
    accent, top, bottom, _en, _motif = theme
    main = _clean_main_title(main, count)
    en_label = en_label_for(title, smart_key)
    # 深色双色渐变底 + 主海报极淡氛围 + 强调色柔光
    base = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(base)
    for y in range(H):
        d.line([(0, y), (W, y)], fill=_lerp(top, bottom, (y / max(1, H - 1)) ** 1.12))
    base = base.convert("RGBA")
    if posters:
        tex = _fit_crop(posters[0], W, H).filter(ImageFilter.GaussianBlur(radius=56))
        tex = ImageEnhance.Brightness(tex).enhance(0.55).convert("RGBA")
        tex.putalpha(34)
        base = Image.alpha_composite(base, tex)
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gr = int(W * 0.55)
    ImageDraw.Draw(glow).ellipse(
        (int(W * 0.78) - gr, int(H * 0.42) - gr, int(W * 0.78) + gr, int(H * 0.42) + gr),
        fill=(*accent, 46))
    base = Image.alpha_composite(base, glow.filter(ImageFilter.GaussianBlur(radius=90)))
    # 左侧暗角保证标题可读
    shade = Image.new("L", (W, 1), 0)
    for x in range(W):
        shade.putpixel((x, 0), int(120 * max(0.0, 1 - x / (W * 0.62)) ** 1.4))
    base = Image.composite(Image.new("RGBA", (W, H), (3, 4, 9, 255)), base, shade.resize((W, H)))

    if not posters:
        glyph = next((c for c in main if c.strip()), "")
        base = _ghost_glyph(base, glyph, accent, W, H, wide)
    if wide:
        base = _paste_stack(base, posters, cx=int(W * 0.655), cy=H // 2, front_h=int(H * 0.8))
        pad, max_w = 104, int(W * 0.44)
        sizes = (148, 128, 110, 94, 80, 68)
    else:
        base = _paste_stack(base, posters, cx=int(W * 0.52), cy=int(H * 0.66), front_h=int(H * 0.52))
        pad, max_w = 72, W - 144
        sizes = (132, 114, 98, 84, 72)
    draw = ImageDraw.Draw(base)
    f_title = None; lines: List[str] = []; title_sz = sizes[-1]
    for sz in sizes:
        cand = _load_serif(sz, main)
        ls = _wrap(draw, main, cand, max_w, max_lines=2)
        if all(draw.textlength(ln, font=cand) <= max_w for ln in ls) and "…" not in "".join(ls):
            f_title, lines, title_sz = cand, ls, sz
            break
    if f_title is None:
        f_title = _load_serif(sizes[-1], main)
        lines = _wrap(draw, main, f_title, max_w, max_lines=2)
    line_h = int(title_sz * 1.18)
    sub = (subtitle or "").strip()
    show_sub = bool(sub) and len(sub) <= 24 and sub not in ("自动整理 · 媒体库映射", "订阅中心自动整理",
                                         "订阅/收藏追踪 · 集级证据分区", "已开看未看完 · 含等待更新")
    block_h = 30 + line_h * len(lines) + 58 + (44 if show_sub else 0) + 66
    y = (H - block_h) // 2 if wide else 92
    draw.rectangle((pad, y, pad + 44, y + 5), fill=(*accent, 255))
    y += 30
    for ln in lines:
        draw.text((pad - 3, y + 5), ln, font=f_title, fill=(0, 0, 0, 165))
        draw.text((pad - 3, y), ln, font=f_title, fill=(255, 255, 255, 255))
        y += line_h
    y += 14
    _draw_tracked(draw, (pad, y), en_label, _load_font(30 if wide else 28, weight=700),
                  (235, 238, 245, 235), tracking=7)
    y += 58
    if show_sub:
        draw.text((pad, y), _wrap(draw, sub, _load_font(25, weight=500), max_w, max_lines=1)[0],
                  font=_load_font(25, weight=500), fill=(210, 218, 230, 205))
        y += 44
    # 部数胶囊
    f_pill = _load_font(27, weight=700)
    pill_txt = f"{count} 部"
    pw = int(draw.textlength(pill_txt, font=f_pill)) + 58
    pill = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pill)
    pd.rounded_rectangle((pad, y, pad + pw, y + 52), radius=26,
                         fill=(255, 255, 255, 26), outline=(*accent, 210), width=2)
    pd.ellipse((pad + 20, y + 19, pad + 34, y + 33), fill=(*accent, 255))
    pd.text((pad + 46, y + 9), pill_txt, font=f_pill, fill=(248, 250, 252, 255))
    base = Image.alpha_composite(base, pill)
    draw = ImageDraw.Draw(base)
    _draw_tracked(draw, (pad, H - 58), "VIRTUAL LIBRARY", _load_font(19, weight=700),
                  (255, 255, 255, 120), tracking=5)
    buf = io.BytesIO()
    base.convert("RGB").save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue()


# ---------------- v9 月洞风（老板 2026-12-15 定：一级与二级片单统一月洞） ----------------
# 拱龛装单张作品海报 + 右侧竖排衬线标题 + 底部部数胶囊/英文副标。
# 一级根库/大类/精细主库与二级子片单（含升主项）统一月洞；素材只取作品海报，绝不混子片单封面。
# 层级与方向判定唯一来源 cover_levels：一级位置横版、二级位置竖版，升主/退回跟当前位置走。


def _arch_mask(w: int, h: int) -> Image.Image:
    """月洞拱龛蒙版：上半圆拱顶 + 直身 + 底部小圆角。"""
    mask = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(mask)
    r = w // 2
    d.pieslice((0, 0, w - 1, w - 1), start=180, end=360, fill=255)
    d.rectangle((0, r, w - 1, h - 29), fill=255)
    d.rounded_rectangle((0, h - 58, w - 1, h - 1), radius=28, fill=255)
    return mask


def _vertical_title(draw: ImageDraw.ImageDraw, text: str, cx: int, top: int,
                    max_h: int, max_size: int = 104) -> None:
    """右侧竖排衬线标题：逐字居中叠放，字数多自动缩字号。"""
    chars = [c for c in (text or "").strip() if not c.isspace()] or ["片", "单"]
    size = max_size
    while size > 44 and int(size * 1.22) * len(chars) > max_h:
        size -= 8
    font = _load_serif(size, "".join(chars))
    line_h = int(size * 1.22)
    y = top
    for ch in chars:
        tw = draw.textlength(ch, font=font)
        draw.text((cx - tw / 2 + 3, y + 4), ch, font=font, fill=(0, 0, 0, 165))
        draw.text((cx - tw / 2, y), ch, font=font, fill=(255, 255, 255, 255))
        y += line_h


def _arch_bytes(W: int, H: int, wide: bool, theme: Theme, title: str, smart_key: str,
                parent: str, main: str, subtitle: str, count: int,
                posters: List[Image.Image]) -> bytes:
    accent, top, bottom, _en, _motif = theme
    main = _clean_main_title(main, count)
    en_label = en_label_for(title, smart_key)
    # 深色双色渐变底（同叠影套系）+ 主海报极淡氛围 + 强调色柔光
    base = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(base)
    for y in range(H):
        d.line([(0, y), (W, y)], fill=_lerp(top, bottom, (y / max(1, H - 1)) ** 1.12))
    base = base.convert("RGBA")
    if posters:
        tex = _fit_crop(posters[0], W, H).filter(ImageFilter.GaussianBlur(radius=56))
        tex = ImageEnhance.Brightness(tex).enhance(0.55).convert("RGBA")
        tex.putalpha(30)
        base = Image.alpha_composite(base, tex)
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gr = int(W * 0.5)
    ImageDraw.Draw(glow).ellipse(
        (int(W * 0.34) - gr, int(H * 0.4) - gr, int(W * 0.34) + gr, int(H * 0.4) + gr),
        fill=(*accent, 40))
    base = Image.alpha_composite(base, glow.filter(ImageFilter.GaussianBlur(radius=90)))

    # 拱龛几何：竖版左占大半、右侧竖题；宽版拱龛居左、竖题贴龛、信息右置
    if wide:
        arch_w, arch_h, arch_x, arch_y = 500, 750, 190, 58
        title_cx, title_top, title_max_h, title_size = 802, 108, 600, 104
    else:
        arch_w, arch_h, arch_x, arch_y = 540, 1050, 62, 66
        title_cx, title_top, title_max_h, title_size = 742, 168, 760, 104
    # 龛影 + 强调色描边框（略大于龛身）
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    shadow.paste(Image.new("RGBA", (arch_w, arch_h), (0, 0, 0, 170)),
                 (arch_x + 16, arch_y + 26), _arch_mask(arch_w, arch_h))
    base = Image.alpha_composite(base, shadow.filter(ImageFilter.GaussianBlur(radius=26)))
    frame = Image.new("RGBA", (arch_w + 6, arch_h + 6), (*accent, 215))
    frame.putalpha(_arch_mask(arch_w + 6, arch_h + 6))
    base.alpha_composite(frame, (arch_x - 3, arch_y - 3))
    if posters:
        card = _fit_crop(posters[0], arch_w, arch_h, bias_y=0.24).convert("RGBA")
    else:
        card = Image.new("RGBA", (arch_w, arch_h), (*_lerp(top, bottom, 0.5), 255))
        glyph = next((c for c in main if c.strip()), "")
        if glyph:
            # 首字水印必须走独立图层 alpha 混合（极淡 alpha=42）；直接画在
            # 不透明 card 上再 putalpha(拱龛蒙版) 会把字覆盖成实心大字。
            overlay = Image.new("RGBA", (arch_w, arch_h), (0, 0, 0, 0))
            gd = ImageDraw.Draw(overlay)
            gf = _load_font(int(arch_w * 0.8), weight=900)
            gw = gd.textlength(glyph, font=gf)
            gd.text(((arch_w - gw) / 2, arch_h * 0.2), glyph, font=gf, fill=(*accent, 42))
            card = Image.alpha_composite(card, overlay)
    card.putalpha(_arch_mask(arch_w, arch_h))
    base.alpha_composite(card, (arch_x, arch_y))

    draw = ImageDraw.Draw(base)
    _vertical_title(draw, main, title_cx, title_top, title_max_h, max_size=title_size)
    # 竖题下方强调色短线
    chars_n = len([c for c in main if not c.isspace()]) or 2
    size = title_size
    while size > 44 and int(size * 1.22) * chars_n > title_max_h:
        size -= 8
    line_y = title_top + int(size * 1.22) * chars_n + 26
    draw.rectangle((title_cx - 24, line_y, title_cx + 24, line_y + 5), fill=(*accent, 255))

    # 底部：部数胶囊左、英文副标右（宽版信息块右置同排）
    f_pill = _load_font(27, weight=700)
    pill_txt = f"{count} 部"
    pw = int(draw.textlength(pill_txt, font=f_pill)) + 58
    pill_x = arch_x if not wide else 968
    pill_y = H - 128 if not wide else 452
    pill = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pill)
    pd.rounded_rectangle((pill_x, pill_y, pill_x + pw, pill_y + 52), radius=26,
                         fill=(255, 255, 255, 26), outline=(*accent, 210), width=2)
    pd.ellipse((pill_x + 20, pill_y + 19, pill_x + 34, pill_y + 33), fill=(*accent, 255))
    pd.text((pill_x + 46, pill_y + 9), pill_txt, font=f_pill, fill=(248, 250, 252, 255))
    base = Image.alpha_composite(base, pill)
    draw = ImageDraw.Draw(base)
    f_en = _load_font(26 if not wide else 30, weight=700)
    en_w = sum(draw.textlength(c, font=f_en) + 6 for c in en_label)
    en_x = max(pill_x + pw + 36, W - 72 - int(en_w)) if not wide else 968
    en_y = pill_y + 10 if not wide else 372
    if wide:
        draw.rectangle((968, 336, 968 + 44, 341), fill=(*accent, 255))
    _draw_tracked(draw, (en_x, en_y), en_label, f_en, (235, 238, 245, 235), tracking=6)
    sub = (subtitle or "").strip()
    if wide and sub and len(sub) <= 24 and sub not in (
            "自动整理 · 媒体库映射", "订阅中心自动整理",
            "订阅/收藏追踪 · 集级证据分区", "已开看未看完 · 含等待更新"):
        draw.text((968, 540), _wrap(draw, sub, _load_font(25, weight=500), 540, max_lines=1)[0],
                  font=_load_font(25, weight=500), fill=(210, 218, 230, 205))
    _draw_tracked(draw, (W - 330, H - 52), "VIRTUAL LIBRARY", _load_font(17, weight=700),
                  (255, 255, 255, 105), tracking=5)
    buf = io.BytesIO()
    base.convert("RGB").save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue()


# ---------------- 封面风格设置（同步与配置⑤封面风格独立组可切换） ----------------
COVER_STYLE_OPTIONS = {
    "arch": "月洞风",
    "stack": "叠影风",
}
_COVER_STYLE_SETTINGS = {"primary": "arch", "secondary": "arch"}


def normalize_cover_style_settings(value=None) -> Dict[str, str]:
    raw = value if isinstance(value, dict) else {}
    out = {}
    for level in ("primary", "secondary"):
        style = str(raw.get(level) or "arch").strip().lower()
        out[level] = style if style in COVER_STYLE_OPTIONS else "arch"
    return out


def get_cover_style_settings() -> Dict[str, str]:
    return dict(_COVER_STYLE_SETTINGS)


def set_cover_style_settings(value=None) -> Dict[str, str]:
    global _COVER_STYLE_SETTINGS
    _COVER_STYLE_SETTINGS = normalize_cover_style_settings(value)
    return get_cover_style_settings()


def load_cover_style_settings(session) -> Dict[str, str]:
    """从 AppState 载入封面风格并更新进程内缓存；无记录默认一级/二级月洞。"""
    try:
        row = session.get(AppState, "cover_style_settings") if session is not None else None
        return set_cover_style_settings(row.value if row else None)
    except Exception:
        return get_cover_style_settings()


def save_cover_style_settings(session, value) -> Dict[str, str]:
    settings = normalize_cover_style_settings(value)
    session.merge(AppState(key="cover_style_settings", value=settings))
    session.commit()
    return set_cover_style_settings(settings)


def cover_style_public_info(settings=None) -> Dict[str, object]:
    cur = normalize_cover_style_settings(settings or _COVER_STYLE_SETTINGS)
    return {
        "primary": cur["primary"],
        "secondary": cur["secondary"],
        "primary_label": COVER_STYLE_OPTIONS[cur["primary"]],
        "secondary_label": COVER_STYLE_OPTIONS[cur["secondary"]],
        "options": [{"value": k, "label": v} for k, v in COVER_STYLE_OPTIONS.items()],
        "primary_orientation": "landscape",
        "secondary_orientation": "portrait",
        "primary_size": [1600, 900],
        "secondary_size": [900, 1350],
        "note": "一级位置封面恒横版 1600×900，二级位置恒竖版 900×1350；二级升主后按一级横版显示、退回二级按竖版显示，层级跟当前位置走。均为自研生成，素材只取作品海报、不混子片单封面。三模式各自样本独立渲染，模式专属上传封面仍优先。切换保存后封面签名变化，播放器刷新即换图。",
    }


def cover_style_for_key(smart_key: str = "", settings=None, level: str = "") -> str:
    cur = normalize_cover_style_settings(settings or _COVER_STYLE_SETTINGS)
    return cur[cover_level_for_key(smart_key, level)]


def cover_signature(title: str, count: int, work_ids: Sequence[str], smart_key: str = "", variant: str = "poster", level: str = "") -> str:
    # 风格、层级与方向进签名：升主横版与合集内竖版是两张独立封面、独立缓存键
    lv = cover_level_for_key(smart_key, level)
    chosen = cover_style_for_key(smart_key, level=lv)
    style = "arch|" if chosen == "arch" else ("" if lv == "primary" else "stack|")
    canonical_variant = cover_variant_for_key(smart_key, variant, level=lv)
    orientation = cover_orientation_for_key(smart_key, level=lv)
    raw = f"{COVER_STYLE_VER}|{style}{lv}|{orientation}|{canonical_variant}|{smart_key}|{title}|{count}|{','.join(work_ids[:8])}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:14]


def render_collection_cover_bytes(
    title: str,
    count: int,
    poster_bytes_list: Sequence[bytes],
    subtitle: str = "",
    smart_key: str = "",
    variant: str = "poster",
    cover_style=None,
    level: str = "",
) -> bytes:
    """渲染单张封面 JPG：一级位置恒横版 1600×900，二级位置恒竖版 900×1350。"""
    lv = cover_level_for_key(smart_key, level)
    canonical_variant = cover_variant_for_key(smart_key, variant, level=lv)
    wide = canonical_variant == "wide"
    W, H = cover_size_for_key(smart_key, level=lv)
    theme = _pick_theme(title, smart_key=smart_key)
    accent, _top, _bottom, en_label, _motif = theme
    # 显示文字过生僻字兜底（主题匹配仍用原标题）：无字形字换「·」不豆腐
    title = sanitize_cover_text(title)
    subtitle = sanitize_cover_text(subtitle)
    parent, main = _split_title(title)
    if smart_key and parent:
        main = parent if main in ("10分殿堂",) else main

    # v8 自研叠影优先：素材只取作品海报，去重后按库名种子轮换主图
    imgs: List[Image.Image] = []
    raws: List[bytes] = []
    for raw in poster_bytes_list[:8]:
        try:
            im = Image.open(io.BytesIO(raw))
            im.load()
            if im.width < 120 or im.height < 160:
                continue
            imgs.append(im.convert("RGB"))
            raws.append(raw)
        except Exception:
            continue
    # 聚合根库样本池互相重叠才轮换主图去重；大类/地区/自定义用首选海报保质量
    _aggregate = smart_key.endswith("_root") or smart_key in ("subs_today", "subs_calendar")
    posters = _dedup_rotate(imgs, raws, seed=f"{smart_key}|{title}" if _aggregate else "")
    # 老板 2026-12-15 定：一级与二级默认统一月洞，设置里可分别切叠影；异常互为兜底
    style = cover_style_for_key(smart_key, cover_style, level=lv)
    engines = (_arch_bytes, _stack_bytes) if style == "arch" else (_stack_bytes, _arch_bytes)
    for engine in engines:
        try:
            return engine(W, H, wide, theme, title, smart_key, parent, main,
                          subtitle, count, posters)
        except Exception:
            continue
    imgs = posters[:2]

    base = _background(W, H, theme, imgs, seed=title or "vl")
    glyph = next((c for c in main if c.strip()), "")
    base = _ghost_glyph(base, glyph, accent, W, H, wide)
    draw = ImageDraw.Draw(base)

    pad = 64 if wide else 52
    max_w = W - pad * 2

    # 眉标：父类中文 + 英文小字，字母间距拉开
    eyebrow_cn = parent or ""
    f_eye = _load_font(21 if not wide else 20, weight=700)
    eye_y = int(H * (0.60 if not wide else 0.30))
    # 竖版标题区压在下半部，上半部留给巨字水印呼吸；宽版左中
    x = pad
    draw.rounded_rectangle((x, eye_y + 4, x + 34, eye_y + 9), radius=3, fill=(*accent, 255))
    eye_txt = "  ".join(list(eyebrow_cn)) if eyebrow_cn else en_label
    draw.text((x + 48, eye_y - 6), eye_txt, font=f_eye, fill=(*accent, 255))
    if eyebrow_cn:
        ew = draw.textlength(eye_txt, font=f_eye)
        f_en = _load_font(16, weight=600)
        draw.text((x + 48 + ew + 18, eye_y - 2), en_label, font=f_en, fill=(255, 255, 255, 110))

    # 特大标题
    sizes = [104, 92, 80, 68, 58, 50] if not wide else [96, 84, 72, 62, 54]
    f_title, lines, title_sz = _fit_title(draw, main, max_w, sizes)
    line_h = int(title_sz * 1.16)
    y = eye_y + 44
    for ln in lines:
        draw.text((x - 2, y + 5), ln, font=f_title, fill=(0, 0, 0, 150))
        draw.text((x - 2, y), ln, font=f_title, fill=(250, 251, 253, 255))
        y += line_h

    # 副标（有才显示，克制一行）
    sub = (subtitle or "").strip()
    if sub and sub not in ("自动整理 · 媒体库映射", "订阅中心自动整理"):
        f_sub = _load_font(23, weight=500)
        sub_lines = _wrap(draw, sub, f_sub, max_w, max_lines=1)
        y += 14
        draw.text((x, y), sub_lines[0], font=f_sub, fill=(226, 232, 240, 205))
        y += 38

    # 部数胶囊 + 品牌行（底部锚定，整套对齐）
    f_pill = _load_font(22, weight=700)
    pill_txt = f"{count} 部"
    pw = int(draw.textlength(pill_txt, font=f_pill)) + 44
    py = H - (118 if not wide else 104)
    pill = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pill)
    pd.rounded_rectangle((pad, py, pad + pw, py + 46), radius=23,
                         fill=(255, 255, 255, 22), outline=(*accent, 200), width=2)
    pd.ellipse((pad + 16, py + 17, pad + 28, py + 29), fill=(*accent, 255))
    pd.text((pad + 38, py + 8), pill_txt, font=f_pill, fill=(248, 250, 252, 255))
    base = Image.alpha_composite(base, pill)
    draw = ImageDraw.Draw(base)

    f_foot = _load_font(15, weight=600)
    foot = "V I R T U A L   L I B R A R Y"
    draw.text((pad, H - 52), foot, font=f_foot, fill=(255, 255, 255, 96))
    # 右下角小方块点缀（品牌记号）
    draw.rounded_rectangle((W - pad - 14, H - 54, W - pad, H - 40), radius=4, fill=(*accent, 220))

    buf = io.BytesIO()
    base.convert("RGB").save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue()


def get_or_render_collection_cover(
    session,
    title: str,
    count: int,
    sample_works: Sequence[Work],
    subtitle: str = "",
    smart_key: str = "",
    variant: str = "poster",
    level: str = "",
) -> Tuple[bytes, str]:
    """读取磁盘缓存或实时生成并落盘封面，返回 (bytes, image/jpeg)。

    level 为当前位置层级：升主 primary 与合集内 secondary 签名/缓存文件独立。
    """
    settings = load_cover_style_settings(session)
    lv = cover_level_for_key(smart_key, level)
    variant = cover_variant_for_key(smart_key, variant, level=lv)
    wids = [w.work_id.hex[:8] for w in sample_works[:8]]
    sig = cover_signature(title, count, wids, smart_key=smart_key, variant=variant, level=lv)
    cov_dir = config.POSTER_DIR / "covers"
    cov_dir.mkdir(parents=True, exist_ok=True)
    fp = cov_dir / f"{variant}_{sig}.jpg"
    if fp.is_file() and fp.stat().st_size > 1000:
        return fp.read_bytes(), "image/jpeg"
    # 同封面 singleflight：并发只渲染一次，其余等锁后命中磁盘缓存
    with path_lock(fp):
        if fp.is_file() and fp.stat().st_size > 1000:
            return fp.read_bytes(), "image/jpeg"
        return _render_collection_cover_locked(
            session, title, count, sample_works, subtitle, smart_key, variant, settings, fp, lv)


def _render_collection_cover_locked(session, title, count, sample_works, subtitle,
                                    smart_key, variant, settings, fp, level=""):

    # 素材池：优先本地已缓存的作品海报（零网络），不足 3 张才实时补图
    posters: List[bytes] = []
    seen_wid = set()
    pool = []
    for w in sample_works[:8]:
        if w.work_id in seen_wid:
            continue
        seen_wid.add(w.work_id)
        pool.append(w)
    deferred = []
    for w in pool:
        local = None
        for stem in (str(w.work_id), w.work_id.hex):
            fp_local = config.POSTER_DIR / f"{stem}_primary.jpg"
            if fp_local.is_file() and fp_local.stat().st_size > 0:
                local = fp_local.read_bytes()
                break
        if local:
            posters.append(local)
        else:
            deferred.append(w)
    if len(posters) < 3:
        for w in deferred:
            res = get_or_fetch_poster(session, w, img_type="Primary")
            if res and res[0]:
                posters.append(res[0])
            if len(posters) >= 6:
                break

    data = render_collection_cover_bytes(
        title=title, count=count, poster_bytes_list=posters,
        subtitle=subtitle, smart_key=smart_key, variant=variant, cover_style=settings,
        level=level,
    )
    try:
        atomic_write_bytes(fp, data)
    except OSError:
        pass  # 封面缓存落盘失败仍直接返图
    return data, "image/jpeg"
