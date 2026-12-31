use serde::{Deserialize, Serialize};
use vl_core::SpaceScope;

/// P1 正交观影状态（与 `is_favorite` 真收藏完全解耦，对齐 Vela v1.4 契约）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum WatchStatus {
    None,
    Want,
    Watching,
    Watched,
}

impl WatchStatus {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::None => "none",
            Self::Want => "want",
            Self::Watching => "watching",
            Self::Watched => "watched",
        }
    }

    pub fn parse_strict(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "none" | "" => Some(Self::None),
            "want" | "queued" => Some(Self::Want),
            "watching" => Some(Self::Watching),
            "watched" | "finished" => Some(Self::Watched),
            _ => None,
        }
    }
}

/// 30 秒起播阈值（1s = 10_000_000 ticks）。
pub const WATCHING_MIN_TICKS: i64 = 30 * 10_000_000;

/// 播放自动流转：`≥90%` 或片尾剩余 `≤180s`（且总时长 ≥10 分钟）判已看完。
pub fn is_progress_finished(pos_ticks: i64, runtime_ticks: i64) -> bool {
    if pos_ticks <= 0 || runtime_ticks <= 0 {
        return false;
    }
    let ratio = pos_ticks as f64 / runtime_ticks as f64;
    if ratio >= 0.90 {
        return true;
    }
    let ten_min = 600 * 10_000_000i64;
    let three_min = 180 * 10_000_000i64;
    runtime_ticks >= ten_min && (runtime_ticks - pos_ticks) <= three_min
}

/// 播放自动流转：满 `≥30s`（或 ≥2%）且未看完 → 观看中。
pub fn is_progress_watching(pos_ticks: i64, runtime_ticks: i64) -> bool {
    if pos_ticks <= 0 || is_progress_finished(pos_ticks, runtime_ticks) {
        return false;
    }
    if pos_ticks >= WATCHING_MIN_TICKS {
        return true;
    }
    runtime_ticks > 0 && (pos_ticks as f64 / runtime_ticks as f64) >= 0.02
}

/// 收藏分层口径（P1 解耦后：`is_favorite` 仅表示真收藏，不再由评分 `>=8` 隐式自动覆盖）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum FavoriteTier {
    Loved,
    Want,
    None,
}

pub fn favorite_tier(
    is_favorite: bool,
    _from_external_video_emby: bool,
    _space: SpaceScope,
    _personal_rating: Option<f64>,
) -> FavoriteTier {
    if is_favorite {
        FavoriteTier::Loved
    } else {
        FavoriteTier::None
    }
}

/// 个人评分金字塔标志（C8：1–10 整分制；P1 解耦后 8 分不再隐式覆盖收藏，9+ 仍入百看不厌）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct RatingFlags {
    pub auto_loved: bool,
    pub rewatch_pool: bool,
    pub hall_of_fame: bool,
}

pub fn rating_pyramid_flags(score: Option<f64>, manual_rewatch: bool) -> RatingFlags {
    let s = score.unwrap_or(0.0);
    RatingFlags {
        auto_loved: false,
        rewatch_pool: s >= 9.0 || manual_rewatch,
        hall_of_fame: (s - 10.0).abs() < f64::EPSILON || s >= 10.0,
    }
}

/// C29 铁律：统一按作品所属空间拼接图片 URL 前缀，禁止向 AV 下发无前缀路径。
pub fn work_image_url(space: SpaceScope, work_id: &str, image_type: &str, query: Option<&str>) -> String {
    space.image_url(work_id, image_type, query)
}

/// 定死横版 AV 分类（2026-12-31 老板定：不受全局 poster_layout_mode 与 category_overrides 影响，三端永远横版）。
pub const FORCE_LANDSCAPE_AV_CATEGORIES: &[&str] = &[
    "探花约拍",
    "探花素人",
    "国产传媒",
    "国产",
    "原生无码",
    "FC2",
    "欧美厂牌",
    "欧美素人",
    "欧美成人",
    "欧美",
    "韩国 BJ",
    "欧美主播",
];

/// 默认横版 AV 分类（含全部定死横版 + R18综艺 / 其他精选）。
pub const DEFAULT_LANDSCAPE_AV_CATEGORIES: &[&str] = &[
    "探花约拍",
    "探花素人",
    "国产传媒",
    "国产",
    "原生无码",
    "FC2",
    "欧美厂牌",
    "欧美素人",
    "欧美成人",
    "欧美",
    "韩国 BJ",
    "欧美主播",
    "R18综艺",
    "其他精选",
];

/// C26 AV 容器画幅解析（与前端 `utils/poster.ts` 及 Vela 伴侣接口唯一权威对齐）。
/// 返回 `(aspect_kind, aspect_ratio, tag_suffix)`：
/// - `("landscape", 1.7777778, "avl169")` / `("landscape", 1.5, "avl32")`
/// - `("portrait", 0.6666667, "avp23")`
pub fn resolve_av_container_aspect(
    poster_layout_mode: &str,
    landscape_ratio: &str,
    override_for_cat: Option<&str>,
    category: &str,
) -> (&'static str, f64, &'static str) {
    let cat = category.trim();
    let mode = poster_layout_mode.trim().to_ascii_lowercase();
    let is_32 = landscape_ratio.trim() == "3:2";

    let aspect = if !cat.is_empty() && FORCE_LANDSCAPE_AV_CATEGORIES.contains(&cat) {
        "landscape"
    } else if mode == "portrait" {
        "portrait"
    } else if mode == "landscape" {
        "landscape"
    } else if let Some(ov) = override_for_cat {
        match ov.trim().to_ascii_lowercase().as_str() {
            "landscape" => "landscape",
            "portrait" => "portrait",
            _ if !cat.is_empty() && DEFAULT_LANDSCAPE_AV_CATEGORIES.contains(&cat) => "landscape",
            _ => "portrait",
        }
    } else if !cat.is_empty() && DEFAULT_LANDSCAPE_AV_CATEGORIES.contains(&cat) {
        "landscape"
    } else {
        "portrait"
    };

    if aspect == "portrait" {
        ("portrait", 0.6666667, "avp23")
    } else if is_32 {
        ("landscape", 1.5, "avl32")
    } else {
        ("landscape", 1.7777778, "avl169")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn enforces_rating_pyramid_and_favorite_tiers() {
        // P1 解耦：评分 >= 8 不再隐式点亮收藏；is_favorite 独立决定真收藏
        assert_eq!(favorite_tier(true, true, SpaceScope::Regular, None), FavoriteTier::Loved);
        assert_eq!(favorite_tier(true, true, SpaceScope::Av, None), FavoriteTier::Loved);
        assert_eq!(favorite_tier(false, true, SpaceScope::Regular, Some(9.0)), FavoriteTier::None);
        let r9 = rating_pyramid_flags(Some(9.0), false);
        assert!(!r9.auto_loved && r9.rewatch_pool && !r9.hall_of_fame);
        let r10 = rating_pyramid_flags(Some(10.0), false);
        assert!(r10.hall_of_fame);
    }

    #[test]
    fn watch_status_transitions_follow_vela_v14() {
        assert_eq!(WatchStatus::parse_strict("want"), Some(WatchStatus::Want));
        assert_eq!(WatchStatus::parse_strict("watching"), Some(WatchStatus::Watching));
        assert_eq!(WatchStatus::parse_strict("watched"), Some(WatchStatus::Watched));
        assert_eq!(WatchStatus::parse_strict("none"), Some(WatchStatus::None));
        assert_eq!(WatchStatus::parse_strict("bogus"), None);

        let rt = 7200 * 10_000_000i64; // 2h
        assert!(!is_progress_watching(10 * 10_000_000, rt)); // 10s < 30s
        assert!(is_progress_watching(35 * 10_000_000, rt)); // 35s >= 30s
        assert!(is_progress_finished(6500 * 10_000_000, rt)); // >90%
        assert!(is_progress_finished(7050 * 10_000_000, rt)); // remaining 150s <= 180s
    }

    #[test]
    fn locked_landscape_av_categories_cannot_be_overridden() {
        for cat in ["探花约拍", "国产传媒", "原生无码", "FC2", "欧美厂牌", "欧美素人", "欧美成人", "韩国 BJ", "欧美主播"] {
            let (a, ratio, suf) = resolve_av_container_aspect("portrait", "16:9", Some("portrait"), cat);
            assert_eq!(a, "landscape", "category {cat} must stay locked landscape");
            assert!((ratio - 1.7777778).abs() < 1e-5);
            assert_eq!(suf, "avl169");
        }
        // 非锁死分类仍遵守默认与覆盖
        assert_eq!(resolve_av_container_aspect("smart", "16:9", None, "日本有码").0, "portrait");
        assert_eq!(resolve_av_container_aspect("smart", "16:9", None, "私拍自拍").0, "portrait");
        assert_eq!(resolve_av_container_aspect("smart", "16:9", Some("portrait"), "R18综艺").0, "portrait");
    }
}
