use std::sync::LazyLock;

use regex::Regex;

static FC2_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)\bFC2[-_\s]*(?:PPV[-_\s]*)?(\d{5,8})\b").expect("fc2 regex"));
static STD_CODE_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)\b([A-Z]{2,6})[-_]?(\d{3,5})\b").expect("code regex"));

/// 规范番号提取（C12/C13 基础原语：精确归并，绝不模糊拼片名）。
pub fn extract_canonical_av_code(input: &str) -> Option<String> {
    if let Some(c) = FC2_RE.captures(input) {
        return Some(format!("FC2-PPV-{}", &c[1]));
    }
    if let Some(c) = STD_CODE_RE.captures(input) {
        let prefix = c[1].to_ascii_uppercase();
        if matches!(prefix.as_str(), "HD" | "FHD" | "UHD" | "MP" | "HEVC" | "AVC" | "WEB") {
            return None;
        }
        return Some(format!("{prefix}-{}", &c[2]));
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_standard_and_fc2_codes() {
        assert_eq!(extract_canonical_av_code("[中字] SSIS-402 标题"), Some("SSIS-402".into()));
        assert_eq!(extract_canonical_av_code("fc2_ppv_1234567"), Some("FC2-PPV-1234567".into()));
        assert_eq!(extract_canonical_av_code("无番号自拍 FHD-1080"), None);
    }
}
