use std::fs;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use base64::engine::general_purpose::{URL_SAFE, URL_SAFE_NO_PAD};
use base64::Engine as _;
use hmac::{Hmac, Mac};
use sha2::Sha256;
use subtle::ConstantTimeEq;
use uuid::Uuid;

type HmacSha256 = Hmac<Sha256>;

pub const VAULT_PREFIX: &str = "enc:v1:";
const FERNET_VERSION: u8 = 0x80;
const KEY_FILENAME: &str = "provider-password.key";

// ---------------------------------------------------------------------------
// 标准 FIPS-197 AES-128 加解密（纯 Rust，零外部依赖，与 Python Fernet 字节级互通）
// ---------------------------------------------------------------------------

#[rustfmt::skip]
const SBOX: [u8; 256] = [
    0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
    0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
    0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
    0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
    0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
    0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
    0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
    0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
    0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
    0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
    0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
    0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
    0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
    0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
    0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
    0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
];

#[rustfmt::skip]
const INV_SBOX: [u8; 256] = [
    0x52,0x09,0x6a,0xd5,0x30,0x36,0xa5,0x38,0xbf,0x40,0xa3,0x9e,0x81,0xf3,0xd7,0xfb,
    0x7c,0xe3,0x39,0x82,0x9b,0x2f,0xff,0x87,0x34,0x8e,0x43,0x44,0xc4,0xde,0xe9,0xcb,
    0x54,0x7b,0x94,0x32,0xa6,0xc2,0x23,0x3d,0xee,0x4c,0x95,0x0b,0x42,0xfa,0xc3,0x4e,
    0x08,0x2e,0xa1,0x66,0x28,0xd9,0x24,0xb2,0x76,0x5b,0xa2,0x49,0x6d,0x8b,0xd1,0x25,
    0x72,0xf8,0xf6,0x64,0x86,0x68,0x98,0x16,0xd4,0xa4,0x5c,0xcc,0x5d,0x65,0xb6,0x92,
    0x6c,0x70,0x48,0x50,0xfd,0xed,0xb9,0xda,0x5e,0x15,0x46,0x57,0xa7,0x8d,0x9d,0x84,
    0x90,0xd8,0xab,0x00,0x8c,0xbc,0xd3,0x0a,0xf7,0xe4,0x58,0x05,0xb8,0xb3,0x45,0x06,
    0xd0,0x2c,0x1e,0x8f,0xca,0x3f,0x0f,0x02,0xc1,0xaf,0xbd,0x03,0x01,0x13,0x8a,0x6b,
    0x3a,0x91,0x11,0x41,0x4f,0x67,0xdc,0xea,0x97,0xf2,0xcf,0xce,0xf0,0xb4,0xe6,0x73,
    0x96,0xac,0x74,0x22,0xe7,0xad,0x35,0x85,0xe2,0xf9,0x37,0xe8,0x1c,0x75,0xdf,0x6e,
    0x47,0xf1,0x1a,0x71,0x1d,0x29,0xc5,0x89,0x6f,0xb7,0x62,0x0e,0xaa,0x18,0xbe,0x1b,
    0xfc,0x56,0x3e,0x4b,0xc6,0xd2,0x79,0x20,0x9a,0xdb,0xc0,0xfe,0x78,0xcd,0x5a,0xf4,
    0x1f,0xdd,0xa8,0x33,0x88,0x07,0xc7,0x31,0xb1,0x12,0x10,0x59,0x27,0x80,0xec,0x5f,
    0x60,0x51,0x7f,0xa9,0x19,0xb5,0x4a,0x0d,0x2d,0xe5,0x7a,0x9f,0x93,0xc9,0x9c,0xef,
    0xa0,0xe0,0x3b,0x4d,0xae,0x2a,0xf5,0xb0,0xc8,0xeb,0xbb,0x3c,0x83,0x53,0x99,0x61,
    0x17,0x2b,0x04,0x7e,0xba,0x77,0xd6,0x26,0xe1,0x69,0x14,0x63,0x55,0x21,0x0c,0x7d,
];

const RCON: [u8; 10] = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36];

#[inline]
fn xtime(a: u8) -> u8 {
    (a << 1) ^ if (a & 0x80) != 0 { 0x1b } else { 0 }
}

#[inline]
fn gmul(mut a: u8, mut b: u8) -> u8 {
    let mut p = 0u8;
    for _ in 0..8 {
        if (b & 1) != 0 {
            p ^= a;
        }
        a = xtime(a);
        b >>= 1;
    }
    p
}

fn aes128_expand_key(key: &[u8; 16]) -> [[u8; 16]; 11] {
    let mut w = [0u8; 176];
    w[..16].copy_from_slice(key);
    let mut i = 16;
    let mut r = 0;
    while i < 176 {
        let mut t = [w[i - 4], w[i - 3], w[i - 2], w[i - 1]];
        if i % 16 == 0 {
            t = [SBOX[t[1] as usize] ^ RCON[r], SBOX[t[2] as usize], SBOX[t[3] as usize], SBOX[t[0] as usize]];
            r += 1;
        }
        for k in 0..4 {
            w[i + k] = w[i - 16 + k] ^ t[k];
        }
        i += 4;
    }
    let mut rk = [[0u8; 16]; 11];
    for rnd in 0..11 {
        rk[rnd].copy_from_slice(&w[rnd * 16..(rnd + 1) * 16]);
    }
    rk
}

fn add_round_key(state: &mut [u8; 16], rk: &[u8; 16]) {
    for i in 0..16 {
        state[i] ^= rk[i];
    }
}

fn aes128_encrypt_block(block: &[u8; 16], rk: &[[u8; 16]; 11]) -> [u8; 16] {
    let mut s = *block;
    add_round_key(&mut s, &rk[0]);
    for rnd in 1..=10 {
        // SubBytes
        for b in &mut s {
            *b = SBOX[*b as usize];
        }
        // ShiftRows (column-major)
        let t = s;
        s[1] = t[5];  s[5] = t[9];  s[9] = t[13]; s[13] = t[1];
        s[2] = t[10]; s[6] = t[14]; s[10] = t[2]; s[14] = t[6];
        s[3] = t[15]; s[7] = t[3];  s[11] = t[7]; s[15] = t[11];
        // MixColumns (skip on final round)
        if rnd < 10 {
            for c in 0..4 {
                let idx = c * 4;
                let (a0, a1, a2, a3) = (s[idx], s[idx + 1], s[idx + 2], s[idx + 3]);
                s[idx]     = gmul(a0, 2) ^ gmul(a1, 3) ^ a2 ^ a3;
                s[idx + 1] = a0 ^ gmul(a1, 2) ^ gmul(a2, 3) ^ a3;
                s[idx + 2] = a0 ^ a1 ^ gmul(a2, 2) ^ gmul(a3, 3);
                s[idx + 3] = gmul(a0, 3) ^ a1 ^ a2 ^ gmul(a3, 2);
            }
        }
        add_round_key(&mut s, &rk[rnd]);
    }
    s
}

fn aes128_decrypt_block(block: &[u8; 16], rk: &[[u8; 16]; 11]) -> [u8; 16] {
    let mut s = *block;
    add_round_key(&mut s, &rk[10]);
    for rnd in (0..10).rev() {
        // InvShiftRows
        let t = s;
        s[1] = t[13]; s[5] = t[1];  s[9] = t[5];   s[13] = t[9];
        s[2] = t[10]; s[6] = t[14]; s[10] = t[2];  s[14] = t[6];
        s[3] = t[7];  s[7] = t[11]; s[11] = t[15]; s[15] = t[3];
        // InvSubBytes
        for b in &mut s {
            *b = INV_SBOX[*b as usize];
        }
        add_round_key(&mut s, &rk[rnd]);
        // InvMixColumns (skip on round 0)
        if rnd > 0 {
            for c in 0..4 {
                let idx = c * 4;
                let (a0, a1, a2, a3) = (s[idx], s[idx + 1], s[idx + 2], s[idx + 3]);
                s[idx]     = gmul(a0, 0x0e) ^ gmul(a1, 0x0b) ^ gmul(a2, 0x0d) ^ gmul(a3, 0x09);
                s[idx + 1] = gmul(a0, 0x09) ^ gmul(a1, 0x0e) ^ gmul(a2, 0x0b) ^ gmul(a3, 0x0d);
                s[idx + 2] = gmul(a0, 0x0d) ^ gmul(a1, 0x09) ^ gmul(a2, 0x0e) ^ gmul(a3, 0x0b);
                s[idx + 3] = gmul(a0, 0x0b) ^ gmul(a1, 0x0d) ^ gmul(a2, 0x09) ^ gmul(a3, 0x0e);
            }
        }
    }
    s
}

// ---------------------------------------------------------------------------
// Fernet Token 加解密核心（100% 遵循 Fernet Spec）
// ---------------------------------------------------------------------------

fn decode_fernet_key(key_b64: &str) -> Result<([u8; 16], [u8; 16]), String> {
    let trimmed = key_b64.trim();
    let bytes = URL_SAFE
        .decode(trimmed)
        .or_else(|_| URL_SAFE_NO_PAD.decode(trimmed))
        .map_err(|_| "Fernet 密钥 Base64 格式无效".to_string())?;
    if bytes.len() != 32 {
        return Err(format!("Fernet 密钥长度应为 32 字节，实际 {}", bytes.len()));
    }
    let mut signing = [0u8; 16];
    let mut enc = [0u8; 16];
    signing.copy_from_slice(&bytes[0..16]);
    enc.copy_from_slice(&bytes[16..32]);
    Ok((signing, enc))
}

/// 使用指定 Fernet Base64 密钥加密明文，输出标准 `gAAAAA...` URL-safe Base64 Token。
pub fn fernet_encrypt_with_key(key_b64: &str, plaintext: &[u8]) -> Result<String, String> {
    let (signing_key, enc_key) = decode_fernet_key(key_b64)?;
    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let iv = *Uuid::new_v4().as_bytes();
    fernet_encrypt_deterministic(&signing_key, &enc_key, ts, &iv, plaintext)
}

fn fernet_encrypt_deterministic(
    signing_key: &[u8; 16],
    enc_key: &[u8; 16],
    timestamp: u64,
    iv: &[u8; 16],
    plaintext: &[u8],
) -> Result<String, String> {
    let pad_len = 16 - (plaintext.len() % 16);
    let mut padded = Vec::with_capacity(plaintext.len() + pad_len);
    padded.extend_from_slice(plaintext);
    padded.resize(plaintext.len() + pad_len, pad_len as u8);

    let rk = aes128_expand_key(enc_key);
    let mut ct = Vec::with_capacity(padded.len());
    let mut prev = *iv;
    for chunk in padded.chunks_exact(16) {
        let mut xored = [0u8; 16];
        for i in 0..16 {
            xored[i] = chunk[i] ^ prev[i];
        }
        let enc_blk = aes128_encrypt_block(&xored, &rk);
        ct.extend_from_slice(&enc_blk);
        prev = enc_blk;
    }

    let mut payload = Vec::with_capacity(1 + 8 + 16 + ct.len() + 32);
    payload.push(FERNET_VERSION);
    payload.extend_from_slice(&timestamp.to_be_bytes());
    payload.extend_from_slice(iv);
    payload.extend_from_slice(&ct);

    let mut mac = <HmacSha256 as Mac>::new_from_slice(signing_key)
        .map_err(|_| "HMAC 初始化失败".to_string())?;
    mac.update(&payload);
    let tag = mac.finalize().into_bytes();
    payload.extend_from_slice(&tag);

    Ok(URL_SAFE.encode(&payload))
}

/// 使用指定 Fernet Base64 密钥解密 `gAAAAA...` Token，返回明文字节。
pub fn fernet_decrypt_with_key(key_b64: &str, token: &str) -> Result<Vec<u8>, String> {
    let (signing_key, enc_key) = decode_fernet_key(key_b64)?;
    let trimmed = token.trim();
    let raw = URL_SAFE
        .decode(trimmed)
        .or_else(|_| URL_SAFE_NO_PAD.decode(trimmed))
        .map_err(|_| "Fernet Token Base64 无效".to_string())?;
    // 最小长度：1(ver) + 8(ts) + 16(iv) + 16(1 block) + 32(hmac) = 73
    if raw.len() < 73 {
        return Err("Fernet Token 长度不足".into());
    }
    if raw[0] != FERNET_VERSION {
        return Err("不支持的 Fernet 版本".into());
    }
    let body_end = raw.len() - 32;
    let body = &raw[..body_end];
    let given_mac = &raw[body_end..];

    let mut mac = <HmacSha256 as Mac>::new_from_slice(&signing_key)
        .map_err(|_| "HMAC 初始化失败".to_string())?;
    mac.update(body);
    let expected_mac = mac.finalize().into_bytes();
    if given_mac.ct_eq(&expected_mac).unwrap_u8() != 1 {
        return Err("Fernet HMAC 校验失败（密钥不匹配或密文损坏）".into());
    }

    let iv = &raw[9..25];
    let ct = &raw[25..body_end];
    if ct.is_empty() || ct.len() % 16 != 0 {
        return Err("Fernet 密文块长度无效".into());
    }

    let rk = aes128_expand_key(&enc_key);
    let mut pt = Vec::with_capacity(ct.len());
    let mut prev = [0u8; 16];
    prev.copy_from_slice(iv);
    for chunk in ct.chunks_exact(16) {
        let mut blk = [0u8; 16];
        blk.copy_from_slice(chunk);
        let dec = aes128_decrypt_block(&blk, &rk);
        for i in 0..16 {
            pt.push(dec[i] ^ prev[i]);
        }
        prev = blk;
    }

    let pad = *pt.last().unwrap_or(&0) as usize;
    if pad == 0 || pad > 16 || pad > pt.len() {
        return Err("Fernet PKCS#7 填充无效".into());
    }
    if !pt[pt.len() - pad..].iter().all(|&b| b as usize == pad) {
        return Err("Fernet PKCS#7 填充校验失败".into());
    }
    pt.truncate(pt.len() - pad);
    Ok(pt)
}

// ---------------------------------------------------------------------------
// Secret Vault 密钥文件加载与高层 API（1:1 兼容 Python secret_vault.py & provider_credentials.py）
// ---------------------------------------------------------------------------

fn resolve_secret_dir(secret_dir: Option<&Path>) -> PathBuf {
    if let Some(d) = secret_dir {
        return d.to_path_buf();
    }
    std::env::var("VL_SECRET_DIR")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/data/secrets"))
}

fn load_or_create_key(secret_dir: Option<&Path>, create_if_missing: bool) -> Result<String, String> {
    if let Ok(env_key) = std::env::var("VL_PROVIDER_SECRET_KEY") {
        let k = env_key.trim().to_string();
        if !k.is_empty() {
            return Ok(k);
        }
    }
    let dir = resolve_secret_dir(secret_dir);
    let path = dir.join(KEY_FILENAME);
    if path.exists() {
        let raw = fs::read_to_string(&path)
            .map_err(|e| format!("读取密钥文件失败: {e}"))?;
        let trimmed = raw.trim().to_string();
        if !trimmed.is_empty() {
            return Ok(trimmed);
        }
    }
    if !create_if_missing {
        return Err("未找到 provider-password.key 密钥文件".into());
    }
    fs::create_dir_all(&dir).map_err(|e| format!("创建密钥目录失败: {e}"))?;
    let mut key_bytes = [0u8; 32];
    key_bytes[..16].copy_from_slice(Uuid::new_v4().as_bytes());
    key_bytes[16..].copy_from_slice(Uuid::new_v4().as_bytes());
    let key_b64 = URL_SAFE.encode(key_bytes);
    fs::write(&path, key_b64.as_bytes()).map_err(|e| format!("写入密钥文件失败: {e}"))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(&dir, fs::Permissions::from_mode(0o700));
        let _ = fs::set_permissions(&path, fs::Permissions::from_mode(0o600));
    }
    Ok(key_b64)
}

/// 判断是否为 `enc:v1:` 或原始 Fernet (`gAAAAA`) 密文。
pub fn is_vault_encrypted(value: &str) -> bool {
    let v = value.trim();
    v.starts_with(VAULT_PREFIX) || v.starts_with("gAAAAA")
}

/// 1:1 兼容 `provider_credentials.encrypt_password`（无前缀原始 Fernet，供 `password_enc` 字段使用）。
pub fn encrypt_password(secret_dir: Option<&Path>, plaintext: &str) -> Result<String, String> {
    if plaintext.is_empty() {
        return Ok(String::new());
    }
    let key = load_or_create_key(secret_dir, true)?;
    fernet_encrypt_with_key(&key, plaintext.as_bytes())
}

/// 1:1 兼容 `provider_credentials.decrypt_password`（自动剥离可选 `enc:v1:` 前缀）。
pub fn decrypt_password(secret_dir: Option<&Path>, enc: &str) -> Result<String, String> {
    let trimmed = enc.trim();
    if trimmed.is_empty() {
        return Ok(String::new());
    }
    let token = trimmed.strip_prefix(VAULT_PREFIX).unwrap_or(trimmed);
    let key = load_or_create_key(secret_dir, false)?;
    let bytes = fernet_decrypt_with_key(&key, token)?;
    String::from_utf8(bytes).map_err(|_| "解密结果不是合法 UTF-8".into())
}

/// 1:1 兼容 `secret_vault.encrypt_value`（输出 `enc:v1:gAAAAA...`，已加密则原样返回）。
pub fn encrypt_value(secret_dir: Option<&Path>, plaintext: &str) -> Result<String, String> {
    let trimmed = plaintext.trim();
    if trimmed.is_empty() {
        return Ok(String::new());
    }
    if trimmed.starts_with(VAULT_PREFIX) {
        return Ok(trimmed.to_string());
    }
    let token = encrypt_password(secret_dir, trimmed)?;
    Ok(format!("{VAULT_PREFIX}{token}"))
}

/// 密文解码状态：明确区分「未配置」「解密成功」与「密钥丢失/不匹配导致的解密失败」。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SecretDecodeState {
    Empty,
    Ok(String),
    DecryptFailed,
}

/// 统一检查任意配置项/凭据密文状态：
/// - 空串 -> `Empty`
/// - `enc:v1:...` / `gAAAAA...` -> 尝试 Fernet 解密，失败返回 `DecryptFailed`（绝不伪装成未配置！）
/// - 存量明文 -> `Ok(plaintext)`
pub fn inspect_secret_status(secret_dir: Option<&Path>, value: &str) -> SecretDecodeState {
    let trimmed = value.trim();
    if trimmed.is_empty() {
        return SecretDecodeState::Empty;
    }
    if let Some(rest) = trimmed.strip_prefix(VAULT_PREFIX) {
        return match decrypt_password(secret_dir, rest) {
            Ok(plain) if !plain.trim().is_empty() => SecretDecodeState::Ok(plain),
            _ => SecretDecodeState::DecryptFailed,
        };
    }
    if trimmed.starts_with("gAAAAA") {
        return match decrypt_password(secret_dir, trimmed) {
            Ok(plain) if !plain.trim().is_empty() => SecretDecodeState::Ok(plain),
            _ => SecretDecodeState::DecryptFailed,
        };
    }
    SecretDecodeState::Ok(trimmed.to_string())
}

/// 确保 secrets 目录为 `700`、`provider-password.key` 为 `600`，返回密钥文件是否已存在且非空。
pub fn ensure_secret_permissions(secret_dir: &Path) -> bool {
    let _ = fs::create_dir_all(secret_dir);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(secret_dir, fs::Permissions::from_mode(0o700));
    }
    let key_path = secret_dir.join(KEY_FILENAME);
    if !key_path.exists() {
        return false;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(&key_path, fs::Permissions::from_mode(0o600));
    }
    fs::read_to_string(&key_path)
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false)
}

/// 1:1 兼容 `secret_vault.decrypt_value`：
/// - `enc:v1:...` 或 `gAAAAA...` 走 Fernet 解密，解密失败 fail-closed 返回空串（绝不把密文当明文外发！）；
/// - 存量明文原样返回。
pub fn decrypt_value(secret_dir: Option<&Path>, value: &str) -> String {
    match inspect_secret_status(secret_dir, value) {
        SecretDecodeState::Ok(s) => s,
        SecretDecodeState::Empty | SecretDecodeState::DecryptFailed => String::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fernet_rfc_spec_official_vector() {
        // 官方 Fernet Spec 测试向量（与 Python cryptography.fernet.Fernet 100% 字节级一致）
        let key = "cw_0x689RpI-jtRR7oE8h_eQsKImvJapLeSbXpwF4e4=";
        let token = "gAAAAAAdwJ6wAAECAwQFBgcICQoLDA0ODy021cpGVWKZ_eEwCGM4BLLF_5CV9dOPmrhuVUPgJobwOz7JcbmrR64jVmpU4IwqDA==";
        let pt = fernet_decrypt_with_key(key, token).expect("官方 Fernet 向量必须解通");
        assert_eq!(pt, b"hello");

        let (sk, ek) = decode_fernet_key(key).unwrap();
        let iv = [0u8, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15];
        let re_enc = fernet_encrypt_deterministic(&sk, &ek, 499162800, &iv, b"hello").unwrap();
        assert_eq!(re_enc, token);
    }

    #[test]
    fn fernet_roundtrip_and_fail_closed() {
        let key = URL_SAFE.encode([0x42u8; 32]);
        let secret = "P@ssw0rd-测试中文-2026!";
        let enc = fernet_encrypt_with_key(&key, secret.as_bytes()).unwrap();
        assert!(enc.starts_with("gAAAAA"));
        let dec = fernet_decrypt_with_key(&key, &enc).unwrap();
        assert_eq!(String::from_utf8(dec).unwrap(), secret);

        // 错误密钥必须校验失败
        let bad_key = URL_SAFE.encode([0x99u8; 32]);
        assert!(fernet_decrypt_with_key(&bad_key, &enc).is_err());
    }

    #[test]
    fn inspect_secret_distinguishes_empty_ok_and_decrypt_failed() {
        let dir = std::env::temp_dir().join(format!("vl_vault_test_{}", Uuid::new_v4()));
        fs::create_dir_all(&dir).unwrap();
        assert_eq!(inspect_secret_status(Some(&dir), ""), SecretDecodeState::Empty);
        assert_eq!(
            inspect_secret_status(Some(&dir), "plain-key"),
            SecretDecodeState::Ok("plain-key".into())
        );

        let enc = encrypt_value(Some(&dir), "emby-secret-123").unwrap();
        assert_eq!(
            inspect_secret_status(Some(&dir), &enc),
            SecretDecodeState::Ok("emby-secret-123".into())
        );
        assert!(ensure_secret_permissions(&dir));

        // 模拟重建容器密钥丢失或换错密钥 -> 必须明确报告 DecryptFailed
        let wrong_dir = std::env::temp_dir().join(format!("vl_vault_wrong_{}", Uuid::new_v4()));
        fs::create_dir_all(&wrong_dir).unwrap();
        assert_eq!(
            inspect_secret_status(Some(&wrong_dir), &enc),
            SecretDecodeState::DecryptFailed
        );
        let _ = encrypt_value(Some(&wrong_dir), "other-key").unwrap();
        assert_eq!(
            inspect_secret_status(Some(&wrong_dir), &enc),
            SecretDecodeState::DecryptFailed
        );
        assert_eq!(decrypt_value(Some(&wrong_dir), &enc), "");

        let _ = fs::remove_dir_all(&dir);
        let _ = fs::remove_dir_all(&wrong_dir);
    }
}
