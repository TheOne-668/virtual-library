use std::collections::HashMap;
use std::net::{IpAddr, SocketAddr};
use std::path::{Component, Path, PathBuf};
use std::sync::{LazyLock, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

use axum::extract::ConnectInfo;
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::{json, Value};
use sqlx::{PgPool, Postgres, QueryBuilder};
use uuid::Uuid;
use vl_core::security::{constant_time_eq, extract_emby_token, is_trusted_ip, parse_trusted_nets};
use vl_core::{AppConfig, SpaceScope, VlError, VlResult};
use vl_db::models::AuthUser;
use vl_db::repo::auth::resolve_token;

pub const SESSION_COOKIE: &str = "vl_session";
pub const SESSION_DAYS: i64 = 90;
pub const ADMIN_USERNAME_DEFAULT: &str = "TheOne";

// ---------------------------------------------------------------------------
// 通用错误处理（支持自定义 HTTP 状态码如 409 / 429，对齐 Python 基线）
// ---------------------------------------------------------------------------

pub fn json_error(status: StatusCode, detail: impl Into<String>) -> Response {
    (status, Json(json!({ "detail": detail.into() }))).into_response()
}

pub fn vl_err_response(err: VlError) -> Response {
    err.into_response()
}

pub fn parse_uuid(raw: &str, label: &str) -> VlResult<Uuid> {
    Uuid::parse_str(raw.trim()).map_err(|_| VlError::BadRequest(format!("bad {label}")))
}

pub fn now_unix_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

pub fn hex_encode(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

pub fn hex_decode(s: &str) -> Option<Vec<u8>> {
    let s = s.trim();
    if s.len() % 2 != 0 {
        return None;
    }
    let mut out = Vec::with_capacity(s.len() / 2);
    let bytes = s.as_bytes();
    for i in (0..bytes.len()).step_by(2) {
        let hi = from_hex(bytes[i])?;
        let lo = from_hex(bytes[i + 1])?;
        out.push((hi << 4) | lo);
    }
    Some(out)
}

fn from_hex(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

pub fn url_encode(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for &b in input.as_bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push('%');
            const HEX: &[u8; 16] = b"0123456789ABCDEF";
            out.push(HEX[(b >> 4) as usize] as char);
            out.push(HEX[(b & 0x0f) as usize] as char);
        }
    }
    out
}

pub fn random_token_hex(bytes_32: bool) -> String {
    if bytes_32 {
        let a = Uuid::new_v4();
        let b = Uuid::new_v4();
        let mut buf = [0u8; 32];
        buf[..16].copy_from_slice(a.as_bytes());
        buf[16..].copy_from_slice(b.as_bytes());
        hex_encode(&buf)
    } else {
        hex_encode(Uuid::new_v4().as_bytes())
    }
}

// ---------------------------------------------------------------------------
// 纯 Rust FIPS 180-4 SHA-256 / RFC 2104 HMAC / RFC 2898 PBKDF2-HMAC-SHA256
// （与 Python users.py `pbkdf2$200000$<salt_hex>$<dk_hex>` 100% 字节级兼容）
// ---------------------------------------------------------------------------

const SHA256_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

pub fn sha256_bytes(data: &[u8]) -> [u8; 32] {
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut msg = Vec::with_capacity(((data.len() + 9 + 63) / 64) * 64);
    msg.extend_from_slice(data);
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());

    let mut w = [0u32; 64];
    for chunk in msg.chunks_exact(64) {
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                chunk[i * 4],
                chunk[i * 4 + 1],
                chunk[i * 4 + 2],
                chunk[i * 4 + 3],
            ]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(SHA256_K[i]).wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);

            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }
        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
        h[5] = h[5].wrapping_add(f);
        h[6] = h[6].wrapping_add(g);
        h[7] = h[7].wrapping_add(hh);
    }

    let mut out = [0u8; 32];
    for i in 0..8 {
        out[i * 4..i * 4 + 4].copy_from_slice(&h[i].to_be_bytes());
    }
    out
}

pub fn sha256_hex(data: &[u8]) -> String {
    hex_encode(&sha256_bytes(data))
}

pub fn hmac_sha256(key: &[u8], data: &[u8]) -> [u8; 32] {
    let mut k_pad = [0u8; 64];
    if key.len() > 64 {
        let kh = sha256_bytes(key);
        k_pad[..32].copy_from_slice(&kh);
    } else {
        k_pad[..key.len()].copy_from_slice(key);
    }
    let mut inner = Vec::with_capacity(64 + data.len());
    let mut outer = [0u8; 64 + 32];
    for i in 0..64 {
        inner.push(k_pad[i] ^ 0x36);
        outer[i] = k_pad[i] ^ 0x5c;
    }
    inner.extend_from_slice(data);
    let inner_hash = sha256_bytes(&inner);
    outer[64..].copy_from_slice(&inner_hash);
    sha256_bytes(&outer)
}

pub fn pbkdf2_hmac_sha256(password: &[u8], salt: &[u8], rounds: u32) -> [u8; 32] {
    let mut salt_blk = Vec::with_capacity(salt.len() + 4);
    salt_blk.extend_from_slice(salt);
    salt_blk.extend_from_slice(&1u32.to_be_bytes());
    let mut u = hmac_sha256(password, &salt_blk);
    let mut dk = u;
    for _ in 1..rounds {
        u = hmac_sha256(password, &u);
        for i in 0..32 {
            dk[i] ^= u[i];
        }
    }
    dk
}

pub fn hash_password(password: &str) -> String {
    let salt = Uuid::new_v4();
    let rounds = 200_000u32;
    let dk = pbkdf2_hmac_sha256(password.as_bytes(), salt.as_bytes(), rounds);
    format!("pbkdf2${rounds}${}${}", hex_encode(salt.as_bytes()), hex_encode(&dk))
}

pub fn verify_password(password: &str, stored: &str) -> bool {
    if stored.is_empty() {
        return password.is_empty();
    }
    let mut parts = stored.splitn(4, '$');
    let algo = parts.next().unwrap_or("");
    if algo != "pbkdf2" {
        return false;
    }
    let Ok(rounds) = parts.next().unwrap_or("").parse::<u32>() else {
        return false;
    };
    if rounds == 0 || rounds > 2_000_000 {
        return false;
    }
    let Some(salt) = parts.next().and_then(hex_decode) else {
        return false;
    };
    let dk_hex = parts.next().unwrap_or("");
    let dk = pbkdf2_hmac_sha256(password.as_bytes(), &salt, rounds);
    constant_time_eq(&hex_encode(&dk), dk_hex)
}

/// 简化 MD5 不可用时使用稳定 SHA-256 截断 32 hex（仅用于本地确定性缓存文件名/person_id）。
pub fn stable_id_hex(input: &str) -> String {
    sha256_hex(input.as_bytes())[..32].to_string()
}

// ---------------------------------------------------------------------------
// 登录限流（对齐 users.py：10 分钟内单账号 10 次 / 单 IP 30 次）
// ---------------------------------------------------------------------------

const FAIL_WINDOW_SECS: f64 = 600.0;
const FAIL_MAX_KEYS: usize = 10_000;

static LOGIN_FAILURES: LazyLock<Mutex<HashMap<String, Vec<f64>>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

fn prune_failures(map: &mut HashMap<String, Vec<f64>>, now: f64) {
    map.retain(|_, v| {
        v.retain(|&t| now - t < FAIL_WINDOW_SECS);
        !v.is_empty()
    });
    while map.len() > FAIL_MAX_KEYS {
        if let Some(k) = map.keys().next().cloned() {
            map.remove(&k);
        } else {
            break;
        }
    }
}

pub fn login_rate_limited(key: &str) -> bool {
    let now = now_unix_secs();
    let Ok(mut map) = LOGIN_FAILURES.lock() else {
        return false;
    };
    prune_failures(&mut map, now);
    let limit = if key.starts_with("ip:") { 30 } else { 10 };
    map.get(key).map(|v| v.len() >= limit).unwrap_or(false)
}

pub fn note_login_failure(key: &str) {
    let now = now_unix_secs();
    if let Ok(mut map) = LOGIN_FAILURES.lock() {
        prune_failures(&mut map, now);
        map.entry(key.to_string()).or_default().push(now);
    }
}

pub fn clear_login_failures(key: &str) {
    if let Ok(mut map) = LOGIN_FAILURES.lock() {
        map.remove(key);
    }
}

// ---------------------------------------------------------------------------
// 请求鉴权上下文（C5 铁律：未登录绝不误判为超级管理员）
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct RequestAuth {
    pub user: AuthUser,
    pub source: &'static str, // "api_token" | "session" | "client_session" | "trusted_super"
    pub explicit_session: bool,
}

impl RequestAuth {
    pub fn is_super(&self) -> bool {
        self.user.role.eq_ignore_ascii_case("super_admin")
    }

    pub fn is_admin(&self) -> bool {
        self.user.is_admin()
    }

    pub fn can_access_space(&self, space: SpaceScope) -> bool {
        if self.user.is_kids {
            return matches!(space, SpaceScope::Regular);
        }
        if self.is_super() {
            return true;
        }
        self.user.can_access_space(space.as_str())
    }
}

#[derive(Debug, Clone)]
pub struct SuperMeta {
    pub user_id: Uuid,
    pub username: String,
    pub display_name: String,
    pub has_password: bool,
    pub enabled: bool,
}

pub fn extract_cookie(headers: &HeaderMap, name: &str) -> Option<String> {
    for hdr in headers.get_all(header::COOKIE) {
        let Ok(raw) = hdr.to_str() else { continue };
        for part in raw.split(';') {
            if let Some((k, v)) = part.trim().split_once('=') {
                if k.trim() == name {
                    let val = v.trim();
                    if !val.is_empty() {
                        return Some(val.to_string());
                    }
                }
            }
        }
    }
    None
}

pub fn extract_web_token(headers: &HeaderMap) -> Option<(String, &'static str)> {
    if let Some(t) = extract_emby_token(headers, None) {
        return Some((t, "api_token"));
    }
    if let Some(t) = extract_cookie(headers, SESSION_COOKIE) {
        return Some((t, "session"));
    }
    None
}

pub fn client_ip_with_cfg(
    cfg: &AppConfig,
    headers: &HeaderMap,
    peer: Option<SocketAddr>,
) -> Option<IpAddr> {
    let peer_ip = peer.map(|p| p.ip())?;
    let proxy_nets = parse_trusted_nets(&cfg.trusted_proxy_cidrs);
    let from_trusted_proxy = is_trusted_ip(peer_ip, &proxy_nets);
    // 仅当直连 TCP Peer 属于显式配置的 VL_TRUSTED_PROXY_CIDRS（默认仅回环）时，
    // 才采信 X-Real-IP / X-Forwarded-For 首位，彻底防止公网伪造代理头绕过鉴权。
    if from_trusted_proxy {
        if let Some(ip) = headers
            .get("x-real-ip")
            .and_then(|v| v.to_str().ok())
            .and_then(|s| s.trim().parse::<IpAddr>().ok())
        {
            return Some(ip);
        }
        if let Some(xff) = headers.get("x-forwarded-for").and_then(|v| v.to_str().ok()) {
            if let Some(first) = xff
                .split(',')
                .next()
                .and_then(|s| s.trim().parse::<IpAddr>().ok())
            {
                return Some(first);
            }
        }
    }
    Some(peer_ip)
}

pub fn client_ip(headers: &HeaderMap, peer: Option<SocketAddr>) -> Option<IpAddr> {
    let peer_ip = peer.map(|p| p.ip())?;
    if peer_ip.is_loopback() {
        if let Some(ip) = headers
            .get("x-real-ip")
            .and_then(|v| v.to_str().ok())
            .and_then(|s| s.trim().parse::<IpAddr>().ok())
        {
            return Some(ip);
        }
        if let Some(xff) = headers.get("x-forwarded-for").and_then(|v| v.to_str().ok()) {
            if let Some(first) = xff
                .split(',')
                .next()
                .and_then(|s| s.trim().parse::<IpAddr>().ok())
            {
                return Some(first);
            }
        }
    }
    Some(peer_ip)
}

/// 若未挂载 `ConnectInfo<SocketAddr>`，fail-closed 返回 false。
pub fn is_trusted_request(
    cfg: &AppConfig,
    headers: &HeaderMap,
    conn: Option<&ConnectInfo<SocketAddr>>,
) -> bool {
    let Some(ip) = client_ip_with_cfg(cfg, headers, conn.map(|c| c.0)) else {
        return false;
    };
    let nets = parse_trusted_nets(&cfg.trusted_cidrs);
    is_trusted_ip(ip, &nets)
}

pub async fn load_super_meta(pool: &PgPool, cfg: &AppConfig) -> VlResult<Option<SuperMeta>> {
    let row: Option<(Uuid, String, String, String, bool)> = sqlx::query_as(
        "SELECT user_id, username, display_name, password_hash, enabled \
         FROM vl_users WHERE role = 'super_admin' ORDER BY created_at ASC LIMIT 1",
    )
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询超级管理员失败: {e}")))?;

    if let Some((user_id, username, display_name, pw_hash, enabled)) = row {
        return Ok(Some(SuperMeta {
            user_id,
            username,
            display_name,
            has_password: !pw_hash.is_empty(),
            enabled,
        }));
    }

    // 兼容旧库：仅存在 admin 时不自动升级写库，只读取
    let legacy: Option<(Uuid, String, String, String, bool)> = sqlx::query_as(
        "SELECT user_id, username, display_name, password_hash, enabled \
         FROM vl_users WHERE role = 'admin' ORDER BY created_at ASC LIMIT 1",
    )
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询管理员失败: {e}")))?;

    Ok(legacy.map(|(user_id, username, display_name, pw_hash, enabled)| SuperMeta {
        user_id,
        username,
        display_name,
        has_password: !pw_hash.is_empty() || !cfg.emby_password.is_empty(),
        enabled,
    }))
}

pub async fn ensure_super_admin_row(pool: &PgPool, cfg: &AppConfig) -> VlResult<SuperMeta> {
    if let Some(m) = load_super_meta(pool, cfg).await? {
        return Ok(m);
    }
    let uname = if cfg.emby_username.trim().is_empty() || cfg.emby_username.trim() == "owner" {
        ADMIN_USERNAME_DEFAULT.to_string()
    } else {
        cfg.emby_username.trim().to_string()
    };
    let pw_hash = if cfg.emby_password.trim().is_empty() {
        String::new()
    } else {
        hash_password(&cfg.emby_password)
    };
    let uid = Uuid::new_v4();
    let row: (Uuid, String, String, String, bool) = sqlx::query_as(
        "INSERT INTO vl_users (user_id, username, display_name, password_hash, role, enabled, permission_version, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, 'super_admin', TRUE, 1, NOW(), NOW()) \
         ON CONFLICT (username) DO UPDATE SET role = 'super_admin', enabled = TRUE, updated_at = NOW() \
         RETURNING user_id, username, display_name, password_hash, enabled",
    )
    .bind(uid)
    .bind(&uname)
    .bind(&uname)
    .bind(&pw_hash)
    .fetch_one(pool)
    .await
    .map_err(|e| VlError::Db(format!("初始化超级管理员失败: {e}")))?;

    Ok(SuperMeta {
        user_id: row.0,
        username: row.1,
        display_name: row.2,
        has_password: !row.3.is_empty(),
        enabled: row.4,
    })
}

pub async fn resolve_request_auth(
    pool: &PgPool,
    cfg: &AppConfig,
    headers: &HeaderMap,
    conn: Option<&ConnectInfo<SocketAddr>>,
) -> VlResult<(Option<RequestAuth>, bool, bool, Option<SuperMeta>)> {
    let trusted = is_trusted_request(cfg, headers, conn);
    let super_meta = load_super_meta(pool, cfg).await?;
    let super_has_pw = super_meta.as_ref().map(|m| m.has_password).unwrap_or(!cfg.emby_password.is_empty());
    let trusted_super_available = trusted && !super_has_pw;

    if let Some((raw, kind_hint)) = extract_web_token(headers) {
        if !cfg.api_token.is_empty() && constant_time_eq(&raw, &cfg.api_token) {
            let uid = super_meta.as_ref().map(|m| m.user_id).unwrap_or_else(Uuid::nil);
            let uname = super_meta
                .as_ref()
                .map(|m| m.username.clone())
                .unwrap_or_else(|| cfg.emby_username.clone());
            let dname = super_meta
                .as_ref()
                .map(|m| m.display_name.clone())
                .unwrap_or_else(|| uname.clone());
            return Ok((
                Some(RequestAuth {
                    user: AuthUser {
                        user_id: uid,
                        username: uname,
                        display_name: dname,
                        role: "super_admin".into(),
                        allowed_spaces: vec!["regular".into(), "midnight".into(), "av".into()],
                        token_kind: "api_token".into(),
                        mode_scope: None,
                        is_kids: false,
                        kids_policy: Value::Null,
                        kids_mode_source: None,
                        active_kids_profile_id: None,
                        session_token_hash: None,
                    },
                    source: "api_token",
                    explicit_session: true,
                }),
                trusted,
                trusted_super_available,
                super_meta,
            ));
        }

        if let Some(u) = resolve_token(pool, &raw).await? {
            let src = if u.token_kind == "api_token" {
                "api_token"
            } else if u.token_kind == "emby" {
                "client_session"
            } else {
                kind_hint
            };
            return Ok((
                Some(RequestAuth {
                    user: u,
                    source: src,
                    explicit_session: true,
                }),
                trusted,
                trusted_super_available,
                super_meta,
            ));
        }
    }

    if trusted_super_available {
        if let Some(ref sm) = super_meta {
            if sm.enabled {
                return Ok((
                    Some(RequestAuth {
                        user: AuthUser {
                            user_id: sm.user_id,
                            username: sm.username.clone(),
                            display_name: sm.display_name.clone(),
                            role: "super_admin".into(),
                            allowed_spaces: vec!["regular".into(), "midnight".into(), "av".into()],
                            token_kind: "trusted_super".into(),
                            mode_scope: None,
                            is_kids: false,
                            kids_policy: Value::Null,
                            kids_mode_source: None,
                            active_kids_profile_id: None,
                            session_token_hash: None,
                        },
                        source: "trusted_super",
                        explicit_session: false,
                    }),
                    trusted,
                    trusted_super_available,
                    super_meta,
                ));
            }
        } else {
            // 兼容刚从旧库升级且 vl_users 尚无 super_admin 记录、且无密码的场景：与 auth/me 同口径放行局域网超管
            let uname = if cfg.emby_username.trim().is_empty() {
                ADMIN_USERNAME_DEFAULT.to_string()
            } else {
                cfg.emby_username.trim().to_string()
            };
            return Ok((
                Some(RequestAuth {
                    user: AuthUser {
                        user_id: Uuid::nil(),
                        username: uname.clone(),
                        display_name: uname,
                        role: "super_admin".into(),
                        allowed_spaces: vec!["regular".into(), "midnight".into(), "av".into()],
                        token_kind: "trusted_super".into(),
                        mode_scope: None,
                        is_kids: false,
                        kids_policy: Value::Null,
                        kids_mode_source: None,
                        active_kids_profile_id: None,
                        session_token_hash: None,
                    },
                    source: "trusted_super",
                    explicit_session: false,
                }),
                trusted,
                trusted_super_available,
                super_meta,
            ));
        }
    }

    Ok((None, trusted, trusted_super_available, super_meta))
}

pub async fn require_auth(
    pool: &PgPool,
    cfg: &AppConfig,
    headers: &HeaderMap,
    conn: Option<&ConnectInfo<SocketAddr>>,
) -> VlResult<RequestAuth> {
    let (auth, _, _, _) = resolve_request_auth(pool, cfg, headers, conn).await?;
    auth.ok_or_else(|| VlError::Unauthorized("未登录或会话已失效".into()))
}

pub async fn require_admin(
    pool: &PgPool,
    cfg: &AppConfig,
    headers: &HeaderMap,
    conn: Option<&ConnectInfo<SocketAddr>>,
) -> VlResult<RequestAuth> {
    let auth = require_auth(pool, cfg, headers, conn).await?;
    if !auth.is_admin() {
        return Err(VlError::Forbidden("仅管理员可操作".into()));
    }
    Ok(auth)
}

pub async fn require_super(
    pool: &PgPool,
    cfg: &AppConfig,
    headers: &HeaderMap,
    conn: Option<&ConnectInfo<SocketAddr>>,
) -> VlResult<RequestAuth> {
    let auth = require_auth(pool, cfg, headers, conn).await?;
    if !auth.is_super() {
        return Err(VlError::Forbidden("仅超级管理员可操作".into()));
    }
    Ok(auth)
}

pub fn enforce_space_access(auth: &RequestAuth, space: SpaceScope) -> VlResult<()> {
    if !auth.can_access_space(space) {
        return Err(VlError::Forbidden(format!("当前账号无权访问 {} 空间", space.as_str())));
    }
    Ok(())
}

pub fn personal_state_key(auth: &RequestAuth, base: &str) -> String {
    if auth.is_super() {
        base.to_string()
    } else {
        format!("{base}:{}", auth.user.user_id)
    }
}

pub fn auth_user_public_json(u: &AuthUser, has_password: bool) -> Value {
    json!({
        "user_id": u.user_id.to_string(),
        "username": u.username,
        "display_name": if u.display_name.is_empty() { &u.username } else { &u.display_name },
        "role": u.role,
        "enabled": true,
        "has_password": has_password,
        "allowed_spaces": u.allowed_spaces,
    })
}

pub fn valid_username(name: &str) -> bool {
    let s = name.trim();
    if s.is_empty() || s.chars().count() > 64 {
        return false;
    }
    let mut chars = s.chars();
    let Some(first) = chars.next() else { return false };
    let is_word = |c: char| c.is_alphanumeric() || c == '_' || ('\u{4e00}'..='\u{9fff}').contains(&c);
    if !is_word(first) {
        return false;
    }
    chars.all(|c| is_word(c) || c == '.' || c == '-')
}

/// 严格校验空间模式（AI / Discover / Batch Match 对齐 `normalize_ai_adult_mode`）。
pub fn parse_space_strict(raw: Option<&str>, allow_av: bool) -> VlResult<SpaceScope> {
    let s = raw.unwrap_or("exclude").trim().to_ascii_lowercase();
    match s.as_str() {
        "" | "exclude" | "regular" => Ok(SpaceScope::Regular),
        "only" | "midnight" => Ok(SpaceScope::Midnight),
        "av" => {
            if !allow_av {
                Err(VlError::Forbidden("该能力仅限常规或午夜影视空间，禁止接入 AV 域".into()))
            } else {
                Ok(SpaceScope::Av)
            }
        }
        _ => Err(VlError::BadRequest("仅支持常规、午夜或 AV 空间".into())),
    }
}

/// 追加三空间 SQL 隔离条件（与 `vl_db::repo::works` 保持同口径）。
pub fn push_space_filter(qb: &mut QueryBuilder<'_, Postgres>, space: SpaceScope) {
    qb.push(" AND w.merged_into_work_id IS NULL");
    qb.push(" AND COALESCE(w.review_status, 'confirmed') <> 'pending'");
    qb.push(
        " AND NOT EXISTS (SELECT 1 FROM tombstones t \
         WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')",
    );
    match space {
        SpaceScope::Regular => {
            qb.push(" AND COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av')");
        }
        SpaceScope::Midnight => {
            qb.push(" AND w.classification_state = 'midnight'");
        }
        SpaceScope::Av => {
            qb.push(" AND w.classification_state = 'av'");
        }
    }
}

/// 严格校验备份文件名，严防路径穿越 `../`、`\`、`/`、NUL 字节。
pub fn validate_backup_filename(filename: &str, require_jsonl: bool) -> VlResult<String> {
    let trimmed = filename.trim();
    if trimmed.is_empty()
        || trimmed.contains('/')
        || trimmed.contains('\\')
        || trimmed.contains("..")
        || trimmed.contains('\0')
    {
        return Err(VlError::BadRequest("invalid filename".into()));
    }
    let p = Path::new(trimmed);
    let mut comps = p.components();
    match (comps.next(), comps.next()) {
        (Some(Component::Normal(_)), None) => {}
        _ => return Err(VlError::BadRequest("invalid filename".into())),
    }
    if require_jsonl && !trimmed.ends_with(".jsonl") {
        return Err(VlError::BadRequest("invalid filename".into()));
    }
    Ok(trimmed.to_string())
}

/// 解析备份真实路径（canonicalize 后必须严格位于 `backup_dir` 之下，防软链穿越）。
pub fn resolve_backup_path(backup_dir: &Path, filename: &str) -> VlResult<PathBuf> {
    let safe_name = validate_backup_filename(filename, false)?;
    let base = std::fs::canonicalize(backup_dir)
        .map_err(|_| VlError::NotFound("backup directory not found".into()))?;
    let candidate = base.join(&safe_name);
    let resolved = std::fs::canonicalize(&candidate)
        .map_err(|_| VlError::NotFound("backup not found".into()))?;
    if resolved.parent() != Some(base.as_path()) || !resolved.is_file() {
        return Err(VlError::BadRequest("invalid filename".into()));
    }
    Ok(resolved)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sha256_matches_fips_vector() {
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn password_hash_roundtrip() {
        let h = hash_password("TestPass123!");
        assert!(h.starts_with("pbkdf2$200000$"));
        assert!(verify_password("TestPass123!", &h));
        assert!(!verify_password("WrongPass!", &h));
    }

    #[test]
    fn blocks_path_traversal_filenames() {
        assert!(validate_backup_filename("../etc/passwd", false).is_err());
        assert!(validate_backup_filename("a/b.jsonl", true).is_err());
        assert!(validate_backup_filename("..\\secret.jsonl", true).is_err());
        assert!(validate_backup_filename("foo..bar.jsonl", true).is_err());
        assert!(validate_backup_filename("vl-full-20261230.jsonl", true).is_ok());
        assert!(validate_backup_filename("vl-full-20261230.txt", true).is_err());
    }

    #[test]
    fn trusted_ip_and_proxy_header_spoof_protection() {
        let mut cfg = AppConfig::from_env();
        cfg.trusted_cidrs = vec![
            "127.0.0.0/8".into(),
            "192.168.0.0/16".into(),
            "100.64.0.0/10".into(),
            "::1/128".into(),
        ];
        cfg.trusted_proxy_cidrs = vec!["127.0.0.0/8".into(), "::1/128".into()];

        let empty_hdrs = HeaderMap::new();
        // 1. 局域网直连 -> 放行
        let lan_conn = ConnectInfo(SocketAddr::from(([192, 168, 31, 88], 54321)));
        assert!(is_trusted_request(&cfg, &empty_hdrs, Some(&lan_conn)));

        // 2. 无 ConnectInfo -> fail-closed 拒绝
        assert!(!is_trusted_request(&cfg, &empty_hdrs, None));

        // 3. 公网直连 -> 拒绝
        let pub_conn = ConnectInfo(SocketAddr::from(([203, 0, 113, 5], 54321)));
        assert!(!is_trusted_request(&cfg, &empty_hdrs, Some(&pub_conn)));

        // 4. 公网直连伪造 X-Forwarded-For / X-Real-IP -> 必须忽略代理头并拒绝！
        let mut spoof_hdrs = HeaderMap::new();
        spoof_hdrs.insert("x-forwarded-for", "192.168.31.10".parse().unwrap());
        spoof_hdrs.insert("x-real-ip", "127.0.0.1".parse().unwrap());
        assert!(!is_trusted_request(&cfg, &spoof_hdrs, Some(&pub_conn)));

        // 5. 可信反代（127.0.0.1）转发公网客户端 -> 提取真实公网 IP -> 拒绝！
        let loop_conn = ConnectInfo(SocketAddr::from(([127, 0, 0, 1], 54321)));
        let mut proxy_pub_hdrs = HeaderMap::new();
        proxy_pub_hdrs.insert("x-forwarded-for", "203.0.113.5, 127.0.0.1".parse().unwrap());
        assert!(!is_trusted_request(&cfg, &proxy_pub_hdrs, Some(&loop_conn)));

        // 6. 可信反代（127.0.0.1）转发局域网客户端 -> 放行！
        let mut proxy_lan_hdrs = HeaderMap::new();
        proxy_lan_hdrs.insert("x-forwarded-for", "192.168.31.20".parse().unwrap());
        assert!(is_trusted_request(&cfg, &proxy_lan_hdrs, Some(&loop_conn)));

        // 7. 显式配置反代容器网段（如 172.18.0.2/32）-> 仅信任该反代传来的真实 IP
        cfg.trusted_proxy_cidrs.push("172.18.0.2/32".into());
        let docker_proxy = ConnectInfo(SocketAddr::from(([172, 18, 0, 2], 40000)));
        assert!(is_trusted_request(&cfg, &proxy_lan_hdrs, Some(&docker_proxy)));
        assert!(!is_trusted_request(&cfg, &proxy_pub_hdrs, Some(&docker_proxy)));
    }
}
