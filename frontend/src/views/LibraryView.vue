<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { vlApi } from '../api/client'
import CategorySelect from '../components/CategorySelect.vue'
import PaginationBar from '../components/PaginationBar.vue'
import PosterCard from '../components/PosterCard.vue'
import { useAppStore } from '../stores/app'
import { spaceLabel, type AiSemanticSearchResponse, type CollectionSummary, type WorkDetail, type WorkListItem } from '../types/vl'
import { DEFAULT_AV_TOP_GROUPS } from '../utils/categoryGroups'
import { posterUrlWithAspect, resolveAvContainerLayout } from '../utils/poster'

const store = useAppStore()
const route = useRoute()
const router = useRouter()
const isAv = computed(() => store.currentSpace === 'av')

const loading = ref(false)
const syncing = ref(false)
const items = ref<WorkListItem[]>([])
const categoryCounts = ref<Record<string, number> | null>(null)
const total = ref(0)
let searchTimer: number | null = null

// 沉浸式影院 Hero 横幅（支持换一部推荐轮播 + 剧照背景 + 简介/时长/题材/紫心个人评分）
const heroIdx = ref(0)
const heroDetail = ref<WorkDetail | null>(null)

// 人物全集墙状态（影视域接 /api/v1/persons/works 显示库内 + 库外 TMDB 全集 + 悬停红心想看）
const personAllData = ref<{
  name: string
  provider?: string
  tmdb_ok: boolean
  avdb_ok?: boolean
  warning?: string
  counts: { total: number; owned: number; intent: number; outside: number; movie: number; tv: number }
  items: Array<{
    work_id?: string
    tmdb_id: string
    number?: string
    movie_id?: string
    media_type: string
    title: string
    year?: number | null
    release_date?: string
    rating?: number | null
    poster_url?: string
    state: 'owned' | 'intent' | 'outside'
    is_favorite?: boolean
    favorite_intent?: string
    is_played?: boolean
    is_finished?: boolean
    is_subscribed?: boolean
    personal_rating?: number | null
    rewatch_worthy?: boolean
    rewatch_count?: number
    is_pinned?: boolean
    progress_pct?: number | null
    poster_path?: string
    studio?: string
    has_zh_sub?: boolean
    primary_av_category?: string
    overview?: string
    provider_playable?: boolean
    provider_line_count?: number
    provider_sources?: string[]
  }>
} | null>(null)
const personFilter = ref<'all' | 'owned' | 'outside' | 'playable'>('all')
const probingPageProviders = ref(false)
const filteredPersonItems = computed(() => {
  const arr = personAllData.value?.items || []
  if (personFilter.value === 'owned') return arr.filter((x) => x.state === 'owned')
  if (personFilter.value === 'playable') return arr.filter((x) => x.state === 'owned' || Boolean(x.provider_playable))
  if (personFilter.value === 'outside') return arr.filter((x) => x.state !== 'owned')
  return arr
})
const personPlayableCount = computed(() =>
  (personAllData.value?.items || []).filter((x) => x.state === 'owned' || Boolean(x.provider_playable)).length,
)

async function onProbeCurrentPageProviders() {
  if (probingPageProviders.value) return
  const ids = pagedPersonItems.value
    .filter((x) => x.state !== 'owned' && Boolean(x.work_id))
    .map((x) => String(x.work_id))
    .slice(0, 24)
  if (!ids.length) {
    store.toast('本页暂无需要探测的已建账未入库作品')
    return
  }
  probingPageProviders.value = true
  try {
    const res = await vlApi.probeWorksProvidersBatch(ids, false)
    let hit = 0
    for (const pw of personAllData.value?.items || []) {
      const r = pw.work_id ? res.results?.[pw.work_id] : null
      if (r) {
        pw.provider_playable = Boolean(r.provider_playable)
        pw.provider_line_count = Number(r.provider_line_count || 0)
        pw.provider_sources = Array.isArray(r.provider_sources) ? r.provider_sources : []
        if (pw.provider_playable) hit += 1
      }
    }
    store.toast(`本页已探测 ${res.probed || 0} 部：其中 ${hit} 部外服可播`)
  } catch (err: any) {
    store.toast(err?.message || '探测本页外服线路失败', 'error')
  } finally {
    probingPageProviders.value = false
  }
}
const personPage = ref(1)
const personPageSize = 48
const personTotalPages = computed(() => Math.max(1, Math.ceil(filteredPersonItems.value.length / personPageSize)))
const pagedPersonItems = computed(() => {
  const start = (personPage.value - 1) * personPageSize
  return filteredPersonItems.value.slice(start, start + personPageSize)
})
const personWantBusy = ref('')
const personFailedImgs = reactive<Record<string, boolean>>({})
const avdbPersonJumpUrl = computed(() => {
  const base = String((store.dashboard as any)?.avdb_base_url || '').trim().replace(/\/+$/, '')
  if (!base || !isAv.value || !filters.person_name.trim()) return ''
  return `${base}/actors/?keyword=${encodeURIComponent(filters.person_name.trim())}`
})
const personIsFav = ref(false)
const personFavBusy = ref(false)
const personAvdbSubId = ref<string | number | null>(null)
const personAvdbSubBusy = ref(false)

// AV 待审核快捷子类确认（V3.5 细化全量二级分类，仅 AV 域使用）
const AV_SUB_CATS = [
  '日本有码', '无码流出', '无码破解', '原生无码', '日系素人', 'FC2',
  '国产传媒', '成人短剧', '探花约拍', '网红博主', '国产剧情', '私拍自拍',
  '中文主播', '韩国 BJ', '欧美主播',
  '欧美厂牌', '欧美素人', '2D 里番', '3D 动漫', 'VR专区', 'R18综艺', '院线三级', '其他精选',
]
const avPendingCats = reactive<Record<string, string>>({})

// V3.5 站外联合搜索状态（常规/午夜搜 TMDB，AV 搜 AVDB/JavDB）
const extSearchLoading = ref(false)
const extSearchResult = ref<{
  query: string
  configured: boolean
  provider: string
  warning?: string
  items: Array<Record<string, any>>
} | null>(null)
const extActionBusy = ref('')
let extSearchSeq = 0

const rootWrapRef = ref<HTMLElement | null>(null)
// V3.5.67：精确测量容器真实宽度（与 CSS repeat(auto-fill, minmax(148px/242px, 1fr)) + gap 15px 100% 一致，根治非末页右下角缺格）
function computeDynamicPageSize(landscape = false, containerWidth?: number): number {
  if (typeof window === 'undefined') return landscape ? 24 : 36
  const measured = containerWidth ?? rootWrapRef.value?.clientWidth ?? 0
  const avail = measured > 200 ? measured : Math.max(320, window.innerWidth - (window.innerWidth > 900 ? 280 : 32))
  const cardW = landscape ? 204 : window.innerWidth <= 700 ? 125 : 148
  const gap = 15
  const cols = Math.max(landscape ? 1 : 2, Math.floor((avail + gap) / (cardW + gap)))
  const rows = landscape ? 6 : cols >= 7 ? 5 : 6
  return Math.min(80, Math.max(18, cols * rows))
}
let resizeTimer: number | null = null
let gridRO: ResizeObserver | null = null
function syncDynamicPageSize(reloadIfChanged = true) {
  const nextSize = computeDynamicPageSize(useAvLandscape.value)
  if (nextSize !== filters.page_size) {
    filters.page_size = nextSize
    if (reloadIfChanged) {
      filters.page = 1
      loadWorks()
    }
  }
}
function onWinResize() {
  if (resizeTimer) window.clearTimeout(resizeTimer)
  resizeTimer = window.setTimeout(() => {
    syncDynamicPageSize(true)
  }, 180)
}

// 批量多选模式
const batchMode = ref(false)
const selectedIds = ref<string[]>([])
const batchBusy = ref(false)
const batchTargetCat = ref('')
const batchTargetCol = ref('')
const userCollections = ref<CollectionSummary[]>([])

// 百看不厌顶部 rwBar 二次筛选
const rwFilter = ref<'all' | '10' | '9' | 'rewatch2'>('all')
// 影视收藏快捷筛选胶囊
const favPill = ref<string>('all')

// AV 侧边栏一级大类顺序（与 SidebarNav 的 store.dashboard.top_categories 100% 同序）
const avSidebarGroups = computed(() => {
  const tops = store.dashboard?.top_categories || []
  if (isAv.value && tops.length) {
    return tops.map((g) => ({
      name: g.name,
      children: (g.children || []).map((c) => c.name || c.key).filter(Boolean),
    }))
  }
  return DEFAULT_AV_TOP_GROUPS
})

const avFavPills = computed(() => [
  { k: 'all', l: '全部收藏' },
  ...avSidebarGroups.value.map((g) => ({ k: `avcat:${g.name}`, l: g.name })),
  { k: 'av_zh', l: '中文字幕' },
  { k: 'played', l: '已观看' },
  { k: 'unplayed', l: '未观看' },
  { k: 'score9', l: '9 分+' },
])

function applyFavPill(k: string) {
  favPill.value = k
  filters.sub_group = ''
  filters.cat_filter = ''
  filters.status = 'all'
  filters.only_zh_sub = false
  filters.category = ''
  filters.min_rating = undefined
  if (k === 'movie' || k === 'tv' || k === 'anime') filters.cat_filter = k === 'movie' ? '电影' : k === 'tv' ? '电视剧' : '动漫'
  else if (k === 'played' || k === 'unplayed' || k === 'unrated_played' || k === 'no_source') filters.status = k
  else if (k === 'score9') filters.min_rating = 9
  else if (k === 'av_zh') filters.only_zh_sub = true
  else if (k.startsWith('avcat:')) filters.cat_filter = k.slice('avcat:'.length)
  else if (AV_ONLY_CAT_NAMES.has(k)) filters.cat_filter = k
  filters.page = 1
  loadWorks()
}

const filters = reactive({
  q: '',
  status: 'all', // all | fav | played | unplayed | watching | unrated_played | no_source | stale
  sub_group: '',
  cat_filter: '',
  category: '',
  region: '',
  decade: '',
  year: undefined as number | undefined,
  min_rating: undefined as number | undefined,
  quality_tier: '',
  midnight_tier: '',
  midnight_region: '',
  kids_sub: '',
  only_zh_sub: false,
  group_series: true,
  sort_by: 'recent',
  sort_order: 'desc' as 'asc' | 'desc',
  favorite_only: false,
  min_rewatch: undefined as number | undefined,
  collection_id: '',
  smart_playlist_id: '',
  person_name: '',
  page: 1,
  page_size: computeDynamicPageSize(),
})

watch([personFilter, () => filters.person_name, () => store.currentSpace], () => {
  personPage.value = 1
})

const REGION_PILLS = [
  { k: '', l: '全部地区' },
  { k: 'cn', l: '大陆' },
  { k: 'hktw', l: '港台' },
  { k: 'western', l: '欧美' },
  { k: 'kr', l: '韩国' },
  { k: 'jp', l: '日本' },
  { k: 'sea', l: '东南亚' },
  { k: 'other', l: '其他' },
]

const DECADE_PILLS = [
  { k: '', l: '全部年代' },
  { k: '2020s', l: '2020s' },
  { k: '2010s', l: '2010s' },
  { k: '2000s', l: '2000s' },
  { k: '90s', l: '90年代' },
  { k: 'classic', l: '经典<90' },
]

const MIDNIGHT_TIER_PILLS = [
  { k: '', l: '全部质感' },
  { k: 'art', l: '艺术情色' },
  { k: 'adult', l: '感官三级' },
]

const hasQuickFilterActive = computed(() =>
  Boolean(
    filters.region ||
      filters.decade ||
      filters.min_rating ||
      filters.quality_tier ||
      filters.midnight_tier ||
      filters.year ||
      filters.only_zh_sub,
  ),
)

function resetQuickFilters() {
  filters.region = ''
  filters.decade = ''
  filters.min_rating = undefined
  filters.quality_tier = ''
  filters.midnight_tier = ''
  filters.year = undefined
  filters.only_zh_sub = false
  filters.page = 1
  loadWorks()
}

const AV_ONLY_CAT_NAMES = new Set([
  '日系 AV', '国产成人', '主播直播', '欧美成人', '里番动漫', '特色专区',
  '中文字幕', '日本有码', '有码', '无码破解', '无码流出', '原生无码', '日系素人', 'FC2',
  '国产', '国产传媒', '成人短剧', '探花素人', '探花约拍', '网红博主', '国产剧情', '私拍合集', '私拍自拍',
  '中文主播', '韩国 BJ', '欧美主播', '欧美厂牌', '欧美素人', '2D 里番', '3D 动漫', 'VR专区', '里番', 'R18综艺', '院线三级', 'AV院线三级', '其他精选',
])

const geminiReady = computed(() => Boolean(store.dashboard?.gemini?.ready))
const aiSemanticBanner = ref<AiSemanticSearchResponse | null>(null)

function openAiModal(tab: 'chat' | 'recommend' | 'semantic' = 'chat') {
  if (!geminiReady.value) return
  store.openAiAssistant(tab)
}

function onApplySemanticFilters(payload: AiSemanticSearchResponse) {
  const f = payload?.filters || {}
  filters.q = String(f.q || '')
  filters.status = String(f.status || 'all')
  filters.sub_group = isAv.value ? '' : String(f.sub_group || '')
  filters.cat_filter = ''
  filters.category = String(f.category || '')
  filters.region = isAv.value ? '' : String(f.region || '')
  filters.decade = String(f.decade || '')
  filters.year = f.year != null ? Number(f.year) : undefined
  filters.min_rating = f.min_rating != null ? Number(f.min_rating) : undefined
  filters.quality_tier = String(f.quality_tier || '')
  filters.midnight_tier = store.currentSpace === 'midnight' ? String(f.midnight_tier || '') : ''
  filters.only_zh_sub = Boolean(f.only_zh_sub)
  filters.favorite_only = Boolean(f.favorite_only)
  if (f.sort_by) filters.sort_by = String(f.sort_by)
  if (f.sort_order === 'asc' || f.sort_order === 'desc') filters.sort_order = f.sort_order
  filters.collection_id = ''
  filters.smart_playlist_id = ''
  filters.person_name = ''
  filters.page = 1
  aiSemanticBanner.value = payload
  loadWorks()
}

function clearAiSemanticBanner() {
  aiSemanticBanner.value = null
  filters.q = ''
  filters.status = 'all'
  filters.sub_group = ''
  filters.cat_filter = ''
  filters.category = ''
  filters.favorite_only = false
  resetQuickFilters()
}
const safeCategory = computed(() => {
  if (!isAv.value && AV_ONLY_CAT_NAMES.has(filters.category)) return ''
  return filters.category
})
const isPendingMode = computed(() => safeCategory.value === '待审核')
const isPersonAllMode = computed(() => Boolean(filters.person_name))
const avContainerLayout = computed(() =>
  isAv.value
    ? resolveAvContainerLayout(store.dashboard?.av_display, isPersonAllMode.value ? '' : safeCategory.value)
    : { aspect: 'portrait' as const, ratio: '16:9' as const },
)
const useAvLandscape = computed(() => isAv.value && avContainerLayout.value.aspect === 'landscape')
watch(useAvLandscape, (land) => {
  const nextSize = computeDynamicPageSize(land)
  if (nextSize !== filters.page_size) {
    filters.page_size = nextSize
    filters.page = 1
    loadWorks()
  }
})
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / filters.page_size)))

// V3.5.67 + P1：AV 首页默认视图仅展示标准番号/正规出版物（保留国产传媒；排除非番号 9 类）。
// 只要停留在 AV 首页（未切入具体分类/女优/片单/收藏/百看不厌，且未输入搜索词），无论翻页、排序还是筛选中字/高分/年份，始终强制标准番号口径。
const AV_NON_STANDARD_CATS = new Set([
  '成人短剧', '探花约拍', '网红博主', '国产剧情', '私拍自拍',
  '中文主播', '韩国 BJ', '欧美主播',
  '其他精选',
])
const isStandardAvHome = computed(
  () =>
    isAv.value &&
    !filters.q.trim() &&
    !filters.sub_group &&
    !filters.cat_filter &&
    !safeCategory.value &&
    !filters.favorite_only &&
    !filters.min_rewatch &&
    !filters.collection_id &&
    !filters.smart_playlist_id &&
    !filters.person_name,
)
const useAvSeriesFold = computed(() => isAv.value && filters.group_series && !isPendingMode.value && !batchMode.value)

const isCleanHome = computed(
  () =>
    !filters.q.trim() &&
    filters.status === 'all' &&
    !filters.sub_group &&
    !filters.cat_filter &&
    !safeCategory.value &&
    !filters.region &&
    !filters.decade &&
    !filters.year &&
    !filters.min_rating &&
    !filters.quality_tier &&
    !filters.midnight_tier &&
    !filters.midnight_region &&
    !filters.kids_sub &&
    !filters.only_zh_sub &&
    !filters.favorite_only &&
    !filters.min_rewatch &&
    !filters.collection_id &&
    !filters.smart_playlist_id &&
    !filters.person_name &&
    filters.page === 1,
)

// 首页 Hero 候选池：优先高分已入库作品（V3.5.67 AV 首页严格排除非标准番号抽帧资源，保留国产传媒）
const heroPool = computed<WorkListItem[]>(() => {
  if (!isCleanHome.value || items.value.length === 0) return []
  const allowHero = (w: WorkListItem) => {
    if (!isAv.value) return true
    const cat = String(w.av_meta?.primary_av_category || '').trim()
    return !AV_NON_STANDARD_CATS.has(cat)
  }
  const pool: WorkListItem[] = []
  const hbHero = store.dashboard?.home_board?.hero as WorkListItem | undefined
  if (hbHero && hbHero.work_id && allowHero(hbHero)) pool.push(hbHero)
  for (const w of items.value) {
    if (w.in_library && allowHero(w) && !pool.some((p) => p.work_id === w.work_id)) {
      pool.push(w)
    }
    if (pool.length >= 12) break
  }
  return pool.length ? pool : items.value.filter(allowHero).slice(0, 6)
})

const currentHero = computed<WorkListItem | null>(() => {
  if (!heroPool.value.length) return null
  return heroPool.value[heroIdx.value % heroPool.value.length] || null
})

const heroRuntimeMins = computed(() => {
  const ticks = Number((heroDetail.value as any)?.meta?.runtime_ticks || 0)
  return ticks > 0 ? `${Math.round(ticks / 600000000)} 分钟` : ''
})

const heroGenres = computed<string[]>(() => {
  const g = (heroDetail.value as any)?.genres
  return Array.isArray(g) ? g.slice(0, 3) : []
})

const pageTitle = computed(() => {
  if (filters.person_name) return `${isAv.value ? '女优作品' : '人物作品'}：${filters.person_name}`
  if (filters.collection_id) return '我的片单'
  if (filters.smart_playlist_id) return '智能片单'
  if (safeCategory.value === '待审核') return isAv.value ? 'AV 待审核' : '午夜待审核'
  if (safeCategory.value && filters.kids_sub) {
    const owner = (store.dashboard?.top_categories || []).find((c) => c.name === safeCategory.value)
    const subObj = (owner?.children || []).find((ch) => ch.key === filters.kids_sub)
    if (subObj?.name) return `${safeCategory.value} · ${subObj.name}`
  }
  if (safeCategory.value) return safeCategory.value
  if (filters.favorite_only) return isAv.value ? '作品收藏' : '影视收藏'
  if (filters.min_rewatch) return '百看不厌'
  return isAv.value ? 'AV 独立影院' : store.currentSpace === 'midnight' ? '午夜剧场' : '精选片库'
})

const avTopPills = computed(() => {
  const tree = store.dashboard?.top_categories || []
  if (tree.length === 0) return []
  const activeCat = safeCategory.value
  if (!activeCat) {
    return tree.map((g) => ({ key: g.name, label: g.name, count: g.count, parent: '' }))
  }
  const owner = tree.find((g) => g.name === activeCat || (g.children || []).some((ch) => ch.key === activeCat))
  if (owner && owner.children && owner.children.length > 0) {
    return [
      { key: owner.name, label: `全部${owner.name}`, count: owner.count, parent: '' },
      ...owner.children.map((ch) => ({ key: ch.key, label: ch.name, count: ch.count, parent: owner.name })),
    ]
  }
  return tree.map((g) => ({ key: g.name, label: g.name, count: g.count, parent: '' }))
})

async function hydrateHeroDetail() {
  const pick = currentHero.value
  if (!pick) {
    heroDetail.value = null
    return
  }
  try {
    heroDetail.value = await vlApi.getWork(pick.work_id)
  } catch {
    heroDetail.value = null
  }
}

function nextHero() {
  if (!heroPool.value.length) return
  heroIdx.value = (heroIdx.value + 1) % heroPool.value.length
  hydrateHeroDetail()
}

function syncFromRoute() {
  filters.favorite_only = route.query.fav === '1'
  filters.min_rewatch = route.query.rewatch === '1' ? 1 : undefined
  if (!filters.min_rewatch) rwFilter.value = 'all'
  if (!filters.favorite_only) favPill.value = 'all'
  filters.category = typeof route.query.category === 'string' ? route.query.category : ''
  filters.cat_filter = ''
  filters.sub_group = ''
  categoryCounts.value = null
  filters.region = typeof route.query.region === 'string' ? route.query.region : ''
  filters.decade = ''
  filters.min_rating = undefined
  filters.quality_tier = ''
  filters.midnight_tier = ''
  filters.year = undefined
  filters.midnight_region = typeof route.query.midnight_region === 'string' ? route.query.midnight_region : ''
  filters.kids_sub = typeof route.query.kids_sub === 'string' ? route.query.kids_sub : ''
  filters.collection_id = typeof route.query.collection === 'string' ? route.query.collection : ''
  filters.smart_playlist_id = typeof route.query.smart === 'string' ? route.query.smart : ''
  filters.person_name = typeof route.query.person === 'string' ? route.query.person : ''
  const qp = Number(route.query.page || 1)
  filters.page = Number.isFinite(qp) && qp >= 1 ? Math.floor(qp) : 1
}

let worksReqSeq = 0
const worksCache = new Map<string, { items: WorkListItem[]; total: number; category_counts?: Record<string, number> | null }>()
let spacesWarmed = false

function makeWorksCacheKey(space: string): string {
  return JSON.stringify([
    space,
    filters.q.trim(),
    filters.sub_group,
    filters.cat_filter,
    safeCategory.value,
    filters.region,
    filters.decade,
    filters.year || 0,
    filters.min_rating || 0,
    filters.quality_tier,
    filters.midnight_tier,
    filters.midnight_region,
    filters.kids_sub,
    route.query.only_anim === '1',
    isAv.value && filters.only_zh_sub,
    filters.favorite_only,
    favPill.value,
    filters.status,
    filters.min_rewatch,
    rwFilter.value,
    filters.collection_id,
    filters.smart_playlist_id,
    filters.person_name,
    filters.sort_by,
    filters.sort_order,
    filters.page,
    filters.page_size,
    isStandardAvHome.value,
    useAvSeriesFold.value,
  ])
}

function warmOtherSpacesHome() {
  if (spacesWarmed || !isCleanHome.value) return
  spacesWarmed = true
  const others = store.allowedSpaces.filter((sp) => sp !== store.currentSpace)
  if (!others.length) return
  window.setTimeout(() => {
    for (const sp of others) {
      const spStdAv = sp === 'av'
      const spGroup = sp === 'av' && filters.group_series
      const ck = JSON.stringify([sp, '', '', '', '', '', '', 0, 0, '', '', '', false, false, false, 'all', 'all', undefined, 'all', '', '', '', filters.sort_by, filters.sort_order, 1, filters.page_size, spStdAv, spGroup])
      if (worksCache.has(ck)) continue
      vlApi
        .listWorks(sp, {
          sort_by: filters.sort_by,
          sort_order: filters.sort_order,
          standard_av_only: spStdAv || undefined,
          group_series: spGroup || undefined,
          page: 1,
          page_size: filters.page_size,
        })
        .then((r) => {
          worksCache.set(ck, { items: r.items || [], total: r.total || 0, category_counts: r.category_counts || null })
        })
        .catch(() => {})
    }
  }, 600)
}

async function loadWorks() {
  const seq = ++worksReqSeq
  const space = store.currentSpace
  const ck = !isPersonAllMode.value ? makeWorksCacheKey(space) : ''
  const hit = ck ? worksCache.get(ck) : undefined
  if (hit) {
    // SWR 秒切：立即命中内存缓存展示，后台静默校验更新（#24）
    items.value = hit.items
    total.value = hit.total
    categoryCounts.value = hit.category_counts || null
    loading.value = false
  } else {
    loading.value = true
  }
  try {
    // 人物全集墙：影视走 TMDB，AV 走本机 AVDB/JavDB（绝不跨空间）
    if (isPersonAllMode.value) {
      personFilter.value = 'all'
      const [pRes, fps, avSubs] = await Promise.all([
        vlApi.getPersonAllWorks(filters.person_name, space),
        vlApi.listFavoritePersons(space).catch(() => []),
        isAv.value ? vlApi.listAvdbSubscriptions().catch(() => null) : Promise.resolve(null),
      ])
      if (seq !== worksReqSeq) return
      personAllData.value = pRes
      total.value = pRes.counts?.total || pRes.items?.length || 0
      items.value = []
      const low = filters.person_name.trim().toLowerCase()
      personIsFav.value = (Array.isArray(fps) ? fps : []).some(
        (fp) => String(fp.name || '').trim().toLowerCase() === low,
      )
      const matchedActorSub = (avSubs?.actor_items || []).find(
        (a) => String(a.actor_name || '').trim().toLowerCase() === low,
      )
      personAvdbSubId.value = matchedActorSub ? (matchedActorSub.id ?? matchedActorSub.actor_name) : null
      return
    }
    personAllData.value = null

    const playedFilterVal =
      filters.status === 'played' ||
      filters.status === 'unplayed' ||
      filters.status === 'watching' ||
      filters.status === 'unrated_played' ||
      filters.status === 'no_source'
        ? filters.status
        : undefined

    // 修复百看不厌口径：传 category='百看不厌' 与侧边栏计数/Emby 100% 一致（9分及以上或标重刷），顶部胶囊仅在集合内二次筛选
    const effCategory = filters.min_rewatch ? '百看不厌' : safeCategory.value || undefined
    const effMinRewatch = filters.min_rewatch && rwFilter.value === 'rewatch2' ? 2 : undefined
    const effMinPersonal =
      (filters.min_rewatch && rwFilter.value === '10') || (filters.favorite_only && favPill.value === 'score10')
        ? 10
        : (filters.min_rewatch && rwFilter.value === '9') || (filters.favorite_only && favPill.value === 'score9')
          ? 9
          : undefined

    const res = await vlApi.listWorks(space, {
      q: filters.q.trim() || undefined,
      sub_group: filters.sub_group || undefined,
      cat_filter: filters.cat_filter || undefined,
      category: effCategory,
      region: filters.region || undefined,
      decade: filters.decade || undefined,
      year: filters.year || undefined,
      min_rating: filters.min_rating || undefined,
      quality_tier: filters.quality_tier || undefined,
      midnight_tier: (space === 'midnight' && filters.midnight_tier) || undefined,
      midnight_region: filters.midnight_region || undefined,
      kids_sub: filters.kids_sub || undefined,
      only_anim: route.query.only_anim === '1' || undefined,
      exclude_anim: (safeCategory.value === '电影' && Boolean(filters.region)) || undefined,
      only_zh_sub: (isAv.value && filters.only_zh_sub) || undefined,
      favorite_only: filters.favorite_only || filters.status === 'fav' || undefined,
      played_filter: playedFilterVal,
      stale_only: filters.status === 'stale' || undefined,
      min_rewatch: effMinRewatch,
      min_personal_rating: effMinPersonal,
      collection_id: filters.collection_id || undefined,
      smart_playlist_id: filters.smart_playlist_id || undefined,
      person_name: filters.person_name || undefined,
      sort_by: filters.sort_by,
      sort_order: filters.sort_order,
      standard_av_only: isStandardAvHome.value || undefined,
      group_series: useAvSeriesFold.value || undefined,
      page: filters.page,
      page_size: filters.page_size,
    })
    if (ck) {
      worksCache.set(ck, {
        items: res.items || [],
        total: res.total || 0,
        category_counts: res.category_counts || null,
      })
      if (worksCache.size > 40) {
        const firstKey = worksCache.keys().next().value
        if (firstKey) worksCache.delete(firstKey)
      }
    }
    if (seq !== worksReqSeq) return
    items.value = res.items || []
    total.value = res.total || 0
    categoryCounts.value = res.category_counts || null
    if (isCleanHome.value) {
      heroIdx.value = 0
      hydrateHeroDetail()
      warmOtherSpacesHome()
    } else {
      heroDetail.value = null
    }
  } catch (err: any) {
    if (seq === worksReqSeq && !hit) {
      store.toast(err?.message || '加载海报墙失败', 'error')
    }
  } finally {
    if (seq === worksReqSeq) loading.value = false
  }
}

async function onTogglePersonWorkWant(w: NonNullable<typeof personAllData.value>['items'][number]) {
  const key = `${w.media_type}:${w.tmdb_id}`
  if (personWantBusy.value === key) return
  personWantBusy.value = key
  try {
    const nextVal = !w.is_favorite
    const res = await vlApi.togglePersonWorkWant({
      name: filters.person_name,
      tmdb_id: String(w.tmdb_id),
      media_type: w.media_type || 'movie',
      title: w.title,
      year: w.year ?? null,
      poster_path: w.poster_path || '',
      value: nextVal,
      scope: store.currentSpace,
    })
    w.is_favorite = Boolean(res?.is_favorite ?? nextVal)
    w.favorite_intent = w.is_favorite ? 'loved' : ''
    if (res?.work_id) w.work_id = res.work_id
    if (res?.state) w.state = res.state
    store.toast(w.is_favorite ? `已收藏想看：${w.title}` : `已取消收藏想看：${w.title}`)
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '收藏想看操作失败', 'error')
  } finally {
    personWantBusy.value = ''
  }
}

async function onPersonWorkFavorite(pw: any) {
  if (!pw.work_id) return
  try {
    const r: any = await vlApi.setFavorite(pw.work_id, !pw.is_favorite)
    pw.is_favorite = !pw.is_favorite
    if (r?.auto_subscribed) {
      pw.is_subscribed = true
      store.toast(`已收藏，库里没资源已自动加入订阅：${r.auto_subscribe_number || pw.number || ''}`)
    } else if (r?.auto_subscribe_error) {
      store.toast(`已收藏，但自动订阅失败：${r.auto_subscribe_error}`, 'error')
    } else {
      store.toast(pw.is_favorite ? '已收藏' : '已取消收藏')
    }
    store.loadDashboard()
  } catch (e: any) {
    store.toast(e?.message || '操作失败', 'error')
  }
}

async function onPersonAvSubscribe(pw: NonNullable<typeof personAllData.value>['items'][number]) {
  const num = String(pw.number || pw.tmdb_id || '').trim().toUpperCase()
  if (!num) return
  const key = `avsub:${num}`
  if (personWantBusy.value === key) return
  personWantBusy.value = key
  try {
    await vlApi.pushAvdbSubscription({
      number: num,
      movie_id: pw.movie_id || undefined,
      title: pw.title || num,
      require_cnsub: true,
    })
    pw.is_subscribed = true
    store.toast(`已推送 AVDB 订阅（自动优先级·优先无码）：${num}`)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '推送 AVDB 订阅失败', 'error')
  } finally {
    personWantBusy.value = ''
  }
}

async function onQuickSyncTop() {
  syncing.value = true
  try {
    await vlApi.triggerAsyncSync()
    store.toast('已触发后台增量同步')
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '触发同步失败', 'error')
  } finally {
    syncing.value = false
  }
}

async function loadExternalSearch(kw: string) {
  const q = kw.trim()
  if (q.length < 2) {
    extSearchResult.value = null
    extSearchLoading.value = false
    return
  }
  const seq = ++extSearchSeq
  extSearchLoading.value = true
  try {
    const res = await vlApi.searchExternal(q, store.currentSpace, 18)
    if (seq !== extSearchSeq) return
    extSearchResult.value = res
  } catch (err: any) {
    if (seq === extSearchSeq) {
      extSearchResult.value = { query: q, configured: true, provider: isAv.value ? 'avdb' : 'tmdb', items: [], warning: err?.message || '站外搜索失败' }
    }
  } finally {
    if (seq === extSearchSeq) extSearchLoading.value = false
  }
}

async function onExtFilmAction(it: Record<string, any>, action: 'want' | 'mp') {
  const key = `${action}:${it.tmdb_id}`
  if (extActionBusy.value === key) return
  extActionBusy.value = key
  try {
    let wid = String(it.work_id || '')
    if (!wid || action === 'want') {
      const nextFav = action === 'want' ? !it.is_favorite : true
      const r = await vlApi.togglePersonWorkWant({
        name: '',
        tmdb_id: String(it.tmdb_id),
        media_type: it.media_type || 'movie',
        title: it.title,
        year: it.year ?? null,
        poster_path: '',
        value: nextFav,
        scope: store.currentSpace,
      })
      if (r?.work_id) {
        wid = String(r.work_id)
        it.work_id = wid
      }
      if (action === 'want') {
        it.is_favorite = Boolean(r?.is_favorite ?? nextFav)
        store.toast(it.is_favorite ? `已加入想看收藏：${it.title}` : `已取消收藏：${it.title}`)
        void store.loadDashboard()
        return
      }
    }
    if (action === 'mp' && wid) {
      await vlApi.pushMpSubscribe(wid)
      it.is_subscribed = true
      store.toast(`已推送 MoviePilot 订阅：${it.title}`)
      void store.loadDashboard()
    }
  } catch (err: any) {
    store.toast(err?.message || '操作失败', 'error')
  } finally {
    extActionBusy.value = ''
  }
}

async function onExtAvSubscribe(it: Record<string, any>) {
  const code = String(it.number || it.title || '').trim()
  if (!code) return
  const key = `av:${code}`
  if (extActionBusy.value === key) return
  extActionBusy.value = key
  try {
    await vlApi.pushAvdbSubscription({
      number: code,
      movie_id: String(it.movie_id || ''),
      title: String(it.title || code),
      require_cnsub: true,
    })
    it.is_subscribed = true
    store.toast(`已推送 AVDB 订阅：${code}`)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '推送 AVDB 订阅失败', 'error')
  } finally {
    extActionBusy.value = ''
  }
}

function onSearchInput() {
  if (searchTimer) window.clearTimeout(searchTimer)
  searchTimer = window.setTimeout(() => {
    filters.page = 1
    loadWorks()
    void loadExternalSearch(filters.q)
  }, 280)
}

function onCatFilterChange() {
  if (filters.favorite_only) {
    if (!filters.cat_filter) {
      favPill.value = 'all'
    } else if (isAv.value) {
      favPill.value = `avcat:${filters.cat_filter}`
    } else if (filters.cat_filter === '电影') {
      favPill.value = 'movie'
    } else if (filters.cat_filter === '电视剧') {
      favPill.value = 'tv'
    } else if (filters.cat_filter === '动漫') {
      favPill.value = 'anime'
    } else {
      favPill.value = 'all'
    }
  }
  filters.page = 1
  loadWorks()
}

function toggleSortOrder() {
  filters.sort_order = filters.sort_order === 'desc' ? 'asc' : 'desc'
  filters.page = 1
  loadWorks()
}

function goBackPrev() {
  if (window.history.length > 1) {
    router.back()
  } else {
    filters.q = ''
    filters.status = 'all'
    filters.sub_group = ''
    filters.cat_filter = ''
    filters.only_zh_sub = false
    rwFilter.value = 'all'
    router.push('/')
  }
}

async function onToggleCurrentPersonFav() {
  if (!filters.person_name || personFavBusy.value) return
  personFavBusy.value = true
  try {
    if (personIsFav.value) {
      if (!window.confirm(`确定取消收藏人物「${filters.person_name}」吗？`)) return
      await vlApi.removeFavoritePerson(filters.person_name)
      personIsFav.value = false
      store.toast(`已取消收藏人物：${filters.person_name}`)
    } else {
      await vlApi.addFavoritePerson({
        name: filters.person_name,
        role: isAv.value ? '女优' : '演员',
        scope: store.currentSpace,
      })
      personIsFav.value = true
      store.toast(`已收藏${isAv.value ? '女优' : '人物'}：${filters.person_name}`)
    }
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '人物收藏操作失败', 'error')
  } finally {
    personFavBusy.value = false
  }
}

async function onToggleCurrentActorAvdbSub() {
  if (!isAv.value || !filters.person_name || personAvdbSubBusy.value) return
  personAvdbSubBusy.value = true
  try {
    if (personAvdbSubId.value != null) {
      if (!window.confirm(`确定取消 AVDB 女优订阅「${filters.person_name}」吗？`)) return
      await vlApi.cancelAvdbActorSubscription(personAvdbSubId.value)
      personAvdbSubId.value = null
      store.toast(`已取消 AVDB 女优订阅：${filters.person_name}`)
    } else {
      await vlApi.pushAvdbActorSubscription({
        actor_name: filters.person_name,
        require_cnsub: true,
        uncensored_mode: 'allow',
        mode: 'priority',
      })
      personAvdbSubId.value = filters.person_name
      store.toast(`已订阅 AVDB 女优（自动优先级 · 优先无码）：${filters.person_name}`)
    }
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || 'AVDB 女优订阅操作失败', 'error')
  } finally {
    personAvdbSubBusy.value = false
  }
}

async function onQuickReviewFilm(workId: string, sp: 'regular' | 'midnight') {
  // 乐观更新：0ms 立刻移出卡片并扣减待审核角标，失败自动回滚
  const prevItems = [...items.value]
  const prevTotal = total.value
  items.value = items.value.filter((w) => w.work_id !== workId)
  total.value = Math.max(0, total.value - 1)
  if (store.dashboard?.totals && typeof store.dashboard.totals.pending_review === 'number') {
    store.dashboard.totals.pending_review = Math.max(0, store.dashboard.totals.pending_review - 1)
  }
  worksCache.clear()
  store.toast(`已归属「${spaceLabel(sp)}」（L0 人工锁定）`)
  try {
    await vlApi.confirmReview(workId, sp, `从午夜待审核墙确认归属 ${spaceLabel(sp)}`)
    void store.loadDashboard()
  } catch (err: any) {
    items.value = prevItems
    total.value = prevTotal
    void store.loadDashboard()
    store.toast(err?.message || '审核失败，已恢复卡片', 'error')
  }
}

async function onQuickReviewAv(workId: string) {
  const cat = avPendingCats[workId] || '日本有码'
  const prevItems = [...items.value]
  const prevTotal = total.value
  items.value = items.value.filter((w) => w.work_id !== workId)
  total.value = Math.max(0, total.value - 1)
  if (store.dashboard?.totals && typeof store.dashboard.totals.pending_review === 'number') {
    store.dashboard.totals.pending_review = Math.max(0, store.dashboard.totals.pending_review - 1)
  }
  worksCache.clear()
  store.toast(`已确认 AV 子类「${cat}」（L0 人工锁定）`)
  try {
    await vlApi.confirmReview(workId, 'av', `从 AV 待审核墙确认子类：${cat}`, cat)
    void store.loadDashboard()
  } catch (err: any) {
    items.value = prevItems
    total.value = prevTotal
    void store.loadDashboard()
    store.toast(err?.message || '审核失败，已恢复卡片', 'error')
  }
}

async function toggleBatchMode() {
  batchMode.value = !batchMode.value
  selectedIds.value = []
  if (batchMode.value && userCollections.value.length === 0) {
    try {
      const cols = await vlApi.listCollections(store.currentSpace)
      userCollections.value = Array.isArray(cols) ? cols : []
    } catch {
      userCollections.value = []
    }
  }
}

function onCardClick(workId: string) {
  if (!batchMode.value) {
    store.openWork(workId)
    return
  }
  if (selectedIds.value.includes(workId)) {
    selectedIds.value = selectedIds.value.filter((x) => x !== workId)
  } else {
    selectedIds.value = [...selectedIds.value, workId]
  }
}

function toggleSelectAllPage() {
  const pageIds = items.value.map((w) => w.work_id)
  if (pageIds.every((id) => selectedIds.value.includes(id))) {
    selectedIds.value = selectedIds.value.filter((id) => !pageIds.includes(id))
  } else {
    selectedIds.value = Array.from(new Set([...selectedIds.value, ...pageIds]))
  }
}

async function runBatch(
  action: 'played' | 'unplayed' | 'favorite' | 'unfavorite' | 'category' | 'collection' | 'tombstone',
) {
  if (!selectedIds.value.length) {
    store.toast('请先点选至少一部作品', 'error')
    return
  }
  if (action === 'category' && !batchTargetCat.value) {
    store.toast('请先选择目标分类', 'error')
    return
  }
  if (action === 'collection' && !batchTargetCol.value) {
    store.toast('请先选择目标片单', 'error')
    return
  }
  if (action === 'unfavorite' && !window.confirm(`确定取消收藏选中的 ${selectedIds.value.length} 部作品吗？`)) return
  if (action === 'tombstone' && !window.confirm(`确认将选中的 ${selectedIds.value.length} 部作品移入墓碑回收站吗？`)) {
    return
  }
  batchBusy.value = true
  try {
    const r: any = await vlApi.batchWorksAction({
      work_ids: selectedIds.value,
      action,
      category: action === 'category' ? batchTargetCat.value : undefined,
      collection_id: action === 'collection' ? batchTargetCol.value : undefined,
    })
    if (r?.auto_subscribed) {
      store.toast(`批量操作已完成（共 ${selectedIds.value.length} 部），其中 ${r.auto_subscribed} 部库里没资源已自动加入订阅`)
    } else if (r?.auto_subscribe_errors?.length) {
      store.toast(`批量操作已完成，但自动订阅失败：${r.auto_subscribe_errors[0]}`, 'error')
    } else {
      store.toast(`批量操作已完成（共 ${selectedIds.value.length} 部）`)
    }
    selectedIds.value = []
    await Promise.all([loadWorks(), store.loadDashboard()])
  } catch (err: any) {
    store.toast(err?.message || '批量操作失败', 'error')
  } finally {
    batchBusy.value = false
  }
}

watch(
  () => [store.currentSpace, route.fullPath],
  () => {
    syncFromRoute()
    loadWorks()
  },
)

watch(
  () => store.workMutatedTick,
  () => {
    loadWorks()
  },
)

watch(
  () => store.pendingAiSemantic,
  (p) => {
    if (!p) return
    const consumed = store.consumePendingAiSemantic()
    if (consumed) onApplySemanticFilters(consumed)
  },
  { immediate: true },
)

onMounted(() => {
  window.addEventListener('resize', onWinResize)
  syncFromRoute()
  syncDynamicPageSize(false)
  if (typeof ResizeObserver !== 'undefined' && rootWrapRef.value) {
    gridRO = new ResizeObserver(() => {
      if (resizeTimer) window.clearTimeout(resizeTimer)
      resizeTimer = window.setTimeout(() => syncDynamicPageSize(true), 120)
    })
    gridRO.observe(rootWrapRef.value)
  }
  loadWorks()
})

onUnmounted(() => {
  window.removeEventListener('resize', onWinResize)
  if (gridRO) {
    gridRO.disconnect()
    gridRO = null
  }
})
</script>

<template>
  <div ref="rootWrapRef">
    <!-- 1:1 复原旧版沉浸式影院焦点推荐横幅（剧照 Backdrop + 紫心个人评分 + 片长/题材/简介 + 换一部轮播） -->
    <section v-if="currentHero" class="home-hero" @click="store.openWork(currentHero.work_id)">
      <div
        class="hero-bg"
        :style="{ backgroundImage: `url(${heroDetail?.backdrop_url || currentHero.backdrop_url || currentHero.poster_url})` }"
      />
      <div class="hero-grad" />
      <div class="hero-content">
        <div class="hero-left">
          <div class="hh-kicker">{{ isAv ? 'AV 精选推荐' : '私藏高分精选' }} · {{ currentHero.category || spaceLabel(store.currentSpace) }}</div>
          <h2 class="hero-title">{{ currentHero.title }}</h2>
          <div class="hero-meta">
            <span v-if="currentHero.rating" class="hh-score">★ {{ Number(currentHero.rating).toFixed(1) }}</span>
            <span v-if="isAv">
              {{ [currentHero.year || '', currentHero.av_meta?.primary_av_category || 'AV', currentHero.av_meta?.studio || ''].filter(Boolean).join(' · ') }}
            </span>
            <span v-else>
              {{ currentHero.year || '' }}
              {{ currentHero.media_type === 'tv' ? `· 电视剧 · ${currentHero.episode_count || 0} 集` : '· 电影' }}
            </span>
            <span v-if="heroRuntimeMins">· {{ heroRuntimeMins }}</span>
            <span v-if="heroGenres.length">· {{ heroGenres.join(' / ') }}</span>
            <span v-if="currentHero.best_quality" class="pill" style="padding:1px 7px">{{ currentHero.best_quality }}</span>
          </div>
          <div class="hh-personal">
            ♥ 个人评分 {{ (heroDetail?.personal_rating ?? currentHero.personal_rating) ? (heroDetail?.personal_rating ?? currentHero.personal_rating) : '未评分' }}
          </div>
          <p v-if="heroDetail?.overview" class="hh-ov">{{ heroDetail.overview }}</p>
          <div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap">
            <button type="button" class="btn sm" @click.stop="store.openWork(currentHero.work_id)">查看详情</button>
            <RouterLink :to="{ path: '/watch', query: { bucket: 'queued' } }" class="btn ghost sm" @click.stop>
              待观看 ({{ store.dashboard?.totals?.watchlist ?? 0 }})
            </RouterLink>
            <button v-if="heroPool.length > 1" type="button" class="btn ghost sm" @click.stop="nextHero">
              换一部推荐
            </button>
          </div>
        </div>
        <img v-if="currentHero.poster_url" :src="currentHero.poster_url" :alt="currentHero.title" class="hero-poster" />
      </div>
    </section>

    <!-- 经典单行标题 + 工具栏（1:1 复原旧版排布） -->
    <div class="bar-header">
      <div>
        <div class="bar-title-wrap">
          <h1 class="page-title">{{ pageTitle }}</h1>
          <span class="page-count">{{ total }} 部</span>
          <button
            v-if="filters.person_name"
            type="button"
            class="btn sm person-fav-btn"
            :class="personIsFav ? 'is-fav' : 'ghost'"
            :disabled="personFavBusy"
            @click="onToggleCurrentPersonFav"
          >
            {{ isAv ? (personIsFav ? '★ 已收藏女优' : '☆ 收藏女优') : personIsFav ? '★ 已收藏人物' : '☆ 收藏人物' }}
          </button>
          <button
            v-if="isAv && filters.person_name && store.isAdmin"
            type="button"
            class="btn sm"
            :class="personAvdbSubId != null ? 'person-fav-btn is-fav' : 'ghost'"
            :disabled="personAvdbSubBusy"
            title="联动本机 AVDB 女优订阅（自动优先级 · 优先无码）"
            @click="onToggleCurrentActorAvdbSub"
          >
            {{ personAvdbSubBusy ? '处理中…' : personAvdbSubId != null ? '✓ 已订该女优' : '+ 订阅该女优' }}
          </button>
          <a
            v-if="avdbPersonJumpUrl"
            :href="avdbPersonJumpUrl"
            target="_blank"
            rel="noopener noreferrer"
            class="btn ghost sm"
            style="text-decoration:none;display:inline-flex;align-items:center"
            title="在新标签页打开本机 AVDB 女优搜索页"
          >
            去 AVDB 看该女优 ↗
          </a>
          <button v-if="!isCleanHome" type="button" class="btn ghost sm" @click="goBackPrev">← 返回上一页</button>
        </div>
        <div v-if="isPersonAllMode && personAllData" class="note" style="margin-top:4px">
          <template v-if="isAv">
            {{ personAllData.avdb_ok ? 'AVDB / JavDB 全网作品' : '仅显示本地 AV 库作品' }}
            · 已入库 {{ personAllData.counts.owned }}
            · 库外未入库 {{ personAllData.counts.outside }}
            <span v-if="personAllData.warning" style="color:#fbbf24"> · {{ personAllData.warning }}</span>
          </template>
          <template v-else>
            {{ personAllData.tmdb_ok ? `TMDB 全部作品（电影 ${personAllData.counts.movie} · 剧集 ${personAllData.counts.tv}）` : '仅显示库内作品' }}
            · 已入库 {{ personAllData.counts.owned }}
            · VL 未入库 {{ personAllData.counts.intent }}
            · 库外未入库 {{ personAllData.counts.outside }}
            （悬停右下角 ♥ 可一键收藏想看）
          </template>
        </div>
      </div>

      <div v-if="!isPersonAllMode" class="toolbar">
        <div class="search-wrap">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <circle cx="11" cy="11" r="8" />
            <line x1="21" y1="21" x2="16.65" y2="16.65" />
          </svg>
          <input
            v-model="filters.q"
            class="search-input"
            type="search"
            :placeholder="isAv ? '搜索番号 / 女优 / 标题…' : '搜索片名 / 原名 / TMDB…'"
            @input="onSearchInput"
          />
        </div>

        <select v-model="filters.status" class="select" @change="filters.page = 1; loadWorks()">
          <option value="all">全部状态</option>
          <option value="fav">只看收藏</option>
          <option value="played">已观看</option>
          <option value="unplayed">未观看</option>
          <option value="watching">在看中</option>
          <option value="unrated_played">已看未评分</option>
          <option value="no_source">全服缺源</option>
          <option value="stale">源疑似丢失</option>
        </select>

        <CategorySelect
          v-if="!isPendingMode"
          v-model="filters.cat_filter"
          :space="store.currentSpace"
          :top-categories="store.dashboard?.top_categories"
          :category-counts="categoryCounts"
          :total-count="filters.cat_filter ? null : total"
          title="按侧边栏大类或精细子类筛选（右侧为当前页动态数量）"
          @change="onCatFilterChange"
        />

        <div class="sort-group">
          <select v-model="filters.sort_by" class="select" @change="filters.page = 1; loadWorks()">
            <option value="recent">最新入库</option>
            <option value="featured">综合精选</option>
            <option value="my_rating">我的评分</option>
            <option value="rewatch">观看频次</option>
            <option value="rating">{{ isAv ? 'JavDB 评分' : '公共评分' }}</option>
            <option value="year">{{ isAv ? '发行年份' : '上映年份' }}</option>
            <option value="played">最近观看</option>
            <option value="title">{{ isAv ? '名称与番号排序' : '片名排序' }}</option>
            <option value="random">随机漫游</option>
          </select>
          <button
            type="button"
            class="sort-dir"
            :title="filters.sort_order === 'desc' ? '当前降序，点击切换升序' : '当前升序，点击切换降序'"
            @click="toggleSortOrder"
          >
            {{ filters.sort_order === 'desc' ? '↓' : '↑' }}
          </button>
        </div>

        <button
          v-if="geminiReady"
          type="button"
          class="btn ghost sm"
          style="border-color:rgba(96,165,250,.45);color:#bfdbfe;background:rgba(59,130,246,.1)"
          :title="isAv ? 'AV 空间自由聊片、私人选片与自然语言语义找片（仅限当前空间）' : 'Gemini 自由聊电影、私人选片顾问与自然语言语义找片'"
          @click="openAiModal('chat')"
        >
          AI 聊片 / 选片
        </button>

        <button
          type="button"
          class="btn sm"
          :class="batchMode ? '' : 'ghost'"
          @click="toggleBatchMode"
        >
          {{ batchMode ? `退出批量 (${selectedIds.length})` : '批量整理' }}
        </button>

        <button
          v-if="store.isAdmin"
          type="button"
          class="btn sm"
          :disabled="syncing"
          @click="onQuickSyncTop"
        >
          {{ syncing ? '同步中…' : '同步' }}
        </button>
      </div>
    </div>

    <!-- 百看不厌顶部 rwBar 快捷筛选胶囊 -->
    <div
      v-if="aiSemanticBanner && !isAv"
      class="card"
      style="margin-bottom:12px;padding:10px 14px;border-left:3px solid #60a5fa;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap"
    >
      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:12.5px">
        <span class="pill blue">AI 语义找片</span>
        <span>{{ aiSemanticBanner.explanation }}</span>
        <span v-for="tg in aiSemanticBanner.tags" :key="tg" class="pill">{{ tg }}</span>
      </div>
      <div style="display:flex;gap:6px">
        <button type="button" class="btn ghost sm" @click="openAiModal('semantic')">换个描述</button>
        <button type="button" class="btn ghost sm" @click="clearAiSemanticBanner">清除 AI 筛选</button>
      </div>
    </div>

    <div v-if="filters.min_rewatch" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px">
      <button
        v-for="opt in [
          { k: 'all', l: '全部百看不厌' },
          { k: '10', l: '10 分神作' },
          { k: '9', l: '9 分以上佳作' },
          { k: 'rewatch2', l: '重刷 2 次+' },
        ]"
        :key="opt.k"
        type="button"
        class="btn ghost sm"
        :class="{ on: rwFilter === opt.k }"
        @click="rwFilter = opt.k as any; filters.page = 1; loadWorks()"
      >
        {{ opt.l }}
      </button>
    </div>

    <!-- 影视收藏 / AV 收藏顶部快捷筛选胶囊（AV 与侧边栏 6 大一级严格同序） -->
    <div v-if="filters.favorite_only && !isPendingMode" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px">
      <button
        v-for="opt in (isAv
          ? avFavPills
          : [
              { k: 'all', l: '全部收藏' },
              { k: 'movie', l: '电影' },
              { k: 'tv', l: '电视剧' },
              { k: 'anime', l: '动漫' },
              { k: 'played', l: '已观看' },
              { k: 'unplayed', l: '未观看' },
              { k: 'unrated_played', l: '已看未评分' },
              { k: 'score9', l: '9 分+佳作' },
              { k: 'score10', l: '10 分神作' },
              { k: 'no_source', l: '缺源' },
            ])"
        :key="opt.k"
        type="button"
        class="btn ghost sm"
        :class="{ on: favPill === opt.k }"
        @click="applyFavPill(opt.k)"
      >
        {{ opt.l }}
      </button>
    </div>

    <!-- 批量多选操作栏 -->
    <div v-if="batchMode && !isPersonAllMode" class="card batch-bar">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <strong>已选 {{ selectedIds.length }} 部</strong>
        <button type="button" class="btn ghost sm" @click="toggleSelectAllPage">全选/取消本页</button>
        <button type="button" class="btn ghost sm" :disabled="batchBusy" @click="runBatch('played')">标已看</button>
        <button type="button" class="btn ghost sm" :disabled="batchBusy" @click="runBatch('unplayed')">标未看</button>
        <button type="button" class="btn ghost sm" :disabled="batchBusy" @click="runBatch('favorite')">收藏</button>
        <button type="button" class="btn ghost sm" :disabled="batchBusy" @click="runBatch('unfavorite')">取消收藏</button>
        <template v-if="store.isAdmin">
          <select v-model="batchTargetCat" class="select" style="height:31px;font-size:12px">
            <option value="">{{ isAv ? '批量改 AV 分类…' : '批量改分类…' }}</option>
            <template v-if="isAv">
              <option v-for="c in AV_SUB_CATS" :key="c" :value="c">{{ c }}</option>
            </template>
            <template v-else>
              <option value="电影">电影</option>
              <option value="剧集">剧集</option>
              <option value="动漫">动漫</option>
              <option value="综艺">综艺</option>
              <option value="纪录片">纪录片</option>
              <option value="午夜剧场">午夜剧场</option>
            </template>
          </select>
          <button type="button" class="btn ghost sm" :disabled="batchBusy || !batchTargetCat" @click="runBatch('category')">应用分类</button>
        </template>
        <template v-if="userCollections.length">
          <select v-model="batchTargetCol" class="select" style="height:31px;font-size:12px">
            <option value="">加入片单…</option>
            <option v-for="c in userCollections" :key="c.collection_id" :value="c.collection_id">{{ c.name }}</option>
          </select>
          <button type="button" class="btn ghost sm" :disabled="batchBusy || !batchTargetCol" @click="runBatch('collection')">加入</button>
        </template>
        <button v-if="store.isAdmin" type="button" class="btn danger sm" :disabled="batchBusy" @click="runBatch('tombstone')">移入回收站</button>
      </div>
    </div>

    <!-- 三空间多维快捷筛选条（参考经典 v2.6.4 胶囊行：常规 / 午夜 / AV 精准适配） -->
    <div
      v-if="!isPendingMode && !isPersonAllMode && !filters.min_rewatch && !filters.favorite_only"
      class="quick-filter-bar"
      :class="`space-${store.currentSpace}`"
    >
      <!-- 常规 / 午夜空间筛选 -->
      <template v-if="!isAv">
        <template v-if="store.currentSpace === 'midnight'">
          <button
            v-for="mt in MIDNIGHT_TIER_PILLS"
            :key="mt.k || 'all-mt'"
            type="button"
            class="qf-pill"
            :class="{ on: filters.midnight_tier === mt.k }"
            @click="filters.midnight_tier = mt.k; filters.page = 1; loadWorks()"
          >
            {{ mt.l }}
          </button>
          <span class="qf-sep" />
        </template>

        <button
          v-for="rg in REGION_PILLS"
          :key="rg.k || 'all-rg'"
          type="button"
          class="qf-pill"
          :class="{ on: filters.region === rg.k }"
          @click="filters.region = rg.k; filters.page = 1; loadWorks()"
        >
          {{ rg.l }}
        </button>

        <span class="qf-sep" />

        <button
          v-for="dc in DECADE_PILLS"
          :key="dc.k || 'all-dc'"
          type="button"
          class="qf-pill"
          :class="{ on: filters.decade === dc.k }"
          @click="filters.decade = dc.k; filters.page = 1; loadWorks()"
        >
          {{ dc.l }}
        </button>

        <span class="qf-sep" />

        <button
          v-if="store.currentSpace === 'regular'"
          type="button"
          class="qf-pill"
          :class="{ on: filters.min_rating === 8 }"
          @click="filters.min_rating = filters.min_rating === 8 ? undefined : 8; filters.page = 1; loadWorks()"
        >
          高分 ≥8
        </button>

        <select v-model="filters.quality_tier" class="qf-select" @change="filters.page = 1; loadWorks()">
          <option value="">全部画质</option>
          <option value="4k">4K 超清</option>
          <option value="hdr_dv">杜比视界 / HDR</option>
          <option value="1080p">1080p</option>
          <option value="low_res">待洗版低清</option>
        </select>

        <button
          type="button"
          class="qf-pill qf-subtle"
          :class="{ on: !filters.group_series }"
          title="默认自动将同系列折叠为剧集卡；点击可临时展开全部单集"
          @click="filters.group_series = !filters.group_series; filters.page = 1; loadWorks()"
        >
          {{ filters.group_series ? '展开单集' : '已展开单集' }}
        </button>

        <button v-if="hasQuickFilterActive" type="button" class="qf-pill qf-reset" style="margin-left:auto" @click="resetQuickFilters">
          重置
        </button>
      </template>

      <!-- AV 独立域筛选条：融合 AV 分类胶囊 + 年份 + 中字 + 画质 -->
      <template v-else>
        <template v-if="avTopPills.length > 0">
          <button
            type="button"
            class="qf-pill"
            :class="{ on: !safeCategory }"
            @click="router.push('/')"
          >
            全部 AV
          </button>
          <button
            v-for="p in avTopPills"
            :key="p.key"
            type="button"
            class="qf-pill"
            :class="{ on: safeCategory === p.key }"
            @click="router.push({ path: '/library', query: p.parent ? { category: p.key, parent: p.parent } : { category: p.key } })"
          >
            {{ p.label }} <span style="opacity:.65;margin-left:2px">{{ p.count }}</span>
          </button>
          <span class="qf-sep" />
        </template>

        <select v-model.number="filters.year" class="qf-select" @change="filters.page = 1; loadWorks()">
          <option :value="undefined">全部年份</option>
          <option :value="2026">2026 年</option>
          <option :value="2025">2025 年</option>
          <option :value="2024">2024 年</option>
          <option :value="2023">2023 年</option>
          <option :value="2022">2022 年</option>
          <option :value="-2021">2021 及更早</option>
        </select>

        <button
          type="button"
          class="qf-pill"
          :class="{ on: filters.only_zh_sub }"
          title="任意 AV 分类叠加筛选中文字幕"
          @click="filters.only_zh_sub = !filters.only_zh_sub; filters.page = 1; loadWorks()"
        >
          仅看中字
        </button>

        <button
          type="button"
          class="qf-pill"
          :class="{ on: filters.min_rating === 8 }"
          title="按 JavDB 评分筛选高分作品（无评分作品不显示）"
          @click="filters.min_rating = filters.min_rating === 8 ? undefined : 8; filters.page = 1; loadWorks()"
        >
          高分 ≥8
        </button>

        <select v-model="filters.quality_tier" class="qf-select" @change="filters.page = 1; loadWorks()">
          <option value="">全部画质</option>
          <option value="4k">4K 超清</option>
          <option value="1080p">1080p</option>
        </select>

        <button
          type="button"
          class="qf-pill qf-subtle"
          :class="{ on: !filters.group_series }"
          title="默认自动将同系列折叠为剧集卡；点击可临时展开全部单集"
          @click="filters.group_series = !filters.group_series; filters.page = 1; loadWorks()"
        >
          {{ filters.group_series ? '展开单集' : '已展开单集' }}
        </button>

        <button v-if="hasQuickFilterActive" type="button" class="qf-pill qf-reset" style="margin-left:auto" @click="resetQuickFilters">
          重置筛选
        </button>
      </template>
    </div>

    <!-- 人物全集墙（影视接 TMDB；AV 接本机 AVDB/JavDB） -->
    <template v-if="isPersonAllMode">
      <div v-if="personAllData && personAllData.counts.total > 0" style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:14px">
        <button type="button" class="btn ghost sm" :class="{ on: personFilter === 'all' }" @click="personFilter = 'all'">
          全部 ({{ personAllData.counts.total }})
        </button>
        <button type="button" class="btn ghost sm" :class="{ on: personFilter === 'owned' }" @click="personFilter = 'owned'">
          已入库 ({{ personAllData.counts.owned }})
        </button>
        <button type="button" class="btn ghost sm" :class="{ on: personFilter === 'playable' }" @click="personFilter = 'playable'">
          只看可播 ({{ personPlayableCount }})
        </button>
        <button type="button" class="btn ghost sm" :class="{ on: personFilter === 'outside' }" @click="personFilter = 'outside'">
          未入库 ({{ (personAllData.counts.outside || 0) + (personAllData.counts.intent || 0) }})
        </button>
        <button
          type="button"
          class="btn ghost sm"
          style="margin-left:auto"
          :disabled="probingPageProviders"
          title="对当前页已建账的未入库作品探测外部供源线路，命中后自动标为「外服可播」"
          @click="onProbeCurrentPageProviders"
        >
          {{ probingPageProviders ? '探测外服中…' : '探测本页外服线路' }}
        </button>
      </div>
      <div v-if="loading && !personAllData" class="card" style="text-align:center;padding:42px"><span class="note">{{ isAv ? '正在拉取女优全部作品…' : '正在拉取人物全部作品…' }}</span></div>
      <div v-else-if="!filteredPersonItems.length" class="card" style="text-align:center;padding:44px">
        <div class="note">{{ isAv ? '当前筛选下暂无该女优作品。' : '暂无该人物相关作品。' }}</div>
      </div>
      <template v-else>
      <div class="poster-grid" :class="{ 'landscape-grid': useAvLandscape, 'ratio-32': useAvLandscape && avContainerLayout.ratio === '3:2' }">
        <div
          v-for="pw in pagedPersonItems"
          :key="`${pw.media_type}-${pw.tmdb_id}-${pw.number || ''}`"
          class="person-work-card"
          :class="{ clickable: Boolean(pw.work_id), landscape: useAvLandscape, 'ratio-32': useAvLandscape && avContainerLayout.ratio === '3:2' }"
          @click="pw.work_id && store.openWork(pw.work_id)"
        >
          <div class="pw-thumb">
            <img
              v-if="pw.poster_url && !personFailedImgs[`${pw.tmdb_id}-${pw.number || ''}`]"
              :src="
                posterUrlWithAspect(pw.poster_url, {
                  width: useAvLandscape ? 480 : 360,
                  isAv,
                  aspect: isAv ? avContainerLayout.aspect : undefined,
                  ratio: avContainerLayout.ratio,
                })
              "
              :alt="pw.number || pw.title"
              loading="lazy"
              decoding="async"
              @error="personFailedImgs[`${pw.tmdb_id}-${pw.number || ''}`] = true"
            />
            <div v-else class="pw-placeholder">{{ (pw.number || pw.title).slice(0, 14) }}</div>
            <span v-if="pw.is_played || pw.is_finished" class="pw-tick" title="已观看">
              <svg width="10.5" height="10.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12" /></svg>
            </span>
            <span v-if="pw.is_pinned" class="pw-pin" :style="pw.is_played || pw.is_finished ? 'top:32px' : ''" title="已置顶">置顶</span>
            <span v-if="pw.rating || pw.personal_rating" class="pw-score-wrap">
              <span v-if="pw.rating" class="pw-score" :title="isAv ? 'JavDB 评分' : '公众评分'">★ {{ Number(pw.rating).toFixed(1) }}</span>
              <span v-if="pw.personal_rating" class="pw-my-rating" title="我的个人评分">♥ {{ pw.personal_rating }}</span>
            </span>
            <span class="pw-bottom-tags">
              <span v-if="pw.state === 'intent'" class="pw-tag intent" title="VL 未入库 · 已记入 VL 账本，基本盘暂无资源">未入库</span>
              <span v-else-if="pw.state === 'outside'" class="pw-tag outside" title="普通未入库 · 不计入 VL 总数">未入库</span>
              <span
                v-if="pw.state !== 'owned' && pw.provider_playable"
                class="pw-tag ext-playable"
                :title="(pw.provider_sources || []).length ? `外服可播：${(pw.provider_sources || []).join('、')}` : '基本盘未入库，但已启用的其他供源服可播'"
              >外服可播</span>
              <span v-if="isAv && pw.has_zh_sub" class="pw-tag" style="background:rgba(37,99,235,.86);color:#fff">中字</span>
              <span v-if="isAv && pw.is_subscribed" class="pw-tag" style="background:rgba(16,185,129,.88);color:#fff">已订</span>
              <span v-if="!isAv && pw.is_favorite && pw.favorite_intent === 'want'" class="pw-tag want">想看</span>
              <span v-if="(pw.rewatch_count || 0) >= 2" class="pw-tag rw">{{ pw.rewatch_count }}刷</span>
              <span v-else-if="pw.rewatch_worthy" class="pw-tag rw">重刷</span>
            </span>
            <span v-if="pw.is_favorite && pw.favorite_intent !== 'want'" class="pw-rest-fav" aria-hidden="true">
              <svg width="10" height="10" viewBox="0 0 24 24" fill="currentColor"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z" /></svg>
            </span>
            <div v-if="!(pw.is_played || pw.is_finished) && Number(pw.progress_pct || 0) > 0 && Number(pw.progress_pct || 0) < 100" class="pw-prog">
              <i :style="{ width: `${Math.min(100, Number(pw.progress_pct || 0))}%` }" />
            </div>
            <div class="pw-hover">
              <div v-if="pw.year || pw.release_date" class="pw-h-y">{{ pw.release_date || pw.year }}</div>
              <div class="pw-h-t">{{ pw.title }}</div>
              <div class="pw-h-ov">{{ pw.overview || (isAv ? '点击查看详情或一键推送 AVDB 订阅' : '点击查看作品详情或一键订阅/想看') }}</div>
              <div class="pw-h-acts">
                <template v-if="isAv">
                  <button
                    type="button"
                    class="pw-ico-btn"
                    :style="pw.is_subscribed ? 'background:rgba(16,185,129,.88);border-color:rgba(110,231,183,.8)' : ''"
                    :disabled="personWantBusy === `avsub:${String(pw.number || pw.tmdb_id).toUpperCase()}`"
                    :title="pw.is_subscribed ? '已在 AVDB 订阅中' : '推送至 AVDB 订阅（自动优先级·优先无码）'"
                    @click.stop="onPersonAvSubscribe(pw)"
                  >
                    <svg v-if="pw.is_subscribed" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6"><polyline points="20 6 9 17 4 12" /></svg>
                    <svg v-else width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><circle cx="11" cy="11" r="7.5" /><line x1="20" y1="20" x2="16.4" y2="16.4" /></svg>
                  </button>
                  <button
                    v-if="pw.work_id"
                    type="button"
                    class="pw-ico-btn heart"
                    :class="{ on: pw.is_favorite }"
                    :title="pw.is_favorite ? '已收藏 · 点击取消' : '加入收藏'"
                    @click.stop="onPersonWorkFavorite(pw)"
                  >
                    <svg width="17" height="17" viewBox="0 0 24 24" :fill="pw.is_favorite ? 'currentColor' : 'none'" stroke="currentColor" stroke-width="2.1"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z" /></svg>
                  </button>
                </template>
                <template v-else>
                  <button
                    type="button"
                    class="pw-ico-btn"
                    title="推送 MoviePilot 订阅"
                    @click.stop="pw.work_id ? vlApi.pushMpSubscribe(pw.work_id).then(() => store.toast(`已推送 MP 订阅：${pw.title}`)).catch((e: any) => store.toast(e?.message || '推送失败', 'error')) : onTogglePersonWorkWant(pw)"
                  >
                    <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><circle cx="11" cy="11" r="7.5" /><line x1="20" y1="20" x2="16.4" y2="16.4" /></svg>
                  </button>
                  <button
                    type="button"
                    class="pw-ico-btn heart"
                    :class="{ on: pw.is_favorite && pw.favorite_intent !== 'want' }"
                    :disabled="personWantBusy === `${pw.media_type}:${pw.tmdb_id}`"
                    :title="pw.is_favorite ? '已收藏想看 · 点击取消' : '收藏想看'"
                    @click.stop="onTogglePersonWorkWant(pw)"
                  >
                    <svg width="17" height="17" viewBox="0 0 24 24" :fill="pw.is_favorite && pw.favorite_intent !== 'want' ? 'currentColor' : 'none'" stroke="currentColor" stroke-width="2.1"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z" /></svg>
                  </button>
                </template>
              </div>
            </div>
          </div>
          <div class="pw-title" :title="pw.title">{{ pw.title }}</div>
          <div class="note" style="font-size:11.5px">
            <template v-if="isAv">
              {{ [pw.year || '', pw.primary_av_category || 'AV', pw.studio || ''].filter(Boolean).join(' · ') || '—' }}
            </template>
            <template v-else>
              {{ pw.year || '—' }} · {{ pw.media_type === 'tv' ? '电视剧' : '电影' }}
            </template>
          </div>
        </div>
      </div>
      <PaginationBar
        v-if="filteredPersonItems.length > personPageSize"
        :page="personPage"
        :total-pages="personTotalPages"
        :total="filteredPersonItems.length"
        unit="部"
        @change="(p) => { personPage = p }"
      />
      </template>
    </template>

    <!-- 常规/午夜/AV 海报网格（#13 静默切换/刷新零闪烁） -->
    <template v-else>
      <div v-if="loading && !items.length" class="card" style="text-align:center;padding:42px">
        <span class="note">正在加载海报墙…</span>
      </div>
      <div v-else-if="items.length === 0" class="card" style="text-align:center;padding:44px">
        <div style="font-size:15px;font-weight:700;margin-bottom:6px">当前条件下暂无作品</div>
        <div class="note">
          {{ isAv ? '前往「设置与维护 → 同步与配置」接入 AV 基本盘 Emby 后即可自动入库展示。' : '尝试切换筛选条件或清空搜索词。' }}
        </div>
      </div>
      <div v-else class="poster-grid" :class="{ 'landscape-grid': useAvLandscape }">
        <div
          v-for="w in items"
          :key="w.work_id"
          class="grid-cell"
          :class="{ 'batch-selected': batchMode && selectedIds.includes(w.work_id) }"
        >
          <div v-if="batchMode" class="batch-check" @click.stop="onCardClick(w.work_id)">
            {{ selectedIds.includes(w.work_id) ? '✓' : '' }}
          </div>
          <PosterCard
            :work="w"
            :landscape="useAvLandscape"
            :landscape-ratio="avContainerLayout.ratio"
            @select="onCardClick"
          />
          <!-- 严格域隔离待审核快捷按钮：午夜待审核仅归常规/归午夜（绝不出现归 AV）；AV 待审核仅确认 AV 子类 -->
          <div v-if="isPendingMode && store.isAdmin && !isAv" style="display:flex;gap:5px;margin-top:6px">
            <button type="button" class="btn ghost sm" style="flex:1;padding:0 4px" @click="onQuickReviewFilm(w.work_id, 'regular')">归常规</button>
            <button
              type="button"
              class="btn sm"
              style="flex:1;padding:0 4px;background:rgba(167,139,250,.22);border-color:rgba(167,139,250,.55);color:#e9d5ff"
              @click="onQuickReviewFilm(w.work_id, 'midnight')"
            >
              归午夜
            </button>
          </div>
          <div v-else-if="isPendingMode && store.isAdmin && isAv" style="display:flex;gap:4px;margin-top:6px">
            <select
              :value="avPendingCats[w.work_id] || '日本有码'"
              class="select"
              style="flex:1;min-width:0;height:31px;font-size:11.5px"
              @change="avPendingCats[w.work_id] = ($event.target as HTMLSelectElement).value"
            >
              <option v-for="c in AV_SUB_CATS" :key="c" :value="c">{{ c }}</option>
            </select>
            <button
              type="button"
              class="btn sm"
              style="padding:0 8px;background:rgba(244,114,182,.22);border-color:rgba(244,114,182,.55);color:#fbcfe8"
              @click="onQuickReviewAv(w.work_id)"
            >
              确认
            </button>
          </div>
        </div>
      </div>

      <!-- 分页 -->
      <PaginationBar
        :page="filters.page"
        :total-pages="totalPages"
        :total="total"
        unit="部"
        @change="(p) => { filters.page = p; loadWorks() }"
      />

      <!-- V3.5 全网站外联合搜索区（常规/午夜查 TMDB，AV 查 AVDB/JavDB） -->
      <section v-if="filters.q.trim().length >= 2" class="card ext-search-box">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:12px">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <h2 class="card-title" style="margin:0">
              {{ isAv ? '全网番号搜索（AVDB / JavDB）' : '全网影视搜索（TMDB）' }}
            </h2>
            <span class="pill blue">「{{ filters.q.trim() }}」</span>
            <span v-if="extSearchResult?.items?.length" class="note">命中 {{ extSearchResult.items.length }} 部</span>
          </div>
          <span v-if="extSearchLoading" class="note">正在检索全网片库…</span>
        </div>

        <div v-if="extSearchResult?.warning" class="note" style="color:#fbbf24;margin-bottom:8px">
          {{ extSearchResult.warning }}
        </div>
        <div v-if="!extSearchLoading && (!extSearchResult || !extSearchResult.items?.length)" class="note">
          未在{{ isAv ? ' AVDB / JavDB ' : ' TMDB ' }}找到与「{{ filters.q.trim() }}」匹配的站外作品。
        </div>

        <div v-else-if="extSearchResult?.items?.length" class="ext-grid">
          <article
            v-for="it in extSearchResult.items"
            :key="isAv ? (it.number || it.movie_id || it.title) : `${it.media_type}:${it.tmdb_id}`"
            class="ext-card"
            @click="it.work_id && store.openWork(it.work_id)"
          >
            <div class="ext-thumb">
              <img v-if="it.poster_url || it.cover_url" :src="it.poster_url || it.cover_url" :alt="it.title" loading="lazy" />
              <div v-else class="ext-fallback">{{ isAv ? (it.number || 'AV') : (it.title || '?').slice(0, 2) }}</div>
              <span v-if="it.rating" class="ext-score">★ {{ Number(it.rating).toFixed(1) }}</span>
              <span class="ext-tag" :class="it.in_library ? 'ok' : 'out'">{{ it.in_library ? '已入库' : '未入库' }}</span>
            </div>
            <div class="ext-body">
              <div class="ext-title" :title="it.title">{{ isAv && it.number ? `${it.number} · ${it.title}` : it.title }}</div>
              <div class="ext-sub">
                {{ isAv ? [it.release_date || it.year || '', it.studio || '', (it.actresses || []).slice(0, 2).join('/')].filter(Boolean).join(' · ') : [it.year || '', it.media_type === 'tv' ? '剧集' : '电影'].filter(Boolean).join(' · ') }}
              </div>
              <div class="ext-acts" @click.stop>
                <button v-if="it.work_id" type="button" class="btn ghost sm" style="height:25px;font-size:11px;padding:0 8px" @click="store.openWork(it.work_id)">看详情</button>
                <template v-if="isAv">
                  <button
                    type="button"
                    class="btn sm"
                    :class="it.is_subscribed ? 'ghost' : ''"
                    style="height:25px;font-size:11px;padding:0 8px"
                    :disabled="extActionBusy === `av:${it.number || it.title}`"
                    @click="onExtAvSubscribe(it)"
                  >
                    {{ it.is_subscribed ? '✓ 已订' : '+ AVDB 订阅' }}
                  </button>
                </template>
                <template v-else>
                  <button
                    type="button"
                    class="btn ghost sm"
                    style="height:25px;font-size:11px;padding:0 8px"
                    :disabled="extActionBusy === `want:${it.tmdb_id}`"
                    @click="onExtFilmAction(it, 'want')"
                  >
                    {{ it.is_favorite ? '♥ 已想看' : '♡ 想看' }}
                  </button>
                  <button
                    v-if="!it.in_library"
                    type="button"
                    class="btn sm"
                    :class="it.is_subscribed ? 'ghost' : ''"
                    style="height:25px;font-size:11px;padding:0 8px"
                    :disabled="extActionBusy === `mp:${it.tmdb_id}`"
                    @click="onExtFilmAction(it, 'mp')"
                  >
                    {{ it.is_subscribed ? '✓ 已订阅' : '+ 推 MP' }}
                  </button>
                </template>
              </div>
            </div>
          </article>
        </div>
      </section>
    </template>

    <!-- 全局 AI 助手弹窗已挂载在 App.vue，支持全站侧边栏常驻呼出 -->
  </div>
</template>

<style scoped>
.home-hero {
  position: relative;
  border-radius: 16px;
  overflow: hidden;
  border: 1px solid var(--border);
  margin-bottom: 20px;
  min-height: 224px;
  cursor: pointer;
  background: #0d1320;
}
.hero-bg {
  position: absolute;
  inset: 0;
  background-size: cover;
  background-position: center 22%;
  filter: blur(1.5px) brightness(0.45);
  transform: scale(1.03);
}
.hero-grad {
  position: absolute;
  inset: 0;
  background: linear-gradient(95deg, rgba(7, 9, 14, 0.94) 0%, rgba(7, 9, 14, 0.68) 54%, rgba(7, 9, 14, 0.28) 100%);
}
.hero-content {
  position: relative;
  z-index: 1;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  padding: 24px 28px;
}
.hero-left {
  flex: 1;
  min-width: 0;
  max-width: 780px;
}
.hh-kicker {
  font-size: 11.5px;
  font-weight: 700;
  color: var(--accent);
  letter-spacing: 0.4px;
  margin-bottom: 6px;
}
.hero-title {
  margin: 0 0 8px;
  font-size: 26px;
  font-weight: 800;
  line-height: 1.2;
  color: #fff;
  text-shadow: 0 2px 12px rgba(0, 0, 0, 0.5);
}
.hero-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 13px;
  color: var(--text2);
}
.hh-score {
  color: var(--gold);
  font-weight: 800;
}
.hh-personal {
  color: #e9d5ff;
  font-size: 13px;
  font-weight: 700;
  margin-top: 5px;
  text-shadow: 0 1px 8px rgba(0, 0, 0, 0.65);
}
.hh-ov {
  margin: 8px 0 0;
  font-size: 12.5px;
  color: rgba(226, 232, 240, 0.85);
  line-height: 1.6;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.hero-poster {
  width: 114px;
  aspect-ratio: 2 / 3;
  object-fit: cover;
  border-radius: 10px;
  box-shadow: 0 12px 32px rgba(0, 0, 0, 0.65);
  border: 1px solid rgba(255, 255, 255, 0.14);
  flex-shrink: 0;
}
.bar-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
  margin-bottom: 18px;
}
.bar-title-wrap {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
}
.page-title {
  margin: 0;
  font-size: 22px;
  font-weight: 800;
}
.page-count {
  font-size: 13px;
  color: var(--muted);
}
.toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.search-wrap {
  position: relative;
  display: flex;
  align-items: center;
}
.search-wrap svg {
  position: absolute;
  left: 10px;
  width: 14px;
  height: 14px;
  color: var(--muted);
  pointer-events: none;
}
.search-input {
  height: var(--ctrl-h);
  width: 210px;
  padding: 0 10px 0 31px;
  border-radius: 9px;
  border: 1px solid var(--border2);
  background: var(--card-solid);
  color: var(--text);
  font-size: 12.5px;
  outline: none;
}
.search-input:focus {
  border-color: var(--accent);
}
.sort-group {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.sort-dir {
  width: var(--ctrl-h);
  height: var(--ctrl-h);
  border-radius: 9px;
  border: 1px solid var(--border2);
  background: var(--card-solid);
  color: var(--text2);
  cursor: pointer;
  font-weight: 700;
}
.sort-dir:hover {
  border-color: var(--border-hi);
  color: #fff;
}
.zh-toggle {
  display: inline-flex;
  align-items: center;
  height: var(--ctrl-h);
  padding: 0 11px;
  border-radius: 9px;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  border: 1px solid var(--border2);
  background: var(--card-solid);
  color: var(--text2);
  user-select: none;
}
.zh-toggle.on {
  border-color: rgba(96, 165, 250, 0.6);
  background: rgba(37, 99, 235, 0.28);
  color: #dbeafe;
}
.poster-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(148px, 1fr));
  gap: 20px 15px;
}
.grid-cell {
  min-width: 0;
  position: relative;
}
.grid-cell.batch-selected {
  outline: 2px solid var(--accent);
  outline-offset: 3px;
  border-radius: 12px;
}
.batch-check {
  position: absolute;
  top: 8px;
  left: 8px;
  z-index: 6;
  width: 24px;
  height: 24px;
  border-radius: 7px;
  border: 2px solid rgba(255, 255, 255, 0.75);
  background: rgba(15, 23, 42, 0.85);
  color: #fff;
  font-size: 13px;
  font-weight: 800;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}
.grid-cell.batch-selected .batch-check {
  background: var(--accent);
  border-color: var(--accent);
}
.batch-bar {
  padding: 10px 14px;
  margin-bottom: 14px;
  border-color: rgba(96, 165, 250, 0.55);
  background: rgba(59, 130, 246, 0.1);
}
/* 人物全集墙卡片 */
.person-work-card {
  display: flex;
  flex-direction: column;
}
.person-work-card.clickable {
  cursor: pointer;
}
.pw-thumb {
  position: relative;
  aspect-ratio: 2 / 3;
  border-radius: 11px;
  overflow: hidden;
  background: var(--card-solid);
  border: 1px solid var(--border);
  margin-bottom: 7px;
}
.person-work-card.landscape .pw-thumb {
  aspect-ratio: 16 / 9;
}
.person-work-card.landscape.ratio-32 .pw-thumb {
  aspect-ratio: 3 / 2;
}
.poster-grid.landscape-grid {
  grid-template-columns: repeat(auto-fill, minmax(204px, 1fr)) !important;
}
.pw-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.pw-placeholder {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 10px;
  text-align: center;
  color: var(--muted);
  font-size: 12px;
}
/* 人物全集卡已看标统一采用 20px 深绿玻璃描边（#1） */
.pw-tick {
  position: absolute;
  top: 7px;
  left: 7px;
  width: 20px;
  height: 20px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.8);
  backdrop-filter: blur(6px);
  border: 1px solid rgba(74, 222, 128, 0.65);
  color: #4ade80;
  font-size: 10.5px;
  font-weight: 800;
  display: flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.45);
}
.pw-score {
  position: absolute;
  top: 7px;
  right: 7px;
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.82);
  border: 1px solid rgba(255, 255, 255, 0.12);
  color: var(--gold);
  font-size: 11px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
}
.pw-tag {
  position: absolute;
  bottom: 7px;
  left: 7px;
  padding: 2px 6px;
  border-radius: 6px;
  font-size: 10.5px;
  font-weight: 700;
  transition: opacity 0.16s ease;
}
.person-work-card:hover .pw-tag {
  opacity: 0;
}
.pw-tag.intent {
  background: #d97706;
  color: #fff;
}
.pw-tag.outside {
  background: rgba(71, 85, 105, 0.92);
  color: #e2e8f0;
  border: 1px solid rgba(148, 163, 184, 0.45);
}
.pw-tag.ext-playable {
  background: rgba(13, 148, 136, 0.92);
  color: #ecfeff;
  border: 1px solid rgba(45, 212, 191, 0.55);
}
/* 人物墙角标与全局 PosterCard 同款 */
.pw-pin{position:absolute;top:7px;left:7px;z-index:6;padding:2px 6px;border-radius:999px;font-size:10px;font-weight:700;background:rgba(96,165,250,.9);color:#fff}
.pw-score-wrap{position:absolute;top:7px;right:7px;z-index:6;display:flex;flex-direction:column;align-items:flex-end;gap:3px;pointer-events:none}
.pw-score-wrap .pw-score{position:static}
.pw-my-rating{height:18px;padding:0 6px;border-radius:999px;font-size:10.5px;font-weight:700;background:rgba(109,40,217,.88);color:#f3e8ff;display:inline-flex;align-items:center;line-height:1}
.pw-bottom-tags{position:absolute;left:7px;right:30px;bottom:8px;z-index:4;display:flex;gap:4px;flex-wrap:wrap;pointer-events:none;transition:opacity .16s ease}
.person-work-card:hover .pw-bottom-tags{opacity:0}
.pw-bottom-tags .pw-tag{position:static;height:19px;padding:0 7px;border-radius:999px;display:inline-flex;align-items:center;line-height:1}
.pw-tag.want{background:rgba(236,72,153,.88);color:#fff}
.pw-tag.rw{background:rgba(15,23,42,.82);backdrop-filter:blur(6px);border:1px solid rgba(96,165,250,.65);color:#93c5fd}
.pw-rest-fav{position:absolute;right:7px;bottom:8px;z-index:4;width:19px;height:19px;border-radius:50%;background:rgba(239,68,68,.9);color:#fff;display:inline-flex;align-items:center;justify-content:center;box-shadow:0 2px 8px rgba(0,0,0,.5);pointer-events:none;transition:opacity .16s ease}
.person-work-card:hover .pw-rest-fav{opacity:0}
.pw-prog{position:absolute;left:0;right:0;bottom:0;z-index:6;height:3px;background:rgba(255,255,255,.18)}
.pw-prog i{display:block;height:100%;background:var(--accent)}
/* MoviePilot 风格暗色悬浮浮层（#5） */
.pw-hover {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  padding: 12px 10px 10px;
  background: linear-gradient(
    180deg,
    rgba(6, 10, 18, 0.32) 0%,
    rgba(6, 10, 18, 0.84) 48%,
    rgba(6, 10, 18, 0.96) 100%
  );
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.2s ease;
  z-index: 4;
}
.person-work-card:hover .pw-hover {
  opacity: 1;
  pointer-events: auto;
}
.pw-h-y {
  font-size: 11px;
  font-weight: 700;
  color: rgba(203, 213, 225, 0.86);
  margin-bottom: 2px;
}
.pw-h-t {
  font-size: 13.5px;
  font-weight: 800;
  color: #fff;
  line-height: 1.28;
  margin-bottom: 5px;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.pw-h-ov {
  font-size: 11.5px;
  line-height: 1.5;
  color: rgba(226, 232, 240, 0.86);
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  margin-bottom: 10px;
}
.pw-h-acts {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.pw-ico-btn {
  width: 32px;
  height: 32px;
  border-radius: 999px;
  border: 1px solid rgba(255, 255, 255, 0.26);
  background: rgba(15, 23, 42, 0.72);
  color: #f8fafc;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: transform 0.14s ease, background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}
.pw-ico-btn:hover {
  transform: scale(1.08);
  background: rgba(59, 130, 246, 0.85);
  border-color: rgba(147, 197, 253, 0.85);
}
.pw-ico-btn.heart:hover {
  background: rgba(244, 63, 94, 0.85);
  border-color: rgba(253, 164, 175, 0.9);
}
.pw-ico-btn.heart.on {
  background: rgba(244, 63, 94, 0.92);
  border-color: rgba(255, 255, 255, 0.5);
  color: #fff;
}
.pw-title {
  font-size: 13px;
  font-weight: 700;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
@media (max-width: 720px) {
  .hero-poster {
    display: none;
  }
  .poster-grid {
    grid-template-columns: repeat(auto-fill, minmax(125px, 1fr));
    gap: 12px 10px;
  }
}
.ext-search-box { margin-top: 22px; border-left: 3px solid rgba(96, 165, 250, 0.55); }
.ext-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(154px, 1fr)); gap: 14px; }
.ext-card { display: flex; flex-direction: column; cursor: pointer; }
.ext-thumb { position: relative; aspect-ratio: 2/3; border-radius: 10px; overflow: hidden; background: #131a28; border: 1px solid rgba(255,255,255,.08); }
.ext-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
.ext-fallback { width: 100%; height: 100%; display: flex; align-items: center; justify-content: center; color: #94a3b8; font-weight: 700; font-size: 16px; }
.ext-score { position: absolute; top: 6px; right: 6px; padding: 1px 6px; border-radius: 6px; background: rgba(10,14,23,.82); color: #f5b942; font-size: 11px; font-weight: 700; }
.ext-tag { position: absolute; left: 6px; bottom: 6px; padding: 1px 6px; border-radius: 6px; font-size: 10.5px; font-weight: 700; }
.ext-tag.ok { background: rgba(16,185,129,.88); color: #ecfdf5; }
.ext-tag.out { background: rgba(234,88,12,.88); color: #fff7ed; }
.ext-body { padding-top: 6px; display: flex; flex-direction: column; gap: 3px; }
.ext-title { font-size: 13px; font-weight: 650; color: #f8fafc; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ext-sub { font-size: 11.5px; color: #64748b; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ext-acts { display: flex; gap: 5px; flex-wrap: wrap; margin-top: 4px; }
/* 三空间多维快捷筛选条（经典 v2.6.4 风格） */
.quick-filter-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  padding: 8px 12px;
  margin-bottom: 14px;
  border-radius: 12px;
  background: rgba(15, 22, 36, 0.72);
  border: 1px solid rgba(255, 255, 255, 0.08);
}
.qf-pill {
  height: 28px;
  padding: 0 11px;
  border-radius: 999px;
  border: 1px solid rgba(255, 255, 255, 0.09);
  background: rgba(255, 255, 255, 0.02);
  color: #94a3b8;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: color 0.14s, border-color 0.14s, background 0.14s;
  white-space: nowrap;
}
.qf-pill:hover {
  color: #f1f5f9;
  border-color: rgba(255, 255, 255, 0.22);
  background: rgba(255, 255, 255, 0.06);
}
.quick-filter-bar.space-regular .qf-pill.on {
  color: #93c5fd;
  border-color: rgba(96, 165, 250, 0.65);
  background: rgba(59, 130, 246, 0.18);
  font-weight: 600;
}
.quick-filter-bar.space-midnight .qf-pill.on {
  color: #e9d5ff;
  border-color: rgba(167, 139, 250, 0.65);
  background: rgba(167, 139, 250, 0.18);
  font-weight: 600;
}
.quick-filter-bar.space-av .qf-pill.on {
  color: #fbcfe8;
  border-color: rgba(244, 114, 182, 0.65);
  background: rgba(244, 114, 182, 0.18);
  font-weight: 600;
}
.qf-pill:focus {
  outline: none;
}
.qf-pill:focus-visible {
  outline: 1px solid rgba(148, 163, 184, 0.45);
  outline-offset: 1px;
}
.qf-pill.qf-subtle {
  color: #64748b;
  border-color: rgba(255, 255, 255, 0.06);
  background: transparent;
}
.qf-pill.qf-subtle:hover {
  color: #cbd5e1;
  border-color: rgba(255, 255, 255, 0.16);
}
.qf-sep {
  width: 1px;
  height: 16px;
  background: rgba(255, 255, 255, 0.11);
  margin: 0 3px;
  flex-shrink: 0;
}
.qf-select {
  height: 28px;
  padding: 0 24px 0 10px;
  border-radius: 999px;
  border: 1px solid rgba(255, 255, 255, 0.11);
  background: rgba(255, 255, 255, 0.03);
  color: #cbd5e1;
  font-size: 12px;
  cursor: pointer;
  outline: none;
}
.qf-select:hover,
.qf-select:focus {
  border-color: rgba(96, 165, 250, 0.55);
  color: #f8fafc;
}
.qf-reset {
  color: #fca5a5;
  border-color: rgba(248, 113, 113, 0.35);
}
.person-fav-btn.is-fav {
  background: rgba(244, 114, 182, 0.2);
  border: 1px solid rgba(244, 114, 182, 0.55);
  color: #fbcfe8;
  font-weight: 600;
}
.person-fav-btn.is-fav:hover {
  background: rgba(244, 114, 182, 0.3);
  color: #fff;
}
</style>
