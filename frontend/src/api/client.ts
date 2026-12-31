import type {
  AuthMeResponse,
  AvdbConfig,
  AvdbSubscriptionsResponse,
  CollectionSummary,
  DashboardPayload,
  FavoritePerson,
  HistoryItem,
  PersonSearchCandidate,
  RatingsSummary,
  ReviewQueueItem,
  SmartPlaylistSummary,
  SourceItem,
  SourceRole,
  Space,
  SpaceLockItem,
  SyncDomain,
  TombstoneItem,
  VlUserInfo,
  WatchQueueResponse,
  WorkDetail,
  WorkListItem,
} from '../types/vl'
import { spaceToAdultMode } from '../types/vl'

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const isForm = init?.body instanceof FormData
  const headers: Record<string, string> = isForm
    ? { ...((init?.headers as Record<string, string>) || {}) }
    : { 'Content-Type': 'application/json', ...((init?.headers as Record<string, string>) || {}) }
  const res = await fetch(url, {
    credentials: 'include',
    ...init,
    headers,
  })
  const text = await res.text()
  let data: any = {}
  try {
    data = text ? JSON.parse(text) : {}
  } catch {
    data = { detail: text }
  }
  if (!res.ok) {
    throw new Error(data.detail || data.error || `HTTP ${res.status}`)
  }
  return data as T
}

function qs(params: Record<string, any>): string {
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === '') continue
    sp.set(k, String(v))
  }
  const s = sp.toString()
  return s ? `?${s}` : ''
}

export function coverScopePrefix(scope: string): string {
  if (scope === 'midnight') return '/midnight'
  if (scope === 'av') return '/AV'
  return '/regular'
}

export const vlApi = {
  // 鉴权与账号权限
  authMe: () => req<AuthMeResponse>('/api/v1/auth/me'),
  login: (username: string, password: string) =>
    req<{ ok: boolean; user: VlUserInfo }>('/api/v1/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  logout: () => req<{ ok: boolean }>('/api/v1/auth/logout', { method: 'POST' }),
  enterKidsMode: (body?: {
    target_kids_user_id?: string
    age_tier?: string
    policy_override?: Record<string, any>
    pin?: string
    password?: string
    confirm?: boolean
  }) =>
    req<{
      ok: boolean
      kids_mode_active: boolean
      kids_mode_source: string
      active_kids_profile_id?: string | null
      effective_kids_policy?: Record<string, any> | null
      has_parent_pin?: boolean
    }>('/api/v1/auth/kids-mode/enter', { method: 'POST', body: JSON.stringify(body || {}) }),
  updateKidsAgeTier: (body: { age_tier: string; pin?: string; password?: string; confirm?: boolean }) =>
    req<{
      ok: boolean
      kids_mode_active: boolean
      age_tier: string
      max_certification: string
      effective_kids_policy?: Record<string, any> | null
    }>('/api/v1/auth/kids-mode/tier', { method: 'PUT', body: JSON.stringify(body) }),
  exitKidsMode: (body: { pin?: string; password?: string; confirm?: boolean }) =>
    req<{ ok: boolean; kids_mode_active: boolean }>('/api/v1/auth/kids-mode/exit', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  updateParentPin: (body: { pin?: string; current_password?: string; clear?: boolean }) =>
    req<{ ok: boolean; has_parent_pin: boolean }>('/api/v1/auth/parent-pin', {
      method: 'PUT',
      body: JSON.stringify(body),
    }),

  // 看板
  dashboard: (space: Space) =>
    req<DashboardPayload>(`/api/v1/dashboard?adult_mode=${spaceToAdultMode(space)}`),

  // 海报墙与作品详情
  listWorks: (
    space: Space,
    params: {
      q?: string
      media_type?: string
      category?: string
      sub_group?: string
      cat_filter?: string
      region?: string
      decade?: string
      year?: number
      midnight_tier?: string
      midnight_region?: string
      kids_sub?: string
      quality_tier?: string
      only_anim?: boolean
      exclude_anim?: boolean
      only_zh_sub?: boolean
      favorite_only?: boolean
      played_filter?: string
      stale_only?: boolean
      min_rewatch?: number
      min_personal_rating?: number
      min_rating?: number
      collection_id?: string
      smart_playlist_id?: string
      person_name?: string
      sort_by?: string
      sort_order?: 'asc' | 'desc'
      standard_av_only?: boolean
      group_series?: boolean
      page?: number
      page_size?: number
    } = {},
  ) =>
    req<{
      items: WorkListItem[]
      total: number
      page: number
      page_size: number
      status_counts?: Record<string, number>
      sub_group_counts?: Record<string, number>
      category_counts?: Record<string, number>
    }>(
      `/api/v1/works${qs({ ...params, adult_mode: spaceToAdultMode(space) })}`,
    ),
  triggerAsyncSync: () => req<any>('/api/v1/sync/emby-new/async', { method: 'POST', body: '{}' }),
  searchExternal: (q: string, space: Space, limit = 18) =>
    req<{
      query: string
      configured: boolean
      provider: 'tmdb' | 'avdb' | string
      warning?: string
      items: Array<Record<string, any>>
    }>(`/api/v1/search/external${qs({ q, adult_mode: spaceToAdultMode(space), limit })}`),
  reclassifyAv: (cleanEmptyShells = true) =>
    req<any>(`/api/v1/av/reclassify${qs({ clean_empty_shells: cleanEmptyShells })}`, { method: 'POST', body: '{}' }),
  startPosterHdUpgrade: (space: 'all' | 'regular' | 'midnight' | 'av' = 'all', minWidth = 650) =>
    req<any>(`/api/v1/posters/upgrade-hd${qs({ space, min_width: minWidth })}`, { method: 'POST', body: '{}' }),
  getPosterHdUpgradeStatus: () => req<any>('/api/v1/posters/upgrade-hd/status'),
  getWork: (workId: string) => req<WorkDetail>(`/api/v1/works/${encodeURIComponent(workId)}`),
  setFavorite: (workId: string, value: boolean) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/favorite`, {
      method: 'POST',
      body: JSON.stringify({ value }),
    }),
  setWatchStatus: (
    workId: string,
    watchStatus: 'none' | 'want' | 'watching' | 'watched',
    opts?: { progress_ticks?: number; season_number?: number; episode_number?: number },
  ) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/watch-status`, {
      method: 'PUT',
      body: JSON.stringify({
        watch_status: watchStatus,
        updated_at_ms: Date.now(),
        device_id: 'vl-web',
        ...(opts || {}),
      }),
    }),
  setPlayed: (workId: string, value: boolean) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/played`, {
      method: 'POST',
      body: JSON.stringify({ value }),
    }),
  quickRate: (
    workId: string,
    body: { personal_rating?: number; rewatch_worthy?: boolean; personal_note?: string },
  ) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/quick-rate`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  updatePersonalReview: (
    workId: string,
    body: {
      personal_rating?: number
      rewatch_worthy?: boolean
      rewatch_count?: number
      personal_tags?: string[]
      personal_note?: string
      is_pinned?: boolean
    },
  ) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/review`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  updateWorkCategory: (workId: string, primaryCategory: string, subCategory?: string, locked = true) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/category`, {
      method: 'PATCH',
      body: JSON.stringify({ primary_category: primaryCategory, sub_category: subCategory, locked }),
    }),
  setMidnightTier: (workId: string, tier: 'art' | 'adult' | 'auto') =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/midnight-tier`, {
      method: 'POST',
      body: JSON.stringify({ tier }),
    }),
  watchQueueAction: (workId: string, action: string) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/watch-queue`, {
      method: 'POST',
      body: JSON.stringify({ action }),
    }),
  tombstoneWork: (workId: string, reason = '用户从 V3 界面移入回收站') =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/tombstone`, {
      method: 'POST',
      body: JSON.stringify({ reason }),
    }),
  batchWorksAction: (body: {
    work_ids: string[]
    action: 'category' | 'collection' | 'played' | 'unplayed' | 'favorite' | 'unfavorite' | 'tombstone'
    category?: string
    collection_id?: string
    reason?: string
  }) =>
    req<any>('/api/v1/works/batch', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  pushMpSubscribe: (workId: string) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/mp-subscribe`, {
      method: 'POST',
      body: '{}',
    }),
  cancelMpSubscribe: (workId: string) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/mp-subscribe`, { method: 'DELETE' }),

  // 播放线路与备用直链、TMDB 绑定与去重合并
  getWorkStreams: (workId: string, refresh = false, includeAll = false) => {
    const qs = new URLSearchParams()
    if (refresh) qs.set('refresh', '1')
    if (includeAll) qs.set('include_all', '1')
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return req<any>(`/api/v1/works/${encodeURIComponent(workId)}/streams${suffix}`)
  },
  setPreferredStream: (workId: string, streamKey: string) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/streams/preferred`, {
      method: 'POST',
      body: JSON.stringify({ stream_key: streamKey }),
    }),
  addBackupStream: (
    workId: string,
    body: { label: string; url: string; quality?: string; container?: string },
  ) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/streams/backup`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  deleteBackupStream: (workId: string, backupId: string) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/streams/backup/${encodeURIComponent(backupId)}`, {
      method: 'DELETE',
    }),
  getTmdbCandidates: (workId: string, q = '', year?: number) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/tmdb-candidates${qs({ q, year })}`),
  bindWorkTmdb: (workId: string, tmdbId: string) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/bind-tmdb`, {
      method: 'POST',
      body: JSON.stringify({ tmdb_id: tmdbId }),
    }),
  patchWorkMetadata: (
    workId: string,
    body: {
      title?: string
      original_title?: string
      year?: number | null
      media_type?: string
      tmdb_id?: string
      imdb_id?: string
      overview?: string
      refresh_from_tmdb?: boolean
    },
  ) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/metadata`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  mergeWorkInto: (workId: string, intoWorkId: string) =>
    req<any>(`/api/v1/works/${encodeURIComponent(workId)}/merge-into`, {
      method: 'POST',
      body: JSON.stringify({ into_work_id: intoWorkId }),
    }),

  // 追看队列与观看历史（完整 6 维筛选）
  getWatchQueue: (space: Space, bucket: 'watching' | 'queued', q = '', mediaType = '') =>
    req<WatchQueueResponse>(
      `/api/v1/watch-queue${qs({ bucket, q, media_type: mediaType, adult_mode: spaceToAdultMode(space) })}`,
    ),
  listHistory: (
    space: Space,
    params: {
      q?: string
      media_type?: string
      category?: string
      genre?: string
      status?: string
      source?: string
      year?: number
      page?: number
      page_size?: number
    } = {},
  ) =>
    req<{ items: HistoryItem[]; total: number; page: number; page_size: number; stats?: any; filters?: any }>(
      `/api/v1/history${qs({ ...params, adult_mode: spaceToAdultMode(space) })}`,
    ),

  // 人物收藏
  listFavoritePersons: (space: Space) =>
    req<FavoritePerson[]>(`/api/v1/persons/favorites?adult_mode=${spaceToAdultMode(space)}`),
  searchPersons: (q: string, space: Space = 'regular') =>
    req<{ query: string; items: PersonSearchCandidate[] }>(
      `/api/v1/persons/search${qs({ q, adult_mode: spaceToAdultMode(space) })}`,
    ),
  addFavoritePerson: (body: {
    name: string
    role?: string
    note?: string
    tmdb_person_id?: number
    avatar_path?: string
    known_for?: string[]
    scope: Space
  }) => req<any>('/api/v1/persons/favorites', { method: 'POST', body: JSON.stringify(body) }),
  removeFavoritePerson: (name: string) =>
    req<any>(`/api/v1/persons/favorites/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  getPersonAllWorks: (name: string, space: Space) =>
    req<{
      name: string
      scope: string
      tmdb_ok: boolean
      counts: { total: number; owned: number; intent: number; outside: number; not_in_library: number; movie: number; tv: number }
      items: Array<{
        work_id?: string
        tmdb_id: string
        media_type: string
        title: string
        year?: number | null
        rating?: number | null
        poster_url?: string
        state: 'owned' | 'intent' | 'outside'
        is_favorite?: boolean
        is_played?: boolean
        personal_rating?: number | null
      }>
    }>(`/api/v1/persons/works${qs({ name, adult_mode: spaceToAdultMode(space) })}`),
  togglePersonWorkWant: (body: {
    name: string
    tmdb_id: string
    media_type: string
    title: string
    year?: number | null
    poster_path?: string
    value: boolean
    scope?: string
  }) => req<any>('/api/v1/persons/works/want', { method: 'POST', body: JSON.stringify(body) }),

  // 个人评分中心
  getRatingsSummary: (space: Space) =>
    req<RatingsSummary>(`/api/v1/ratings/summary?adult_mode=${spaceToAdultMode(space)}`),
  listRatingsWorks: (
    space: Space,
    params: {
      mode?: string
      tier?: string
      score?: number
      category?: string
      q?: string
      sort_by?: string
      page?: number
      page_size?: number
    } = {},
  ) =>
    req<{ total: number; page: number; page_size: number; items: WorkListItem[]; category_counts?: Record<string, number> }>(
      `/api/v1/ratings/works${qs({ ...params, adult_mode: spaceToAdultMode(space) })}`,
    ),

  // 自定义片单与智能片单（含模板、预览、创建/编辑/删除与归属分配）
  listCollections: (space: Space) =>
    req<CollectionSummary[]>(`/api/v1/collections?adult_mode=${spaceToAdultMode(space)}`),
  getBoxsetsOrder: (space: Space) =>
    req<{ items: Array<{ id: string; name: string; kind: string; visible: boolean }>; hidden: string[] }>(
      `/api/v1/collections/boxsets-order?adult_mode=${spaceToAdultMode(space)}`,
    ),
  reorderCollections: (body: { order: string[]; adult_mode: string }) =>
    req<any>('/api/v1/collections/reorder', { method: 'POST', body: JSON.stringify(body) }),
  reorderSmartPlaylists: (order: string[]) =>
    req<any>('/api/v1/smart-playlists/reorder', { method: 'POST', body: JSON.stringify({ order }) }),
  createCollection: (body: { name: string; description?: string }) =>
    req<any>('/api/v1/collections', { method: 'POST', body: JSON.stringify(body) }),
  renameCollection: (collectionId: string, body: { name: string; description?: string }) =>
    req<any>(`/api/v1/collections/${encodeURIComponent(collectionId)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  deleteCollection: (collectionId: string) =>
    req<any>(`/api/v1/collections/${encodeURIComponent(collectionId)}`, { method: 'DELETE' }),
  addCollectionItem: (collectionId: string, workId: string) =>
    req<any>(`/api/v1/collections/${encodeURIComponent(collectionId)}/items`, {
      method: 'POST',
      body: JSON.stringify({ work_id: workId }),
    }),
  removeCollectionItem: (collectionId: string, workId: string) =>
    req<any>(`/api/v1/collections/${encodeURIComponent(collectionId)}/items/${encodeURIComponent(workId)}`, {
      method: 'DELETE',
    }),
  setCollectionAssignment: (boxsetId: string, containerKey: string, space: Space) =>
    req<any>('/api/v1/collections/assignment', {
      method: 'POST',
      body: JSON.stringify({ boxset_id: boxsetId, container_key: containerKey, adult_mode: spaceToAdultMode(space) }),
    }),
  listSmartPlaylists: (space: Space) =>
    req<{ items: SmartPlaylistSummary[] } | SmartPlaylistSummary[]>(
      `/api/v1/smart-playlists?adult_mode=${spaceToAdultMode(space)}`,
    ),
  listSmartPlaylistTemplates: (space: Space) =>
    req<{ templates?: any[]; items?: any[] } | any[]>(
      `/api/v1/smart-playlists/templates?adult_mode=${spaceToAdultMode(space)}`,
    ),
  previewSmartPlaylist: (rule: Record<string, any>) =>
    req<{ total: number; items: any[] }>('/api/v1/smart-playlists/preview', {
      method: 'POST',
      body: JSON.stringify({ rule }),
    }),
  createSmartPlaylist: (body: {
    name: string
    desc?: string
    rule: Record<string, any>
    map_to_emby?: boolean
    template_key?: string
  }) => req<any>('/api/v1/smart-playlists', { method: 'POST', body: JSON.stringify(body) }),
  updateSmartPlaylist: (
    spId: string,
    body: { name: string; desc?: string; rule: Record<string, any>; map_to_emby?: boolean; template_key?: string },
  ) =>
    req<any>(`/api/v1/smart-playlists/${encodeURIComponent(spId)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  deleteSmartPlaylist: (spId: string) =>
    req<any>(`/api/v1/smart-playlists/${encodeURIComponent(spId)}`, { method: 'DELETE' }),
  importUrlList: (url: string, collectionName = '') =>
    req<any>('/api/v1/intake/import-url', {
      method: 'POST',
      body: JSON.stringify({ url, collection_name: collectionName }),
    }),
  importTextList: (text: string, collectionName = '') =>
    req<any>('/api/v1/intake/import-text', {
      method: 'POST',
      body: JSON.stringify({ text, collection_name: collectionName }),
    }),

  // 缺源中心与定时追看巡检
  getMissingCenter: (space: Space = 'regular') =>
    req<any>(`/api/v1/missing-center?adult_mode=${spaceToAdultMode(space)}`),
  runWatchProbeNow: (maxItems = 80, force = false) =>
    req<any>(`/api/v1/providers/watch-probe${qs({ max_items: maxItems, force })}`, {
      method: 'POST',
      body: '{}',
    }),

  // 墓碑回收站（C4：分类筛选、无损恢复、单条/批量彻底清除）
  listTombstones: (space?: Space) =>
    req<TombstoneItem[]>(`/api/v1/tombstones${qs({ adult_mode: space ? spaceToAdultMode(space) : 'all', limit: 2000 })}`),
  listTombstonesEnriched: (
    space: Space,
    params: { reason_kind?: string; category?: string; q?: string; include_purged?: boolean; limit?: number } = {},
  ) =>
    req<any>(
      `/api/v1/tombstones/enriched${qs({
        adult_mode: spaceToAdultMode(space),
        limit: params.limit ?? 3000,
        reason_kind: params.reason_kind || undefined,
        category: params.category || undefined,
        q: params.q || undefined,
        include_purged: params.include_purged ? 'true' : undefined,
      })}`,
    ),
  restoreTombstone: (tombstoneId: string) =>
    req<any>(`/api/v1/tombstones/${encodeURIComponent(tombstoneId)}/restore`, { method: 'POST' }),
  restoreTombstonesBatch: (tombstoneIds: string[]) =>
    req<any>('/api/v1/tombstones/restore-batch', {
      method: 'POST',
      body: JSON.stringify({ tombstone_ids: tombstoneIds }),
    }),
  purgeTombstones: (payload: {
    tombstone_ids?: string[]
    purge_filter?: { adult_mode: string; reason_kind?: string; category?: string; q?: string; include_purged?: boolean }
    allow_reimport?: boolean
  }) =>
    req<any>('/api/v1/tombstones/purge', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  // 用户管理、编辑、删除、观影概况与三空间授权（含 P3 儿童模式）
  listUsers: () => req<{ ok: boolean; users: VlUserInfo[] }>('/api/v1/users'),
  createUser: (payload: {
    username: string
    display_name: string
    password: string
    role: 'admin' | 'user'
    spaces?: Space[]
    is_kids?: boolean
    kids_policy?: any
  }) => req<{ ok: boolean; user: VlUserInfo }>('/api/v1/users', { method: 'POST', body: JSON.stringify(payload) }),
  updateUser: (
    userId: string,
    payload: {
      username?: string
      display_name?: string
      password?: string
      enabled?: boolean
      role?: string
      is_kids?: boolean
      kids_policy?: any
    },
  ) =>
    req<{ ok: boolean; user: VlUserInfo }>(`/api/v1/users/${encodeURIComponent(userId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  deleteUser: (userId: string, confirmUsername: string) =>
    req<{ ok: boolean }>(`/api/v1/users/${encodeURIComponent(userId)}?confirm=${encodeURIComponent(confirmUsername)}`, {
      method: 'DELETE',
    }),
  getUserInsights: (userId: string) =>
    req<any>(`/api/v1/users/${encodeURIComponent(userId)}/insights`),
  updateUserGrants: (userId: string, spaces: Space[]) =>
    req<{ ok: boolean; user_id: string; allowed_spaces: Space[] }>(`/api/v1/users/${encodeURIComponent(userId)}/grants`, {
      method: 'POST',
      body: JSON.stringify({ spaces }),
    }),

  // 三空间独立锁
  getSpaceLocks: () => req<{ username: string; spaces: SpaceLockItem[] }>('/api/v1/space-locks'),
  saveSpaceLock: (
    space: Space,
    body: { password?: string | null; login_alias?: string | null; clear_password?: boolean; clear_alias?: boolean },
  ) =>
    req<{ ok: boolean; space: Space; has_space_password: boolean; login_alias: string | null }>(
      `/api/v1/space-locks/${space}`,
      { method: 'POST', body: JSON.stringify(body) },
    ),

  // 基本盘构成宪法 + 媒体源与外部 Emby + 供源池线路策略
  getBaseSources: () => req<any>('/api/v1/base-sources'),
  setInitialSourceVisibility: (visible: boolean) =>
    req<any>('/api/v1/base-sources/initial/visibility', { method: 'POST', body: JSON.stringify({ visible }) }),
  deleteInitialSource: () => req<any>('/api/v1/base-sources/initial', { method: 'DELETE' }),
  selectBaseSource: (kind: 'emby' | 'trakt_collection' | 'none', refSourceId = '') =>
    req<any>('/api/v1/base-sources/base', {
      method: 'POST',
      body: JSON.stringify({ kind, ref_source_id: refSourceId }),
    }),
  syncBaseSource: () => req<any>('/api/v1/base-sources/base/sync', { method: 'POST', body: '{}' }),

  listSourceRoles: () => req<{ total: number; items: SourceItem[] }>('/api/v1/sources/roles'),
  getProvidersOverview: () => req<{ settings: any; providers: any[] }>('/api/v1/providers'),
  getProviderStats: (hours = 24, fresh = 0) =>
    req<any>(`/api/v1/providers/stats${qs({ hours, fresh })}`),
  saveProviderSettings: (body: Record<string, any>) =>
    req<{ ok: boolean; settings: any }>('/api/v1/providers/settings', { method: 'POST', body: JSON.stringify(body) }),
  reorderProviders: (order: string[]) =>
    req<any>('/api/v1/providers/reorder', { method: 'POST', body: JSON.stringify({ order }) }),
  updateProviderDisplayName: (sourceId: string, displayName: string) =>
    req<any>(`/api/v1/providers/${encodeURIComponent(sourceId)}/display-name`, {
      method: 'POST',
      body: JSON.stringify({ display_name: displayName }),
    }),
  updateProviderLines: (sourceId: string, lines: Array<{ url: string; enabled: boolean; name: string; note?: string }>) =>
    req<any>(`/api/v1/providers/${encodeURIComponent(sourceId)}/lines`, {
      method: 'POST',
      body: JSON.stringify({ lines }),
    }),
  updateProviderScope: (sourceId: string, scope: string[]) =>
    req<any>(`/api/v1/providers/${encodeURIComponent(sourceId)}/scope`, {
      method: 'POST',
      body: JSON.stringify({ scope }),
    }),
  promoteFastestProviderLine: (sourceId: string) =>
    req<any>(`/api/v1/providers/${encodeURIComponent(sourceId)}/lines/promote-fastest`, {
      method: 'POST',
      body: '{}',
    }),
  resetProviderCircuit: (sourceId: string) =>
    req<any>(`/api/v1/providers/${encodeURIComponent(sourceId)}/circuit/reset`, { method: 'POST', body: '{}' }),
  reloginProvider: (sourceId: string, username: string, password: string) =>
    req<any>(`/api/v1/providers/${encodeURIComponent(sourceId)}/relogin`, {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  clearProviderPassword: (sourceId: string) =>
    req<any>(`/api/v1/providers/${encodeURIComponent(sourceId)}/password/clear`, { method: 'POST', body: '{}' }),
  testAllProviders: () => req<any>('/api/v1/providers/test-all', { method: 'POST', body: '{}' }),
  testProvider: (sourceId: string) =>
    req<any>(`/api/v1/providers/${encodeURIComponent(sourceId)}/test`, { method: 'POST', body: '{}' }),
  probeMissingProviders: () => req<any>('/api/v1/providers/probe-missing', { method: 'POST', body: '{}' }),
  toggleSourceProgressSync: (sourceId: string, enabled: boolean) =>
    req<any>(`/api/v1/sources/${encodeURIComponent(sourceId)}/progress-sync`, {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    }),
  runProgressSyncNow: () => req<any>('/api/v1/sources/progress-sync/run', { method: 'POST', body: '{}' }),
  runSingleSourceProgressSync: (sourceId: string) =>
    req<any>(`/api/v1/sources/${encodeURIComponent(sourceId)}/progress-sync/run`, { method: 'POST', body: '{}' }),
  getProgressSyncStatus: () => req<any>('/api/v1/sources/progress-sync/status'),
  addEmbySource: (body: {
    name: string
    base_url: string
    username: string
    password: string
    role: SourceRole
    default_sync_domain: SyncDomain
    set_as_default_base: boolean
    mode: string
    lines?: Array<{ url: string; enabled: boolean; name: string; note: string }>
  }) => req<any>('/api/v1/sources/emby', { method: 'POST', body: JSON.stringify(body) }),
  updateSourceRole: (
    sourceId: string,
    patch: Partial<{
      role: SourceRole
      default_sync_domain: SyncDomain
      enabled: boolean
      scan_enabled: boolean
      playback_enabled: boolean
      is_default_base: boolean
    }>,
  ) =>
    req<any>(`/api/v1/sources/${encodeURIComponent(sourceId)}/role`, {
      method: 'POST',
      body: JSON.stringify(patch),
    }),
  syncSource: (sourceId: string) =>
    req<any>(`/api/v1/sources/${encodeURIComponent(sourceId)}/sync`, { method: 'POST' }),
  deleteSource: (sourceId: string) =>
    req<any>(`/api/v1/sources/${encodeURIComponent(sourceId)}`, { method: 'DELETE' }),
  calibrateSources: (dryRun: boolean) =>
    req<{
      dry_run: boolean
      total_sources: number
      changed_count: number
      disabled_porn_count: number
      purged_stream_caches: number
    }>('/api/v1/sources/calibrate', {
      method: 'POST',
      body: JSON.stringify({ dry_run: dryRun }),
    }),

  // 同步策略
  getSyncPolicy: () => req<any>('/api/v1/settings/sync-policy'),
  saveSyncPolicy: (body: {
    watch_interval_days?: number
    today_watch_interval_hours?: number
    sync_interval_hours?: number
    event_notify_enabled?: boolean
    on_demand_query_enabled?: boolean
    auto_relogin_enabled?: boolean
  }) => req<any>('/api/v1/settings/sync-policy', { method: 'POST', body: JSON.stringify(body) }),

  // 订阅中心双轨（MoviePilot vs AVDB）
  listMpSubscriptions: (space: Space) =>
    req<{ configured?: boolean; items: any[]; status?: any }>(
      `/api/v1/mp-subscriptions?adult_mode=${spaceToAdultMode(space)}`,
    ),
  syncMpSubscriptions: () => req<any>('/api/v1/mp-subscriptions/sync', { method: 'POST', body: '{}' }),

  getAvdbConfig: () => req<AvdbConfig>('/api/v1/avdb/config'),
  saveAvdbConfig: (body: { base_url: string; username: string; password?: string; enabled: boolean; test_login: boolean }) =>
    req<{ ok: boolean; config: AvdbConfig; javdb_account: any }>('/api/v1/avdb/config', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  listAvdbSubscriptions: () => req<AvdbSubscriptionsResponse>('/api/v1/avdb/subscriptions'),
  syncAvdbSubscriptions: () => req<any>('/api/v1/avdb/subscriptions/sync', { method: 'POST' }),
  pushAvdbSubscription: (body: { number: string; movie_id?: string; title?: string; require_cnsub?: boolean; uncensored_mode?: string }) =>
    req<any>('/api/v1/avdb/subscriptions/push', { method: 'POST', body: JSON.stringify(body) }),
  cancelAvdbSubscription: (number: string) =>
    req<any>(`/api/v1/avdb/subscriptions/${encodeURIComponent(number)}`, { method: 'DELETE' }),
  pushAvdbActorSubscription: (body: { actor_name: string; actor_id?: string; avatar_url?: string; require_cnsub?: boolean; uncensored_mode?: string; mode?: string }) =>
    req<any>('/api/v1/avdb/actor-subscriptions/push', { method: 'POST', body: JSON.stringify(body) }),
  cancelAvdbActorSubscription: (target: string | number) =>
    req<any>(`/api/v1/avdb/actor-subscriptions/${encodeURIComponent(String(target))}`, { method: 'DELETE' }),

  // 深度外部集成配置（Runtime Config / TMDB / Trakt）
  getRuntimeConfig: () => req<any>('/api/v1/settings/runtime-config'),
  saveRuntimeConfig: (values: Record<string, any>, clear: string[] = [], expected_rev?: number) =>
    req<any>('/api/v1/settings/runtime-config', {
      method: 'POST',
      body: JSON.stringify({ values, clear, expected_rev }),
    }),
  saveTmdbKey: (apiKey: string) =>
    req<any>('/api/v1/settings/tmdb', { method: 'POST', body: JSON.stringify({ api_key: apiKey }) }),
  getTmdbEnrichStatus: () => req<any>('/api/v1/works/enrich-tmdb/status'),
  triggerTmdbEnrich: () => req<any>('/api/v1/works/enrich-tmdb', { method: 'POST', body: '{}' }),
  getTraktStatus: () => req<any>('/api/v1/trakt/status'),
  saveTraktConfig: (body: {
    client_id?: string
    client_secret?: string
    username?: string
    auto_sync?: boolean
    writeback_enabled?: boolean
    sync_lists?: boolean
  }) => req<any>('/api/v1/trakt/config', { method: 'POST', body: JSON.stringify(body) }),
  traktDeviceStart: () =>
    req<{
      ok: boolean
      qr_svg?: string
      device_code: string
      user_code: string
      verification_url: string
      expires_in: number
      interval: number
    }>('/api/v1/trakt/device/start', { method: 'POST', body: '{}' }),
  traktDevicePoll: (deviceCode: string) =>
    req<any>('/api/v1/trakt/device/poll', {
      method: 'POST',
      body: JSON.stringify({ device_code: deviceCode }),
    }),
  syncTraktNow: () => req<any>('/api/v1/trakt/sync', { method: 'POST', body: '{}' }),
  disconnectTrakt: () => req<any>('/api/v1/trakt/disconnect', { method: 'POST', body: '{}' }),

  // 封面工坊（自研风格 + 自定义一级/二级上传删除与状态查询）
  getCoverStyle: () => req<any>('/api/v1/settings/cover-style'),
  saveCoverStyle: (primary: 'arch' | 'stack', secondary: 'arch' | 'stack') =>
    req<any>('/api/v1/settings/cover-style', { method: 'POST', body: JSON.stringify({ primary, secondary }) }),
  getCustomCoverStatus: (scope: string, itemId: string, level: 'primary' | 'secondary') =>
    req<{ scope: string; item_id: string; level: string; has_custom: boolean; tag: string }>(
      `/api/v1/settings/cover-custom/status${qs({ scope, item_id: itemId, level })}`,
    ),
  coverImageUrl: (
    scope: string,
    itemId: string,
    level: 'primary' | 'secondary',
    ver?: number | string,
    width?: number,
  ) => {
    const pref = coverScopePrefix(scope)
    const parts = [`level=${level}`]
    if (width && width > 0) parts.push(`w=${Math.floor(width)}`)
    if (ver !== undefined && ver !== null && String(ver) !== '' && ver !== 0) {
      parts.push(`v=${encodeURIComponent(String(ver))}`)
    }
    return `${pref}/emby/Items/${encodeURIComponent(itemId)}/Images/Primary?${parts.join('&')}`
  },
  uploadCustomCover: async (scope: string, itemId: string, level: 'primary' | 'secondary', file: File) => {
    const pref = coverScopePrefix(scope)
    const scopeParam = scope === 'shared' ? '&cover_scope=shared' : ''
    const buf = await file.arrayBuffer()
    const res = await fetch(
      `${pref}/emby/Items/${encodeURIComponent(itemId)}/Images/Primary?level=${level}${scopeParam}`,
      {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': file.type || 'application/octet-stream' },
        body: buf,
      },
    )
    if (!res.ok) throw new Error(`上传失败 (HTTP ${res.status})`)
    return { ok: true }
  },
  deleteCustomCover: async (scope: string, itemId: string, level: 'primary' | 'secondary') => {
    const pref = coverScopePrefix(scope)
    const scopeParam = scope === 'shared' ? '&cover_scope=shared' : ''
    const res = await fetch(
      `${pref}/emby/Items/${encodeURIComponent(itemId)}/Images/Primary?level=${level}${scopeParam}`,
      { method: 'DELETE', credentials: 'include' },
    )
    if (!res.ok) throw new Error(`删除失败 (HTTP ${res.status})`)
    return { ok: true }
  },

  // 独立映射设置（主映射 + 合集子列表 + 提权）
  getEmbyViews: (space: Space) =>
    req<any>(`/api/v1/settings/emby-views?adult_mode=${spaceToAdultMode(space)}`),
  saveEmbyViews: (body: {
    order?: string[]
    hidden?: string[]
    granularity?: 'fine' | 'coarse'
    display_modes?: Record<string, string>
    display_names?: Record<string, string>
    adult_mode?: string
    reset?: boolean
  }) => req<any>('/api/v1/settings/emby-views', { method: 'POST', body: JSON.stringify(body) }),
  getMappingSublists: (space: Space) =>
    req<{ containers: any[] }>(`/api/v1/mapping/sublists?adult_mode=${spaceToAdultMode(space)}`),
  saveMappingSublist: (
    containerKey: string,
    order: string[],
    hidden: string[],
    space: Space,
    displayNames?: Record<string, string>,
  ) =>
    req<any>(`/api/v1/mapping/sublists/${encodeURIComponent(containerKey)}`, {
      method: 'POST',
      body: JSON.stringify({
        order,
        hidden,
        display_names: displayNames,
        adult_mode: spaceToAdultMode(space),
      }),
    }),
  togglePromoteBoxset: (boxsetId: string, promoted: boolean, space: Space) =>
    req<any>('/api/v1/mapping/promote-boxset', {
      method: 'POST',
      body: JSON.stringify({ boxset_id: boxsetId, promoted, adult_mode: spaceToAdultMode(space) }),
    }),

  // AV 展示规则（洗版去重 + C26 容器画幅策略）
  getAvDisplaySettings: () => req<any>('/api/v1/settings/av-display'),
  saveAvDisplaySettings: (
    payload:
      | boolean
      | {
          hide_censored_after_cracked?: boolean
          poster_layout_mode?: 'smart' | 'landscape' | 'portrait'
          landscape_ratio?: '16:9' | '3:2'
          category_overrides?: Record<string, 'landscape' | 'portrait'>
        },
  ) =>
    req<any>('/api/v1/settings/av-display', {
      method: 'POST',
      body: JSON.stringify(typeof payload === 'boolean' ? { hide_censored_after_cracked: payload } : payload),
    }),
  probeWorksProvidersBatch: (workIds: string[], forceRefresh = false) =>
    req<{
      ok: boolean
      probed: number
      results: Record<string, { provider_playable: boolean; provider_line_count: number; provider_sources: string[] }>
    }>('/api/v1/works/probe-providers-batch', {
      method: 'POST',
      body: JSON.stringify({ work_ids: workIds, force_refresh: forceRefresh }),
    }),

  // 防灾备份、多目的地 WebDAV、快照下载/恢复/校验与虚拟媒体源开关
  getBackupSettings: () => req<any>('/api/v1/settings/backup'),
  saveBackupSettings: (body: Record<string, any>) =>
    req<any>('/api/v1/settings/backup', { method: 'POST', body: JSON.stringify(body) }),
  listBackups: () => req<{ files: any[] } | any[]>('/api/v1/backups'),
  runBackup: (excludeAv: boolean) =>
    req<{ ok: boolean; file: string; exclude_av: boolean }>(
      `/api/v1/backups/run${excludeAv ? '?exclude_av=true' : ''}`,
      { method: 'POST' },
    ),
  verifyBackup: (filename: string) =>
    req<any>(`/api/v1/backups/${encodeURIComponent(filename)}/verify`, { method: 'POST', body: '{}' }),
  restoreBackup: (filename: string) =>
    req<any>(`/api/v1/backups/${encodeURIComponent(filename)}/restore`, { method: 'POST', body: '{}' }),
  importBackupFile: (file: File, restore = true) => {
    const fd = new FormData()
    fd.append('file', file)
    return req<any>(`/api/v1/backups/import?restore=${restore ? 'true' : 'false'}`, {
      method: 'POST',
      body: fd,
    })
  },
  webdavListDir: (body: { dest_id?: string; target?: string; username?: string; password?: string }) =>
    req<any>('/api/v1/settings/backup/webdav/list', { method: 'POST', body: JSON.stringify(body) }),
  webdavMkdir: (body: { dest_id?: string; target?: string; username?: string; password?: string; name: string }) =>
    req<any>('/api/v1/settings/backup/webdav/mkdir', { method: 'POST', body: JSON.stringify(body) }),
  toggleVirtualMediaSource: (enabled: boolean) =>
    req<any>('/api/v1/settings/virtual-media-source', { method: 'POST', body: JSON.stringify({ enabled }) }),

  // 边界灰区与 AV 分类复核台
  listReviewQueue: (limit = 50, space?: Space) =>
    req<{ counts: { pending_total: number; midnight_grey_total: number; av_pending_total: number }; items: ReviewQueueItem[] }>(
      `/api/v1/review-queue${qs({ limit, adult_mode: space ? spaceToAdultMode(space) : undefined })}`,
    ),
  confirmReview: (workId: string, space: Space, note = '', category = '') =>
    req<any>(`/api/v1/review-queue/${encodeURIComponent(workId)}/confirm`, {
      method: 'POST',
      body: JSON.stringify({ space, note, category }),
    }),
  undoReview: (workId: string) =>
    req<any>(`/api/v1/review-queue/${encodeURIComponent(workId)}/undo`, { method: 'POST' }),

  // AI 2.0 多模型服务商 + 脱敏反馈工单 + F-50 公告 + 兼容旧 Gemini 接口
  getGeminiStatus: () => req<any>('/api/v1/ai/status'),
  saveGeminiConfig: (body: {
    api_key?: string
    clear_api_key?: boolean
    base_url?: string
    model?: string
    enabled?: boolean
  }) => req<any>('/api/v1/ai/config', { method: 'POST', body: JSON.stringify(body) }),
  testGeminiConnection: (body: { api_key?: string; base_url?: string; model?: string } = {}) =>
    req<{ ok: boolean; model: string; base_url: string; latency_ms: number; reply_preview?: string }>(
      '/api/v1/ai/test',
      { method: 'POST', body: JSON.stringify(body) },
    ),
  listPublicAiProviders: () =>
    req<{ ok: boolean; providers: any[] }>('/api/v1/ai/providers/public'),
  listAdminAiProviders: () =>
    req<{ ok: boolean; providers: any[] }>('/api/v1/ai/providers'),
  createAiProvider: (body: {
    vendor: string
    label: string
    base_url?: string
    model?: string
    api_key?: string
    enabled?: boolean
    is_default?: boolean
    supports_chat?: boolean
    supports_translate?: boolean
  }) => req<any>('/api/v1/ai/providers', { method: 'POST', body: JSON.stringify(body) }),
  updateAiProvider: (
    providerId: string,
    body: {
      label?: string
      base_url?: string
      model?: string
      api_key?: string
      enabled?: boolean
      supports_chat?: boolean
      supports_translate?: boolean
    },
  ) =>
    req<any>(`/api/v1/ai/providers/${encodeURIComponent(providerId)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  deleteAiProvider: (providerId: string) =>
    req<any>(`/api/v1/ai/providers/${encodeURIComponent(providerId)}`, { method: 'DELETE' }),
  testAiProvider: (providerId: string) =>
    req<any>(`/api/v1/ai/providers/${encodeURIComponent(providerId)}/test`, {
      method: 'POST',
      body: '{}',
    }),
  setDefaultAiProvider: (providerId: string) =>
    req<any>(`/api/v1/ai/providers/${encodeURIComponent(providerId)}/default`, {
      method: 'POST',
      body: '{}',
    }),
  chatgptOAuthStart: (body: { label?: string; model?: string } = {}) =>
    req<{
      ok: boolean
      session_id: string
      user_code: string
      verification_url: string
      interval: number
      expires_in: number
    }>('/api/v1/ai/oauth/chatgpt/start', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  chatgptOAuthPoll: (sessionId: string) =>
    req<any>('/api/v1/ai/oauth/chatgpt/poll', {
      method: 'POST',
      body: JSON.stringify({ session_id: sessionId }),
    }),
  aiRecommend: (
    space: Space,
    body: {
      prompt: string
      limit?: number
      playable_only?: boolean
      unplayed_only?: boolean
      provider_id?: string
    },
  ) =>
    req<any>('/api/v1/ai/recommend', {
      method: 'POST',
      body: JSON.stringify({ ...body, adult_mode: spaceToAdultMode(space) }),
    }),
  aiSavePlaylist: (
    space: Space,
    body: { name: string; description?: string; work_ids: string[] },
  ) =>
    req<{ ok: boolean; collection_id: string; name: string; added_count: number }>(
      '/api/v1/ai/recommend/save-playlist',
      {
        method: 'POST',
        body: JSON.stringify({ ...body, adult_mode: spaceToAdultMode(space) }),
      },
    ),
  aiSemanticSearch: (space: Space, query: string, providerId?: string) =>
    req<any>('/api/v1/ai/semantic-search', {
      method: 'POST',
      body: JSON.stringify({
        query,
        adult_mode: spaceToAdultMode(space),
        provider_id: providerId || undefined,
      }),
    }),
  aiViewingInsights: (space: Space, providerId?: string) =>
    req<any>('/api/v1/ai/insights', {
      method: 'POST',
      body: JSON.stringify({
        adult_mode: spaceToAdultMode(space),
        provider_id: providerId || undefined,
      }),
    }),
  aiChat: (
    space: Space,
    messages: Array<{ role: 'user' | 'assistant'; content: string }>,
    providerId?: string,
  ) =>
    req<{
      ok: boolean
      space: string
      reply: string
      picks: any[]
      followups: string[]
      feedback_card?: any
      model: string
      provider_id?: string
      vendor?: string
    }>('/api/v1/ai/chat', {
      method: 'POST',
      body: JSON.stringify({
        messages,
        adult_mode: spaceToAdultMode(space),
        provider_id: providerId || undefined,
      }),
    }),
  aiChatStream: async (
    space: Space,
    messages: Array<{ role: 'user' | 'assistant'; content: string }>,
    opts: {
      providerId?: string
      signal?: AbortSignal
      onDelta?: (text: string) => void
      onPicks?: (picks: any[]) => void
      onActionCard?: (card: any) => void
      onFeedbackCard?: (card: any) => void
      onDone?: (meta: any) => void
      onError?: (msg: string) => void
    } = {},
  ) => {
    const res = await fetch('/api/v1/ai/chat', {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
      },
      body: JSON.stringify({
        messages,
        adult_mode: spaceToAdultMode(space),
        provider_id: opts.providerId || undefined,
        stream: true,
      }),
      signal: opts.signal,
    })
    const ctype = (res.headers.get('content-type') || '').toLowerCase()
    if (!res.ok) {
      const txt = await res.text()
      let msg = `HTTP ${res.status}`
      try {
        const j = JSON.parse(txt)
        msg = j.detail || j.error || msg
      } catch {
        if (txt) msg = txt.slice(0, 200)
      }
      throw new Error(msg)
    }
    if (!ctype.includes('text/event-stream') || !res.body) {
      const data = await res.json()
      if (data?.ok === false) {
        throw new Error(data.error || data.detail || 'AI 未就绪')
      }
      if (data?.reply) opts.onDelta?.(String(data.reply))
      if (Array.isArray(data?.picks) && data.picks.length) opts.onPicks?.(data.picks)
      if (data?.action_card) opts.onActionCard?.(data.action_card)
      if (data?.feedback_card) opts.onFeedbackCard?.(data.feedback_card)
      opts.onDone?.(data)
      return
    }

    const reader = res.body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buffer = ''
    let curEvent = 'message'
    let curData: string[] = []

    const flushEvent = () => {
      if (!curData.length) {
        curEvent = 'message'
        return
      }
      const raw = curData.join('\n')
      const evName = curEvent
      curEvent = 'message'
      curData = []
      try {
        const parsed = JSON.parse(raw)
        if (evName === 'delta' && typeof parsed?.text === 'string') {
          opts.onDelta?.(parsed.text)
        } else if (evName === 'picks' && Array.isArray(parsed?.picks)) {
          opts.onPicks?.(parsed.picks)
        } else if (evName === 'action_card' && parsed && typeof parsed === 'object') {
          opts.onActionCard?.(parsed)
        } else if (evName === 'feedback_card' && parsed && typeof parsed === 'object') {
          opts.onFeedbackCard?.(parsed)
        } else if (evName === 'done') {
          opts.onDone?.(parsed)
        } else if (evName === 'error') {
          opts.onError?.(parsed?.error || 'AI 流式生成异常')
        }
      } catch {
        if (evName === 'delta' && raw) opts.onDelta?.(raw)
      }
    }

    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const lines = buffer.split(/\r?\n/)
      buffer = lines.pop() ?? ''
      for (const line of lines) {
        if (line === '') {
          flushEvent()
        } else if (line.startsWith('event:')) {
          curEvent = line.slice(6).trim()
        } else if (line.startsWith('data:')) {
          curData.push(line.slice(5).trimStart())
        }
      }
    }
    if (buffer.trim()) {
      if (buffer.startsWith('data:')) curData.push(buffer.slice(5).trimStart())
      flushEvent()
    }
  },
  aiSuggestWorkMetadata: (workId: string) =>
    req<any>(`/api/v1/ai/works/${encodeURIComponent(workId)}/suggest-metadata`, {
      method: 'POST',
      body: '{}',
    }),

  // P2A 脱敏反馈工单 + Notion 双写配置 + F-50 共创公告
  previewFeedback: (body: { kind: string; title: string; description: string; space?: string }) =>
    req<{
      ok: boolean
      sanitized: { kind: string; title: string; description: string; space_hint: string }
      redacted_fields: string[]
      semantic_hash: string
    }>('/api/v1/feedback/preview', { method: 'POST', body: JSON.stringify(body) }),
  submitFeedback: (body: {
    kind: string
    title: string
    description: string
    client?: string
    app_version?: string
    space?: string
  }) => req<any>('/api/v1/feedback/tickets', { method: 'POST', body: JSON.stringify(body) }),
  listFeedbackTickets: (params: { status?: string; kind?: string; limit?: number } = {}) =>
    req<{ ok: boolean; total: number; summary: Record<string, any>; items: any[] }>(
      `/api/v1/feedback/tickets${qs(params)}`,
    ),
  updateFeedbackTicket: (ticketId: string, body: { status?: string; dev_note?: string }) =>
    req<any>(`/api/v1/feedback/tickets/${encodeURIComponent(ticketId)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  getFeedbackNotionConfig: () => req<any>('/api/v1/feedback/notion-config'),
  saveFeedbackNotionConfig: (body: {
    enabled?: boolean
    api_token?: string
    clear_token?: boolean
    database_id?: string
  }) => req<any>('/api/v1/feedback/notion-config', { method: 'POST', body: JSON.stringify(body) }),
  getCommunityAnnouncements: () => req<any>('/api/v1/community/announcements'),
  saveCommunityAnnouncements: (body: {
    version?: string
    title: string
    summary: string
    vote_url?: string
    proposals?: Array<{ id: string; title: string; votes: number; status: string }>
  }) => req<any>('/api/v1/community/announcements', { method: 'PUT', body: JSON.stringify(body) }),

  // P2B 双域 ActionCard 确认/回滚/任务进度与 L2 媒体根路径
  listAiActions: (limit = 30) => req<{ ok: boolean; total: number; items: any[] }>(`/api/v1/ai/actions${qs({ limit })}`),
  proposeAiAction: (body: Record<string, any>) =>
    req<any>('/api/v1/ai/actions/propose', { method: 'POST', body: JSON.stringify(body) }),
  confirmAiAction: (actionId: string, space?: Space) =>
    req<any>(`/api/v1/ai/actions/${encodeURIComponent(actionId)}/confirm`, {
      method: 'POST',
      headers: space ? { 'X-Vela-Space': space === 'av' ? 'private_vault' : space === 'midnight' ? 'extended' : 'standard' } : undefined,
      body: '{}',
    }),
  rollbackAiAction: (actionId: string) =>
    req<any>(`/api/v1/ai/actions/${encodeURIComponent(actionId)}/rollback`, {
      method: 'POST',
      body: '{}',
    }),
  getAiJob: (jobId: string) => req<any>(`/api/v1/ai/jobs/${encodeURIComponent(jobId)}`),
  getAiMediaRoots: () => req<{ ok: boolean; roots: string[] }>('/api/v1/ai/media-roots'),
  saveAiMediaRoots: (roots: string[]) =>
    req<{ ok: boolean; roots: string[] }>('/api/v1/ai/media-roots', {
      method: 'POST',
      body: JSON.stringify({ roots }),
    }),

  // P3 Sync Delta 增量同步与冲突留痕查询
  getSyncDelta: (space: Space, sinceSeq = 0, limit = 200) =>
    req<any>(`/api/v1/sync/delta${qs({ space, since_seq: sinceSeq, limit })}`),
  listSyncConflicts: () => req<{ ok: boolean; total: number; items: any[] }>('/api/v1/sync/conflicts'),
}
