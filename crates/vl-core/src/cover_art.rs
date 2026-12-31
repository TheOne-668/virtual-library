//! 原生 Rust 封面合图、AV 容器画幅无损适配（C26）与缩略图缩放引擎。
//!
//! 1:1 复刻 Python `cover_generator.py`（v8 叠影风 + v9 月洞风）：
//! - 一级媒体库 / 横版封面：1600×900（16:9）
//! - 二级子片单 / 竖版封面：900×1350（2:3）
//! - 月洞风 (`arch`)：左拱形月洞窗嵌主海报 + 主题色亮边 + 竖排粗体衬线标题 + 英文眉标 + 圆角部数胶囊 + `VIRTUAL LIBRARY`
//! - 叠影风 (`stack`)：深色主题渐变 + 右/下三张错落微旋海报叠放 + 粗体衬线大标题 + 英文眉标 + 部数胶囊
//! - AV 画幅适配：`avl169`（960×540）、`avl32`（900×600）、`avp23`（600×900），异形海报高斯模糊底 + 居中无损合成，一像素不截脸。

use std::collections::HashSet;
use std::io::Cursor;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use ab_glyph::{Font, FontArc, GlyphId, PxScale, ScaleFont};
use image::codecs::jpeg::JpegEncoder;
use image::imageops::{self, FilterType};
use image::{DynamicImage, GenericImageView, Rgba, RgbaImage};

use crate::security::md5_hex;

type Rgb = (u8, u8, u8);

#[derive(Clone, Copy)]
struct Theme {
    accent: Rgb,
    top: Rgb,
    bottom: Rgb,
    en: &'static str,
}

static SANS_FONT: OnceLock<Option<FontArc>> = OnceLock::new();
static SERIF_FONT: OnceLock<Option<FontArc>> = OnceLock::new();

const FALLBACK_THEMES: &[Theme] = &[
    Theme { accent: (96, 165, 250), top: (16, 36, 76), bottom: (6, 14, 34), en: "COLLECTION" },
    Theme { accent: (167, 139, 250), top: (40, 28, 80), bottom: (15, 11, 36), en: "COLLECTION" },
    Theme { accent: (52, 211, 153), top: (10, 48, 38), bottom: (4, 20, 16), en: "COLLECTION" },
    Theme { accent: (245, 196, 81), top: (60, 42, 10), bottom: (24, 16, 4), en: "COLLECTION" },
    Theme { accent: (244, 114, 182), top: (64, 18, 48), bottom: (26, 7, 20), en: "COLLECTION" },
];

fn lookup_theme_exact(key: &str) -> Option<Theme> {
    Some(match key {
        "电影" => Theme { accent: (232, 197, 109), top: (38, 34, 66), bottom: (10, 10, 22), en: "MOVIES" },
        "电视剧" => Theme { accent: (94, 234, 212), top: (8, 47, 58), bottom: (4, 18, 26), en: "TV SHOWS" },
        "动漫" => Theme { accent: (244, 164, 250), top: (52, 22, 78), bottom: (16, 8, 34), en: "ANIME" },
        "综艺" => Theme { accent: (251, 191, 36), top: (66, 38, 8), bottom: (26, 14, 4), en: "VARIETY SHOWS" },
        "纪录片" => Theme { accent: (163, 230, 184), top: (20, 48, 38), bottom: (7, 20, 16), en: "DOCUMENTARIES" },
        "演唱会" => Theme { accent: (251, 113, 182), top: (70, 16, 54), bottom: (28, 6, 24), en: "CONCERTS & LIVE" },
        "儿童片" => Theme { accent: (125, 211, 252), top: (14, 52, 86), bottom: (6, 22, 40), en: "KIDS & FAMILY" },
        "午夜剧场" | "情色" => Theme { accent: (244, 63, 94), top: (58, 10, 26), bottom: (20, 4, 12), en: "MIDNIGHT THEATRE" },
        "待观看" => Theme { accent: (103, 232, 249), top: (10, 50, 70), bottom: (4, 20, 30), en: "WATCHLIST" },
        "观看中" => Theme { accent: (74, 222, 128), top: (10, 52, 34), bottom: (4, 22, 14), en: "NOW WATCHING" },
        "今日更新" => Theme { accent: (96, 165, 250), top: (16, 40, 84), bottom: (6, 16, 38), en: "TODAY UPDATES" },
        "播出日历" => Theme { accent: (129, 140, 248), top: (30, 32, 84), bottom: (10, 12, 38), en: "AIRING CALENDAR" },
        "订阅中心" => Theme { accent: (56, 189, 248), top: (10, 44, 78), bottom: (4, 18, 36), en: "SUBSCRIPTIONS" },
        "我的收藏" | "影视收藏" => Theme { accent: (192, 132, 252), top: (46, 24, 84), bottom: (18, 10, 38), en: "MY FAVOURITES" },
        "人物收藏" => Theme { accent: (216, 180, 254), top: (52, 28, 88), bottom: (20, 12, 40), en: "PEOPLE" },
        "百看不厌" => Theme { accent: (245, 196, 81), top: (64, 44, 10), bottom: (26, 17, 4), en: "TIMELESS" },
        "观看历史" => Theme { accent: (148, 197, 255), top: (28, 38, 64), bottom: (10, 14, 28), en: "WATCH HISTORY" },
        "我的片单" | "自定义片单" => Theme { accent: (167, 139, 250), top: (40, 28, 80), bottom: (15, 11, 36), en: "MY COLLECTIONS" },
        "动画电影" => Theme { accent: (250, 204, 21), top: (58, 40, 10), bottom: (24, 16, 4), en: "ANIMATED FILMS" },
        "华语电影" => Theme { accent: (232, 197, 109), top: (52, 30, 30), bottom: (22, 11, 13), en: "CHINESE CINEMA" },
        "外语电影" => Theme { accent: (147, 197, 253), top: (22, 36, 72), bottom: (8, 14, 32), en: "WORLD CINEMA" },
        "国产剧" => Theme { accent: (94, 234, 212), top: (10, 52, 50), bottom: (4, 22, 22), en: "CHINESE SERIES" },
        "日韩剧" => Theme { accent: (249, 168, 212), top: (62, 24, 52), bottom: (26, 9, 22), en: "JP & KR SERIES" },
        "欧美剧" => Theme { accent: (147, 197, 253), top: (20, 38, 76), bottom: (8, 15, 34), en: "WESTERN SERIES" },
        "国漫" => Theme { accent: (244, 164, 250), top: (58, 24, 70), bottom: (24, 9, 30), en: "CHINESE ANIME" },
        "日漫" => Theme { accent: (165, 180, 252), top: (34, 30, 88), bottom: (13, 12, 40), en: "JAPANESE ANIME" },
        "追看" => Theme { accent: (45, 212, 191), top: (8, 44, 52), bottom: (4, 18, 24), en: "KEEP WATCHING" },
        "我的" => Theme { accent: (167, 139, 250), top: (40, 28, 80), bottom: (15, 11, 36), en: "MY LIBRARY" },
        "艺术情色" => Theme { accent: (251, 113, 133), top: (62, 14, 32), bottom: (24, 5, 14), en: "ART HOUSE" },
        "感官三级" | "经典三级" => Theme { accent: (244, 63, 94), top: (66, 12, 30), bottom: (26, 5, 13), en: "SENSUAL" },
        "情色高分" | "情色高分 100 部" => Theme { accent: (232, 121, 249), top: (56, 16, 66), bottom: (22, 7, 28), en: "TOP 100" },
        "评分中心" => Theme { accent: (129, 140, 248), top: (30, 32, 84), bottom: (10, 12, 38), en: "MY RATINGS" },
        "大陆风月合集" => Theme { accent: (248, 113, 113), top: (58, 18, 24), bottom: (24, 7, 10), en: "MAINLAND CLASSICS" },
        // AV 独立影院 6 大一级媒体库专属配色
        "日系 AV" => Theme { accent: (244, 114, 182), top: (66, 18, 48), bottom: (24, 7, 20), en: "JAPANESE AV" },
        "国产成人" => Theme { accent: (251, 113, 133), top: (64, 18, 30), bottom: (22, 6, 12), en: "CHINESE ADULT" },
        "主播直播" => Theme { accent: (232, 121, 249), top: (54, 18, 72), bottom: (20, 7, 30), en: "LIVE STREAMERS" },
        "欧美成人" => Theme { accent: (129, 140, 248), top: (26, 30, 76), bottom: (10, 12, 34), en: "WESTERN ADULT" },
        "里番动漫" => Theme { accent: (192, 132, 252), top: (48, 20, 78), bottom: (18, 8, 34), en: "HENTAI ANIME" },
        "特色专区" => Theme { accent: (251, 191, 36), top: (62, 36, 14), bottom: (24, 14, 6), en: "SPECIAL ZONE" },
        "剧集与综艺" | "电视剧与娱乐" => Theme { accent: (94, 234, 212), top: (8, 47, 58), bottom: (4, 18, 26), en: "TV & ENTERTAINMENT" },
        _ => return None,
    })
}

fn region_accent(name: &str) -> Option<Rgb> {
    Some(match name {
        "大陆" => (248, 113, 113),
        "港台" | "香港" => (251, 191, 36),
        "日本" => (249, 168, 212),
        "韩国" => (147, 197, 253),
        "东南亚" => (52, 211, 153),
        "欧美" => (125, 211, 252),
        "其他" => (203, 213, 225),
        _ => return None,
    })
}

fn split_title(title: &str) -> (&str, &str) {
    let t = title.trim();
    for sep in ['·', '・', '-'] {
        if let Some((a, b)) = t.split_once(sep) {
            let aa = a.trim();
            let bb = b.trim();
            if !aa.is_empty() && !bb.is_empty() {
                return (aa, bb);
            }
        }
    }
    ("", t)
}

fn pick_theme(title: &str, smart_key: &str) -> Theme {
    match smart_key {
        "ten" => return lookup_theme_exact("百看不厌").unwrap(),
        "person" => return lookup_theme_exact("人物收藏").unwrap(),
        "erotic" => return lookup_theme_exact("午夜剧场").unwrap(),
        "watchlist" => return lookup_theme_exact("待观看").unwrap(),
        _ => {}
    }
    let (parent, main) = split_title(title);
    for cand in [parent, main, title.trim()] {
        if !cand.is_empty() {
            if let Some(mut th) = lookup_theme_exact(cand) {
                if !parent.is_empty() {
                    if let Some(ra) = region_accent(main) {
                        th.accent = ra;
                    }
                }
                return th;
            }
        }
    }
    for key in [
        "午夜", "情色", "电影", "电视剧", "动漫", "综艺", "纪录片", "演唱会", "儿童片", "日系",
        "国产", "主播", "欧美", "里番", "精选",
    ] {
        if title.contains(key) {
            let mapped = match key {
                "午夜" => "午夜剧场",
                "日系" => "日系 AV",
                "国产" => "国产成人",
                "主播" => "主播直播",
                "欧美" => "欧美成人",
                "里番" => "里番动漫",
                "精选" => "我的片单",
                other => other,
            };
            if let Some(th) = lookup_theme_exact(mapped) {
                return th;
            }
        }
    }
    let h = usize::from_str_radix(&md5_hex(title.as_bytes())[..6], 16).unwrap_or(0);
    FALLBACK_THEMES[h % FALLBACK_THEMES.len()]
}

fn en_label_for(title: &str, smart_key: &str, theme: Theme) -> String {
    let (parent, main) = split_title(title);
    if smart_key.starts_with("mid_region_") {
        let reg = match main {
            "大陆" => "MAINLAND",
            "港台" => "HK & TW",
            "香港" => "HONG KONG",
            "台湾" => "TAIWAN",
            "日本" => "JAPAN",
            "韩国" => "KOREA",
            "东南亚" => "SOUTHEAST ASIA",
            "欧美" => "WEST",
            _ => "WORLD",
        };
        return format!("MIDNIGHT · {reg}");
    }
    if let Some(th) = lookup_theme_exact(title.trim()) {
        return th.en.to_string();
    }
    if let Some(th) = lookup_theme_exact(main) {
        return th.en.to_string();
    }
    if !parent.is_empty() {
        if let Some(th) = lookup_theme_exact(parent) {
            return th.en.to_string();
        }
    }
    theme.en.to_string()
}

fn clean_main_title(title: &str, count: Option<i64>) -> String {
    let (_, main) = split_title(title);
    let trimmed = if main.is_empty() { title.trim() } else { main };
    if let Some(c) = count {
        let suffix = format!("{c} 部");
        let suffix2 = format!("{c}部");
        for suf in [&suffix, &suffix2] {
            if let Some(stripped) = trimmed.strip_suffix(suf.as_str()) {
                let s = stripped.trim();
                if !s.is_empty() {
                    return s.to_string();
                }
            }
        }
    }
    trimmed.to_string()
}

fn load_font_file(candidates: &[PathBuf]) -> Option<FontArc> {
    for p in candidates {
        if let Ok(bytes) = std::fs::read(p) {
            if let Ok(font) = FontArc::try_from_vec(bytes) {
                return Some(font);
            }
        }
    }
    None
}

fn load_serif_font(extra_dirs: &[PathBuf]) -> Option<&'static FontArc> {
    SERIF_FONT
        .get_or_init(|| {
            let mut cands = Vec::new();
            for d in extra_dirs {
                cands.push(d.join("fonts").join("NotoSerifSC-Bold-subset.ttf"));
                cands.push(d.join("NotoSerifSC-Bold-subset.ttf"));
            }
            cands.push(PathBuf::from("/app/static/fonts/NotoSerifSC-Bold-subset.ttf"));
            cands.push(PathBuf::from("static/fonts/NotoSerifSC-Bold-subset.ttf"));
            load_font_file(&cands)
        })
        .as_ref()
}

fn load_sans_font(extra_dirs: &[PathBuf]) -> Option<&'static FontArc> {
    SANS_FONT
        .get_or_init(|| {
            let mut cands = Vec::new();
            for d in extra_dirs {
                cands.push(d.join("fonts").join("NotoSansSC.ttf"));
                cands.push(d.join("NotoSansSC.ttf"));
            }
            cands.push(PathBuf::from("/app/static/fonts/NotoSansSC.ttf"));
            cands.push(PathBuf::from("static/fonts/NotoSansSC.ttf"));
            cands.push(PathBuf::from("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"));
            cands.push(PathBuf::from("/System/Library/Fonts/PingFang.ttc"));
            load_font_file(&cands)
        })
        .as_ref()
}

/// 优先选用真粗体衬线子集；若标题包含子集外字，整题回退 `NotoSansSC` 并启用加粗描边。
fn pick_title_font<'a>(
    text: &str,
    extra_dirs: &[PathBuf],
) -> Option<(&'static FontArc, bool)> {
    if let Some(serif) = load_serif_font(extra_dirs) {
        let all_covered = text
            .chars()
            .filter(|c| !c.is_whitespace())
            .all(|c| serif.glyph_id(c) != GlyphId(0));
        if all_covered {
            return Some((serif, false)); // 原生粗体衬线，无需假粗
        }
    }
    load_sans_font(extra_dirs).map(|f| (f, true))
}

fn encode_jpeg(img: &RgbaImage, quality: u8) -> Option<Vec<u8>> {
    let rgb = DynamicImage::ImageRgba8(img.clone()).to_rgb8();
    let mut buf = Cursor::new(Vec::with_capacity(96 * 1024));
    let mut enc = JpegEncoder::new_with_quality(&mut buf, quality);
    enc.encode_image(&rgb).ok()?;
    Some(buf.into_inner())
}

fn lerp_rgb(a: Rgb, b: Rgb, t: f32) -> Rgb {
    let tt = t.clamp(0.0, 1.0);
    (
        (a.0 as f32 + (b.0 as f32 - a.0 as f32) * tt).round() as u8,
        (a.1 as f32 + (b.1 as f32 - a.1 as f32) * tt).round() as u8,
        (a.2 as f32 + (b.2 as f32 - a.2 as f32) * tt).round() as u8,
    )
}

fn cover_crop_resize(src: &DynamicImage, tw: u32, th: u32, bias_y: f32) -> RgbaImage {
    let (sw, sh) = src.dimensions();
    if sw == 0 || sh == 0 || tw == 0 || th == 0 {
        return RgbaImage::new(tw.max(1), th.max(1));
    }
    let src_ratio = sw as f32 / sh as f32;
    let dst_ratio = tw as f32 / th as f32;
    let cropped = if src_ratio > dst_ratio {
        let new_w = ((sh as f32 * dst_ratio).round() as u32).clamp(1, sw);
        let x = (sw - new_w) / 2;
        src.crop_imm(x, 0, new_w, sh)
    } else {
        let new_h = ((sw as f32 / dst_ratio).round() as u32).clamp(1, sh);
        let y = ((sh - new_h) as f32 * bias_y).round() as u32;
        src.crop_imm(0, y.min(sh - new_h), sw, new_h)
    };
    cropped.resize_exact(tw, th, FilterType::Triangle).to_rgba8()
}

fn fit_inside(src: &DynamicImage, max_w: u32, max_h: u32) -> RgbaImage {
    let (sw, sh) = src.dimensions();
    if sw == 0 || sh == 0 {
        return RgbaImage::new(max_w.max(1), max_h.max(1));
    }
    let scale = (max_w as f32 / sw as f32).min(max_h as f32 / sh as f32);
    let nw = ((sw as f32 * scale).round() as u32).clamp(1, max_w);
    let nh = ((sh as f32 * scale).round() as u32).clamp(1, max_h);
    src.resize_exact(nw, nh, FilterType::Triangle).to_rgba8()
}

#[inline]
fn blend_pixel(dst: &mut Rgba<u8>, src: Rgba<u8>, alpha_mul: f32) {
    let a = ((src[3] as f32 / 255.0) * alpha_mul).clamp(0.0, 1.0);
    if a <= 0.001 {
        return;
    }
    let inv = 1.0 - a;
    dst[0] = (src[0] as f32 * a + dst[0] as f32 * inv).round().clamp(0.0, 255.0) as u8;
    dst[1] = (src[1] as f32 * a + dst[1] as f32 * inv).round().clamp(0.0, 255.0) as u8;
    dst[2] = (src[2] as f32 * a + dst[2] as f32 * inv).round().clamp(0.0, 255.0) as u8;
    dst[3] = 255;
}

fn draw_rect_alpha(canvas: &mut RgbaImage, x0: i32, y0: i32, w: i32, h: i32, color: Rgba<u8>) {
    let (cw, ch) = (canvas.width() as i32, canvas.height() as i32);
    let sx = x0.max(0);
    let sy = y0.max(0);
    let ex = (x0 + w).min(cw);
    let ey = (y0 + h).min(ch);
    if sx >= ex || sy >= ey {
        return;
    }
    for y in sy..ey {
        for x in sx..ex {
            blend_pixel(canvas.get_pixel_mut(x as u32, y as u32), color, 1.0);
        }
    }
}

/// 抗锯齿实心圆。
fn draw_filled_circle(canvas: &mut RgbaImage, cx: f32, cy: f32, r: f32, color: Rgba<u8>) {
    let (cw, ch) = (canvas.width() as i32, canvas.height() as i32);
    let x0 = ((cx - r - 1.0).floor() as i32).max(0);
    let y0 = ((cy - r - 1.0).floor() as i32).max(0);
    let x1 = ((cx + r + 1.0).ceil() as i32).min(cw - 1);
    let y1 = ((cy + r + 1.0).ceil() as i32).min(ch - 1);
    for y in y0..=y1 {
        let dy = y as f32 + 0.5 - cy;
        for x in x0..=x1 {
            let dx = x as f32 + 0.5 - cx;
            let dist = (dx * dx + dy * dy).sqrt();
            let cov = (r + 0.5 - dist).clamp(0.0, 1.0);
            if cov > 0.005 {
                blend_pixel(canvas.get_pixel_mut(x as u32, y as u32), color, cov);
            }
        }
    }
}

/// 圆角矩形有向距离（内部为负，边界为 0，外部为正）。
#[inline]
fn rounded_rect_sdf(px: f32, py: f32, w: f32, h: f32, r: f32) -> f32 {
    let qx = (px - w * 0.5).abs() - (w * 0.5 - r);
    let qy = (py - h * 0.5).abs() - (h * 0.5 - r);
    let out_d = (qx.max(0.0).hypot(qy.max(0.0))).max(0.0);
    let in_d = qx.max(qy).min(0.0);
    out_d + in_d - r
}

/// 绘制半透明填充 + 描边圆角胶囊（如 `● 100 部`）。
fn draw_rounded_pill(
    canvas: &mut RgbaImage,
    x0: i32,
    y0: i32,
    w: i32,
    h: i32,
    radius: f32,
    fill: Rgba<u8>,
    stroke: Rgba<u8>,
    stroke_w: f32,
) {
    let (cw, ch) = (canvas.width() as i32, canvas.height() as i32);
    let wf = w as f32;
    let hf = h as f32;
    for py in -1..=(h + 1) {
        let cy = y0 + py;
        if cy < 0 || cy >= ch {
            continue;
        }
        for px in -1..=(w + 1) {
            let cx = x0 + px;
            if cx < 0 || cx >= cw {
                continue;
            }
            let d = rounded_rect_sdf(px as f32 + 0.5, py as f32 + 0.5, wf, hf, radius);
            if d < 0.75 {
                let inside_cov = (0.5 - d).clamp(0.0, 1.0);
                if d < -stroke_w + 0.5 {
                    let fill_cov = ((-d - stroke_w + 0.5).clamp(0.0, 1.0)).min(inside_cov);
                    blend_pixel(canvas.get_pixel_mut(cx as u32, cy as u32), fill, fill_cov);
                }
                let border_cov = inside_cov * (1.0 - (-d - stroke_w + 0.5).clamp(0.0, 1.0));
                if border_cov > 0.005 {
                    blend_pixel(canvas.get_pixel_mut(cx as u32, cy as u32), stroke, border_cov);
                }
            }
        }
    }
}

/// 月洞拱龛 SDF：上半圆拱顶（半径 w/2）+ 直身 + 底部圆角（r=28）。
#[inline]
fn arch_sdf(px: f32, py: f32, w: f32, h: f32) -> f32 {
    let r_top = w * 0.5;
    if py < r_top {
        (px - r_top).hypot(py - r_top) - r_top
    } else {
        // 下半部仅底部两角做 r=28 圆角，顶边接平直身
        let rb = 28.0f32.min(r_top);
        let qx = (px - w * 0.5).abs() - (w * 0.5 - rb);
        let by = py - (h - rb);
        if by > 0.0 {
            let out_d = qx.max(0.0).hypot(by);
            let in_d = qx.max(by).min(0.0);
            out_d + in_d - rb
        } else {
            (px - w * 0.5).abs() - w * 0.5
        }
    }
}

fn fill_theme_backdrop(
    w: u32,
    h: u32,
    theme: Theme,
    hero: Option<&DynamicImage>,
    glow_cx_ratio: f32,
    glow_cy_ratio: f32,
    glow_r_ratio: f32,
    glow_alpha: u8,
    tex_alpha: f32,
) -> RgbaImage {
    let mut canvas = RgbaImage::new(w, h);
    let hf = (h.saturating_sub(1)).max(1) as f32;
    for y in 0..h {
        let t = (y as f32 / hf).powf(1.12);
        let (r, g, b) = lerp_rgb(theme.top, theme.bottom, t);
        let p = Rgba([r, g, b, 255]);
        for x in 0..w {
            canvas.put_pixel(x, y, p);
        }
    }

    // 主海报极淡氛围底纹（降采样 1/6 快速高斯模糊后叠入，不抢文字）
    if let Some(im) = hero {
        let small = cover_crop_resize(im, (w / 6).max(32), (h / 6).max(32), 0.30);
        let blurred = imageops::blur(&small, 9.0);
        let full = imageops::resize(&blurred, w, h, FilterType::Triangle);
        for y in 0..h {
            for x in 0..w {
                let mut p = *full.get_pixel(x, y);
                // 压暗 0.55 对齐 Python ImageEnhance.Brightness(0.55)
                p[0] = (p[0] as f32 * 0.55) as u8;
                p[1] = (p[1] as f32 * 0.55) as u8;
                p[2] = (p[2] as f32 * 0.55) as u8;
                blend_pixel(canvas.get_pixel_mut(x, y), p, tex_alpha);
            }
        }
    }

    // 强调色柔光径向渐变（解析高斯衰减，比全图模糊快 20 倍且零 banding）
    let gcx = w as f32 * glow_cx_ratio;
    let gcy = h as f32 * glow_cy_ratio;
    let gr = w as f32 * glow_r_ratio;
    let max_a = glow_alpha as f32 / 255.0;
    let glow_col = Rgba([theme.accent.0, theme.accent.1, theme.accent.2, 255]);
    for y in 0..h {
        let dy = y as f32 - gcy;
        for x in 0..w {
            let dx = x as f32 - gcx;
            let nr = (dx * dx + dy * dy).sqrt() / gr;
            if nr < 1.35 {
                let a = max_a * (-nr * nr * 2.1).exp();
                if a > 0.002 {
                    blend_pixel(canvas.get_pixel_mut(x, y), glow_col, a);
                }
            }
        }
    }

    canvas
}

fn measure_text_width(font: &FontArc, scale_px: f32, text: &str, tracking: f32) -> f32 {
    let sf = font.as_scaled(PxScale::from(scale_px));
    let mut width = 0.0f32;
    let mut prev = None;
    let mut count = 0usize;
    for ch in text.chars() {
        let gid = sf.glyph_id(ch);
        if let Some(p) = prev {
            width += sf.kern(p, gid);
        }
        width += sf.h_advance(gid);
        prev = Some(gid);
        count += 1;
    }
    if count > 1 {
        width += tracking * (count - 1) as f32;
    }
    width
}

/// 绘制文字（支持原生粗体衬线 + 对变量字体 `NotoSansSC` 的多向加粗描边，彻底杜绝发虚发细）。
#[allow(clippy::too_many_arguments)]
fn draw_text_styled(
    canvas: &mut RgbaImage,
    font: &FontArc,
    scale_px: f32,
    start_x: f32,
    baseline_y: f32,
    color: Rgba<u8>,
    text: &str,
    tracking: f32,
    faux_bold: bool,
    shadow: Option<(f32, f32, Rgba<u8>)>,
) {
    let sf = font.as_scaled(PxScale::from(scale_px));
    let (cw, ch) = (canvas.width() as i32, canvas.height() as i32);

    // 针对可变细体 NotoSansSC 的自适应加粗偏移核（随字号等比扩展）
    let b = if faux_bold {
        (scale_px * 0.022).clamp(0.75, 2.6)
    } else {
        0.0
    };
    let bold_offsets: Vec<(f32, f32)> = if faux_bold {
        if scale_px >= 60.0 {
            vec![
                (-b, 0.0), (b, 0.0), (0.0, -b), (0.0, b),
                (-b * 0.7, -b * 0.7), (b * 0.7, -b * 0.7),
                (-b * 0.7, b * 0.7), (b * 0.7, b * 0.7),
                (0.0, 0.0),
            ]
        } else {
            vec![(-b, 0.0), (b, 0.0), (0.0, -b * 0.7), (0.0, b * 0.7), (0.0, 0.0)]
        }
    } else {
        vec![(0.0, 0.0)]
    };

    let render_pass = |canvas: &mut RgbaImage, ox: f32, oy: f32, col: Rgba<u8>| {
        let mut pen_x = start_x + ox;
        let mut prev = None;
        for ch_char in text.chars() {
            let gid = sf.glyph_id(ch_char);
            if let Some(p) = prev {
                pen_x += sf.kern(p, gid);
            }
            for &(bx, by) in &bold_offsets {
                let glyph = gid.with_scale_and_position(
                    PxScale::from(scale_px),
                    ab_glyph::point(pen_x + bx, baseline_y + oy + by),
                );
                if let Some(og) = font.outline_glyph(glyph) {
                    let bb = og.px_bounds();
                    og.draw(|gx, gy, cov| {
                        let px = bb.min.x as i32 + gx as i32;
                        let py = bb.min.y as i32 + gy as i32;
                        if px >= 0 && px < cw && py >= 0 && py < ch && cov > 0.01 {
                            blend_pixel(canvas.get_pixel_mut(px as u32, py as u32), col, cov);
                        }
                    });
                }
            }
            pen_x += sf.h_advance(gid) + tracking;
            prev = Some(gid);
        }
    };

    if let Some((sx, sy, scol)) = shadow {
        render_pass(canvas, sx, sy, scol);
    }
    render_pass(canvas, 0.0, 0.0, color);
}

/// 将标题拆成竖排单元：中文逐字成行；连续 2~3 位 ASCII 短词（如 `AV`/`BJ`/`VR`/`FC2`/`2D`/`3D`）合并同行居中更美观。
fn vertical_units(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let chars: Vec<char> = text.trim().chars().collect();
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        if c.is_whitespace() {
            i += 1;
            continue;
        }
        if c.is_ascii_alphanumeric() {
            let start = i;
            while i < chars.len() && chars[i].is_ascii_alphanumeric() && (i - start) < 3 {
                i += 1;
            }
            out.push(chars[start..i].iter().collect());
        } else {
            out.push(c.to_string());
            i += 1;
        }
    }
    if out.is_empty() {
        out.push("片".into());
        out.push("单".into());
    }
    out
}

fn wrap_lines(font: &FontArc, scale_px: f32, text: &str, max_w: f32, max_lines: usize) -> Vec<String> {
    let t = text.trim();
    if t.is_empty() {
        return vec!["媒体库".into()];
    }
    if measure_text_width(font, scale_px, t, 0.0) <= max_w {
        return vec![t.to_string()];
    }
    let mut lines: Vec<String> = Vec::new();
    let mut cur = String::new();
    for ch in t.chars() {
        let mut cand = cur.clone();
        cand.push(ch);
        if !cur.is_empty() && measure_text_width(font, scale_px, &cand, 0.0) > max_w {
            lines.push(cur);
            cur = ch.to_string();
            if lines.len() == max_lines {
                break;
            }
        } else {
            cur.push(ch);
        }
    }
    if !cur.is_empty() && lines.len() < max_lines {
        lines.push(cur);
    }
    if lines.len() == max_lines {
        let joined: String = lines.concat();
        if joined.chars().count() < t.chars().count() {
            if let Some(last) = lines.last_mut() {
                while !last.is_empty()
                    && measure_text_width(font, scale_px, &format!("{last}…"), 0.0) > max_w
                {
                    last.pop();
                }
                last.push('…');
            }
        }
    }
    lines
}

/// 贴一张微旋转的圆角海报（用于叠影风 `stack`）。
fn paste_rotated_rounded_card(
    canvas: &mut RgbaImage,
    src: &DynamicImage,
    cx: i32,
    cy: i32,
    pw: u32,
    ph: u32,
    angle_deg: f32,
    bright: f32,
) {
    let mut card = cover_crop_resize(src, pw, ph, 0.28);
    if bright < 0.99 {
        for p in card.pixels_mut() {
            p[0] = (p[0] as f32 * bright) as u8;
            p[1] = (p[1] as f32 * bright) as u8;
            p[2] = (p[2] as f32 * bright) as u8;
        }
    }
    let rad = angle_deg.to_radians();
    let cos_a = rad.cos();
    let sin_a = rad.sin();
    let hw = pw as f32 * 0.5;
    let hh = ph as f32 * 0.5;
    let bw = (pw as f32 * cos_a.abs() + ph as f32 * sin_a.abs()).ceil() as i32 + 44;
    let bh = (pw as f32 * sin_a.abs() + ph as f32 * cos_a.abs()).ceil() as i32 + 44;
    let (cw, ch) = (canvas.width() as i32, canvas.height() as i32);

    // 1. 柔和投影（向右下方偏移 +14, +22）
    let sh_cx = cx + 14;
    let sh_cy = cy + 22;
    for dy in (-bh / 2)..=(bh / 2) {
        let y = sh_cy + dy;
        if y < 0 || y >= ch {
            continue;
        }
        for dx in (-bw / 2)..=(bw / 2) {
            let x = sh_cx + dx;
            if x < 0 || x >= cw {
                continue;
            }
            let lx = dx as f32 * cos_a + dy as f32 * sin_a + hw;
            let ly = -dx as f32 * sin_a + dy as f32 * cos_a + hh;
            let d = rounded_rect_sdf(lx, ly, pw as f32, ph as f32, 20.0);
            if d < 22.0 {
                let a = if d <= 0.0 {
                    0.50
                } else {
                    0.50 * (1.0 - d / 22.0).powi(2)
                };
                blend_pixel(canvas.get_pixel_mut(x as u32, y as u32), Rgba([0, 0, 0, 255]), a);
            }
        }
    }

    // 2. 卡片本体 + 圆角抗锯齿 + 2px 细白描边
    for dy in (-bh / 2)..=(bh / 2) {
        let y = cy + dy;
        if y < 0 || y >= ch {
            continue;
        }
        for dx in (-bw / 2)..=(bw / 2) {
            let x = cx + dx;
            if x < 0 || x >= cw {
                continue;
            }
            let lx = dx as f32 * cos_a + dy as f32 * sin_a + hw;
            let ly = -dx as f32 * sin_a + dy as f32 * cos_a + hh;
            let d = rounded_rect_sdf(lx, ly, pw as f32, ph as f32, 18.0);
            if d < 0.75 {
                let cov = (0.5 - d).clamp(0.0, 1.0);
                let sx = (lx.floor() as i32).clamp(0, pw as i32 - 1) as u32;
                let sy = (ly.floor() as i32).clamp(0, ph as i32 - 1) as u32;
                let mut col = *card.get_pixel(sx, sy);
                if d > -2.0 {
                    // 细白外边框（与 Python outline=(255,255,255,90) 对齐）
                    blend_pixel(&mut col, Rgba([255, 255, 255, 90]), 1.0);
                }
                blend_pixel(canvas.get_pixel_mut(x as u32, y as u32), col, cov);
            }
        }
    }
}

/// 海报按字节哈希去重，并按库名种子轮换主图避免相邻库撞图。
fn dedup_rotate_posters(poster_blobs: &[Vec<u8>], seed: &str) -> Vec<DynamicImage> {
    let mut seen: HashSet<String> = HashSet::new();
    let mut imgs: Vec<DynamicImage> = Vec::new();
    for blob in poster_blobs {
        let h = md5_hex(blob);
        if !seen.insert(h) {
            continue;
        }
        if let Ok(im) = image::load_from_memory(blob) {
            imgs.push(im);
            if imgs.len() >= 8 {
                break;
            }
        }
    }
    if imgs.len() > 1 && !seed.is_empty() {
        let n = imgs.len();
        let start = usize::from_str_radix(&md5_hex(seed.as_bytes())[..8], 16).unwrap_or(0) % n;
        imgs.rotate_left(start);
    }
    imgs
}

/// v9 月洞风渲染（1:1 对齐 Python `cover_generator.py::_arch_bytes`）。
fn render_arch_cover(
    title: &str,
    smart_key: &str,
    subtitle: &str,
    count: Option<i64>,
    posters: &[DynamicImage],
    wide: bool,
    extra_font_dirs: &[PathBuf],
) -> Option<Vec<u8>> {
    let (w, h) = if wide { (1600u32, 900u32) } else { (900u32, 1350u32) };
    let theme = pick_theme(title, smart_key);
    let main = clean_main_title(title, count);
    let en_label = en_label_for(title, smart_key, theme);

    let mut canvas = fill_theme_backdrop(w, h, theme, posters.first(), 0.34, 0.40, 0.50, 44, 0.13);

    // 拱龛几何（完全对齐 Python 坐标）
    let (arch_w, arch_h, arch_x, arch_y, title_cx, title_top, title_max_h, title_max_sz): (
        u32, u32, i32, i32, f32, f32, f32, f32,
    ) = if wide {
        (500, 750, 190, 58, 802.0, 108.0, 600.0, 104.0)
    } else {
        (540, 1050, 62, 66, 742.0, 168.0, 760.0, 104.0)
    };

    // 1. 拱龛柔影（偏移 +16, +26，柔和扩散 28px）
    let awf = arch_w as f32;
    let ahf = arch_h as f32;
    let sh_x0 = arch_x + 16;
    let sh_y0 = arch_y + 26;
    for py in -30..=(arch_h as i32 + 30) {
        let cy = sh_y0 + py;
        if cy < 0 || cy >= h as i32 {
            continue;
        }
        for px in -30..=(arch_w as i32 + 30) {
            let cx = sh_x0 + px;
            if cx < 0 || cx >= w as i32 {
                continue;
            }
            let d = arch_sdf(px as f32 + 0.5, py as f32 + 0.5, awf, ahf);
            if d < 28.0 {
                let a = if d <= 0.0 {
                    0.56
                } else {
                    0.56 * (1.0 - d / 28.0).powi(2)
                };
                blend_pixel(canvas.get_pixel_mut(cx as u32, cy as u32), Rgba([0, 0, 0, 255]), a);
            }
        }
    }

    // 2. 拱龛内主海报（或无图时的渐变底 + 暗水印首字）+ 3px 主题色亮边
    let card_img: RgbaImage = if let Some(hero) = posters.first() {
        cover_crop_resize(hero, arch_w, arch_h, 0.24)
    } else {
        let (mr, mg, mb) = lerp_rgb(theme.top, theme.bottom, 0.5);
        let mut fallback = RgbaImage::from_pixel(arch_w, arch_h, Rgba([mr, mg, mb, 255]));
        if let Some((font, fb)) = pick_title_font(&main, extra_font_dirs) {
            if let Some(ch) = main.chars().find(|c| !c.is_whitespace()) {
                let s = ch.to_string();
                let sz = arch_w as f32 * 0.68;
                let gw = measure_text_width(font, sz, &s, 0.0);
                draw_text_styled(
                    &mut fallback,
                    font,
                    sz,
                    (arch_w as f32 - gw) * 0.5,
                    arch_h as f32 * 0.62,
                    Rgba([theme.accent.0, theme.accent.1, theme.accent.2, 46]),
                    &s,
                    0.0,
                    fb,
                    None,
                );
            }
        }
        fallback
    };

    let border_col = Rgba([theme.accent.0, theme.accent.1, theme.accent.2, 220]);
    for py in -4..=(arch_h as i32 + 4) {
        let cy = arch_y + py;
        if cy < 0 || cy >= h as i32 {
            continue;
        }
        for px in -4..=(arch_w as i32 + 4) {
            let cx = arch_x + px;
            if cx < 0 || cx >= w as i32 {
                continue;
            }
            let d = arch_sdf(px as f32 + 0.5, py as f32 + 0.5, awf, ahf);
            if d <= 3.5 {
                if d <= 0.5 {
                    let cov = (0.5 - d).clamp(0.0, 1.0);
                    let sx = px.clamp(0, arch_w as i32 - 1) as u32;
                    let sy = py.clamp(0, arch_h as i32 - 1) as u32;
                    let p = *card_img.get_pixel(sx, sy);
                    blend_pixel(canvas.get_pixel_mut(cx as u32, cy as u32), p, cov);
                }
                if d > -0.5 && d <= 3.5 {
                    let outer = (3.5 - d).clamp(0.0, 1.0);
                    let inner = (d + 0.5).clamp(0.0, 1.0);
                    blend_pixel(
                        canvas.get_pixel_mut(cx as u32, cy as u32),
                        border_col,
                        outer * inner,
                    );
                }
            }
        }
    }

    // 3. 竖排粗体衬线标题（字多自动缩字号）+ 下方主题色短线
    let units = vertical_units(&main);
    let mut size = title_max_sz;
    while size > 44.0 && (size * 1.22) * units.len() as f32 > title_max_h {
        size -= 8.0;
    }
    let line_h = size * 1.22;
    if let Some((font, faux_bold)) = pick_title_font(&main, extra_font_dirs) {
        let sf = font.as_scaled(PxScale::from(size));
        let ascent = sf.ascent();
        for (i, unit) in units.iter().enumerate() {
            let unit_sz = if unit.len() >= 2 && unit.is_ascii() {
                size * 0.78
            } else {
                size
            };
            let uw = measure_text_width(font, unit_sz, unit, 0.0);
            let y_top = title_top + i as f32 * line_h;
            draw_text_styled(
                &mut canvas,
                font,
                unit_sz,
                title_cx - uw * 0.5,
                y_top + ascent * 0.92,
                Rgba([255, 255, 255, 255]),
                unit,
                0.0,
                faux_bold,
                Some((3.0, 4.0, Rgba([0, 0, 0, 175]))),
            );
        }
    }
    let accent_line_y = (title_top + line_h * units.len() as f32 + 24.0) as i32;
    draw_rect_alpha(
        &mut canvas,
        title_cx as i32 - 24,
        accent_line_y,
        48,
        5,
        Rgba([theme.accent.0, theme.accent.1, theme.accent.2, 255]),
    );

    // 4. 右侧/底部信息块：强调短横线 + 宽字距英文标 + 圆角部数胶囊 + 可选副标 + VIRTUAL LIBRARY
    if let Some(sans) = load_sans_font(extra_font_dirs) {
        let pill_x = if wide { 968 } else { arch_x };
        let pill_y = if wide { 452 } else { h as i32 - 128 };
        let mut pill_w = 0i32;

        if let Some(c) = count.filter(|&v| v > 0) {
            let pill_txt = format!("{c} 部");
            let tw = measure_text_width(sans, 28.0, &pill_txt, 1.0);
            pill_w = (tw.ceil() as i32) + 64;
            draw_rounded_pill(
                &mut canvas,
                pill_x,
                pill_y,
                pill_w,
                52,
                26.0,
                Rgba([255, 255, 255, 28]),
                Rgba([theme.accent.0, theme.accent.1, theme.accent.2, 215]),
                2.0,
            );
            draw_filled_circle(
                &mut canvas,
                pill_x as f32 + 27.0,
                pill_y as f32 + 26.0,
                7.0,
                Rgba([theme.accent.0, theme.accent.1, theme.accent.2, 255]),
            );
            draw_text_styled(
                &mut canvas,
                sans,
                28.0,
                pill_x as f32 + 46.0,
                pill_y as f32 + 36.0,
                Rgba([248, 250, 252, 255]),
                &pill_txt,
                1.0,
                true,
                None,
            );
        }

        let en_sz = if wide { 30.0 } else { 26.0 };
        let en_w = measure_text_width(sans, en_sz, &en_label, 6.0);
        let en_x = if wide {
            968.0
        } else {
            ((pill_x + pill_w + 32) as f32).max(w as f32 - 72.0 - en_w)
        };
        let en_y = if wide { 398.0 } else { pill_y as f32 + 36.0 };
        if wide {
            draw_rect_alpha(
                &mut canvas,
                968,
                336,
                44,
                5,
                Rgba([theme.accent.0, theme.accent.1, theme.accent.2, 255]),
            );
        }
        draw_text_styled(
            &mut canvas,
            sans,
            en_sz,
            en_x,
            en_y,
            Rgba([235, 238, 245, 240]),
            &en_label,
            6.0,
            true,
            None,
        );

        let sub = subtitle.trim();
        let show_sub = wide
            && !sub.is_empty()
            && sub.chars().count() <= 24
            && !matches!(
                sub,
                "自动整理 · 媒体库映射"
                    | "智能媒体库"
                    | "AV 独立影院"
                    | "精选片单"
                    | "Virtual Library"
            );
        if show_sub {
            draw_text_styled(
                &mut canvas,
                sans,
                25.0,
                968.0,
                565.0,
                Rgba([210, 218, 230, 210]),
                sub,
                1.0,
                false,
                None,
            );
        }

        draw_text_styled(
            &mut canvas,
            sans,
            18.0,
            (w as i32 - 335) as f32,
            (h as i32 - 34) as f32,
            Rgba([255, 255, 255, 130]),
            "VIRTUAL LIBRARY",
            5.0,
            true,
            None,
        );
    }

    encode_jpeg(&canvas, 90)
}

/// v8 叠影风渲染（1:1 对齐 Python `cover_generator.py::_stack_bytes`）。
fn render_stack_cover(
    title: &str,
    smart_key: &str,
    subtitle: &str,
    count: Option<i64>,
    posters: &[DynamicImage],
    wide: bool,
    extra_font_dirs: &[PathBuf],
) -> Option<Vec<u8>> {
    let (w, h) = if wide { (1600u32, 900u32) } else { (900u32, 1350u32) };
    let theme = pick_theme(title, smart_key);
    let main = clean_main_title(title, count);
    let en_label = en_label_for(title, smart_key, theme);

    let mut canvas = fill_theme_backdrop(w, h, theme, posters.first(), 0.78, 0.42, 0.55, 48, 0.14);

    // 左侧暗角保证标题对比度
    let shade_lim = w as f32 * 0.62;
    for y in 0..h {
        for x in 0..((shade_lim as u32).min(w)) {
            let a = 0.48 * (1.0 - x as f32 / shade_lim).powf(1.4);
            if a > 0.004 {
                blend_pixel(canvas.get_pixel_mut(x, y), Rgba([3, 4, 9, 255]), a);
            }
        }
    }

    // 三张海报错落微旋叠放（自后向前）
    let n = posters.len().min(3);
    if n > 0 {
        let (cx, cy, front_h) = if wide {
            ((w as f32 * 0.655) as i32, (h / 2) as i32, (h as f32 * 0.80) as f32)
        } else {
            ((w as f32 * 0.52) as i32, (h as f32 * 0.66) as i32, (h as f32 * 0.52) as f32)
        };
        let all_slots: &[(i32, i32, f32, f32, f32)] = &[
            (196, 30, 0.84, 4.0, 0.62),
            (102, 14, 0.92, 2.0, 0.80),
            (0, 0, 1.00, -1.6, 1.00),
        ];
        let slots = &all_slots[3 - n..];
        for (idx, &(dx, dy, ratio, angle, bright)) in slots.iter().enumerate() {
            let p_idx = n - 1 - idx;
            let ph = (front_h * ratio).round() as u32;
            let pw = ((ph as f32 * 2.0 / 3.0).round() as u32).max(1);
            paste_rotated_rounded_card(
                &mut canvas,
                &posters[p_idx],
                cx + dx,
                cy + dy,
                pw,
                ph,
                angle,
                bright,
            );
        }
    }

    let pad = if wide { 104.0 } else { 72.0 };
    let max_w = if wide { w as f32 * 0.44 } else { w as f32 - 144.0 };
    let sizes: &[f32] = if wide {
        &[140.0, 122.0, 106.0, 92.0, 78.0, 66.0]
    } else {
        &[126.0, 110.0, 96.0, 82.0, 70.0]
    };

    if let Some((tfont, faux_bold)) = pick_title_font(&main, extra_font_dirs) {
        let mut chosen_sz = *sizes.last().unwrap_or(&68.0);
        let mut chosen_lines = wrap_lines(tfont, chosen_sz, &main, max_w, 2);
        for &sz in sizes {
            let ls = wrap_lines(tfont, sz, &main, max_w, 2);
            if ls.iter().all(|ln| !ln.contains('…') && measure_text_width(tfont, sz, ln, 0.0) <= max_w) {
                chosen_sz = sz;
                chosen_lines = ls;
                break;
            }
        }
        let line_h = chosen_sz * 1.18;
        let block_h = 30.0 + line_h * chosen_lines.len() as f32 + 58.0 + 66.0;
        let mut y = if wide {
            ((h as f32 - block_h) * 0.5).max(80.0)
        } else {
            92.0
        };

        draw_rect_alpha(
            &mut canvas,
            pad as i32,
            y as i32,
            44,
            5,
            Rgba([theme.accent.0, theme.accent.1, theme.accent.2, 255]),
        );
        y += 30.0;

        let sf = tfont.as_scaled(PxScale::from(chosen_sz));
        let ascent = sf.ascent();
        for ln in &chosen_lines {
            draw_text_styled(
                &mut canvas,
                tfont,
                chosen_sz,
                pad - 3.0,
                y + ascent * 0.92,
                Rgba([255, 255, 255, 255]),
                ln,
                0.0,
                faux_bold,
                Some((0.0, 5.0, Rgba([0, 0, 0, 175]))),
            );
            y += line_h;
        }
        y += 28.0;

        if let Some(sans) = load_sans_font(extra_font_dirs) {
            draw_text_styled(
                &mut canvas,
                sans,
                if wide { 30.0 } else { 28.0 },
                pad,
                y + 18.0,
                Rgba([235, 238, 245, 238]),
                &en_label,
                7.0,
                true,
                None,
            );
            y += 58.0;

            let sub = subtitle.trim();
            if !sub.is_empty()
                && sub.chars().count() <= 24
                && !matches!(
                    sub,
                    "自动整理 · 媒体库映射"
                        | "智能媒体库"
                        | "AV 独立影院"
                        | "精选片单"
                        | "Virtual Library"
                )
            {
                draw_text_styled(
                    &mut canvas,
                    sans,
                    25.0,
                    pad,
                    y + 12.0,
                    Rgba([210, 218, 230, 210]),
                    sub,
                    1.0,
                    false,
                    None,
                );
                y += 44.0;
            }

            if let Some(c) = count.filter(|&v| v > 0) {
                let pill_txt = format!("{c} 部");
                let tw = measure_text_width(sans, 28.0, &pill_txt, 1.0);
                let pw = (tw.ceil() as i32) + 64;
                let py = y as i32;
                draw_rounded_pill(
                    &mut canvas,
                    pad as i32,
                    py,
                    pw,
                    52,
                    26.0,
                    Rgba([255, 255, 255, 28]),
                    Rgba([theme.accent.0, theme.accent.1, theme.accent.2, 215]),
                    2.0,
                );
                draw_filled_circle(
                    &mut canvas,
                    pad + 27.0,
                    py as f32 + 26.0,
                    7.0,
                    Rgba([theme.accent.0, theme.accent.1, theme.accent.2, 255]),
                );
                draw_text_styled(
                    &mut canvas,
                    sans,
                    28.0,
                    pad + 46.0,
                    py as f32 + 36.0,
                    Rgba([248, 250, 252, 255]),
                    &pill_txt,
                    1.0,
                    true,
                    None,
                );
            }

            draw_text_styled(
                &mut canvas,
                sans,
                19.0,
                pad,
                (h as i32 - 40) as f32,
                Rgba([255, 255, 255, 130]),
                "VIRTUAL LIBRARY",
                5.0,
                true,
                None,
            );
        }
    }

    encode_jpeg(&canvas, 90)
}

/// 统一入口：根据 `style`（`"arch"` 月洞风 / `"stack"` 叠影风）与 `wide`（一级 1600×900 / 二级 900×1350）渲染封面 JPEG。
#[allow(clippy::too_many_arguments)]
pub fn render_collection_cover_styled(
    title: &str,
    smart_key: &str,
    subtitle: &str,
    count: Option<i64>,
    poster_blobs: &[Vec<u8>],
    wide: bool,
    style: &str,
    extra_font_dirs: &[PathBuf],
) -> Option<Vec<u8>> {
    let seed = if smart_key.is_empty() { title } else { smart_key };
    let posters = dedup_rotate_posters(poster_blobs, seed);
    if style.eq_ignore_ascii_case("stack") {
        render_stack_cover(title, smart_key, subtitle, count, &posters, wide, extra_font_dirs)
    } else {
        render_arch_cover(title, smart_key, subtitle, count, &posters, wide, extra_font_dirs)
    }
}

/// 兼容旧调用签名（默认月洞风）。
pub fn render_collection_cover(
    title: &str,
    subtitle: &str,
    count: Option<i64>,
    poster_blobs: &[Vec<u8>],
    wide: bool,
    extra_font_dirs: &[PathBuf],
) -> Option<Vec<u8>> {
    render_collection_cover_styled(
        title,
        "",
        subtitle,
        count,
        poster_blobs,
        wide,
        "arch",
        extra_font_dirs,
    )
}

/// C26 AV 容器画幅无损适配：
/// - `avl169` → 960×540
/// - `avl32`  → 900×600
/// - `avp23`  → 600×900
/// 比例接近（差值 ≤18%）温和铺满；异形图采用高斯模糊底 + 等比居中叠放，绝不截脸。
pub fn adapt_av_aspect(raw_bytes: &[u8], code: &str) -> Option<Vec<u8>> {
    let (tw, th) = match code {
        "avl169" => (960u32, 540u32),
        "avl32" => (900u32, 600u32),
        "avp23" => (600u32, 900u32),
        _ => return None,
    };
    let src = image::load_from_memory(raw_bytes).ok()?;
    let (sw, sh) = src.dimensions();
    if sw == 0 || sh == 0 {
        return None;
    }
    let src_ratio = sw as f32 / sh as f32;
    let dst_ratio = tw as f32 / th as f32;
    let rel_diff = ((src_ratio - dst_ratio) / dst_ratio).abs();

    let out = if rel_diff <= 0.18 {
        cover_crop_resize(&src, tw, th, 0.22)
    } else {
        let bg_small = cover_crop_resize(&src, (tw / 4).max(16), (th / 4).max(16), 0.22);
        let bg_blur = imageops::blur(&bg_small, 7.5);
        let mut canvas = imageops::resize(&bg_blur, tw, th, FilterType::Triangle);
        for p in canvas.pixels_mut() {
            blend_pixel(p, Rgba([6, 8, 14, 255]), 0.36);
        }
        let fg = fit_inside(&src, tw, th);
        let ox = ((tw - fg.width()) / 2) as i64;
        let oy = ((th - fg.height()) / 2) as i64;
        imageops::overlay(&mut canvas, &fg, ox, oy);
        canvas
    };
    encode_jpeg(&out, 88)
}

/// 按目标最大宽度等比缩放 JPEG 缩略图（若原图已足够小则返回 None 表示无需重编码）。
pub fn resize_thumb_jpeg(raw_bytes: &[u8], max_width: u32) -> Option<Vec<u8>> {
    if max_width < 64 || max_width > 2400 {
        return None;
    }
    let src = image::load_from_memory(raw_bytes).ok()?;
    let (sw, sh) = src.dimensions();
    if sw == 0 || sh == 0 || sw <= max_width {
        return None;
    }
    let nh = ((sh as f64 * max_width as f64 / sw as f64).round() as u32).max(1);
    let resized = src
        .resize_exact(max_width, nh, FilterType::Triangle)
        .to_rgba8();
    encode_jpeg(&resized, 86)
}

/// 原子写盘（若容器挂载只读则静默忽略，绝不影响图片返回）。
pub async fn try_atomic_write(path: &Path, bytes: &[u8]) {
    if let Some(parent) = path.parent() {
        if tokio::fs::create_dir_all(parent).await.is_err() {
            return;
        }
    }
    let tmp = path.with_extension(format!("tmp.{}", uuid::Uuid::new_v4().simple()));
    if tokio::fs::write(&tmp, bytes).await.is_ok() {
        if tokio::fs::rename(&tmp, path).await.is_err() {
            let _ = tokio::fs::remove_file(&tmp).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_jpeg(w: u32, h: u32, color: [u8; 4]) -> Vec<u8> {
        let mut img = RgbaImage::new(w, h);
        for p in img.pixels_mut() {
            *p = Rgba(color);
        }
        encode_jpeg(&img, 85).expect("sample jpeg")
    }

    #[test]
    fn renders_arch_and_stack_covers_in_exact_v9_dimensions() {
        let p1 = sample_jpeg(400, 600, [40, 120, 210, 255]);
        let p2 = sample_jpeg(400, 600, [200, 80, 120, 255]);
        let p3 = sample_jpeg(400, 600, [60, 170, 130, 255]);
        let blobs = vec![p1, p2, p3];

        let arch_w = render_collection_cover_styled("电影", "top_00", "", Some(1200), &blobs, true, "arch", &[])
            .expect("arch wide");
        assert_eq!(image::load_from_memory(&arch_w).unwrap().dimensions(), (1600, 900));

        let arch_p = render_collection_cover_styled("大陆精选", "col_1", "", Some(100), &blobs, false, "arch", &[])
            .expect("arch portrait");
        assert_eq!(image::load_from_memory(&arch_p).unwrap().dimensions(), (900, 1350));

        let stack_w = render_collection_cover_styled("日系 AV", "av_grp_00", "", Some(1092), &blobs, true, "stack", &[])
            .expect("stack wide");
        assert_eq!(image::load_from_memory(&stack_w).unwrap().dimensions(), (1600, 900));

        let stack_p = render_collection_cover_styled("午夜剧场", "cat_12", "", Some(1345), &blobs, false, "stack", &[])
            .expect("stack portrait");
        assert_eq!(image::load_from_memory(&stack_p).unwrap().dimensions(), (900, 1350));
    }

    #[test]
    fn adapts_av_vertical_poster_into_landscape_without_cropping() {
        let vert = sample_jpeg(400, 600, [180, 90, 140, 255]);
        let adapted = adapt_av_aspect(&vert, "avl169").expect("avl169");
        let im = image::load_from_memory(&adapted).expect("decode adapted");
        assert_eq!(im.dimensions(), (960, 540));

        let adapted32 = adapt_av_aspect(&vert, "avl32").expect("avl32");
        let im32 = image::load_from_memory(&adapted32).expect("decode adapted32");
        assert_eq!(im32.dimensions(), (900, 600));
    }
}
