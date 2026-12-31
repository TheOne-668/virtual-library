use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use moka::future::Cache;
use serde_json::Value;

/// 单进程共享缓存（合并 vl-app + vl-worker 后彻底根治双进程缓存割裂）。
#[derive(Clone)]
pub struct SharedCache {
    json: Cache<String, Value>,
    epoch: Arc<AtomicU64>,
}

impl SharedCache {
    pub fn new(max_capacity: u64, ttl_secs: u64) -> Self {
        let json = Cache::builder()
            .max_capacity(max_capacity)
            .time_to_live(Duration::from_secs(ttl_secs))
            .build();
        Self {
            json,
            epoch: Arc::new(AtomicU64::new(1)),
        }
    }

    pub fn epoch(&self) -> u64 {
        self.epoch.load(Ordering::Relaxed)
    }

    pub async fn get_json(&self, key: &str) -> Option<Value> {
        self.json.get(key).await
    }

    pub async fn set_json(&self, key: impl Into<String>, val: Value) {
        self.json.insert(key.into(), val).await;
    }

    /// 同步任务完成后毫秒级全进程失效。
    pub fn invalidate_all(&self) {
        self.epoch.fetch_add(1, Ordering::Relaxed);
        self.json.invalidate_all();
    }
}
