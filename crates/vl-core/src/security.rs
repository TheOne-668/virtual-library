use std::net::IpAddr;
use std::sync::LazyLock;

use http::HeaderMap;
use ipnet::IpNet;
use regex::Regex;
use subtle::ConstantTimeEq;
use url::Url;

static SECRET_QS_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(token|api_key|apikey|password|passwd|sign|access_token)=([^& \t]+)")
        .expect("valid secret regex")
});

static EMBY_TOKEN_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?i)Token\s*=\s*"?([^",\s]+)"?"#).expect("valid emby auth regex")
});

/// 常量时间字节比较（防时序攻击）。
pub fn constant_time_eq(a: &str, b: &str) -> bool {
    if a.is_empty() || b.is_empty() || a.len() != b.len() {
        return false;
    }
    a.as_bytes().ct_eq(b.as_bytes()).into()
}

/// 脱敏日志中的敏感查询参数（`token=`、`api_key=` 等）。
pub fn redact_query_secrets(input: &str) -> String {
    SECRET_QS_RE.replace_all(input, "$1=***").into_owned()
}

/// 判断客户端 IP 是否位于可信内网网段（局域网 / Tailscale / 本机回环）。
pub fn is_trusted_ip(ip: IpAddr, cidrs: &[IpNet]) -> bool {
    let canonical = match ip {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map(IpAddr::V4).unwrap_or(IpAddr::V6(v6)),
        v4 => v4,
    };
    cidrs.iter().any(|net| net.contains(&canonical))
}

pub fn parse_trusted_nets(raw: &[String]) -> Vec<IpNet> {
    raw.iter().filter_map(|s| s.parse::<IpNet>().ok()).collect()
}

/// 从 Header 或 Query 提取 Emby Token（兼容 Vidora / Infuse / 标准 Emby 客户端）。
pub fn extract_emby_token(headers: &HeaderMap, query: Option<&str>) -> Option<String> {
    for h in ["x-emby-token", "x-mediabrowser-token"] {
        if let Some(val) = headers.get(h).and_then(|v| v.to_str().ok()) {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                return Some(trimmed.to_string());
            }
        }
    }
    for h in ["x-emby-authorization", "authorization"] {
        if let Some(val) = headers.get(h).and_then(|v| v.to_str().ok()) {
            if let Some(caps) = EMBY_TOKEN_RE.captures(val) {
                if let Some(m) = caps.get(1) {
                    let t = m.as_str().trim();
                    if !t.is_empty() {
                        return Some(t.to_string());
                    }
                }
            }
            if let Some(bearer) = val.strip_prefix("Bearer ").or_else(|| val.strip_prefix("bearer ")) {
                let t = bearer.trim();
                if !t.is_empty() {
                    return Some(t.to_string());
                }
            }
        }
    }
    if let Some(qs) = query {
        for pair in qs.split('&') {
            if let Some((k, v)) = pair.split_once('=') {
                if matches!(k.to_ascii_lowercase().as_str(), "api_key" | "x-emby-token" | "token") {
                    let v = v.trim();
                    if !v.is_empty() {
                        return Some(v.to_string());
                    }
                }
            }
        }
    }
    None
}

/// 校验上游流媒体/代理地址：拒绝非 http(s)、内嵌账密、云元数据、链路本地（SSRF 防护）。
pub fn validate_upstream_url(raw: &str) -> Result<Url, String> {
    let parsed = Url::parse(raw.trim()).map_err(|e| format!("非法 URL: {e}"))?;
    if !matches!(parsed.scheme(), "http" | "https") {
        return Err("仅允许 http/https 协议".into());
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err("禁止 URL 内嵌账号密码".into());
    }
    let host = parsed.host_str().ok_or_else(|| "缺少主机名".to_string())?;
    let host_l = host.to_ascii_lowercase();
    if host_l == "metadata.google.internal" || host_l == "169.254.169.254" {
        return Err("禁止访问云元数据地址".into());
    }
    if let Ok(ip) = host.parse::<IpAddr>() {
        match ip {
            IpAddr::V4(v4) if v4.is_link_local() => {
                return Err("禁止访问 IPv4 链路本地地址".into());
            }
            IpAddr::V6(v6) if (v6.segments()[0] & 0xffc0) == 0xfe80 => {
                return Err("禁止访问 IPv6 链路本地地址".into());
            }
            _ => {}
        }
    }
    Ok(parsed)
}

/// 标准 RFC 1321 MD5 十六进制摘要（仅用于与 Python 缓存文件名 `person_{md5}.jpg` / `ext_{md5}.jpg` 对齐，绝不用于密码学安全）。
pub fn md5_hex(data: &[u8]) -> String {
    const S: [u32; 64] = [
        7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
        5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20,
        4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
        6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21,
    ];
    const K: [u32; 64] = [
        0xd76aa478, 0xe8c7b756, 0x242070db, 0xc1bdceee, 0xf57c0faf, 0x4787c62a, 0xa8304613, 0xfd469501,
        0x698098d8, 0x8b44f7af, 0xffff5bb1, 0x895cd7be, 0x6b901122, 0xfd987193, 0xa679438e, 0x49b40821,
        0xf61e2562, 0xc040b340, 0x265e5a51, 0xe9b6c7aa, 0xd62f105d, 0x02441453, 0xd8a1e681, 0xe7d3fbc8,
        0x21e1cde6, 0xc33707d6, 0xf4d50d87, 0x455a14ed, 0xa9e3e905, 0xfcefa3f8, 0x676f02d9, 0x8d2a4c8a,
        0xfffa3942, 0x8771f681, 0x6d9d6122, 0xfde5380c, 0xa4beea44, 0x4bdecfa9, 0xf6bb4b60, 0xbebfbc70,
        0x289b7ec6, 0xeaa127fa, 0xd4ef3085, 0x04881d05, 0xd9d4d039, 0xe6db99e5, 0x1fa27cf8, 0xc4ac5665,
        0xf4292244, 0x432aff97, 0xab9423a7, 0xfc93a039, 0x655b59c3, 0x8f0ccc92, 0xffeff47d, 0x85845dd1,
        0x6fa87e4f, 0xfe2ce6e0, 0xa3014314, 0x4e0811a1, 0xf7537e82, 0xbd3af235, 0x2ad7d2bb, 0xeb86d391,
    ];

    let mut a0: u32 = 0x67452301;
    let mut b0: u32 = 0xefcdab89;
    let mut c0: u32 = 0x98badcfe;
    let mut d0: u32 = 0x10325476;

    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut msg = data.to_vec();
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_le_bytes());

    for chunk in msg.chunks_exact(64) {
        let mut m = [0u32; 16];
        for i in 0..16 {
            m[i] = u32::from_le_bytes([
                chunk[i * 4],
                chunk[i * 4 + 1],
                chunk[i * 4 + 2],
                chunk[i * 4 + 3],
            ]);
        }
        let (mut a, mut b, mut c, mut d) = (a0, b0, c0, d0);
        for i in 0..64 {
            let (f, g) = match i {
                0..=15 => ((b & c) | ((!b) & d), i),
                16..=31 => ((d & b) | ((!d) & c), (5 * i + 1) % 16),
                32..=47 => (b ^ c ^ d, (3 * i + 5) % 16),
                _ => (c ^ (b | (!d)), (7 * i) % 16),
            };
            let f = f.wrapping_add(a).wrapping_add(K[i]).wrapping_add(m[g]);
            a = d;
            d = c;
            c = b;
            b = b.wrapping_add(f.rotate_left(S[i]));
        }
        a0 = a0.wrapping_add(a);
        b0 = b0.wrapping_add(b);
        c0 = c0.wrapping_add(c);
        d0 = d0.wrapping_add(d);
    }

    let mut digest = [0u8; 16];
    digest[0..4].copy_from_slice(&a0.to_le_bytes());
    digest[4..8].copy_from_slice(&b0.to_le_bytes());
    digest[8..12].copy_from_slice(&c0.to_le_bytes());
    digest[12..16].copy_from_slice(&d0.to_le_bytes());
    let mut hex = String::with_capacity(32);
    for b in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut hex, "{b:02x}");
    }
    hex
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn md5_matches_rfc1321_vectors() {
        assert_eq!(md5_hex(b""), "d41d8cd98f00b204e9800998ecf8427e");
        assert_eq!(md5_hex(b"abc"), "900150983cd24fb0d6963f7d28e17f72");
        assert_eq!(md5_hex(b"message digest"), "f96b697d7cb7938d525a2f31aaf161d0");
    }

    #[test]
    fn redacts_tokens_in_logs() {
        assert_eq!(
            redact_query_secrets("/api/v1/emby-webhook?token=abc123XYZ&a=1"),
            "/api/v1/emby-webhook?token=***&a=1"
        );
        assert_eq!(
            redact_query_secrets("/Items?api_key=secretkey"),
            "/Items?api_key=***"
        );
    }

    #[test]
    fn blocks_ssrf_targets() {
        assert!(validate_upstream_url("http://169.254.169.254/latest/meta-data").is_err());
        assert!(validate_upstream_url("http://user:pass@192.168.31.107:8096").is_err());
        assert!(validate_upstream_url("file:///etc/passwd").is_err());
        assert!(validate_upstream_url("http://192.168.31.107:8096/emby/System/Info").is_ok());
    }

    #[test]
    fn extracts_emby_token_from_auth_header_and_query() {
        let mut h = HeaderMap::new();
        h.insert(
            "x-emby-authorization",
            r#"MediaBrowser Client="Vidora", Token="tok_abc""#.parse().unwrap(),
        );
        assert_eq!(extract_emby_token(&h, None).as_deref(), Some("tok_abc"));
        assert_eq!(
            extract_emby_token(&HeaderMap::new(), Some("api_key=k999")).as_deref(),
            Some("k999")
        );
    }
}
