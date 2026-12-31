use std::fmt;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

/// 三空间强类型枚举（红线 1：编译期硬隔离，永不恢复 `full`/`normal`）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SpaceScope {
    Regular,
    Midnight,
    Av,
}

impl SpaceScope {
    pub const ALL: [SpaceScope; 3] = [SpaceScope::Regular, SpaceScope::Midnight, SpaceScope::Av];

    /// 数据库与配置侧规范键名。
    pub fn as_str(self) -> &'static str {
        match self {
            SpaceScope::Regular => "regular",
            SpaceScope::Midnight => "midnight",
            SpaceScope::Av => "av",
        }
    }

    /// 虚拟 Emby 入口固定 URL 前缀（红线 1）。
    pub fn emby_prefix(self) -> &'static str {
        match self {
            SpaceScope::Regular => "/regular",
            SpaceScope::Midnight => "/midnight",
            SpaceScope::Av => "/AV",
        }
    }

    /// 对应旧 Web API `adult_mode` 参数值（C1 / v3.5.80）。
    pub fn adult_mode(self) -> &'static str {
        match self {
            SpaceScope::Regular => "exclude",
            SpaceScope::Midnight => "only",
            SpaceScope::Av => "av",
        }
    }

    /// 离线海报磁盘物理隔离目录（红线 1 & C17）。
    pub fn poster_dir(self, root: &Path) -> PathBuf {
        root.join(self.as_str())
    }

    /// AV 域永久禁外泄到 TMDB / Trakt / MoviePilot（红线 1 & C2）。
    pub fn allows_external_media_cloud(self) -> bool {
        !matches!(self, SpaceScope::Av)
    }

    /// 按 C29 铁律为作品图片 URL 强制拼接空间前缀，AV 绝不下发无前缀 `/emby/Items/...`。
    pub fn image_url(self, item_id: &str, image_type: &str, query: Option<&str>) -> String {
        let base = format!("{}/emby/Items/{}/Images/{}", self.emby_prefix(), item_id, image_type);
        match query {
            Some(q) if !q.is_empty() => format!("{base}?{q}"),
            _ => base,
        }
    }

    /// 解析 Web 端 `adult_mode` / 空间参数；`all` / `normal` / `full` / 未知一律 fail-closed 回 `Regular`（v3.5.80）。
    pub fn from_web_mode_fail_closed(raw: Option<&str>) -> Self {
        match raw.unwrap_or("").trim().to_ascii_lowercase().as_str() {
            "only" | "midnight" => SpaceScope::Midnight,
            "av" => SpaceScope::Av,
            _ => SpaceScope::Regular,
        }
    }
}

impl fmt::Display for SpaceScope {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PrefixMatch {
    /// 命中已删除的 `/full` 或 `/全库`（v3.5.80），一律返回 404。
    DeprecatedFull,
    /// 命中三空间前缀，返回规范空间与剥离前缀后的剩余路径。
    Matched { space: SpaceScope, stripped_path: String },
    /// 未命中任何空间前缀。
    None,
}

/// 剥离 `/regular`、`/midnight`、`/AV` 或 `/emby/{regular,midnight,AV}` 前缀。
pub fn strip_space_prefix(path: &str) -> PrefixMatch {
    // 1. v3.5.80：/full 与 /全库（无论大小写或是否带 /emby）一律 404
    let lower = path.to_ascii_lowercase();
    for bad in ["/emby/full", "/emby/全库", "/full", "/全库"] {
        if lower == bad || lower.starts_with(&format!("{bad}/")) {
            return PrefixMatch::DeprecatedFull;
        }
    }

    // 2. 三空间标准前缀（兼容大小写 /av 与 /AV）
    let candidates = [
        ("/emby/regular", SpaceScope::Regular, "/emby"),
        ("/emby/midnight", SpaceScope::Midnight, "/emby"),
        ("/emby/av", SpaceScope::Av, "/emby"),
        ("/regular", SpaceScope::Regular, ""),
        ("/midnight", SpaceScope::Midnight, ""),
        ("/av", SpaceScope::Av, ""),
    ];
    for (pref, space, keep) in candidates {
        if lower == pref {
            return PrefixMatch::Matched {
                space,
                stripped_path: if keep.is_empty() { "/".into() } else { format!("{keep}/") },
            };
        }
        if lower.starts_with(&format!("{pref}/")) {
            let tail = &path[pref.len()..];
            return PrefixMatch::Matched {
                space,
                stripped_path: format!("{keep}{tail}"),
            };
        }
    }
    PrefixMatch::None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deprecated_full_always_rejected() {
        assert_eq!(strip_space_prefix("/full"), PrefixMatch::DeprecatedFull);
        assert_eq!(strip_space_prefix("/full/emby/Items"), PrefixMatch::DeprecatedFull);
        assert_eq!(strip_space_prefix("/emby/FULL/Items"), PrefixMatch::DeprecatedFull);
        assert_eq!(strip_space_prefix("/全库/Items"), PrefixMatch::DeprecatedFull);
    }

    #[test]
    fn matches_three_spaces_and_preserves_tail() {
        assert_eq!(
            strip_space_prefix("/regular/emby/Items"),
            PrefixMatch::Matched {
                space: SpaceScope::Regular,
                stripped_path: "/emby/Items".into()
            }
        );
        assert_eq!(
            strip_space_prefix("/AV/Items/123/Images/Primary"),
            PrefixMatch::Matched {
                space: SpaceScope::Av,
                stripped_path: "/Items/123/Images/Primary".into()
            }
        );
        assert_eq!(
            strip_space_prefix("/emby/midnight/System/Info"),
            PrefixMatch::Matched {
                space: SpaceScope::Midnight,
                stripped_path: "/emby/System/Info".into()
            }
        );
    }

    #[test]
    fn web_mode_fail_closed_to_regular() {
        assert_eq!(SpaceScope::from_web_mode_fail_closed(Some("all")), SpaceScope::Regular);
        assert_eq!(SpaceScope::from_web_mode_fail_closed(Some("normal")), SpaceScope::Regular);
        assert_eq!(SpaceScope::from_web_mode_fail_closed(Some("full")), SpaceScope::Regular);
        assert_eq!(SpaceScope::from_web_mode_fail_closed(Some("only")), SpaceScope::Midnight);
        assert_eq!(SpaceScope::from_web_mode_fail_closed(Some("av")), SpaceScope::Av);
    }

    #[test]
    fn image_url_always_has_space_prefix() {
        assert_eq!(
            SpaceScope::Av.image_url("abc", "Primary", Some("maxWidth=400")),
            "/AV/emby/Items/abc/Images/Primary?maxWidth=400"
        );
        assert!(!SpaceScope::Av.allows_external_media_cloud());
        assert!(SpaceScope::Regular.allows_external_media_cloud());
    }
}
