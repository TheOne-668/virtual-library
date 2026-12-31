use std::sync::Arc;
use std::time::{Duration, Instant};

use dashmap::DashMap;
use reqwest::redirect::Policy;
use reqwest::Client;
use vl_core::security::validate_upstream_url;
use vl_core::{VlError, VlResult};

/// 45 秒熔断器（对齐 C23 契约：外部 AVDB / Emby 高频探测故障快速降级）。
#[derive(Clone, Default)]
pub struct CircuitBreaker {
    open_until: Arc<DashMap<String, Instant>>,
}

impl CircuitBreaker {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn is_open(&self, key: &str) -> bool {
        if let Some(entry) = self.open_until.get(key) {
            if Instant::now() < *entry.value() {
                return true;
            }
            drop(entry);
            self.open_until.remove(key);
        }
        false
    }

    pub fn record_failure(&self, key: &str, cooldown: Duration) {
        self.open_until.insert(key.to_string(), Instant::now() + cooldown);
    }

    pub fn record_success(&self, key: &str) {
        self.open_until.remove(key);
    }
}

/// 构造强制直连的 HTTP 客户端（等同 Python `trust_env=False` + 逐跳 SSRF 重定向拦截）。
pub fn build_direct_client(timeout_secs: u64) -> VlResult<Client> {
    let redirect = Policy::custom(|attempt| {
        if attempt.previous().len() >= 5 {
            return attempt.error("重定向跳数超过上限 (5)");
        }
        if let Err(reason) = validate_upstream_url(attempt.url().as_str()) {
            return attempt.error(format!("重定向目标被 SSRF 策略拦截: {reason}"));
        }
        attempt.follow()
    });

    Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(timeout_secs.max(2)))
        .redirect(redirect)
        .user_agent(format!("VirtualLibrary-RS/{}", vl_core::VERSION))
        .build()
        .map_err(|e| VlError::Internal(format!("构造 HTTP 客户端失败: {e}")))
}

/// 构造长视频流式代理专用客户端：仅限制连接超时与单块读超时，**不设总时长上限**（防 2h 电影播放中途断流）。
pub fn build_stream_client() -> VlResult<Client> {
    let redirect = Policy::custom(|attempt| {
        if attempt.previous().len() >= 5 {
            return attempt.error("重定向跳数超过上限 (5)");
        }
        if let Err(reason) = validate_upstream_url(attempt.url().as_str()) {
            return attempt.error(format!("重定向目标被 SSRF 策略拦截: {reason}"));
        }
        attempt.follow()
    });

    Client::builder()
        .no_proxy()
        .connect_timeout(Duration::from_secs(10))
        .read_timeout(Duration::from_secs(60))
        .redirect(redirect)
        .user_agent(format!("VirtualLibrary-RS/{}", vl_core::VERSION))
        .build()
        .map_err(|e| VlError::Internal(format!("构造流式 HTTP 客户端失败: {e}")))
}
