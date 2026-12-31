pub mod ai;
pub mod ai_actions;
pub mod ai_providers;
pub mod auth;
pub mod backup;
pub mod collections;
pub mod common;
pub mod feedback;
pub mod persons;
pub mod player;
pub mod providers;
pub mod ratings;
pub mod setup;
pub mod sync_delta;
pub mod tombstones;
pub mod trakt;
pub mod users;

use axum::Router;

use crate::WebState;

/// 统一导出 Web 扩展域子路由（主会话只需在 `lib.rs` 中 `.merge(ext::router(state))` 接线，
/// 并移除 `lib.rs` 中旧的 `/api/v1/auth/me` 占位路由以避免 Axum 重复路由冲突）。
pub fn router(state: WebState) -> Router {
    Router::new()
        .merge(auth::router())
        .merge(users::router())
        .merge(collections::router())
        .merge(tombstones::router())
        .merge(ratings::router())
        .merge(player::router())
        .merge(ai::router())
        .merge(ai_actions::router())
        .merge(ai_providers::router())
        .merge(feedback::router())
        .merge(sync_delta::router())
        .merge(backup::router())
        .merge(trakt::router())
        .merge(setup::router())
        .merge(persons::router())
        .merge(providers::router())
        .with_state(state)
}
