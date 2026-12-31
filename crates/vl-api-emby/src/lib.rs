mod auth;
mod helpers;
mod images;
mod items;
mod metadata;
mod playback;
mod system;
mod user_data;
mod views;

use axum::routing::{any, get, post};
use axum::Router;
use serde::Deserialize;
use vl_core::{AppConfig, SpaceScope};
use vl_db::PgPool;
use vl_domain::SharedCache;

/// 保持对外导出签名完全兼容 `vl-server`。
#[derive(Clone)]
pub struct EmbyState {
    pub pool: PgPool,
    pub cfg: AppConfig,
    pub cache: SharedCache,
}

/// 剥离空间前缀中间件写入的请求级强类型空间上下文。
#[derive(Debug, Clone, Copy)]
pub struct RequestSpace(pub SpaceScope);

#[derive(Debug, Deserialize, Default)]
pub struct EmbyItemsQuery {
    #[serde(rename = "Limit")]
    pub limit: Option<i64>,
    #[serde(rename = "StartIndex")]
    pub start_index: Option<i64>,
    #[serde(rename = "SearchTerm")]
    pub search_term: Option<String>,
    #[serde(rename = "IncludeItemTypes")]
    pub include_item_types: Option<String>,
}

/// 注册 `router.py` 全部 65 个唯一逻辑端点（每个端点挂无前缀与 `/emby/...` 双路径，共 130 条路由注册）。
pub fn router(state: EmbyState) -> Router {
    Router::new()
        // ===== 1. 系统与认证 (10 个唯一端点) =====
        .route("/System/Info/Public", get(system::system_info_public))
        .route("/emby/System/Info/Public", get(system::system_info_public))
        .route("/System/Info", get(system::system_info))
        .route("/emby/System/Info", get(system::system_info))
        .route("/System/Ext/ServerDomains", get(system::system_ext_server_domains))
        .route("/emby/System/Ext/ServerDomains", get(system::system_ext_server_domains))
        .route("/System/Ping", any(system::system_ping))
        .route("/emby/System/Ping", any(system::system_ping))
        .route("/Users/Public", get(auth::users_public))
        .route("/emby/Users/Public", get(auth::users_public))
        .route("/Users", get(auth::users_list))
        .route("/emby/Users", get(auth::users_list))
        .route("/Users/Query", get(auth::users_query))
        .route("/emby/Users/Query", get(auth::users_query))
        .route("/Users/AuthenticateByName", post(auth::authenticate_by_name))
        .route("/emby/Users/AuthenticateByName", post(auth::authenticate_by_name))
        .route("/Users/Me", get(auth::get_user_me))
        .route("/emby/Users/Me", get(auth::get_user_me))
        .route("/Users/:user_id", get(auth::get_user_by_id))
        .route("/emby/Users/:user_id", get(auth::get_user_by_id))
        // ===== 2. 媒体库视图 (4 个唯一端点) =====
        .route("/Users/:user_id/Views", get(views::user_views))
        .route("/emby/Users/:user_id/Views", get(views::user_views))
        .route("/Library/VirtualFolders", get(views::library_virtual_folders))
        .route("/emby/Library/VirtualFolders", get(views::library_virtual_folders))
        .route("/Library/SelectableMediaFolders", get(views::library_virtual_folders))
        .route("/emby/Library/SelectableMediaFolders", get(views::library_virtual_folders))
        .route("/Library/VirtualFolders/Query", get(views::library_virtual_folders_query))
        .route("/emby/Library/VirtualFolders/Query", get(views::library_virtual_folders_query))
        // ===== 3. 元数据与筛选 (9 个唯一端点) =====
        .route("/Items/Counts", get(metadata::items_counts))
        .route("/emby/Items/Counts", get(metadata::items_counts))
        .route("/Genres", get(metadata::list_genres))
        .route("/emby/Genres", get(metadata::list_genres))
        .route("/Years", get(metadata::list_years))
        .route("/emby/Years", get(metadata::list_years))
        .route("/Persons", get(metadata::list_persons))
        .route("/emby/Persons", get(metadata::list_persons))
        .route("/Persons/:person_name", get(metadata::get_person_by_name))
        .route("/emby/Persons/:person_name", get(metadata::get_person_by_name))
        .route("/Studios", get(metadata::list_studios))
        .route("/emby/Studios", get(metadata::list_studios))
        .route("/Tags", get(metadata::list_tags))
        .route("/emby/Tags", get(metadata::list_tags))
        .route("/Items/Filters", get(metadata::items_filters))
        .route("/emby/Items/Filters", get(metadata::items_filters))
        .route("/Items/Filters2", get(metadata::items_filters))
        .route("/emby/Items/Filters2", get(metadata::items_filters))
        // ===== 4. 列表 / 搜索 / 详情 / 季 / 集 / 推荐 (12 个唯一端点) =====
        .route("/Users/:user_id/Items", get(items::list_items_for_user))
        .route("/emby/Users/:user_id/Items", get(items::list_items_for_user))
        .route("/Items", get(items::list_items))
        .route("/emby/Items", get(items::list_items))
        .route("/Playlists/:playlist_id/Items", get(items::playlist_items))
        .route("/emby/Playlists/:playlist_id/Items", get(items::playlist_items))
        .route("/Users/:user_id/Items/Latest", get(items::latest_items))
        .route("/emby/Users/:user_id/Items/Latest", get(items::latest_items))
        .route("/Users/:user_id/Items/Resume", get(items::resume_items))
        .route("/emby/Users/:user_id/Items/Resume", get(items::resume_items))
        .route("/Shows/NextUp", get(items::shows_next_up))
        .route("/emby/Shows/NextUp", get(items::shows_next_up))
        .route("/Search/Hints", get(items::search_hints))
        .route("/emby/Search/Hints", get(items::search_hints))
        .route("/Users/:user_id/Items/:item_id", get(items::get_item_detail_for_user))
        .route("/emby/Users/:user_id/Items/:item_id", get(items::get_item_detail_for_user))
        .route("/Items/:item_id", get(items::get_item_detail))
        .route("/emby/Items/:item_id", get(items::get_item_detail))
        .route("/Shows/:series_id/Seasons", get(items::show_seasons))
        .route("/emby/Shows/:series_id/Seasons", get(items::show_seasons))
        .route("/Shows/:series_id/Episodes", get(items::show_episodes))
        .route("/emby/Shows/:series_id/Episodes", get(items::show_episodes))
        .route("/Items/:item_id/Similar", get(items::similar_items))
        .route("/emby/Items/:item_id/Similar", get(items::similar_items))
        // ===== 5. 海报与封面管理 (6 个唯一端点) =====
        .route("/Items/:item_id/Images", get(images::list_item_images))
        .route("/emby/Items/:item_id/Images", get(images::list_item_images))
        .route(
            "/Items/:item_id/Images/:image_type",
            get(images::get_item_image)
                .post(images::upload_item_image)
                .delete(images::delete_item_image),
        )
        .route(
            "/emby/Items/:item_id/Images/:image_type",
            get(images::get_item_image)
                .post(images::upload_item_image)
                .delete(images::delete_item_image),
        )
        .route("/Items/:item_id/Images/:image_type/Delete", post(images::delete_item_image))
        .route("/emby/Items/:item_id/Images/:image_type/Delete", post(images::delete_item_image))
        .route("/Items/:item_id/Images/:image_type/:index", get(images::get_item_image_indexed))
        .route("/emby/Items/:item_id/Images/:image_type/:index", get(images::get_item_image_indexed))
        // ===== 6. 收藏 / 已观看 / UserData (7 个唯一端点) =====
        .route(
            "/Users/:user_id/FavoriteItems/:item_id",
            post(user_data::mark_favorite).delete(user_data::unmark_favorite),
        )
        .route(
            "/emby/Users/:user_id/FavoriteItems/:item_id",
            post(user_data::mark_favorite).delete(user_data::unmark_favorite),
        )
        .route("/Users/:user_id/FavoriteItems/:item_id/Delete", post(user_data::unmark_favorite))
        .route("/emby/Users/:user_id/FavoriteItems/:item_id/Delete", post(user_data::unmark_favorite))
        .route(
            "/Users/:user_id/PlayedItems/:item_id",
            post(user_data::mark_played).delete(user_data::unmark_played),
        )
        .route(
            "/emby/Users/:user_id/PlayedItems/:item_id",
            post(user_data::mark_played).delete(user_data::unmark_played),
        )
        .route("/Users/:user_id/PlayedItems/:item_id/Delete", post(user_data::unmark_played))
        .route("/emby/Users/:user_id/PlayedItems/:item_id/Delete", post(user_data::unmark_played))
        .route("/Users/:user_id/Items/:item_id/UserData", post(user_data::update_item_userdata))
        .route("/emby/Users/:user_id/Items/:item_id/UserData", post(user_data::update_item_userdata))
        // ===== 7. 会话 / 播放 / 流代理 / 字幕 (17 个唯一端点) =====
        .route("/Sessions", get(playback::list_sessions))
        .route("/emby/Sessions", get(playback::list_sessions))
        .route("/Sessions/Playing", post(playback::session_playing))
        .route("/emby/Sessions/Playing", post(playback::session_playing))
        .route("/Sessions/Playing/Progress", post(playback::session_playing))
        .route("/emby/Sessions/Playing/Progress", post(playback::session_playing))
        .route("/Sessions/Playing/Stopped", post(playback::session_playing))
        .route("/emby/Sessions/Playing/Stopped", post(playback::session_playing))
        .route("/Sessions/Playing/Ping", post(playback::session_playing))
        .route("/emby/Sessions/Playing/Ping", post(playback::session_playing))
        .route("/Sessions/Capabilities/Full", post(playback::session_capabilities))
        .route("/emby/Sessions/Capabilities/Full", post(playback::session_capabilities))
        .route("/Sessions/Capabilities", post(playback::session_capabilities))
        .route("/emby/Sessions/Capabilities", post(playback::session_capabilities))
        .route(
            "/Users/:user_id/Items/:item_id/PlaybackInfo",
            get(playback::playback_info_for_user).post(playback::playback_info_for_user),
        )
        .route(
            "/emby/Users/:user_id/Items/:item_id/PlaybackInfo",
            get(playback::playback_info_for_user).post(playback::playback_info_for_user),
        )
        .route(
            "/Items/:item_id/PlaybackInfo",
            get(playback::playback_info).post(playback::playback_info),
        )
        .route(
            "/emby/Items/:item_id/PlaybackInfo",
            get(playback::playback_info).post(playback::playback_info),
        )
        // 覆盖 /Videos/:item_id/stream, /stream.:ext, /original.:ext
        .route("/Videos/:item_id/:stream_seg", get(playback::video_stream).head(playback::video_stream))
        .route("/emby/Videos/:item_id/:stream_seg", get(playback::video_stream).head(playback::video_stream))
        .route("/StreamProxy/:key", get(playback::stream_proxy_root).head(playback::stream_proxy_root))
        .route("/emby/StreamProxy/:key", get(playback::stream_proxy_root).head(playback::stream_proxy_root))
        .route("/StreamProxy/:key/:filename", get(playback::stream_proxy_file).head(playback::stream_proxy_file))
        .route("/emby/StreamProxy/:key/:filename", get(playback::stream_proxy_file).head(playback::stream_proxy_file))
        // 覆盖 /Videos/:item_id/:media_source_id/Subtitles/:index/Stream.:fmt
        .route(
            "/Videos/:item_id/:media_source_id/Subtitles/:index/:stream_seg",
            get(playback::subtitle_stream).head(playback::subtitle_stream),
        )
        .route(
            "/emby/Videos/:item_id/:media_source_id/Subtitles/:index/:stream_seg",
            get(playback::subtitle_stream).head(playback::subtitle_stream),
        )
        .with_state(state)
}
