# Virtual Library v3.5.90 数据库 45 张表 Rust (sqlx) 映射清单

> 来源：只读 `pg_dump --schema-only`（2026-12-30）。

共 **45** 张表。

## `admin_tokens` (9 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `token_id` | `uuid` | 否 | `Uuid` |
| `user_id` | `uuid` | 否 | `Uuid` |
| `purpose` | `character varying(128)` | 否 | `String` |
| `token_hash` | `character varying(64)` | 否 | `String` |
| `permission_version` | `integer` | 否 | `i32` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `expires_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `revoked_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `last_used_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |

## `alembic_version` (1 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `version_num` | `character varying(32)` | 否 | `String` |

## `api_tokens` (10 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `token_id` | `uuid` | 否 | `Uuid` |
| `user_id` | `uuid` | 否 | `Uuid` |
| `mode_scope` | `character varying(16)` | 否 | `String` |
| `purpose` | `character varying(128)` | 否 | `String` |
| `token_hash` | `character varying(64)` | 否 | `String` |
| `permission_version` | `integer` | 否 | `i32` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `expires_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `revoked_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `last_used_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |

## `app_state` (3 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `key` | `character varying(128)` | 否 | `String` |
| `value` | `jsonb` | 否 | `serde_json::Value` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `audit_events` (5 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `kind` | `character varying(64)` | 否 | `String` |
| `actor` | `character varying(64)` | 否 | `String` |
| `detail` | `jsonb` | 否 | `serde_json::Value` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `av_work_identifiers` (7 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `id_type` | `character varying(32)` | 否 | `String` |
| `id_value` | `character varying(160)` | 否 | `String` |
| `confidence` | `double precision` | 否 | `f64` |
| `source_kind` | `character varying(32)` | 否 | `String` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `av_work_meta` (16 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `work_id` | `uuid` | 否 | `Uuid` |
| `identity_track` | `character varying(32)` | 否 | `String` |
| `canonical_code` | `character varying(128)` | 否 | `String` |
| `actresses` | `jsonb` | 否 | `serde_json::Value` |
| `studio` | `character varying(128)` | 否 | `String` |
| `series_name` | `character varying(256)` | 否 | `String` |
| `release_date` | `character varying(32)` | 否 | `String` |
| `is_episodic` | `boolean` | 否 | `bool` |
| `creator_group` | `character varying(128)` | 否 | `String` |
| `duration_seconds` | `integer` | 否 | `i32` |
| `primary_av_category` | `character varying(64)` | 否 | `String` |
| `version_categories` | `jsonb` | 否 | `serde_json::Value` |
| `has_zh_sub` | `boolean` | 否 | `bool` |
| `is_playable` | `boolean` | 否 | `bool` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `av_tags` | `jsonb` | 否 | `serde_json::Value` |

## `base_sources` (13 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `source_key` | `character varying(64)` | 否 | `String` |
| `name` | `character varying(256)` | 否 | `String` |
| `kind` | `character varying(32)` | 否 | `String` |
| `role` | `character varying(16)` | 否 | `String` |
| `visible` | `boolean` | 否 | `bool` |
| `enabled` | `boolean` | 否 | `bool` |
| `ref_source_id` | `uuid` | 是 | `Option<Uuid>` |
| `config_json` | `jsonb` | 否 | `serde_json::Value` |
| `last_sync_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `deleted_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `classification_decisions` (13 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `decision_id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `space` | `character varying(16)` | 否 | `String` |
| `source_kind` | `character varying(32)` | 否 | `String` |
| `category` | `character varying(64)` | 否 | `String` |
| `confidence` | `double precision` | 否 | `f64` |
| `evidence_json` | `jsonb` | 否 | `serde_json::Value` |
| `locked` | `boolean` | 否 | `bool` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `decision_status` | `character varying(32)` | 否 | `String` |
| `previous_space` | `character varying(16)` | 否 | `String` |
| `previous_category` | `character varying(64)` | 否 | `String` |
| `reviewed_by` | `character varying(64)` | 否 | `String` |

## `collection_items` (6 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `collection_id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `sort_order` | `integer` | 否 | `i32` |
| `note` | `text` | 否 | `String` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `collections` (8 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `collection_id` | `uuid` | 否 | `Uuid` |
| `name` | `character varying(256)` | 否 | `String` |
| `description` | `text` | 否 | `String` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `kind` | `character varying(16)` | 是 | `Option<String>` |
| `rule_json` | `jsonb` | 是 | `Option<serde_json::Value>` |
| `owner_user_id` | `uuid` | 是 | `Option<Uuid>` |

## `episodes` (15 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `episode_id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `season_number` | `integer` | 否 | `i32` |
| `episode_number` | `integer` | 否 | `i32` |
| `title` | `character varying(512)` | 否 | `String` |
| `overview` | `text` | 否 | `String` |
| `meta_json` | `jsonb` | 否 | `serde_json::Value` |
| `best_quality` | `character varying(128)` | 否 | `String` |
| `is_played` | `boolean` | 否 | `bool` |
| `identity_status` | `character varying(16)` | 否 | `String` |
| `first_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `last_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `playback_position_ticks` | `bigint` | 是 | `Option<i64>` |
| `last_played_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `last_played_source` | `character varying(32)` | 是 | `Option<String>` |

## `external_ids` (10 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `provider` | `character varying(32)` | 否 | `String` |
| `provider_scope` | `character varying(32)` | 否 | `String` |
| `external_id` | `character varying(128)` | 否 | `String` |
| `source_key` | `character varying(128)` | 否 | `String` |
| `is_primary` | `boolean` | 否 | `bool` |
| `confidence` | `double precision` | 否 | `f64` |
| `valid_from` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `valid_to` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |

## `favorite_suppressions` (4 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `user_id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `reason` | `character varying(64)` | 否 | `String` |
| `suppressed_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `favorites` (3 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `work_id` | `uuid` | 否 | `Uuid` |
| `note` | `text` | 否 | `String` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `file_fingerprints` (9 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `fingerprint_id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `resource_id` | `uuid` | 是 | `Option<Uuid>` |
| `gcid` | `character varying(64)` | 否 | `String` |
| `size_bytes` | `bigint` | 否 | `i64` |
| `duration_seconds` | `integer` | 否 | `i32` |
| `norm_title_hash` | `character varying(64)` | 否 | `String` |
| `source_item_key` | `character varying(256)` | 否 | `String` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `identity_review_queue` (5 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `kind` | `character varying(64)` | 否 | `String` |
| `detail` | `jsonb` | 否 | `serde_json::Value` |
| `status` | `character varying(16)` | 否 | `String` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `intake_records` (8 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `intake_kind` | `character varying(32)` | 否 | `String` |
| `intake_key` | `character varying(256)` | 否 | `String` |
| `label` | `character varying(256)` | 否 | `String` |
| `detail` | `jsonb` | 否 | `serde_json::Value` |
| `first_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `last_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `legacy_import_map` (5 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `entry_key` | `character varying(512)` | 否 | `String` |
| `work_id` | `uuid` | 是 | `Option<Uuid>` |
| `episode_id` | `uuid` | 是 | `Option<Uuid>` |
| `batch` | `character varying(64)` | 否 | `String` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `playback_events` (14 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `event_id` | `uuid` | 否 | `Uuid` |
| `idempotency_key` | `character varying(128)` | 否 | `String` |
| `user_id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `episode_id` | `uuid` | 是 | `Option<Uuid>` |
| `source_kind` | `character varying(32)` | 否 | `String` |
| `action` | `character varying(32)` | 否 | `String` |
| `ticks` | `bigint` | 否 | `i64` |
| `is_played` | `boolean` | 是 | `Option<bool>` |
| `event_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `origin_event_id` | `character varying(128)` | 否 | `String` |
| `outcome` | `character varying(32)` | 否 | `String` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `client_kind` | `character varying(32)` | 否 | `String` |

## `playback_routing_logs` (11 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `log_id` | `uuid` | 否 | `Uuid` |
| `user_id` | `uuid` | 否 | `Uuid` |
| `space` | `character varying(16)` | 否 | `String` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `episode_id` | `uuid` | 是 | `Option<Uuid>` |
| `requested_line` | `character varying(256)` | 否 | `String` |
| `actual_line` | `character varying(256)` | 否 | `String` |
| `is_fallback` | `boolean` | 否 | `bool` |
| `fallback_reason` | `character varying(256)` | 否 | `String` |
| `result` | `character varying(32)` | 否 | `String` |
| `played_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `poster_cache` (5 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `work_id` | `uuid` | 否 | `Uuid` |
| `source` | `character varying(32)` | 否 | `String` |
| `path` | `character varying(1024)` | 否 | `String` |
| `status` | `character varying(16)` | 否 | `String` |
| `fetched_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |

## `provider_circuit_state` (12 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `source_id` | `uuid` | 否 | `Uuid` |
| `state` | `character varying(16)` | 否 | `String` |
| `reason` | `character varying(32)` | 否 | `String` |
| `consecutive_auth_failures` | `integer` | 否 | `i32` |
| `consecutive_failures` | `integer` | 否 | `i32` |
| `open_count` | `integer` | 否 | `i32` |
| `open_until` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `probe_started_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `last_auth_error_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `last_success_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `last_error` | `character varying(240)` | 否 | `String` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `provider_line_hourly` (11 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `source_id` | `uuid` | 否 | `Uuid` |
| `bucket_hour` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `line_key` | `character varying(32)` | 否 | `String` |
| `label` | `character varying(128)` | 否 | `String` |
| `total` | `integer` | 否 | `i32` |
| `ok` | `integer` | 否 | `i32` |
| `errors` | `integer` | 否 | `i32` |
| `auth_error` | `integer` | 否 | `i32` |
| `server_error` | `integer` | 否 | `i32` |
| `latency_sum_ms` | `bigint` | 否 | `i64` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `provider_line_status` (13 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `source_id` | `uuid` | 否 | `Uuid` |
| `line_key` | `character varying(32)` | 否 | `String` |
| `label` | `character varying(128)` | 否 | `String` |
| `last_status` | `integer` | 否 | `i32` |
| `last_category` | `character varying(32)` | 否 | `String` |
| `last_error` | `character varying(240)` | 否 | `String` |
| `last_latency_ms` | `integer` | 否 | `i32` |
| `total` | `integer` | 否 | `i32` |
| `ok` | `integer` | 否 | `i32` |
| `errors` | `integer` | 否 | `i32` |
| `last_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `last_success_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `provider_request_hourly` (15 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `source_id` | `uuid` | 否 | `Uuid` |
| `bucket_hour` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `endpoint` | `character varying(32)` | 否 | `String` |
| `total` | `integer` | 否 | `i32` |
| `ok` | `integer` | 否 | `i32` |
| `auth_error` | `integer` | 否 | `i32` |
| `client_error` | `integer` | 否 | `i32` |
| `server_error` | `integer` | 否 | `i32` |
| `network_error` | `integer` | 否 | `i32` |
| `timeout_error` | `integer` | 否 | `i32` |
| `latency_sum_ms` | `bigint` | 否 | `i64` |
| `latency_max_ms` | `integer` | 否 | `i32` |
| `last_status` | `integer` | 否 | `i32` |
| `last_error` | `character varying(240)` | 否 | `String` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `resource_episode_links` (5 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `resource_id` | `uuid` | 否 | `Uuid` |
| `episode_id` | `uuid` | 否 | `Uuid` |
| `link_type` | `character varying(32)` | 否 | `String` |
| `part_number` | `integer` | 是 | `Option<i32>` |

## `resource_versions` (30 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `resource_id` | `uuid` | 否 | `Uuid` |
| `source_id` | `uuid` | 否 | `Uuid` |
| `source_library_id` | `uuid` | 是 | `Option<Uuid>` |
| `emby_item_id` | `character varying(128)` | 否 | `String` |
| `emby_series_id` | `character varying(128)` | 否 | `String` |
| `media_source_id` | `character varying(256)` | 否 | `String` |
| `work_id` | `uuid` | 是 | `Option<Uuid>` |
| `path_hash` | `character varying(64)` | 否 | `String` |
| `file_name` | `character varying(1024)` | 否 | `String` |
| `container` | `character varying(32)` | 否 | `String` |
| `size_bytes` | `bigint` | 否 | `i64` |
| `bitrate` | `bigint` | 否 | `i64` |
| `width` | `integer` | 否 | `i32` |
| `height` | `integer` | 否 | `i32` |
| `video_codec` | `character varying(32)` | 否 | `String` |
| `dynamic_range` | `character varying(32)` | 否 | `String` |
| `source_type` | `character varying(32)` | 否 | `String` |
| `high_bitrate` | `boolean` | 否 | `bool` |
| `quality_signals` | `jsonb` | 否 | `serde_json::Value` |
| `audio_summary` | `jsonb` | 否 | `serde_json::Value` |
| `subtitle_summary` | `jsonb` | 否 | `serde_json::Value` |
| `emby_date_created` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `first_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `last_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `missing_streak` | `integer` | 否 | `i32` |
| `availability` | `character varying(32)` | 否 | `String` |
| `provenance` | `character varying(32)` | 否 | `String` |
| `raw_hash` | `character varying(64)` | 否 | `String` |
| `censor_edition` | `character varying(32)` | 否 | `String` |
| `zh_sub_type` | `character varying(32)` | 否 | `String` |

## `source_libraries` (8 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `source_id` | `uuid` | 否 | `Uuid` |
| `emby_library_id` | `character varying(128)` | 否 | `String` |
| `name` | `character varying(256)` | 否 | `String` |
| `collection_type` | `character varying(64)` | 否 | `String` |
| `enabled` | `boolean` | 否 | `bool` |
| `last_complete_scan_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `sync_domain` | `character varying(16)` | 是 | `Option<String>` |

## `sources` (17 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `source_id` | `uuid` | 否 | `Uuid` |
| `kind` | `character varying(32)` | 否 | `String` |
| `name` | `character varying(128)` | 否 | `String` |
| `base_url` | `character varying(512)` | 否 | `String` |
| `secret_ref` | `character varying(128)` | 否 | `String` |
| `enabled` | `boolean` | 否 | `bool` |
| `config_json` | `jsonb` | 否 | `serde_json::Value` |
| `health_status` | `character varying(32)` | 否 | `String` |
| `last_success_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `last_error` | `text` | 否 | `String` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `role` | `character varying(32)` | 否 | `String` |
| `default_sync_domain` | `character varying(16)` | 否 | `String` |
| `scan_enabled` | `boolean` | 否 | `bool` |
| `playback_enabled` | `boolean` | 否 | `bool` |
| `is_default_base` | `boolean` | 否 | `bool` |

## `subscription_intents` (8 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 是 | `Option<Uuid>` |
| `tmdb_id` | `character varying(64)` | 否 | `String` |
| `media_type` | `character varying(16)` | 否 | `String` |
| `status` | `character varying(32)` | 否 | `String` |
| `detail` | `jsonb` | 否 | `serde_json::Value` |
| `first_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `last_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `sync_library_runs` (8 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `run_id` | `uuid` | 否 | `Uuid` |
| `library_name` | `character varying(256)` | 否 | `String` |
| `expected` | `integer` | 否 | `i32` |
| `received` | `integer` | 否 | `i32` |
| `complete` | `boolean` | 否 | `bool` |
| `counts` | `jsonb` | 否 | `serde_json::Value` |
| `error` | `text` | 否 | `String` |

## `sync_outbox` (15 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `outbox_id` | `uuid` | 否 | `Uuid` |
| `target_source_id` | `uuid` | 否 | `Uuid` |
| `user_id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `episode_id` | `uuid` | 是 | `Option<Uuid>` |
| `action_type` | `character varying(32)` | 否 | `String` |
| `payload_json` | `jsonb` | 否 | `serde_json::Value` |
| `origin_event_id` | `character varying(128)` | 否 | `String` |
| `status` | `character varying(32)` | 否 | `String` |
| `retry_count` | `integer` | 否 | `i32` |
| `next_retry_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `last_readback_json` | `jsonb` | 否 | `serde_json::Value` |
| `last_error` | `text` | 否 | `String` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `sync_runs` (10 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `run_id` | `uuid` | 否 | `Uuid` |
| `source_id` | `uuid` | 是 | `Option<Uuid>` |
| `trigger` | `character varying(32)` | 否 | `String` |
| `dry_run` | `boolean` | 否 | `bool` |
| `status` | `character varying(32)` | 否 | `String` |
| `complete` | `boolean` | 否 | `bool` |
| `started_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `finished_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `counts` | `jsonb` | 否 | `serde_json::Value` |
| `error` | `text` | 否 | `String` |

## `tombstones` (17 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `tombstone_id` | `uuid` | 否 | `Uuid` |
| `scope` | `character varying(16)` | 否 | `String` |
| `work_id` | `uuid` | 是 | `Option<Uuid>` |
| `episode_id` | `uuid` | 是 | `Option<Uuid>` |
| `resource_id` | `uuid` | 是 | `Option<Uuid>` |
| `reason` | `text` | 否 | `String` |
| `actor` | `character varying(64)` | 否 | `String` |
| `active` | `boolean` | 否 | `bool` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `restored_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `restored_by` | `character varying(64)` | 否 | `String` |
| `media_type` | `character varying(16)` | 是 | `Option<String>` |
| `title_snapshot` | `character varying(512)` | 是 | `Option<String>` |
| `year_snapshot` | `integer` | 是 | `Option<i32>` |
| `tmdb_snapshot` | `character varying(64)` | 是 | `Option<String>` |
| `imdb_snapshot` | `character varying(64)` | 是 | `Option<String>` |
| `identity_fingerprint` | `character varying(256)` | 是 | `Option<String>` |

## `user_episode_state` (12 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `user_id` | `uuid` | 否 | `Uuid` |
| `episode_id` | `uuid` | 否 | `Uuid` |
| `is_played` | `boolean` | 否 | `bool` |
| `playback_position_ticks` | `bigint` | 否 | `i64` |
| `last_played_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `manual_locked` | `boolean` | 否 | `bool` |
| `manual_locked_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `last_played_source` | `character varying(32)` | 否 | `String` |
| `watched_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `observed_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `synced_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |

## `user_mode_grants` (12 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `user_id` | `uuid` | 否 | `Uuid` |
| `mode` | `character varying(16)` | 否 | `String` |
| `can_read` | `boolean` | 否 | `bool` |
| `can_write_state` | `boolean` | 否 | `bool` |
| `can_play` | `boolean` | 否 | `bool` |
| `can_export` | `boolean` | 否 | `bool` |
| `login_alias` | `character varying(64)` | 是 | `Option<String>` |
| `space_password_hash` | `character varying(256)` | 是 | `Option<String>` |
| `space_permission_version` | `integer` | 否 | `i32` |
| `granted_by` | `character varying(64)` | 否 | `String` |
| `granted_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `revoked_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |

## `user_work_projection` (12 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `user_id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `space` | `character varying(16)` | 否 | `String` |
| `in_resume` | `boolean` | 否 | `bool` |
| `resume_episode_id` | `uuid` | 是 | `Option<Uuid>` |
| `resume_ticks` | `bigint` | 否 | `i64` |
| `resume_sort_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `watch_state` | `character varying(16)` | 否 | `String` |
| `favorite_state` | `character varying(16)` | 否 | `String` |
| `watched_episode_count` | `integer` | 否 | `i32` |
| `total_episode_count` | `integer` | 否 | `i32` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `user_work_state` (25 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `user_id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `is_favorite` | `boolean` | 否 | `bool` |
| `favorite_intent` | `character varying(16)` | 否 | `String` |
| `favorite_suppressed` | `boolean` | 否 | `bool` |
| `is_played` | `boolean` | 否 | `bool` |
| `playback_position_ticks` | `bigint` | 否 | `i64` |
| `last_played_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `personal_rating` | `integer` | 是 | `Option<i32>` |
| `rewatch_worthy` | `boolean` | 否 | `bool` |
| `rewatch_count` | `integer` | 否 | `i32` |
| `personal_tags` | `jsonb` | 否 | `serde_json::Value` |
| `personal_note` | `text` | 否 | `String` |
| `is_pinned` | `boolean` | 否 | `bool` |
| `pinned_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `queue_manual` | `boolean` | 否 | `bool` |
| `queue_override` | `character varying(16)` | 否 | `String` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `personal_rating_updated_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `manual_locked` | `boolean` | 否 | `bool` |
| `manual_locked_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `last_played_source` | `character varying(32)` | 否 | `String` |
| `watched_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `observed_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `synced_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |

## `vl_sessions` (9 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `token_hash` | `character varying(64)` | 否 | `String` |
| `user_id` | `uuid` | 否 | `Uuid` |
| `kind` | `character varying(16)` | 否 | `String` |
| `device` | `character varying(256)` | 否 | `String` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `expires_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `mode_scope` | `character varying(16)` | 是 | `Option<String>` |
| `permission_version` | `integer` | 否 | `i32` |
| `revoked_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |

## `vl_users` (10 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `user_id` | `uuid` | 否 | `Uuid` |
| `username` | `character varying(64)` | 否 | `String` |
| `display_name` | `character varying(128)` | 否 | `String` |
| `password_hash` | `character varying(256)` | 否 | `String` |
| `role` | `character varying(16)` | 否 | `String` |
| `enabled` | `boolean` | 否 | `bool` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `last_login_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `permission_version` | `integer` | 否 | `i32` |

## `watch_events` (7 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `episode_id` | `uuid` | 是 | `Option<Uuid>` |
| `kind` | `character varying(32)` | 否 | `String` |
| `detail` | `jsonb` | 否 | `serde_json::Value` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `user_id` | `uuid` | 是 | `Option<Uuid>` |

## `watch_state` (4 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `work_id` | `uuid` | 否 | `Uuid` |
| `status` | `character varying(32)` | 否 | `String` |
| `progress_seconds` | `integer` | 否 | `i32` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `work_source_membership` (6 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `id` | `uuid` | 否 | `Uuid` |
| `work_id` | `uuid` | 否 | `Uuid` |
| `base_source_id` | `uuid` | 否 | `Uuid` |
| `external_ref` | `character varying(256)` | 否 | `String` |
| `first_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `last_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |

## `works` (49 列)

| 列名 | PG 类型 | 可空 | Rust 类型 |
| --- | --- | --- | --- |
| `work_id` | `uuid` | 否 | `Uuid` |
| `media_type` | `character varying(16)` | 否 | `String` |
| `canonical_title` | `character varying(512)` | 否 | `String` |
| `original_title` | `character varying(512)` | 否 | `String` |
| `sort_title` | `character varying(512)` | 否 | `String` |
| `year` | `integer` | 是 | `Option<i32>` |
| `overview` | `text` | 否 | `String` |
| `poster_path` | `character varying(1024)` | 否 | `String` |
| `backdrop_path` | `character varying(1024)` | 否 | `String` |
| `rating` | `double precision` | 是 | `Option<f64>` |
| `genres` | `jsonb` | 否 | `serde_json::Value` |
| `origin_country` | `jsonb` | 否 | `serde_json::Value` |
| `meta_json` | `jsonb` | 否 | `serde_json::Value` |
| `tmdb_id` | `character varying(64)` | 否 | `String` |
| `imdb_id` | `character varying(64)` | 否 | `String` |
| `douban_id` | `character varying(64)` | 否 | `String` |
| `identity_status` | `character varying(16)` | 否 | `String` |
| `primary_category` | `character varying(64)` | 否 | `String` |
| `category_source` | `character varying(16)` | 否 | `String` |
| `category_locked` | `boolean` | 否 | `bool` |
| `asset_status` | `character varying(32)` | 否 | `String` |
| `best_quality` | `character varying(128)` | 否 | `String` |
| `season_count` | `integer` | 否 | `i32` |
| `episode_count` | `integer` | 否 | `i32` |
| `intake_tags` | `jsonb` | 否 | `serde_json::Value` |
| `emby_primary_item_id` | `character varying(128)` | 否 | `String` |
| `is_favorite` | `boolean` | 否 | `bool` |
| `is_played` | `boolean` | 否 | `bool` |
| `merged_into_work_id` | `uuid` | 是 | `Option<Uuid>` |
| `first_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `last_seen_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `created_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `updated_at` | `timestamp with time zone` | 否 | `DateTime<Utc>` |
| `playback_position_ticks` | `bigint` | 是 | `Option<i64>` |
| `last_played_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `sub_category` | `character varying(64)` | 是 | `Option<String>` |
| `personal_rating` | `double precision` | 是 | `Option<f64>` |
| `personal_review` | `text` | 是 | `Option<String>` |
| `personal_tags` | `jsonb` | 是 | `Option<serde_json::Value>` |
| `rewatch_worthy` | `boolean` | 是 | `Option<bool>` |
| `rewatch_count` | `integer` | 是 | `Option<i32>` |
| `personal_note` | `text` | 是 | `Option<String>` |
| `is_pinned` | `boolean` | 是 | `Option<bool>` |
| `pinned_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `personal_rating_updated_at` | `timestamp with time zone` | 是 | `Option<DateTime<Utc>>` |
| `classification_state` | `character varying(16)` | 是 | `Option<String>` |
| `review_status` | `character varying(16)` | 是 | `Option<String>` |
| `classification_evidence` | `jsonb` | 是 | `Option<serde_json::Value>` |
| `last_played_source` | `character varying(32)` | 是 | `Option<String>` |
