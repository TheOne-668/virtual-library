use std::time::Duration;

use reqwest::Client;
use serde_json::Value;
use vl_core::security::validate_upstream_url;
use vl_core::{VlError, VlResult};

use crate::http::{build_direct_client, CircuitBreaker};

/// Emby 只读连接器（修复旧版无 uid 调 `/emby/Users/Me` 触发 API Key 500 的缺陷）。
#[derive(Clone)]
pub struct EmbyClient {
    http: Client,
    breaker: CircuitBreaker,
}

impl EmbyClient {
    pub fn new(timeout_secs: u64, breaker: CircuitBreaker) -> VlResult<Self> {
        Ok(Self {
            http: build_direct_client(timeout_secs)?,
            breaker,
        })
    }

    /// 线路健康探测：
    /// - 有 `uid` 时请求 `/emby/Users/{uid}/Items?Limit=1`；
    /// - 无 `uid` 时改走 `/emby/System/Info`（兼容管理员 API Key 与普通会话 Token）。
    pub async fn probe_line(&self, base_url: &str, token: &str, user_id: Option<&str>) -> VlResult<u16> {
        let base = base_url.trim_end_matches('/');
        let path = match user_id.map(str::trim).filter(|s| !s.is_empty()) {
            Some(uid) => format!("{base}/emby/Users/{uid}/Items?Recursive=true&IncludeItemTypes=Movie&Limit=1"),
            None => format!("{base}/emby/System/Info"),
        };
        validate_upstream_url(&path).map_err(VlError::BadRequest)?;
        if self.breaker.is_open(base) {
            return Err(VlError::Upstream(format!("线路熔断中：{base}")));
        }

        let resp = self
            .http
            .get(&path)
            .header("X-Emby-Token", token)
            .header("Accept", "application/json")
            .send()
            .await
            .map_err(|e| {
                self.breaker.record_failure(base, Duration::from_secs(45));
                VlError::Upstream(format!("Emby 探测网络错误: {e}"))
            })?;

        let status = resp.status().as_u16();
        if status >= 500 {
            self.breaker.record_failure(base, Duration::from_secs(45));
        } else if status < 400 {
            self.breaker.record_success(base);
        }
        Ok(status)
    }

    /// 只读读取 Emby 服务器公开信息。
    pub async fn system_info_public(&self, base_url: &str) -> VlResult<Value> {
        let url = format!("{}/emby/System/Info/Public", base_url.trim_end_matches('/'));
        validate_upstream_url(&url).map_err(VlError::BadRequest)?;
        let resp = self
            .http
            .get(&url)
            .send()
            .await
            .map_err(|e| VlError::Upstream(format!("请求 Emby Public Info 失败: {e}")))?;
        if !resp.status().is_success() {
            return Err(VlError::Upstream(format!("Emby HTTP {}", resp.status())));
        }
        resp.json()
            .await
            .map_err(|e| VlError::Upstream(format!("解析 Emby JSON 失败: {e}")))
    }
}
