/** VL V3 严格领域类型定义（TS 编译期穷举保护，覆盖全部三阶段页面与设置） */

export type Space = 'regular' | 'midnight' | 'av'
export type AdultModeParam = 'exclude' | 'only' | 'av'
export type SourceRole = 'owned_media' | 'provider_stream' | 'ledger_index' | 'integration'
export type SyncDomain = 'film' | 'av' | 'ignore'

export function spaceToAdultMode(space: Space): AdultModeParam {
  switch (space) {
    case 'regular':
      return 'exclude'
    case 'midnight':
      return 'only'
    case 'av':
      return 'av'
  }
}

export function spaceLabel(space: Space): string {
  switch (space) {
    case 'regular':
      return '常规'
    case 'midnight':
      return '午夜'
    case 'av':
      return 'AV'
  }
}

export interface VlUserInfo {
  user_id: string
  username: string
  display_name: string
  role: 'super_admin' | 'admin' | 'user'
  enabled: boolean
  allowed_spaces?: Space[]
}

export interface AuthMeResponse {
  ok: boolean
  user: VlUserInfo | null
  allowed_spaces: Space[]
  is_admin: boolean
  login_required: boolean
  super_username?: string | null
  super_has_password?: boolean | null
}

export interface SourceItem {
  source_id: string
  name: string
  custom_name?: string
  kind: string
  role: SourceRole
  default_sync_domain: SyncDomain
  enabled: boolean
  scan_enabled: boolean
  playback_enabled: boolean
  is_default_base: boolean
  health?: string
  health_status?: string
  last_success_at?: string | null
  last_error?: string
  progress_sync?: boolean
  provider_priority?: number
}

export interface SpaceLockItem {
  space: Space
  has_grant: boolean
  has_space_password: boolean
  login_alias: string | null
  custom_path_slug?: string | null
  hide_default_slug?: boolean
  space_permission_version: number
}

export interface AvMetaInfo {
  canonical_code: string
  identity_track: string
  primary_av_category: string
  version_categories: string[]
  av_tags: string[]
  has_zh_sub: boolean
  is_playable: boolean
  actresses: string[]
  people?: Array<{ name: string; role: string }>
  studio: string
  release_date?: string
  duration_seconds?: number
}

export interface WorkListItem {
  work_id: string
  emby_id: string
  media_type: 'movie' | 'tv' | string
  title: string
  original_title?: string
  overview?: string
  year: number | null
  rating: number | null
  category: string
  top_group?: string
  classification_state?: string
  review_status?: string
  asset_status: string
  in_library: boolean
  source_label?: string
  best_quality?: string
  season_count?: number | null
  episode_count?: number | null
  tmdb_id?: string | null
  is_favorite: boolean
  favorite_intent?: string
  is_subscribed?: boolean
  is_played: boolean
  is_finished?: boolean
  personal_rating: number | null
  rewatch_worthy: boolean
  rewatch_count?: number
  personal_tags?: string[]
  personal_note?: string
  is_pinned?: boolean
  progress_pct?: number
  poster_url: string
  backdrop_url?: string
  watch?: any
  av_meta?: AvMetaInfo | null
}

export interface WorkDetail extends WorkListItem {
  overview?: string
  genres?: string[]
  origin_country?: string[]
  imdb_id?: string | null
  category_locked?: boolean
  category_lock_label?: string
  mp_configured?: boolean
  avdb_base_url?: string
  subscription?: any
  episodes?: Array<{
    episode_id: string
    season: number
    episode: number
    title: string
    best_quality: string
    is_played: boolean
    premiere_date: string | null
    air_status: string
    has_resource: boolean
    is_placeholder: boolean
  }>
  resources?: Array<{
    resource_id: string
    source_name: string
    display_name: string
    file_name: string
    container?: string
    size_bytes?: number
    height?: number
    dynamic_range?: string
    source_type?: string
    availability?: string
  }>
}

export interface WatchQueueGroup {
  group: string
  label: string
  count: number
  items: WorkListItem[]
}

export interface WatchQueueResponse {
  bucket: 'queued' | 'watching'
  total: number
  counts: {
    watching?: number
    queued?: number
    ready?: number
    new?: number
    [k: string]: number | undefined
  }
  groups: WatchQueueGroup[]
}

export interface HistoryItem {
  work_id: string
  title: string
  year: number | null
  media_type: string
  category: string
  watched_at: string
  source?: string
  episode_label?: string
  personal_rating?: number | null
  rating?: number | null
  poster_url?: string
}

export interface FavoritePerson {
  person_id: string
  tmdb_person_id?: number | null
  name: string
  role: string
  note: string
  known_for: string[]
  created_at?: string
  work_count: number
  sample_titles: string[]
  avatar_url: string
  scope: Space | string
}

export interface PersonSearchCandidate {
  tmdb_person_id?: number
  name: string
  original_name?: string
  role?: string
  avatar_path?: string
  avatar_url?: string
  known_for?: string[]
}

export interface RatingsSummary {
  total_works?: number
  rated_count?: number
  favorite_count?: number
  rewatch_count?: number
  unrated_played_count?: number
  avg_personal?: number | null
  avg_public?: number | null
  avg_diff?: number | null
  distribution: Array<{ score: number; count: number }>
  tier_counts: Record<string, number>
  anchors: Record<string, string[]>
}

export interface CollectionSummary {
  collection_id: string
  name: string
  description: string
  item_count: number
  scope?: string
  cover_url?: string
  sample_titles?: string[]
  items?: Array<{ work_id: string; title: string }>
}

export interface SmartPlaylistSummary {
  id: string
  name: string
  description?: string
  count: number
  scope?: string
  rule_summary?: string
  sample_posters?: string[]
}

export interface TombstoneItem {
  tombstone_id: string
  scope: string
  is_purged_fingerprint?: boolean
  space?: string
  work_id: string | null
  title: string
  year: number | null
  media_type?: string
  primary_category?: string
  primary_av_category?: string
  canonical_code?: string
  category_label?: string
  reason_kind?: string
  reason_label?: string
  poster_url?: string
  reason: string
  identity_fingerprint?: string
  created_at: string
}

export interface TombstonesEnrichedResponse {
  items: TombstoneItem[]
  total: number
  total_in_space: number
  purged_fingerprints: number
  facets: {
    by_reason: Record<string, number>
    by_category: Record<string, number>
  }
}

export interface AvdbConfig {
  configured: boolean
  source_id?: string
  name: string
  base_url: string
  username: string
  has_password: boolean
  enabled: boolean
  health_status: string
  last_success_at?: string | null
  last_error?: string
}

export interface AvdbSubscriptionItem {
  id: number | string
  movie_id: string
  number: string
  title: string
  cover_url: string
  release_date: string
  mode: string
  quality: string
  require_cnsub: boolean
  uncensored_mode: string | null
  active: boolean
  completed: boolean
  last_error: string
  work_id: string
  rating?: number | null
  asset_state: 'owned_playable' | 'ledger_only' | 'untracked'
  subscription_state: 'active' | 'paused' | 'completed' | 'source_error'
}

export interface AvdbActorSubscriptionItem {
  id: number | string
  actor_id: string
  actor_name: string
  avatar_url: string
  mode: string
  quality: string
  require_cnsub: boolean
  uncensored_mode: string | null
  active: boolean
  completed?: boolean
  last_checked_at?: string | null
  last_error: string
  owned_count: number
  movie_count?: number
  subscription_state: 'active' | 'paused' | 'completed' | 'source_error'
}

export interface AvdbSubscriptionsResponse {
  configured: boolean
  config?: AvdbConfig
  synced_at: string | null
  javdb_account: {
    reachable?: boolean
    javdb_logged_in?: boolean
    javdb_username?: string
    warning?: string
  }
  counts: {
    active_total: number
    completed_total: number
    loaded_items: number
    owned_playable: number
    ledger_only: number
    untracked: number
    paused: number
    error: number
    actor_total?: number
    actor_active?: number
    actor_paused?: number
  }
  items: AvdbSubscriptionItem[]
  actor_items?: AvdbActorSubscriptionItem[]
}

export interface ReviewQueueItem {
  work_id: string
  title: string
  year: number | null
  media_type: string
  classification_state: string
  primary_category: string
  review_status: string
  asset_status: string
  tmdb_id: string
  douban_id: string
  reason: string
  can_undo: boolean
}

export interface TopCategoryItem {
  name: string
  count: number
  children?: Array<{ key: string; name: string; count: number }>
}

export interface DashboardPayload {
  version: string
  adult_mode: string
  mp_subscriptions_total?: number
  avdb_status?: {
    configured?: boolean
    enabled?: boolean
    health_status?: string
    movie_count?: number
    actor_count?: number
    warning?: string
  }
  emby_mount: {
    server_name: string
    server_id: string
    username: string
  }
  totals: {
    works: number
    works_owned: number
    works_intent: number
    movies: number
    series: number
    episodes: number
    favorites: number
    watchlist: number
    watching: number
    subscriptions: number
    collections: number
    favorite_persons: number
    rated: number
    rewatch?: number
    tombstones?: number
    missing_center_total?: number
    pending_review: number
  }
  top_categories?: TopCategoryItem[]
  smart_playlists?: SmartPlaylistSummary[]
  home_board?: any
  sources: SourceItem[]
  backup_files: Array<{ name: string; size?: number; mtime?: string }>
  backup_settings: {
    enabled?: boolean
    interval_hours?: number
    max_keep?: number
    last_backup_at?: string | null
  }
  trakt?: {
    connected?: boolean
    username?: string
    last_sync_at?: string | null
  }
  tmdb_configured?: boolean
}
