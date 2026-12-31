use std::env;
use std::path::PathBuf;

pub const VERSION: &str = "3.6.3";
pub const SCHEMA_VERSION: i32 = 6;
pub const SOURCE_NAME_PRIMARY: &str = "TheOne（New）";

/// 应用全局配置：仅从环境变量读取密钥，绝不硬编码或日志打印。
#[derive(Debug, Clone)]
pub struct AppConfig {
    pub bind_addr: String,
    pub database_url: String,
    pub db_max_connections: u32,
    pub api_token: String,
    pub emby_server_name: String,
    pub emby_username: String,
    pub emby_password: String,
    pub emby_new_host: String,
    pub emby_new_apikey: String,
    pub virtual_media_source: bool,
    pub mount_lan_host: String,
    pub mount_tailscale_host: String,
    pub poster_dir: PathBuf,
    pub backup_dir: PathBuf,
    pub secret_dir: PathBuf,
    pub static_dir: PathBuf,
    pub emby_webhook_secret_file: PathBuf,
    pub sync_interval_hours: u64,
    pub mp_base_url: String,
    pub mp_api_token: String,
    pub mp_sync_interval_minutes: u64,
    pub tmdb_api_key: String,
    pub trusted_cidrs: Vec<String>,
    /// 仅当直连 TCP Peer 属于此可信反代网段时，才采信 `X-Real-IP` / `X-Forwarded-For`（默认仅回环，防公网伪造）。
    pub trusted_proxy_cidrs: Vec<String>,
}

impl AppConfig {
    pub fn from_env() -> Self {
        let raw_db = env::var("DATABASE_URL")
            .unwrap_or_else(|_| "postgresql://vlib:vlib@127.0.0.1:5432/virtual_library".to_string());
        let database_url = normalize_pg_url(&raw_db);

        let trusted_cidrs = env::var("VL_TRUSTED_CIDRS")
            .ok()
            .map(|s| {
                s.split(',')
                    .map(str::trim)
                    .filter(|x| !x.is_empty())
                    .map(ToOwned::to_owned)
                    .collect::<Vec<_>>()
            })
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| {
                vec![
                    "127.0.0.0/8".into(),
                    "192.168.0.0/16".into(),
                    "100.64.0.0/10".into(),
                    "::1/128".into(),
                ]
            });

        let trusted_proxy_cidrs = env::var("VL_TRUSTED_PROXY_CIDRS")
            .ok()
            .map(|s| {
                s.split(',')
                    .map(str::trim)
                    .filter(|x| !x.is_empty())
                    .map(ToOwned::to_owned)
                    .collect::<Vec<_>>()
            })
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| vec!["127.0.0.0/8".into(), "::1/128".into()]);

        Self {
            bind_addr: env::var("VL_BIND_ADDR").unwrap_or_else(|_| "0.0.0.0:8000".into()),
            database_url,
            db_max_connections: env::var("VL_DB_MAX_CONNECTIONS")
                .ok()
                .and_then(|v| v.parse().ok())
                .filter(|&n| n >= 2)
                .unwrap_or(16),
            api_token: env::var("VL_API_TOKEN")
                .or_else(|_| env::var("VIDORA_API_TOKEN"))
                .unwrap_or_default(),
            emby_server_name: env::var("VL_EMBY_SERVER_NAME")
                .unwrap_or_else(|_| "Virtual Library".into()),
            emby_username: env::var("VL_EMBY_USERNAME").unwrap_or_else(|_| "TheOne".into()),
            emby_password: env::var("VL_EMBY_PASSWORD").unwrap_or_default(),
            emby_new_host: env::var("EMBY_NEW_HOST")
                .unwrap_or_else(|_| "http://host.docker.internal:8096".into())
                .trim_end_matches('/')
                .to_string(),
            emby_new_apikey: env::var("EMBY_NEW_APIKEY").unwrap_or_default(),
            virtual_media_source: parse_bool_env("VL_VIRTUAL_MEDIA_SOURCE", true),
            mount_lan_host: env::var("VL_MOUNT_LAN_HOST")
                .unwrap_or_default()
                .trim()
                .to_string(),
            mount_tailscale_host: env::var("VL_MOUNT_TAILSCALE_HOST")
                .unwrap_or_default()
                .trim()
                .to_string(),
            poster_dir: PathBuf::from(env::var("VL_POSTER_DIR").unwrap_or_else(|_| "/data/posters".into())),
            backup_dir: PathBuf::from(env::var("VL_BACKUP_DIR").unwrap_or_else(|_| "/data/backups".into())),
            secret_dir: PathBuf::from(env::var("VL_SECRET_DIR").unwrap_or_else(|_| "/data/secrets".into())),
            static_dir: PathBuf::from(env::var("VL_STATIC_DIR").unwrap_or_else(|_| "/app/static".into())),
            emby_webhook_secret_file: PathBuf::from(
                env::var("VL_EMBY_WEBHOOK_SECRET_FILE")
                    .unwrap_or_else(|_| "/data/secrets/emby_webhook_secret".into()),
            ),
            sync_interval_hours: env::var("VL_SYNC_INTERVAL_HOURS")
                .ok()
                .and_then(|v| v.parse().ok())
                .map(|n: u64| n.max(1))
                .unwrap_or(24),
            mp_base_url: env::var("MP_BASE_URL")
                .unwrap_or_else(|_| "http://host.docker.internal:3001".into())
                .trim_end_matches('/')
                .to_string(),
            mp_api_token: env::var("MP_API_TOKEN").unwrap_or_default(),
            mp_sync_interval_minutes: env::var("VL_MP_SYNC_INTERVAL_MINUTES")
                .ok()
                .and_then(|v| v.parse().ok())
                .map(|n: u64| n.max(5))
                .unwrap_or(60),
            tmdb_api_key: env::var("TMDB_API_KEY").unwrap_or_default(),
            trusted_cidrs,
            trusted_proxy_cidrs,
        }
    }
}

/// 将 SQLAlchemy 风格 `postgresql+psycopg://` 归一化为 sqlx 可用的 `postgresql://`。
pub fn normalize_pg_url(raw: &str) -> String {
    if let Some(rest) = raw.strip_prefix("postgresql+psycopg://") {
        format!("postgresql://{rest}")
    } else if let Some(rest) = raw.strip_prefix("postgresql+asyncpg://") {
        format!("postgresql://{rest}")
    } else if let Some(rest) = raw.strip_prefix("postgres+psycopg://") {
        format!("postgresql://{rest}")
    } else {
        raw.to_string()
    }
}

fn parse_bool_env(key: &str, default: bool) -> bool {
    match env::var(key) {
        Ok(v) => matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on"),
        Err(_) => default,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_sqlalchemy_postgres_urls() {
        assert_eq!(
            normalize_pg_url("postgresql+psycopg://u:p@vl-db:5432/virtual_library"),
            "postgresql://u:p@vl-db:5432/virtual_library"
        );
        assert_eq!(
            normalize_pg_url("postgresql://u:p@localhost:5432/db"),
            "postgresql://u:p@localhost:5432/db"
        );
    }
}
