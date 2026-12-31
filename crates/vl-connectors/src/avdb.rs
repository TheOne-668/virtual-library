use std::time::Duration;

use reqwest::Client;
use vl_core::security::validate_upstream_url;
use vl_core::{VlError, VlResult};

use crate::http::{build_direct_client, CircuitBreaker};

/// 可插拔 AVDB 客户端（红线 3 & C23：强制 `trust_env=False` + 45s 熔断降级，零硬依赖）。
#[derive(Clone)]
pub struct AvdbClient {
    base_url: String,
    http: Client,
    breaker: CircuitBreaker,
}

impl AvdbClient {
    pub fn new(base_url: impl Into<String>, breaker: CircuitBreaker) -> VlResult<Self> {
        Ok(Self {
            base_url: base_url.into().trim_end_matches('/').to_string(),
            http: build_direct_client(8)?,
            breaker,
        })
    }

    pub async fn ping(&self) -> VlResult<bool> {
        if self.base_url.is_empty() || self.breaker.is_open(&self.base_url) {
            return Ok(false);
        }
        let url = format!("{}/health", self.base_url);
        validate_upstream_url(&url).map_err(VlError::BadRequest)?;
        match self.http.get(&url).send().await {
            Ok(resp) if resp.status().is_success() => {
                self.breaker.record_success(&self.base_url);
                Ok(true)
            }
            _ => {
                self.breaker.record_failure(&self.base_url, Duration::from_secs(45));
                Ok(false)
            }
        }
    }
}
