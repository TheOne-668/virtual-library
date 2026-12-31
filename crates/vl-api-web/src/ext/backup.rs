use std::collections::{BTreeMap, HashMap, HashSet};
use std::net::SocketAddr;
use std::path::Path as FsPath;
use std::time::{Duration, UNIX_EPOCH};

use axum::body::Bytes;
use axum::extract::{ConnectInfo, Extension, Multipart, Path, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tracing::warn;
use uuid::Uuid;
use vl_core::security::validate_upstream_url;
use vl_core::{VlError, VlResult};
use vl_db::repo::app_state::get_state;

use crate::WebState;

use super::common::{
    hex_encode, random_token_hex, require_admin, resolve_backup_path, url_encode,
    validate_backup_filename,
};

const MAX_UPLOAD_BYTES: u64 = 200 * 1024 * 1024;
const FERNET_HEADER: &[u8] = b"gAAAAA";

/// M4 安全红线：凭据材料表永不导入恢复，确保已撤销凭据永不复活。
const EXCLUDE_RESTORE_TABLES: &[&str] = &["vl_sessions", "api_tokens", "admin_tokens"];

/// 严格表名白名单（按外键依赖拓扑排序，家长表先于子表；`works` 自引用走两遍 upsert）。
const SAFE_RESTORE_TABLES: &[&str] = &[
    "vl_users",
    "sources",
    "base_sources",
    "source_libraries",
    "works",
    "external_ids",
    "episodes",
    "resource_versions",
    "resource_episode_links",
    "intake_records",
    "tombstones",
    "sync_runs",
    "sync_library_runs",
    "identity_review_queue",
    "audit_events",
    "legacy_import_map",
    "subscription_intents",
    "favorites",
    "collections",
    "collection_items",
    "watch_state",
    "watch_events",
    "poster_cache",
    "app_state",
    "work_source_membership",
    "user_mode_grants",
    "user_work_state",
    "user_episode_state",
    "favorite_suppressions",
    "playback_events",
    "user_work_projection",
    "sync_outbox",
    "playback_routing_logs",
    "av_work_meta",
    "av_work_identifiers",
    "file_fingerprints",
    "classification_decisions",
    "provider_request_hourly",
    "provider_circuit_state",
    "provider_line_status",
    "provider_line_hourly",
];

// ---------------------------------------------------------------------------
// 流式 FIPS 180-4 SHA-256（O(1) 内存校验 200MB+ JSONL `body_sha256` 与 .enc 文件哈希）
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

struct Sha256Stream {
    h: [u32; 8],
    buf: [u8; 64],
    buf_len: usize,
    total_len: u64,
}

impl Sha256Stream {
    fn new() -> Self {
        Self {
            h: [
                0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
            ],
            buf: [0u8; 64],
            buf_len: 0,
            total_len: 0,
        }
    }

    fn compress(h: &mut [u32; 8], block: &[u8; 64]) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                block[i * 4],
                block[i * 4 + 1],
                block[i * 4 + 2],
                block[i * 4 + 3],
            ]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = *h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(SHA256_K[i])
                .wrapping_add(w[i]);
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

    fn update(&mut self, mut data: &[u8]) {
        self.total_len = self.total_len.wrapping_add(data.len() as u64);
        if self.buf_len > 0 {
            let take = (64 - self.buf_len).min(data.len());
            self.buf[self.buf_len..self.buf_len + take].copy_from_slice(&data[..take]);
            self.buf_len += take;
            data = &data[take..];
            if self.buf_len == 64 {
                let blk = self.buf;
                Self::compress(&mut self.h, &blk);
                self.buf_len = 0;
            }
        }
        while data.len() >= 64 {
            let mut blk = [0u8; 64];
            blk.copy_from_slice(&data[..64]);
            Self::compress(&mut self.h, &blk);
            data = &data[64..];
        }
        if !data.is_empty() {
            self.buf[..data.len()].copy_from_slice(data);
            self.buf_len = data.len();
        }
    }

    fn finalize_hex(mut self) -> String {
        let bit_len = self.total_len.wrapping_mul(8);
        self.buf[self.buf_len] = 0x80;
        self.buf_len += 1;
        if self.buf_len > 56 {
            for b in &mut self.buf[self.buf_len..] {
                *b = 0;
            }
            let blk = self.buf;
            Self::compress(&mut self.h, &blk);
            self.buf_len = 0;
        }
        for b in &mut self.buf[self.buf_len..56] {
            *b = 0;
        }
        self.buf[56..64].copy_from_slice(&bit_len.to_be_bytes());
        let blk = self.buf;
        Self::compress(&mut self.h, &blk);

        let mut out = [0u8; 32];
        for i in 0..8 {
            out[i * 4..i * 4 + 4].copy_from_slice(&self.h[i].to_be_bytes());
        }
        hex_encode(&out)
    }
}

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/backups", get(list_backups))
        .route("/api/v1/backups/import", post(import_backup))
        .route("/api/v1/backups/:filename/download", get(download_backup))
        .route("/api/v1/backups/:filename/restore", post(restore_backup))
        .route("/api/v1/backups/:filename/verify", post(verify_backup))
        .route("/api/v1/identity/duplicates", get(identity_duplicates))
        .route("/api/v1/settings/backup/webdav/list", post(webdav_list_dir))
        .route("/api/v1/settings/backup/webdav/mkdir", post(webdav_mkdir))
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct WebDavBrowseReq {
    pub dest_id: String,
    #[serde(alias = "url")]
    pub target: String,
    pub username: String,
    pub password: String,
    #[serde(alias = "dir_name", alias = "folder")]
    pub name: String,
}

#[derive(Debug, Deserialize, Default)]
pub struct ImportBackupQuery {
    pub restore: Option<bool>,
}

#[derive(Debug, Deserialize, Default)]
pub struct RestoreBackupQuery {
    pub confirm: Option<bool>,
    pub reset_space_passwords: Option<bool>,
}

fn validate_backup_name_allow_enc(filename: &str) -> VlResult<String> {
    let safe_name = validate_backup_filename(filename, false)?;
    let lower = safe_name.to_ascii_lowercase();
    if !(lower.ends_with(".jsonl") || lower.ends_with(".jsonl.enc")) {
        return Err(VlError::BadRequest("invalid filename".into()));
    }
    Ok(safe_name)
}

#[cfg(unix)]
fn set_mode_0600(path: &FsPath) {
    use std::os::unix::fs::PermissionsExt;
    if let Err(e) = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600)) {
        warn!(path = %path.display(), error = %e, "设置备份文件权限 0o600 失败");
    }
}

#[cfg(not(unix))]
fn set_mode_0600(_path: &FsPath) {}

struct EncReport {
    size_bytes: u64,
    header_detected: bool,
    base64_chars_ok: bool,
    file_sha256: String,
}

async fn inspect_encrypted_file(path: &FsPath) -> VlResult<EncReport> {
    let meta = tokio::fs::metadata(path)
        .await
        .map_err(|e| VlError::Internal(format!("读取加密备份元信息失败: {e}")))?;
    let mut f = tokio::fs::File::open(path)
        .await
        .map_err(|e| VlError::Internal(format!("打开加密备份失败: {e}")))?;
    let mut hasher = Sha256Stream::new();
    let mut chunk = vec![0u8; 64 * 1024];
    let mut prefix = Vec::with_capacity(16);
    let mut base64_ok = true;

    loop {
        let n = f
            .read(&mut chunk)
            .await
            .map_err(|e| VlError::Internal(format!("流式读取加密备份失败: {e}")))?;
        if n == 0 {
            break;
        }
        let slice = &chunk[..n];
        hasher.update(slice);
        if prefix.len() < 16 {
            let need = (16 - prefix.len()).min(n);
            prefix.extend_from_slice(&slice[..need]);
        }
        if base64_ok {
            for &b in slice {
                let valid = b.is_ascii_alphanumeric()
                    || matches!(b, b'-' | b'_' | b'=' | b'\r' | b'\n' | b' ');
                if !valid {
                    base64_ok = false;
                    break;
                }
            }
        }
    }

    let trimmed_prefix: Vec<u8> = prefix
        .into_iter()
        .skip_while(|b| b.is_ascii_whitespace())
        .collect();
    let header_detected = trimmed_prefix.starts_with(FERNET_HEADER);
    Ok(EncReport {
        size_bytes: meta.len(),
        header_detected,
        base64_chars_ok: base64_ok,
        file_sha256: hasher.finalize_hex(),
    })
}

async fn peek_is_fernet(path: &FsPath) -> VlResult<bool> {
    let mut f = tokio::fs::File::open(path)
        .await
        .map_err(|e| VlError::Internal(format!("打开备份文件失败: {e}")))?;
    let mut buf = [0u8; 16];
    let n = f
        .read(&mut buf)
        .await
        .map_err(|e| VlError::Internal(format!("读取备份文件头失败: {e}")))?;
    let trimmed: Vec<u8> = buf[..n]
        .iter()
        .copied()
        .skip_while(|b| b.is_ascii_whitespace())
        .collect();
    Ok(trimmed.starts_with(FERNET_HEADER))
}

struct JsonlVerifyResult {
    is_full: bool,
    encrypted: bool,
    manifest: Option<Value>,
    table_counts: BTreeMap<String, i64>,
    total_lines: i64,
    total_rows: i64,
    body_sha256_computed: String,
    body_sha256_expected: String,
    checksum_ok: Option<bool>,
    counts_ok: Option<bool>,
    count_mismatches: Vec<Value>,
    report: Value,
}

async fn verify_jsonl_file(path: &FsPath) -> VlResult<JsonlVerifyResult> {
    if peek_is_fernet(path).await? {
        let enc = inspect_encrypted_file(path).await?;
        let ok = enc.header_detected && enc.size_bytes > 0 && enc.base64_chars_ok;
        let report = json!({
            "encrypted": true,
            "format": "fernet",
            "header_detected": enc.header_detected,
            "base64_chars_ok": enc.base64_chars_ok,
            "size_bytes": enc.size_bytes,
            "file_sha256": enc.file_sha256,
            "note": "检测到 Fernet 加密备份（gAAAAA），需使用原部署密钥解密后方可逐行校验 manifest 与恢复",
        });
        return Ok(JsonlVerifyResult {
            is_full: true,
            encrypted: true,
            manifest: None,
            table_counts: BTreeMap::new(),
            total_lines: 0,
            total_rows: 0,
            body_sha256_computed: String::new(),
            body_sha256_expected: String::new(),
            checksum_ok: if ok { Some(true) } else { Some(false) },
            counts_ok: None,
            count_mismatches: Vec::new(),
            report,
        });
    }

    let f = tokio::fs::File::open(path)
        .await
        .map_err(|e| VlError::Internal(format!("打开备份文件失败: {e}")))?;
    let mut lines = BufReader::new(f).lines();
    let mut is_full = false;
    let mut manifest: Option<Value> = None;
    let mut table_counts: BTreeMap<String, i64> = BTreeMap::new();
    let mut total_lines: i64 = 0;
    let mut total_rows: i64 = 0;
    let mut body_hasher = Sha256Stream::new();
    let mut has_body_line = false;

    while let Some(line) = lines
        .next_line()
        .await
        .map_err(|_| VlError::BadRequest("不是有效的 JSONL 备份（编码须 UTF-8）".into()))?
    {
        if line.trim().is_empty() {
            continue;
        }
        let line_no = total_lines + 1;
        let obj: Value = serde_json::from_str(&line)
            .map_err(|_| VlError::BadRequest(format!("第 {line_no} 行不是有效的 JSONL 对象")))?;
        if !obj.is_object() {
            return Err(VlError::BadRequest(format!(
                "第 {line_no} 行必须是 JSON 对象"
            )));
        }
        let kind = obj.get("kind").and_then(Value::as_str).unwrap_or("");
        if total_lines == 0 && kind == "full_manifest" {
            is_full = true;
            manifest = Some(obj);
            total_lines += 1;
            continue;
        }

        // 流式计算正文 sha256（与 Python `"\n".join(non_empty_lines[1:])` 字节级一致）
        if is_full {
            if has_body_line {
                body_hasher.update(b"\n");
            }
            body_hasher.update(line.as_bytes());
            has_body_line = true;
        }

        if is_full {
            let tbl = obj.get("table").and_then(Value::as_str).unwrap_or("").trim();
            if kind != "row" || tbl.is_empty() {
                return Err(VlError::BadRequest(format!(
                    "第 {line_no} 行全量备份格式无效（缺少 row/table）"
                )));
            }
            *table_counts.entry(tbl.to_string()).or_insert(0) += 1;
            total_rows += 1;
        } else {
            if !kind.is_empty() {
                *table_counts.entry(kind.to_string()).or_insert(0) += 1;
            }
            total_rows += 1;
        }
        total_lines += 1;
    }

    if total_lines == 0 {
        return Err(VlError::BadRequest("文件为空".into()));
    }
    if !is_full {
        let recognized = ["work", "collection", "tombstone", "app_state"]
            .iter()
            .any(|k| table_counts.contains_key(*k));
        if !recognized {
            return Err(VlError::BadRequest(
                "未识别为 Virtual Library 备份（便携快照或明文全量）".into(),
            ));
        }
    }

    let body_sha256_computed = if is_full {
        body_hasher.finalize_hex()
    } else {
        String::new()
    };

    let mut body_sha256_expected = String::new();
    let mut checksum_ok: Option<bool> = None;
    let mut counts_ok: Option<bool> = None;
    let mut count_mismatches = Vec::new();

    if let Some(ref mf) = manifest {
        if let Some(exp) = mf.get("body_sha256").and_then(Value::as_str) {
            body_sha256_expected = exp.trim().to_ascii_lowercase();
            checksum_ok = Some(body_sha256_computed.eq_ignore_ascii_case(&body_sha256_expected));
        } else {
            checksum_ok = Some(false);
        }

        let mut all_match = true;
        if let Some(exp_tables) = mf.get("tables").and_then(Value::as_object) {
            for (tbl, exp_v) in exp_tables {
                let expected = exp_v.as_i64().unwrap_or(-1);
                let actual = *table_counts.get(tbl).unwrap_or(&0);
                if actual != expected {
                    all_match = false;
                    count_mismatches.push(json!({
                        "table": tbl,
                        "expected": expected,
                        "actual": actual,
                    }));
                }
            }
            for (tbl, &actual) in &table_counts {
                if !exp_tables.contains_key(tbl) && actual > 0 {
                    all_match = false;
                    count_mismatches.push(json!({
                        "table": tbl,
                        "expected": 0,
                        "actual": actual,
                    }));
                }
            }
        }
        if let Some(exp_total) = mf.get("total_rows").and_then(Value::as_i64) {
            if exp_total != total_rows {
                all_match = false;
                count_mismatches.push(json!({
                    "table": "__total_rows__",
                    "expected": exp_total,
                    "actual": total_rows,
                }));
            }
        }
        counts_ok = Some(all_match);
    }

    let report = json!({
        "encrypted": false,
        "total_lines": total_lines,
        "total_rows": total_rows,
        "is_full": is_full,
        "manifest": manifest,
        "table_counts": table_counts,
        "body_sha256_computed": body_sha256_computed,
        "body_sha256_expected": body_sha256_expected,
        "checksum_ok": checksum_ok,
        "counts_ok": counts_ok,
        "count_mismatches": count_mismatches,
    });

    Ok(JsonlVerifyResult {
        is_full,
        encrypted: false,
        manifest,
        table_counts,
        total_lines,
        total_rows,
        body_sha256_computed,
        body_sha256_expected,
        checksum_ok,
        counts_ok,
        count_mismatches,
        report,
    })
}

async fn list_backups(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let mut entries_meta = Vec::new();
    if let Ok(mut rd) = tokio::fs::read_dir(&st.cfg.backup_dir).await {
        while let Ok(Some(entry)) = rd.next_entry().await {
            let name = entry.file_name().to_string_lossy().to_string();
            let is_jsonl = name.ends_with(".jsonl");
            let is_enc = name.starts_with("vl-full-") && name.ends_with(".jsonl.enc");
            if (!is_jsonl && !is_enc) || name.starts_with('.') {
                continue;
            }
            if let Ok(meta) = entry.metadata().await {
                if !meta.is_file() {
                    continue;
                }
                let mtime = meta.modified().ok().unwrap_or(UNIX_EPOCH);
                let dt: DateTime<Utc> = mtime.into();
                entries_meta.push((
                    mtime,
                    json!({
                        "name": name,
                        "size_bytes": meta.len(),
                        "modified_at": dt.to_rfc3339(),
                        "is_legacy": !(name.starts_with("vl-assets-") || name.starts_with("vl-full-")),
                        "kind": if name.starts_with("vl-full-") { "full" } else { "portable" },
                        "encrypted": is_enc,
                    }),
                ));
            }
        }
    }
    entries_meta.sort_by(|a, b| b.0.cmp(&a.0));
    let out: Vec<Value> = entries_meta.into_iter().map(|(_, v)| v).collect();
    Ok(Json(Value::Array(out)))
}

async fn download_backup(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(filename): Path<String>,
) -> Response {
    if let Err(e) = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await {
        return e.into_response();
    }
    let safe_name = match validate_backup_name_allow_enc(&filename) {
        Ok(n) => n,
        Err(e) => return e.into_response(),
    };
    let fp = match resolve_backup_path(&st.cfg.backup_dir, &safe_name) {
        Ok(p) => p,
        Err(e) => return e.into_response(),
    };
    let bytes = match tokio::fs::read(&fp).await {
        Ok(b) => b,
        Err(_) => return VlError::NotFound("backup not found".into()).into_response(),
    };

    let ct = if safe_name.to_ascii_lowercase().ends_with(".enc") {
        "application/octet-stream"
    } else {
        "application/x-ndjson"
    };
    let mut resp = (StatusCode::OK, bytes).into_response();
    resp.headers_mut()
        .insert(header::CONTENT_TYPE, HeaderValue::from_static(ct));
    if let Ok(cd) = HeaderValue::from_str(&format!("attachment; filename=\"{safe_name}\"")) {
        resp.headers_mut().insert(header::CONTENT_DISPOSITION, cd);
    }
    resp
}

async fn verify_backup(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(filename): Path<String>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let safe_name = validate_backup_name_allow_enc(&filename)?;
    let fp = resolve_backup_path(&st.cfg.backup_dir, &safe_name)?;

    // 显式识别 .enc 加密文件（Fernet 头 `gAAAAA`），绝不崩溃
    if safe_name.to_ascii_lowercase().ends_with(".enc") {
        let enc = inspect_encrypted_file(&fp).await?;
        let ok = enc.header_detected && enc.size_bytes > 0 && enc.base64_chars_ok;
        return Ok(Json(json!({
            "ok": ok,
            "file": safe_name,
            "encrypted": true,
            "format": if enc.header_detected { "fernet" } else { "unknown_encrypted" },
            "header_detected": enc.header_detected,
            "base64_chars_ok": enc.base64_chars_ok,
            "size_bytes": enc.size_bytes,
            "file_sha256": enc.file_sha256,
            "report": {
                "encrypted": true,
                "header_detected": enc.header_detected,
                "base64_chars_ok": enc.base64_chars_ok,
                "size_bytes": enc.size_bytes,
                "file_sha256": enc.file_sha256,
            },
            "note": if ok {
                "检测到 Fernet 加密全量备份（gAAAAA），文件格式与大小完整；需使用原部署密钥解密后方可核对 manifest"
            } else {
                "加密文件为空或未检测到合法 Fernet 头（gAAAAA）"
            },
        })));
    }

    let res = verify_jsonl_file(&fp).await?;
    if res.encrypted {
        return Ok(Json(json!({
            "ok": res.checksum_ok.unwrap_or(false),
            "file": safe_name,
            "encrypted": true,
            "report": res.report,
        })));
    }

    if !safe_name.starts_with("vl-full-") && !res.is_full {
        return Ok(Json(json!({
            "ok": false,
            "file": safe_name,
            "encrypted": false,
            "error": "便携快照无 manifest 校验，请用真全量备份演练",
            "report": res.report,
        })));
    }

    let checksum_ok = res.checksum_ok.unwrap_or(false);
    let counts_ok = res.counts_ok.unwrap_or(false);
    let ok = res.is_full && checksum_ok && counts_ok;
    let err_msg = if !res.is_full {
        Some("不是真全量备份（首行缺少 full_manifest）")
    } else if !checksum_ok {
        Some("manifest.body_sha256 校验和不符，文件可能损坏或被篡改")
    } else if !counts_ok {
        Some("表行数与 manifest 不符")
    } else {
        None
    };

    let mut out = json!({
        "ok": ok,
        "file": safe_name,
        "encrypted": false,
        "drill": true,
        "checksum_ok": checksum_ok,
        "counts_ok": counts_ok,
        "body_sha256_computed": res.body_sha256_computed,
        "body_sha256_expected": res.body_sha256_expected,
        "total_lines": res.total_lines,
        "total_rows": res.total_rows,
        "tables": res.table_counts,
        "count_mismatches": res.count_mismatches,
        "report": res.report,
    });
    if let Some(msg) = err_msg {
        out["error"] = json!(msg);
    }
    if let Some(ref mf) = res.manifest {
        out["app_version"] = mf.get("app_version").cloned().unwrap_or(Value::Null);
        out["schema_version"] = mf.get("schema_version").cloned().unwrap_or(Value::Null);
        out["created_at"] = mf.get("created_at").cloned().unwrap_or(Value::Null);
    }
    Ok(Json(out))
}

fn unwrap_backup_value(v: Value) -> Value {
    match v {
        Value::Object(map) => {
            if map.len() == 1 {
                if let Some(Value::String(s)) = map.get("__uuid__") {
                    return Value::String(s.clone());
                }
                if let Some(Value::String(s)) = map.get("__dt__") {
                    return Value::String(s.clone());
                }
            }
            let out: serde_json::Map<String, Value> = map
                .into_iter()
                .map(|(k, val)| (k, unwrap_backup_value(val)))
                .collect();
            Value::Object(out)
        }
        Value::Array(arr) => Value::Array(arr.into_iter().map(unwrap_backup_value).collect()),
        other => other,
    }
}

fn sanitize_app_state_row(data: &mut serde_json::Map<String, Value>) {
    // 对齐 v3.5.80：恢复旧全量备份时丢弃已废弃的 normal 全库分支
    if let Some(Value::Object(val_obj)) = data.get_mut("value") {
        if let Some(Value::Object(modes)) = val_obj.get_mut("modes") {
            modes.remove("normal");
            modes.remove("full");
        }
    }
}

fn is_valid_ident(name: &str) -> bool {
    let mut chars = name.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    if !(first.is_ascii_lowercase() || first == '_') {
        return false;
    }
    chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
}

async fn current_table_count(pool: &sqlx::PgPool, table: &str) -> Option<i64> {
    if !SAFE_RESTORE_TABLES.contains(&table) || !is_valid_ident(table) {
        return None;
    }
    let sql = format!("SELECT count(*)::bigint FROM \"{table}\"");
    sqlx::query_scalar::<_, i64>(&sql)
        .fetch_optional(pool)
        .await
        .ok()
        .flatten()
}

async fn execute_full_restore_tx(
    pool: &sqlx::PgPool,
    path: &FsPath,
    reset_space_passwords: bool,
) -> VlResult<(BTreeMap<String, i64>, i64, u64)> {
    let safe_set: HashSet<&str> = SAFE_RESTORE_TABLES.iter().copied().collect();
    let excl_set: HashSet<&str> = EXCLUDE_RESTORE_TABLES.iter().copied().collect();

    // 读入按表分组的记录（仅在 confirm=true 且已通过 SHA-256 与行数校验后执行）
    let f = tokio::fs::File::open(path)
        .await
        .map_err(|e| VlError::Internal(format!("打开备份文件失败: {e}")))?;
    let mut lines = BufReader::new(f).lines();
    let mut rows_by_table: HashMap<String, Vec<serde_json::Map<String, Value>>> = HashMap::new();
    let mut first = true;

    while let Some(line) = lines
        .next_line()
        .await
        .map_err(|_| VlError::BadRequest("读取备份失败（编码须 UTF-8）".into()))?
    {
        if line.trim().is_empty() {
            continue;
        }
        let obj: Value = serde_json::from_str(&line)
            .map_err(|_| VlError::BadRequest("备份包含非法 JSON 行".into()))?;
        if first {
            first = false;
            if obj.get("kind").and_then(Value::as_str) == Some("full_manifest") {
                continue;
            }
        }
        let tbl = obj.get("table").and_then(Value::as_str).unwrap_or("").trim();
        if excl_set.contains(tbl) {
            continue;
        }
        if !safe_set.contains(tbl) || !is_valid_ident(tbl) {
            return Err(VlError::BadRequest(format!(
                "备份含未允许恢复的表: {tbl}"
            )));
        }
        let Some(Value::Object(raw_data)) = obj.get("data") else {
            return Err(VlError::BadRequest(format!("表 {tbl} 含无效 data 字段")));
        };
        let mut clean_map = serde_json::Map::new();
        for (k, v) in raw_data {
            if !is_valid_ident(k) {
                return Err(VlError::BadRequest(format!("表 {tbl} 含非法列名: {k}")));
            }
            clean_map.insert(k.clone(), unwrap_backup_value(v.clone()));
        }
        if tbl == "app_state" {
            sanitize_app_state_row(&mut clean_map);
        }
        rows_by_table.entry(tbl.to_string()).or_default().push(clean_map);
    }

    let mut tx = pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启恢复事务失败: {e}")))?;

    let mut applied: BTreeMap<String, i64> = BTreeMap::new();
    let mut total_applied: i64 = 0;

    for &tbl in SAFE_RESTORE_TABLES {
        let Some(rows) = rows_by_table.get(tbl) else {
            continue;
        };
        if rows.is_empty() {
            continue;
        }
        let db_cols: Vec<(String,)> = sqlx::query_as(
            "SELECT column_name FROM information_schema.columns \
             WHERE table_schema = current_schema() AND table_name = $1 ORDER BY ordinal_position",
        )
        .bind(tbl)
        .fetch_all(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("读取表 {tbl} 列元数据失败: {e}")))?;
        let valid_cols: HashSet<String> = db_cols.into_iter().map(|(c,)| c).collect();
        if valid_cols.is_empty() {
            continue;
        }

        let pk_rows: Vec<(String,)> = sqlx::query_as(
            "SELECT kcu.column_name \
             FROM information_schema.table_constraints tc \
             JOIN information_schema.key_column_usage kcu \
               ON tc.constraint_name = kcu.constraint_name \
              AND tc.table_schema = kcu.table_schema \
             WHERE tc.constraint_type = 'PRIMARY KEY' \
               AND tc.table_schema = current_schema() \
               AND tc.table_name = $1 \
             ORDER BY kcu.ordinal_position",
        )
        .bind(tbl)
        .fetch_all(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("读取表 {tbl} 主键失败: {e}")))?;
        let pk_cols: Vec<String> = pk_rows.into_iter().map(|(c,)| c).collect();
        let pk_set: HashSet<&str> = pk_cols.iter().map(String::as_str).collect();

        let mut merged_backfill: Vec<(String, String)> = Vec::new();
        for row in rows {
            let mut row_val = row.clone();
            if tbl == "works" {
                if let (Some(Value::String(wid)), Some(Value::String(target))) = (
                    row_val.get("work_id").cloned(),
                    row_val.get("merged_into_work_id").cloned(),
                ) {
                    if !target.trim().is_empty() {
                        merged_backfill.push((wid, target));
                    }
                    row_val.insert("merged_into_work_id".into(), Value::Null);
                }
            }
            let cols: Vec<String> = row_val
                .keys()
                .filter(|k| valid_cols.contains(k.as_str()) && is_valid_ident(k))
                .cloned()
                .collect();
            if cols.is_empty() {
                continue;
            }
            let col_list = cols
                .iter()
                .map(|c| format!("\"{c}\""))
                .collect::<Vec<_>>()
                .join(", ");
            let sql = if !pk_cols.is_empty() {
                let pk_list = pk_cols
                    .iter()
                    .map(|c| format!("\"{c}\""))
                    .collect::<Vec<_>>()
                    .join(", ");
                let update_cols: Vec<String> = cols
                    .iter()
                    .filter(|c| !pk_set.contains(c.as_str()))
                    .map(|c| format!("\"{c}\" = EXCLUDED.\"{c}\""))
                    .collect();
                if update_cols.is_empty() {
                    format!(
                        "INSERT INTO \"{tbl}\" ({col_list}) \
                         SELECT {col_list} FROM jsonb_populate_record(NULL::\"{tbl}\", $1::jsonb) \
                         ON CONFLICT ({pk_list}) DO NOTHING"
                    )
                } else {
                    let set_clause = update_cols.join(", ");
                    format!(
                        "INSERT INTO \"{tbl}\" ({col_list}) \
                         SELECT {col_list} FROM jsonb_populate_record(NULL::\"{tbl}\", $1::jsonb) \
                         ON CONFLICT ({pk_list}) DO UPDATE SET {set_clause}"
                    )
                }
            } else {
                format!(
                    "INSERT INTO \"{tbl}\" ({col_list}) \
                     SELECT {col_list} FROM jsonb_populate_record(NULL::\"{tbl}\", $1::jsonb)"
                )
            };

            let payload = Value::Object(row_val);
            sqlx::query(&sql)
                .bind(payload)
                .execute(&mut *tx)
                .await
                .map_err(|e| {
                    VlError::Db(format!("恢复失败已整笔回滚（表 {tbl}）: {e}"))
                })?;
        }

        // P0-4 自引用外键两遍恢复：回填 works.merged_into_work_id
        if tbl == "works" && !merged_backfill.is_empty() {
            for (wid, target) in merged_backfill {
                sqlx::query(
                    "UPDATE works SET merged_into_work_id = $1::uuid WHERE work_id = $2::uuid",
                )
                .bind(&target)
                .bind(&wid)
                .execute(&mut *tx)
                .await
                .map_err(|e| {
                    VlError::Db(format!("恢复失败已整笔回滚（回填 works 合并指针）: {e}"))
                })?;
            }
        }

        let cnt = rows.len() as i64;
        applied.insert(tbl.to_string(), cnt);
        total_applied += cnt;
    }

    // V3.1 安全重置（P0-3）：提升权限版本，杜绝旧已撤销授权复活
    if reset_space_passwords {
        let _ = sqlx::query(
            "UPDATE user_mode_grants SET space_permission_version = COALESCE(space_permission_version, 1) + 1, \
             space_password_hash = NULL, updated_at = NOW()",
        )
        .execute(&mut *tx)
        .await;
    } else {
        let _ = sqlx::query(
            "UPDATE user_mode_grants SET space_permission_version = COALESCE(space_permission_version, 1) + 1, \
             updated_at = NOW()",
        )
        .execute(&mut *tx)
        .await;
    }

    // P1-11：强制保持 Porn 源禁用状态
    let porn_disabled = sqlx::query(
        "UPDATE sources SET enabled = FALSE, updated_at = NOW() \
         WHERE enabled = TRUE AND (lower(name) LIKE '%porn%' OR lower(kind) LIKE '%porn%')",
    )
    .execute(&mut *tx)
    .await
    .map(|r| r.rows_affected())
    .unwrap_or(0);

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交恢复事务失败（已回滚）: {e}")))?;

    Ok((applied, total_applied, porn_disabled))
}

async fn restore_backup(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(filename): Path<String>,
    Query(q): Query<RestoreBackupQuery>,
    body_bytes: Bytes,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let safe_name = validate_backup_name_allow_enc(&filename)?;
    let fp = resolve_backup_path(&st.cfg.backup_dir, &safe_name)?;

    // 允许从 query `?confirm=true` 或可选 JSON body `{ "confirm": true }` 读取确认标记
    let body_json: Value = if body_bytes.is_empty() {
        Value::Null
    } else {
        serde_json::from_slice(&body_bytes).unwrap_or(Value::Null)
    };
    let confirmed = q.confirm.unwrap_or(false)
        || body_json
            .get("confirm")
            .and_then(Value::as_bool)
            .unwrap_or(false);
    let reset_space_passwords = q
        .reset_space_passwords
        .or_else(|| {
            body_json
                .get("reset_space_passwords")
                .and_then(Value::as_bool)
        })
        .unwrap_or(true);

    // 显式识别 .enc 加密文件，绝不崩溃也不写入数据库
    if safe_name.to_ascii_lowercase().ends_with(".enc") || peek_is_fernet(&fp).await? {
        let enc = inspect_encrypted_file(&fp).await?;
        return Ok(Json(json!({
            "ok": false,
            "dry_run": true,
            "confirm_required": true,
            "encrypted": true,
            "file": safe_name,
            "size_bytes": enc.size_bytes,
            "header_detected": enc.header_detected,
            "file_sha256": enc.file_sha256,
            "error": "检测到 Fernet 加密备份（gAAAAA），暂不支持在 Rust 端自动解密恢复；请先用原部署密钥解密为 .jsonl 后再预检恢复",
        })));
    }

    let res = verify_jsonl_file(&fp).await?;
    let checksum_ok = res.checksum_ok.unwrap_or(!res.is_full);
    let counts_ok = res.counts_ok.unwrap_or(!res.is_full);

    // 构造严格的 dry-run 预检摘要（统计将影响的记录数与当前库行数对比）
    let mut per_table_summary = serde_json::Map::new();
    let mut will_affect_rows: i64 = 0;
    let mut skipped_excluded_tables = Vec::new();
    let mut unrecognized_tables = Vec::new();

    for (tbl, &backup_rows) in &res.table_counts {
        if EXCLUDE_RESTORE_TABLES.contains(&tbl.as_str()) {
            skipped_excluded_tables.push(tbl.clone());
            continue;
        }
        if res.is_full && !SAFE_RESTORE_TABLES.contains(&tbl.as_str()) {
            unrecognized_tables.push(tbl.clone());
            continue;
        }
        let current_rows = if res.is_full {
            current_table_count(&st.pool, tbl).await
        } else {
            None
        };
        will_affect_rows += backup_rows;
        per_table_summary.insert(
            tbl.clone(),
            json!({
                "backup_rows": backup_rows,
                "current_rows": current_rows,
            }),
        );
    }

    let preflight = json!({
        "will_affect_rows": will_affect_rows,
        "total_lines": res.total_lines,
        "table_count": per_table_summary.len(),
        "per_table": Value::Object(per_table_summary),
        "checksum_ok": res.checksum_ok,
        "counts_ok": res.counts_ok,
        "count_mismatches": res.count_mismatches,
        "excluded_tables": EXCLUDE_RESTORE_TABLES,
        "skipped_excluded_tables": skipped_excluded_tables,
        "unrecognized_tables": unrecognized_tables,
        "reset_space_passwords": reset_space_passwords,
    });

    if res.is_full && (!checksum_ok || !counts_ok || !unrecognized_tables.is_empty()) {
        return Ok(Json(json!({
            "ok": false,
            "dry_run": true,
            "confirm_required": true,
            "file": safe_name,
            "kind": "full",
            "preflight": preflight,
            "error": "全量备份完整性校验未通过（校验和/行数/表名白名单），已拒绝写入数据库",
        })));
    }

    // 强制 dry-run 保护：未显式传入 confirm=true 绝不执行事务回写！
    if !confirmed {
        return Ok(Json(json!({
            "ok": true,
            "dry_run": true,
            "confirm_required": true,
            "file": safe_name,
            "kind": if res.is_full { "full" } else { "portable" },
            "preflight": preflight,
            "message": format!(
                "已完成恢复预检（未修改数据库）：预计影响 {will_affect_rows} 条记录。如确认执行恢复，请携带 confirm=true 重新提交"
            ),
        })));
    }

    if !res.is_full {
        return Ok(Json(json!({
            "ok": false,
            "dry_run": true,
            "confirm_required": false,
            "file": safe_name,
            "kind": "portable",
            "preflight": preflight,
            "pending_connector": true,
            "error": "便携快照增量合并恢复器待接通；全量备份（vl-full-*.jsonl）已支持单事务原子恢复",
        })));
    }

    let (applied, total_applied, porn_disabled) =
        execute_full_restore_tx(&st.pool, &fp, reset_space_passwords).await?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "dry_run": false,
        "atomic": true,
        "file": safe_name,
        "kind": "full",
        "preflight": preflight,
        "tables": applied,
        "total_rows": total_applied,
        "porn_sources_enforced_disabled": porn_disabled,
        "app_version": res.manifest.as_ref().and_then(|m| m.get("app_version")).cloned().unwrap_or(Value::Null),
    })))
}

async fn identity_duplicates(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    // 只报告不删不合并（ARCH-04 / SYNC-04）
    let tmdb_dups: Vec<(String, String, i64, Vec<Uuid>)> = sqlx::query_as(
        "SELECT media_type, tmdb_id, count(*)::bigint AS cnt, array_agg(work_id) AS work_ids \
         FROM works \
         WHERE merged_into_work_id IS NULL AND COALESCE(tmdb_id, '') <> '' \
         GROUP BY media_type, tmdb_id \
         HAVING count(*) > 1 \
         ORDER BY cnt DESC LIMIT 100",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("扫描 TMDB 重复身份失败: {e}")))?;

    let av_dups: Vec<(String, i64, Vec<Uuid>)> = sqlx::query_as(
        "SELECT upper(am.canonical_code) AS code, count(*)::bigint AS cnt, array_agg(am.work_id) AS work_ids \
         FROM av_work_meta am JOIN works w ON w.work_id = am.work_id \
         WHERE w.merged_into_work_id IS NULL \
           AND COALESCE(am.canonical_code, '') <> '' \
           AND am.canonical_code NOT LIKE 'EPISODIC:%' \
         GROUP BY upper(am.canonical_code) \
         HAVING count(*) > 1 \
         ORDER BY cnt DESC LIMIT 100",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("扫描 AV 重复番号失败: {e}")))?;

    let tmdb_list: Vec<Value> = tmdb_dups
        .into_iter()
        .map(|(mt, tid, cnt, wids)| {
            json!({
                "media_type": mt,
                "tmdb_id": tid,
                "count": cnt,
                "work_ids": wids.into_iter().map(|u| u.to_string()).collect::<Vec<_>>(),
            })
        })
        .collect();
    let av_list: Vec<Value> = av_dups
        .into_iter()
        .map(|(code, cnt, wids)| {
            json!({
                "canonical_code": code,
                "count": cnt,
                "work_ids": wids.into_iter().map(|u| u.to_string()).collect::<Vec<_>>(),
            })
        })
        .collect();

    Ok(Json(json!({
        "ok": true,
        "tmdb_duplicate_groups": tmdb_list.len(),
        "av_duplicate_groups": av_list.len(),
        "tmdb_duplicates": tmdb_list,
        "av_duplicates": av_list,
    })))
}

async fn import_backup(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<ImportBackupQuery>,
    mut multipart: Multipart,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let restore = q.restore.unwrap_or(false);

    tokio::fs::create_dir_all(&st.cfg.backup_dir)
        .await
        .map_err(|e| VlError::Internal(format!("创建备份目录失败: {e}")))?;

    let mut uploaded: Option<(String, std::path::PathBuf, u64)> = None;
    while let Some(mut field) = multipart
        .next_field()
        .await
        .map_err(|e| VlError::BadRequest(format!("解析上传文件失败: {e}")))?
    {
        if field.name() != Some("file") && uploaded.is_some() {
            continue;
        }
        let raw_name = field
            .file_name()
            .unwrap_or("")
            .rsplit(['/', '\\'])
            .next()
            .unwrap_or("")
            .to_string();
        if !raw_name.to_ascii_lowercase().ends_with(".jsonl") {
            return Err(VlError::BadRequest(
                "只支持 .jsonl 备份文件（便携快照或明文全量）".into(),
            ));
        }
        let safe: String = raw_name
            .chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-') {
                    c
                } else {
                    '_'
                }
            })
            .collect();
        let tmp_name = format!(".vl-import-{}.tmp.jsonl", random_token_hex(false));
        let tmp_path = st.cfg.backup_dir.join(&tmp_name);
        let mut f = tokio::fs::File::create(&tmp_path)
            .await
            .map_err(|e| VlError::Internal(format!("创建临时上传文件失败: {e}")))?;
        // 上传落盘即刻收紧权限为 0o600（防多用户/容器同组读到敏感数据）
        set_mode_0600(&tmp_path);

        let mut size: u64 = 0;
        let write_res: VlResult<()> = async {
            while let Some(chunk) = field
                .chunk()
                .await
                .map_err(|e| VlError::BadRequest(format!("读取上传分块失败: {e}")))?
            {
                size = size.saturating_add(chunk.len() as u64);
                if size > MAX_UPLOAD_BYTES {
                    return Err(VlError::BadRequest("文件超过 200MB 上限".into()));
                }
                f.write_all(&chunk)
                    .await
                    .map_err(|e| VlError::Internal(format!("写入临时文件失败: {e}")))?;
            }
            f.flush()
                .await
                .map_err(|e| VlError::Internal(format!("刷盘临时文件失败: {e}")))?;
            Ok(())
        }
        .await;

        if let Err(err) = write_res {
            let _ = tokio::fs::remove_file(&tmp_path).await;
            return Err(err);
        }
        if size == 0 {
            let _ = tokio::fs::remove_file(&tmp_path).await;
            return Err(VlError::BadRequest("文件为空".into()));
        }
        uploaded = Some((safe, tmp_path, size));
        break;
    }

    let Some((safe, tmp_path, size)) = uploaded else {
        return Err(VlError::BadRequest("缺少上传字段 file".into()));
    };

    let res = match verify_jsonl_file(&tmp_path).await {
        Ok(v) => v,
        Err(e) => {
            let _ = tokio::fs::remove_file(&tmp_path).await;
            return Err(e);
        }
    };

    if res.encrypted {
        let _ = tokio::fs::remove_file(&tmp_path).await;
        return Err(VlError::BadRequest(
            "检测到 Fernet 加密内容（gAAAAA），请先解密为明文 .jsonl 再导入".into(),
        ));
    }

    if res.is_full && (!res.checksum_ok.unwrap_or(false) || !res.counts_ok.unwrap_or(false)) {
        let _ = tokio::fs::remove_file(&tmp_path).await;
        return Err(VlError::BadRequest(
            "全量备份 manifest 校验和或行数校验失败，未覆盖已有备份".into(),
        ));
    }

    let ts = Utc::now().format("%Y%m%d-%H%M%S");
    let dest_name = if safe.starts_with("vl-full-") && safe.ends_with(".jsonl") {
        safe
    } else {
        format!("vl-import-{ts}-{}-{safe}", &random_token_hex(false)[..6])
    };
    let dest_path = st.cfg.backup_dir.join(&dest_name);
    if let Err(e) = tokio::fs::rename(&tmp_path, &dest_path).await {
        let _ = tokio::fs::remove_file(&tmp_path).await;
        return Err(VlError::Internal(format!("落盘备份文件失败: {e}")));
    }
    // 原子替换后再显式加固一次权限 0o600
    set_mode_0600(&dest_path);

    Ok(Json(json!({
        "ok": true,
        "file": dest_name,
        "size_bytes": size,
        "mode": "0600",
        "kind": if res.is_full { "full" } else { "portable" },
        "verified": res.report,
        "restore_requested": restore,
        "confirm_required": restore,
        "detail": if restore {
            "备份已校验并按 0600 权限安全落盘；为防止误覆盖，请再调用 /restore?confirm=true 确认执行恢复"
        } else {
            "备份已校验并按 0600 权限安全落盘"
        },
    })))
}

// ---------------------------------------------------------------------------
// WebDAV 目录浏览与新建文件夹（PROPFIND Depth: 1 / MKCOL，绝不记录密码）
// ---------------------------------------------------------------------------

const WEBDAV_PROPFIND_BODY: &str = r#"<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:"><d:prop><d:displayname/><d:resourcetype/><d:getcontentlength/></d:prop></d:propfind>"#;

async fn resolve_webdav_creds(
    pool: &sqlx::PgPool,
    secret_dir: &std::path::Path,
    body: &WebDavBrowseReq,
) -> VlResult<(reqwest::Url, String, String, bool)> {
    let mut target = body.target.trim().to_string();
    let mut username = body.username.trim().to_string();
    let mut password = body.password.clone();
    let mut has_encrypted_only = false;

    let dest_id = body.dest_id.trim();
    if !dest_id.is_empty() && (target.is_empty() || username.is_empty() || password.is_empty()) {
        if let Some(cfg) = get_state(pool, "backup_settings").await? {
            if let Some(dests) = cfg.get("destinations").and_then(Value::as_array) {
                for d in dests {
                    let did = d.get("id").and_then(Value::as_str).unwrap_or("").trim();
                    let dtype = d.get("type").and_then(Value::as_str).unwrap_or("").trim();
                    if did == dest_id && dtype == "webdav" {
                        if target.is_empty() {
                            target = d
                                .get("target")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .trim()
                                .to_string();
                        }
                        if username.is_empty() {
                            username = d
                                .get("username")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .trim()
                                .to_string();
                        }
                        if password.is_empty() {
                            if let Some(pw) = d
                                .get("password")
                                .and_then(Value::as_str)
                                .filter(|s| !s.is_empty())
                            {
                                password = vl_core::vault::decrypt_value(Some(secret_dir), pw);
                            } else if let Some(enc) = d
                                .get("password_enc")
                                .and_then(Value::as_str)
                                .filter(|s| !s.trim().is_empty())
                            {
                                let dec = vl_core::vault::decrypt_value(Some(secret_dir), enc);
                                if !dec.is_empty() {
                                    password = dec;
                                } else {
                                    has_encrypted_only = true;
                                }
                            }
                        }
                        break;
                    }
                }
            }
        }
    }

    if target.is_empty() {
        return Err(VlError::BadRequest("先填 WebDAV 地址再选择目录".into()));
    }
    let validated = validate_upstream_url(&target)
        .map_err(|e| VlError::BadRequest(format!("WebDAV 地址无效：{e}")))?;
    let norm_str = format!("{}/", validated.as_str().trim_end_matches('/'));
    let norm_url = reqwest::Url::parse(&norm_str)
        .map_err(|e| VlError::BadRequest(format!("WebDAV 地址格式错误：{e}")))?;
    Ok((norm_url, username, password, has_encrypted_only))
}

fn webdav_client() -> VlResult<reqwest::Client> {
    reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(15))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|e| VlError::Internal(format!("初始化 WebDAV HTTP 客户端失败: {e}")))
}

fn webdav_parent_url(url: &reqwest::Url) -> Option<String> {
    let trimmed = url.path().trim_end_matches('/');
    if trimmed.is_empty() {
        return None;
    }
    let parent_path = match trimmed.rsplit_once('/') {
        Some((prefix, _)) => format!("{prefix}/"),
        None => "/".to_string(),
    };
    let mut parent = url.clone();
    parent.set_path(&parent_path);
    parent.set_query(None);
    parent.set_fragment(None);
    Some(parent.to_string())
}

fn same_origin(a: &reqwest::Url, b: &reqwest::Url) -> bool {
    a.scheme().eq_ignore_ascii_case(b.scheme())
        && a.host_str().map(|h| h.to_ascii_lowercase()) == b.host_str().map(|h| h.to_ascii_lowercase())
        && a.port_or_known_default() == b.port_or_known_default()
}

fn xml_unescape(raw: &str) -> String {
    let mut s = raw.trim().to_string();
    if let Some(inner) = s.strip_prefix("<![CDATA[").and_then(|v| v.strip_suffix("]]>")) {
        return inner.to_string();
    }
    s = s
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&apos;", "'")
        .replace("&amp;", "&");
    s
}

fn percent_decode_utf8(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            let h1 = (bytes[i + 1] as char).to_digit(16);
            let h2 = (bytes[i + 2] as char).to_digit(16);
            if let (Some(a), Some(b)) = (h1, h2) {
                out.push(((a << 4) | b) as u8);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn extract_xml_blocks<'a>(xml: &'a str, local_name: &str) -> Vec<&'a str> {
    let lower = xml.to_ascii_lowercase();
    let bytes = lower.as_bytes();
    let target = local_name.to_ascii_lowercase();
    let mut blocks = Vec::new();
    let mut pos = 0;

    while pos < bytes.len() {
        let Some(lt_rel) = lower[pos..].find('<') else {
            break;
        };
        let lt = pos + lt_rel;
        if lt + 1 >= bytes.len() {
            break;
        }
        // 跳过注释 / 声明 / 结束标签
        let next_b = bytes[lt + 1];
        if matches!(next_b, b'/' | b'!' | b'?') {
            pos = lt + 1;
            continue;
        }
        let Some(gt_rel) = lower[lt..].find('>') else {
            break;
        };
        let gt = lt + gt_rel;
        let open_tag = &lower[lt + 1..gt];
        let is_self_closing = open_tag.trim_end().ends_with('/');
        let tag_token = open_tag
            .split(|c: char| c.is_ascii_whitespace() || c == '/')
            .next()
            .unwrap_or("");
        let tag_local = tag_token.rsplit(':').next().unwrap_or(tag_token);
        if tag_local == target {
            if is_self_closing {
                blocks.push("");
                pos = gt + 1;
                continue;
            }
            // 查找匹配的关闭标签 `</...:local_name>` 或 `</local_name>`
            let content_start = gt + 1;
            let mut scan = content_start;
            let mut found_end = None;
            while scan < bytes.len() {
                let Some(c_rel) = lower[scan..].find("</") else {
                    break;
                };
                let c_start = scan + c_rel;
                let Some(c_gt_rel) = lower[c_start..].find('>') else {
                    break;
                };
                let c_gt = c_start + c_gt_rel;
                let close_token = lower[c_start + 2..c_gt].trim();
                let close_local = close_token.rsplit(':').next().unwrap_or(close_token);
                if close_local == target {
                    found_end = Some((c_start, c_gt + 1));
                    break;
                }
                scan = c_gt + 1;
            }
            if let Some((end_idx, after_close)) = found_end {
                blocks.push(&xml[content_start..end_idx]);
                pos = after_close;
                continue;
            }
        }
        pos = gt + 1;
    }
    blocks
}

fn has_xml_tag(xml: &str, local_name: &str) -> bool {
    let lower = xml.to_ascii_lowercase();
    let target = local_name.to_ascii_lowercase();
    let mut pos = 0;
    while let Some(lt_rel) = lower[pos..].find('<') {
        let lt = pos + lt_rel;
        if lt + 1 >= lower.len() {
            break;
        }
        let next_b = lower.as_bytes()[lt + 1];
        if matches!(next_b, b'/' | b'!' | b'?') {
            pos = lt + 1;
            continue;
        }
        let Some(gt_rel) = lower[lt..].find('>') else {
            break;
        };
        let gt = lt + gt_rel;
        let tag_token = lower[lt + 1..gt]
            .split(|c: char| c.is_ascii_whitespace() || c == '/')
            .next()
            .unwrap_or("");
        let tag_local = tag_token.rsplit(':').next().unwrap_or(tag_token);
        if tag_local == target {
            return true;
        }
        pos = gt + 1;
    }
    false
}

fn parse_webdav_propfind(xml_text: &str, current_url: &reqwest::Url) -> Vec<Value> {
    let cur_trimmed = current_url.as_str().trim_end_matches('/');
    let mut seen: HashSet<String> = HashSet::new();
    let mut entries: Vec<(bool, String, Value)> = Vec::new();

    for block in extract_xml_blocks(xml_text, "response") {
        let href = extract_xml_blocks(block, "href")
            .into_iter()
            .next()
            .map(xml_unescape)
            .unwrap_or_default();
        if href.is_empty() {
            continue;
        }
        let Ok(mut abs_url) = current_url.join(&href) else {
            continue;
        };
        if !same_origin(current_url, &abs_url) {
            continue;
        }
        if abs_url.as_str().trim_end_matches('/') == cur_trimmed {
            continue;
        }
        let is_dir = has_xml_tag(block, "collection");
        if is_dir && !abs_url.as_str().ends_with('/') {
            let with_slash = format!("{}/", abs_url.as_str());
            if let Ok(u) = reqwest::Url::parse(&with_slash) {
                abs_url = u;
            }
        }
        let abs_str = abs_url.to_string();
        if !seen.insert(abs_str.clone()) {
            continue;
        }
        let display = extract_xml_blocks(block, "displayname")
            .into_iter()
            .next()
            .map(xml_unescape)
            .unwrap_or_default();
        let name = if !display.is_empty() {
            display
        } else {
            let seg = abs_url
                .path()
                .trim_end_matches('/')
                .rsplit('/')
                .next()
                .unwrap_or("");
            percent_decode_utf8(seg)
        };
        if name.trim().is_empty() {
            continue;
        }
        let size_bytes: Option<i64> = extract_xml_blocks(block, "getcontentlength")
            .into_iter()
            .next()
            .map(xml_unescape)
            .and_then(|s| s.trim().parse::<i64>().ok());

        let sort_name = name.to_ascii_lowercase();
        entries.push((
            !is_dir,
            sort_name,
            json!({
                "name": name,
                "url": abs_str,
                "is_dir": is_dir,
                "size_bytes": size_bytes,
            }),
        ));
    }

    entries.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    entries.into_iter().map(|(_, _, v)| v).collect()
}

fn map_webdav_status_err(status: u16, action: &str, has_encrypted_only: bool) -> VlError {
    match status {
        401 => {
            if has_encrypted_only {
                VlError::BadRequest("账号或密码不对（HTTP 401）；已存密码为加密格式，请重新填写密码后重试".into())
            } else {
                VlError::BadRequest("账号或密码不对（HTTP 401）".into())
            }
        }
        403 => VlError::BadRequest("无权限访问该目录（HTTP 403）".into()),
        404 => VlError::BadRequest("目录不存在（HTTP 404）：检查地址路径，或先新建文件夹".into()),
        code => VlError::BadRequest(format!("{action}失败 HTTP {code}")),
    }
}

fn map_webdav_req_err(err: &reqwest::Error) -> VlError {
    if err.is_timeout() {
        return VlError::BadRequest("连接或请求超时：地址/端口不通，或 WebDAV 服务无响应".into());
    }
    let msg = err.to_string().to_ascii_lowercase();
    if msg.contains("certificate") || msg.contains("ssl") || msg.contains("tls") {
        return VlError::BadRequest("SSL 证书错误：多半是自签名证书，改用 http 地址或换有效证书".into());
    }
    VlError::BadRequest("连不上：地址/端口不通，或 WebDAV 服务未开启".into())
}

async fn webdav_list_dir(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<WebDavBrowseReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (mut cur_url, username, password, has_encrypted_only) =
        resolve_webdav_creds(&st.pool, &st.cfg.secret_dir, &body).await?;
    let client = webdav_client()?;
    let method = reqwest::Method::from_bytes(b"PROPFIND")
        .map_err(|e| VlError::Internal(format!("构造 PROPFIND 方法失败: {e}")))?;

    let mut resp_opt = None;
    for _hop in 0..3 {
        let mut req = client
            .request(method.clone(), cur_url.clone())
            .header("Depth", "1")
            .header("Content-Type", "application/xml; charset=utf-8")
            .body(WEBDAV_PROPFIND_BODY);
        if !username.is_empty() {
            req = req.basic_auth(&username, Some(&password));
        }
        let resp = req.send().await.map_err(|e| map_webdav_req_err(&e))?;
        let status = resp.status().as_u16();
        if matches!(status, 301 | 302 | 307 | 308) {
            let loc = resp
                .headers()
                .get(reqwest::header::LOCATION)
                .and_then(|v| v.to_str().ok())
                .unwrap_or("");
            if !loc.is_empty() {
                if let Ok(nxt) = cur_url.join(loc) {
                    if same_origin(&cur_url, &nxt) {
                        let norm = format!("{}/", nxt.as_str().trim_end_matches('/'));
                        if let Ok(u) = reqwest::Url::parse(&norm) {
                            cur_url = u;
                            continue;
                        }
                    }
                }
            }
            return Err(VlError::BadRequest("WebDAV 目录重定向到站外，已拒绝".into()));
        }
        resp_opt = Some(resp);
        break;
    }

    let Some(resp) = resp_opt else {
        return Err(VlError::BadRequest("WebDAV 重定向次数过多".into()));
    };
    let status = resp.status().as_u16();
    if !matches!(status, 200 | 207) {
        return Err(map_webdav_status_err(status, "列目录", has_encrypted_only));
    }
    let text = resp
        .text()
        .await
        .map_err(|_| VlError::BadRequest("读取 WebDAV 响应失败".into()))?;
    if !text.contains('<') {
        return Err(VlError::BadRequest(
            "WebDAV 返回内容无法解析：确认地址是 WebDAV 入口".into(),
        ));
    }
    let entries = parse_webdav_propfind(&text, &cur_url);
    Ok(Json(json!({
        "ok": true,
        "url": cur_url.as_str(),
        "parent_url": webdav_parent_url(&cur_url),
        "entries": entries,
    })))
}

async fn webdav_mkdir(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<WebDavBrowseReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (cur_url, username, password, has_encrypted_only) =
        resolve_webdav_creds(&st.pool, &st.cfg.secret_dir, &body).await?;

    let folder = body.name.trim();
    if folder.is_empty()
        || matches!(folder, "." | "..")
        || folder.contains('/')
        || folder.contains('\\')
        || folder.contains('\0')
    {
        return Err(VlError::BadRequest(
            "文件夹名不能为空，且不能含 / 或 \\".into(),
        ));
    }
    if folder.chars().count() > 100 {
        return Err(VlError::BadRequest("文件夹名太长（最多 100 字）".into()));
    }

    let encoded = url_encode(folder);
    let target_str = format!("{}{encoded}/", cur_url.as_str());
    let target_url = reqwest::Url::parse(&target_str)
        .map_err(|e| VlError::BadRequest(format!("构造目标目录 URL 失败：{e}")))?;

    let client = webdav_client()?;
    let method = reqwest::Method::from_bytes(b"MKCOL")
        .map_err(|e| VlError::Internal(format!("构造 MKCOL 方法失败: {e}")))?;
    let mut req = client.request(method, target_url.clone());
    if !username.is_empty() {
        req = req.basic_auth(&username, Some(&password));
    }
    let resp = req.send().await.map_err(|e| map_webdav_req_err(&e))?;
    let status = resp.status().as_u16();
    let created = match status {
        200 | 201 | 204 => true,
        405 => false, // 多数 WebDAV 对已存在目录回 405
        code => return Err(map_webdav_status_err(code, "新建文件夹", has_encrypted_only)),
    };

    Ok(Json(json!({
        "ok": true,
        "url": target_url.as_str(),
        "path": target_url.path(),
        "name": folder,
        "created": created,
    })))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ext::common::sha256_hex;

    #[test]
    fn streaming_sha256_matches_oneshot() {
        let mut s = Sha256Stream::new();
        s.update(b"abc");
        assert_eq!(s.finalize_hex(), sha256_hex(b"abc"));

        let mut s2 = Sha256Stream::new();
        s2.update(b"line1");
        s2.update(b"\n");
        s2.update(b"line2");
        assert_eq!(s2.finalize_hex(), sha256_hex(b"line1\nline2"));

        let long = vec![b'x'; 200];
        let mut s3 = Sha256Stream::new();
        for chunk in long.chunks(17) {
            s3.update(chunk);
        }
        assert_eq!(s3.finalize_hex(), sha256_hex(&long));
    }
}
