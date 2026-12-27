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
      region?: string
      decade?: string
      year?: number
      midnight_tier?: string
      midnight_region?: string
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
      page?: number
      page_size?: number
    } = {},
  ) =>
    req<{ items: WorkListItem[]; total: number; page: number; page_size: number; status_counts?: Record<string, number> }>(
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
    req<{ total: number; page: number; page_size: number; items: WorkListItem[] }>(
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

  // 用户管理、编辑、删除、观影概况与三空间授权
  listUsers: () => req<{ ok: boolean; users: VlUserInfo[] }>('/api/v1/users'),
  createUser: (payload: { username: string; display_name: string; password: string; role: 'admin' | 'user'; spaces?: Space[] }) =>
    req<{ ok: boolean; user: VlUserInfo }>('/api/v1/users', { method: 'POST', body: JSON.stringify(payload) }),
  updateUser: (
    userId: string,
    payload: { username?: string; display_name?: string; password?: string; enabled?: boolean; role?: string },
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
  coverImageUrl: (scope: string, itemId: string, level: 'primary' | 'secondary', bust?: number) => {
    const pref = coverScopePrefix(scope)
    return `${pref}/emby/Items/${encodeURIComponent(itemId)}/Images/Primary?level=${level}${bust ? `&t=${bust}` : ''}`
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
  saveMappingSublist: (containerKey: string, order: string[], hidden: string[], space: Space) =>
    req<any>(`/api/v1/mapping/sublists/${encodeURIComponent(containerKey)}`, {
      method: 'POST',
      body: JSON.stringify({ order, hidden, adult_mode: spaceToAdultMode(space) }),
    }),
  togglePromoteBoxset: (boxsetId: string, promoted: boolean, space: Space) =>
    req<any>('/api/v1/mapping/promote-boxset', {
      method: 'POST',
      body: JSON.stringify({ boxset_id: boxsetId, promoted, adult_mode: spaceToAdultMode(space) }),
    }),

  // AV 展示规则
  getAvDisplaySettings: () => req<{ hide_censored_after_cracked: boolean }>('/api/v1/settings/av-display'),
  saveAvDisplaySettings: (hideCensoredAfterCracked: boolean) =>
    req<{ ok: boolean; hide_censored_after_cracked: boolean }>('/api/v1/settings/av-display', {
      method: 'POST',
      body: JSON.stringify({ hide_censored_after_cracked: hideCensoredAfterCracked }),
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
}
