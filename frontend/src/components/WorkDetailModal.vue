<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { vlApi } from '../api/client'
import { useAppStore } from '../stores/app'
import { spaceLabel, type CollectionSummary, type FavoritePerson, type WorkDetail } from '../types/vl'
import { posterUrlWithAspect, resolveAvContainerLayout } from '../utils/poster'

const store = useAppStore()
const router = useRouter()

const loading = ref(false)
const detail = ref<WorkDetail | null>(null)
const busy = ref(false)
const activeTab = ref<'intro' | 'streams' | 'eps' | 'res'>('intro')

const personalNote = ref('')
const customTagDraft = ref('')
const catDraft = ref('')
const catRegionDraft = ref('')
const avSubCatDraft = ref('日本有码')
const rateSaveMsg = ref('')

// 自定义片单 + 人物收藏缓存（用于演职员栏小星星）
const collections = ref<CollectionSummary[]>([])
const targetColId = ref('')
const addingToCol = ref(false)
const favPersons = ref<FavoritePerson[]>([])

// 分季剧集
const activeSeason = ref<number>(1)

// 播放线路 Tab
const streamsLoading = ref(false)
const streamsData = ref<any>(null)
const includeAllAvStreams = ref(false)
const backupForm = reactive({ label: '', url: '', quality: '' })

// 维护工具抽屉：TMDB 手动改数据与候选绑定 / 合并重复
const maintPanel = ref<'none' | 'tmdb' | 'merge'>('none')
const tmdbQuery = ref('')
const tmdbYear = ref<number | undefined>(undefined)
const tmdbLoading = ref(false)
const tmdbCandidates = ref<any[]>([])
const manualMeta = reactive({
  title: '',
  original_title: '',
  year: undefined as number | undefined,
  media_type: 'movie',
  tmdb_id: '',
  imdb_id: '',
  overview: '',
  refresh_from_tmdb: true,
})
const manualMetaBusy = ref(false)
const aiMetaLoading = ref(false)
const aiMetaDraft = ref<any>(null)
const aiMetaErr = ref('')
const mergeQuery = ref('')
const mergeCandidates = ref<any[]>([])
const mergeSearching = ref(false)

const PRESET_TAGS_BY_SPACE: Record<'regular' | 'midnight' | 'av', string[]> = {
  regular: ['下饭神器', '视听天花板', '解压爽片', '情绪治愈', '烧脑神作', '常刷经典'],
  midnight: ['氛围拉满', '美学佳作', '尺度惊艳', '剧情带感', '微醺独享', '值得二刷'],
  av: ['颜值顶配', '身材绝佳', '演技在线', '剧情带感', '高能实用', '必留私藏'],
}
const NOTE_PLACEHOLDER_BY_SPACE: Record<'regular' | 'midnight' | 'av', string> = {
  regular: '一句话短评（如：配乐封神 / 反转拉满 / 拿来测杜比视界）',
  midnight: '一句话短评（如：光影绝美 / 氛围极佳 / 情感张力强）',
  av: '一句话备注（如：高能片段 42:10 / 妆造封神 / 必留珍藏）',
}
const FILM_CATEGORIES = ['电影', '电视剧', '动漫', '国漫', '日漫', '欧美动漫', '综艺', '纪录片', '儿童片', '演唱会', '午夜剧场']
const REGION_CATS = ['', '大陆', '港台', '日本', '韩国', '欧美', '其他']
const AV_SUB_CATS = [
  '日本有码', '无码流出', '无码破解', '原生无码', '日系素人', 'FC2',
  '国产传媒', '成人短剧', '探花约拍', '网红博主', '国产剧情', '私拍自拍',
  '中文主播', '韩国 BJ', '欧美主播',
  '欧美厂牌', '欧美素人', '2D 里番', '3D 动漫', 'VR专区', 'R18综艺', '院线三级', '其他精选',
]
const showFullAvTitle = ref(false)
const copiedCode = ref(false)

const isAv = computed(
  () => Boolean(detail.value?.av_meta) || detail.value?.classification_state === 'av' || detail.value?.category === 'AV',
)
const geminiReady = computed(() => !isAv.value && Boolean(store.dashboard?.gemini?.ready))

const meta = computed<any>(() => (detail.value as any)?.meta || {})
const runtimeMins = computed(() => {
  const ticks = Number(meta.value?.runtime_ticks || 0)
  return ticks > 0 ? `${Math.round(ticks / 600000000)} 分钟` : ''
})

// 仅电视剧显示已完结/连载中，电影不展示（修复电影 status='Released' 误显连载中 Bug）
const tvAirStatusText = computed(() => {
  if (!detail.value || detail.value.media_type === 'movie') return ''
  const st = String(meta.value?.status || '')
  if (!st) return ''
  return st === 'Ended' ? '已完结' : '连载中'
})

const genresText = computed(() => {
  const arr = (detail.value as any)?.genres
  return Array.isArray(arr) && arr.length ? arr.join(' / ') : ''
})

const countryText = computed(() => {
  const arr = (detail.value as any)?.origin_country
  return Array.isArray(arr) && arr.length ? arr.join(' / ') : ''
})

// 去重分类面包屑（防止出现「午夜剧场 · 午夜剧场」）
const categoryBreadcrumbs = computed(() => {
  if (!detail.value) return ''
  const parts: string[] = []
  const push = (v?: string | null) => {
    const s = String(v || '').trim()
    if (s && !parts.includes(s)) parts.push(s)
  }
  push((detail.value as any).top_group)
  push(detail.value.category)
  push((detail.value as any).sub_category)
  return parts.join(' · ')
})

const showSubscribeBtn = computed(() => {
  if (!detail.value) return false
  return detail.value.asset_status !== 'owned' || (detail.value as any).provider_availability === 'missing'
})

const mpSubActive = computed(() => {
  const sub = (detail.value as any)?.subscription
  return Boolean(sub && sub.status && sub.status !== 'ended')
})

const currentSpaceKey = computed<'regular' | 'midnight' | 'av'>(() => {
  if (isAv.value) return 'av'
  if (detail.value?.category === '午夜剧场' || store.currentSpace === 'midnight') return 'midnight'
  return 'regular'
})

const currentPresetTags = computed(() => PRESET_TAGS_BY_SPACE[currentSpaceKey.value])
const currentNotePlaceholder = computed(() => NOTE_PLACEHOLDER_BY_SPACE[currentSpaceKey.value])

const personalTags = computed<string[]>(() => {
  const raw = (detail.value as any)?.personal_tags
  return Array.isArray(raw) ? raw : []
})

const allTagChips = computed<string[]>(() => {
  const set = new Set<string>([...currentPresetTags.value, ...personalTags.value])
  return Array.from(set)
})

const avCodeClean = computed(() => String(detail.value?.av_meta?.canonical_code || '').trim())
const avLeadActress = computed(() => {
  const ppl = detail.value?.av_meta?.people || []
  const female = ppl.find((p) => p.role === '女优' || p.role === '创作者')
  if (female?.name) return female.name
  return (detail.value?.av_meta?.actresses || [])[0] || ''
})
const avHeadline = computed(() => {
  if (!detail.value) return ''
  const parts = [avLeadActress.value, avCodeClean.value].filter(Boolean)
  if (parts.length) return parts.join(' · ')
  return detail.value.title
})
const avDurationMins = computed(() => {
  const sec = Number(detail.value?.av_meta?.duration_seconds || 0)
  if (sec > 0) return `${Math.round(sec / 60)} 分钟`
  return runtimeMins.value
})
const avUniqueTags = computed<string[]>(() => {
  const am = detail.value?.av_meta
  if (!am) return []
  const set = new Set<string>()
  const skip = new Set([am.primary_av_category, am.canonical_code, '版本待确认'])
  if (am.has_zh_sub) set.add('中文字幕')
  for (const t of [...(am.version_categories || []), ...(am.av_tags || [])]) {
    const s = String(t || '').trim()
    if (s && !skip.has(s)) set.add(s)
  }
  return Array.from(set)
})
const avdbJumpUrl = computed(() => {
  const base = String(detail.value?.avdb_base_url || (store.dashboard as any)?.avdb_base_url || '').trim().replace(/\/+$/, '')
  if (!base) return ''
  // 优先直达本机 AVDB 女优搜索页（/actors/?keyword=<女优名>），无女优时回退在线资源搜索
  if (avLeadActress.value) {
    return `${base}/actors/?keyword=${encodeURIComponent(avLeadActress.value)}`
  }
  const kw = avCodeClean.value || detail.value?.title || ''
  return kw ? `${base}/online-resources?q=${encodeURIComponent(kw)}` : `${base}/actors/`
})

async function onCopyAvCode() {
  const code = avCodeClean.value
  if (!code) return
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(code)
    } else {
      const ta = document.createElement('textarea')
      ta.value = code
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    copiedCode.value = true
    store.toast(`已复制番号：${code}`)
    window.setTimeout(() => { copiedCode.value = false }, 1800)
  } catch {
    store.toast('复制失败，请手动选中复制', 'error')
  }
}

function openManualMetaEditor() {
  if (!detail.value) return
  manualMeta.title = detail.value.title || ''
  manualMeta.original_title = String((detail.value as any).original_title || '')
  manualMeta.year = detail.value.year ?? undefined
  manualMeta.media_type = detail.value.media_type === 'tv' ? 'tv' : 'movie'
  manualMeta.tmdb_id = String((detail.value as any).tmdb_id || '')
  manualMeta.imdb_id = String((detail.value as any).imdb_id || '')
  manualMeta.overview = String(detail.value.overview || '')
  manualMeta.refresh_from_tmdb = true
  aiMetaDraft.value = null
  aiMetaErr.value = ''
  activeTab.value = 'intro'
  maintPanel.value = maintPanel.value === 'tmdb' ? 'none' : 'tmdb'
}

async function onAiSuggestMetadata() {
  if (!detail.value || isAv.value || aiMetaLoading.value) return
  aiMetaLoading.value = true
  aiMetaErr.value = ''
  try {
    const res = await vlApi.aiSuggestWorkMetadata(detail.value.work_id)
    aiMetaDraft.value = res?.suggestion || null
    if (!aiMetaDraft.value) {
      aiMetaErr.value = '未获取到识别建议'
    }
  } catch (err: any) {
    aiMetaErr.value = err?.message || 'AI 辅助识别失败'
    store.toast(aiMetaErr.value, 'error')
  } finally {
    aiMetaLoading.value = false
  }
}

function applyAiDraftToForm() {
  const s = aiMetaDraft.value
  if (!s) return
  if (s.canonical_title) manualMeta.title = s.canonical_title
  if (s.original_title) manualMeta.original_title = s.original_title
  if (s.year) manualMeta.year = Number(s.year)
  if (s.media_type === 'movie' || s.media_type === 'tv') manualMeta.media_type = s.media_type
  if (s.overview) manualMeta.overview = s.overview
  if (s.suggested_category && FILM_CATEGORIES.includes(s.suggested_category)) {
    catDraft.value = s.suggested_category
  }
  store.toast('已填入表单草稿（未自动保存），请核对后再点击「保存修改」')
}

async function searchTmdbWithAiQuery() {
  const s = aiMetaDraft.value
  if (!s) return
  tmdbQuery.value = s.tmdb_search_query || s.canonical_title || ''
  tmdbYear.value = s.year ? Number(s.year) : undefined
  await searchTmdb()
}

async function onSaveManualMeta() {
  if (!detail.value || manualMetaBusy.value) return
  manualMetaBusy.value = true
  try {
    const res = await vlApi.patchWorkMetadata(detail.value.work_id, {
      title: manualMeta.title.trim() || undefined,
      original_title: manualMeta.original_title.trim() || undefined,
      year: manualMeta.year ?? null,
      media_type: manualMeta.media_type,
      tmdb_id: manualMeta.tmdb_id.trim(),
      imdb_id: manualMeta.imdb_id.trim(),
      overview: manualMeta.overview.trim() || undefined,
      refresh_from_tmdb: manualMeta.refresh_from_tmdb,
    })
    store.toast(res?.enriched ? '已保存并从 TMDB 刷新元数据与海报' : '已保存手动修改的元数据')
    store.notifyWorkMutated()
    await loadDetail(detail.value.work_id)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '保存元数据失败', 'error')
  } finally {
    manualMetaBusy.value = false
  }
}

async function onRemoveCustomTag(tag: string) {
  const next = personalTags.value.filter((t) => t !== tag)
  await onSaveReviewPatch({ personal_tags: next }, `已删除自定义标签「${tag}」`)
}

const cleanOverview = computed(() => {
  const raw = String(detail.value?.overview || '').trim()
  if (!raw) return '暂无简介'
  return raw
    .replace(/<br\s*\/?>/gi, '\n')
    .replace(/<\/?[^>]+>/g, '')
    .replace(/[ \t]{2,}/g, ' ')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
})

const studiosText = computed(() => {
  const arr = meta.value?.studios
  if (!Array.isArray(arr) || !arr.length) return ''
  return arr.map((s: any) => (typeof s === 'string' ? s : s?.Name || s?.name || '')).filter(Boolean).join(' · ')
})

const intakeTagsText = computed(() => {
  const arr = (detail.value as any)?.intake_tags
  return Array.isArray(arr) && arr.length ? arr.join('、') : ''
})

// 演职员列表（去重 + 身份标注：AV 女优优先、导演在后）
const peopleChips = computed<Array<{ name: string; role: string }>>(() => {
  if (!detail.value) return []
  const list: Array<{ name: string; role: string }> = []
  const seen = new Set<string>()
  const push = (name: string, role: string) => {
    const clean = String(name || '').trim()
    if (!clean || seen.has(clean.toLowerCase())) return
    seen.add(clean.toLowerCase())
    list.push({ name: clean, role })
  }
  if (isAv.value) {
    const structured = detail.value.av_meta?.people || []
    if (structured.length) {
      for (const p of structured) push(p.name, p.role || '女优')
    } else {
      for (const n of detail.value.av_meta?.actresses || []) push(n, '女优')
    }
    return list
  }
  for (const p of meta.value?.people || []) {
    if (p?.Name || p?.name) push(p.Name || p.name, p.Type === 'Director' ? '导演' : '演员')
  }
  for (const d of meta.value?.directors || []) push(typeof d === 'string' ? d : d?.name, '导演')
  for (const a of meta.value?.actors || meta.value?.cast || []) push(typeof a === 'string' ? a : a?.name, '演员')
  return list
})

const peopleCols = computed(() => Math.max(1, Math.ceil(peopleChips.value.length / 2)))

const seasonList = computed<number[]>(() => {
  const eps = detail.value?.episodes || []
  const set = new Set<number>()
  for (const e of eps) set.add(Number(e.season ?? 1))
  return Array.from(set).sort((a, b) => a - b)
})

const shownEpisodes = computed(() => {
  const eps = detail.value?.episodes || []
  if (seasonList.value.length <= 1) return eps
  return eps.filter((e) => Number(e.season ?? 1) === activeSeason.value)
})

const avSeriesInfo = computed(() => {
  const s = detail.value?.av_series
  return s && Array.isArray(s.episodes) && s.episodes.length >= 2 ? s : null
})

// v3.5.74 方案 A：VL Web 选集弹窗跟随当前分类画幅（竖版分类用 2:3 竖卡全露脸；横版分类用 16:9 / 3:2 适配图不截脸）
const avSeriesEpLayout = computed(() =>
  resolveAvContainerLayout(
    store.dashboard?.av_display,
    detail.value?.av_meta?.primary_av_category || '',
  ),
)

function avSeriesEpPosterUrl(url: string | null | undefined): string {
  const lay = avSeriesEpLayout.value
  return posterUrlWithAspect(url, {
    isAv: true,
    aspect: lay.aspect,
    ratio: lay.ratio,
    width: lay.aspect === 'landscape' ? 480 : 360,
  })
}

function onSelectAvSeriesEpisode(epWorkId: string) {
  if (!epWorkId || epWorkId === detail.value?.work_id) return
  store.openWork(epWorkId)
}

function isFavPerson(name: string): boolean {
  const low = name.trim().toLowerCase()
  return favPersons.value.some((fp) => String(fp.name || '').trim().toLowerCase() === low)
}

async function loadDetail(workId: string | null) {
  if (!workId) {
    detail.value = null
    activeTab.value = 'intro'
    maintPanel.value = 'none'
    streamsData.value = null
    includeAllAvStreams.value = false
    return
  }
  loading.value = true
  activeTab.value = 'intro'
  maintPanel.value = 'none'
  streamsData.value = null
  includeAllAvStreams.value = false
  rateSaveMsg.value = ''
  try {
    const [res, cols, fps] = await Promise.all([
      vlApi.getWork(workId),
      vlApi.listCollections(store.currentSpace).catch(() => []),
      vlApi.listFavoritePersons(store.currentSpace).catch(() => []),
    ])
    detail.value = res
    collections.value = Array.isArray(cols) ? cols : []
    favPersons.value = Array.isArray(fps) ? fps : []
    if (collections.value.length && !collections.value.some((c) => c.collection_id === targetColId.value)) {
      targetColId.value = collections.value[0].collection_id
    }
    personalNote.value = res.personal_note || ''
    catDraft.value = res.category || '电影'
    catRegionDraft.value = (res as any).sub_category || ''
    avSubCatDraft.value = res.av_meta?.primary_av_category || '日本有码'
    tmdbQuery.value = res.title || ''
    tmdbYear.value = res.year ? Number(res.year) : undefined
    mergeQuery.value = res.title || ''
    if (res.episodes?.length) {
      const seasons = Array.from(new Set(res.episodes.map((e) => Number(e.season ?? 1)))).sort((a, b) => a - b)
      activeSeason.value = seasons.find((s) => s > 0) ?? seasons[0] ?? 1
    } else if (res.av_series && res.av_series.episodes?.length >= 2) {
      // V3.5.67 方案 C：进入多集系列作品详情时，自动定位「系列选集」视图，体验与电视剧一致
      activeTab.value = 'eps'
    }
  } catch (err: any) {
    store.toast(err?.message || '读取作品详情失败', 'error')
    store.closeWork()
  } finally {
    loading.value = false
  }
}

watch(
  () => store.activeWorkId,
  (id) => {
    loadDetail(id)
  },
  { immediate: true },
)

async function switchTab(tab: 'intro' | 'streams' | 'eps' | 'res') {
  activeTab.value = tab
  if (tab === 'streams' && detail.value && !streamsData.value) {
    await loadStreams(false)
  }
}

async function refreshAfterAction(msg?: string) {
  if (msg) store.toast(msg)
  store.notifyWorkMutated()
  if (store.activeWorkId) {
    const res = await vlApi.getWork(store.activeWorkId)
    detail.value = res
    personalNote.value = res.personal_note || ''
  }
  await store.loadDashboard()
}

function jumpToPerson(name: string) {
  store.closeWork()
  router.push({ path: '/library', query: { person: name } })
}

async function onToggleFavPersonQuick(name: string, role: string) {
  try {
    if (isFavPerson(name)) {
      if (!window.confirm(`确定取消收藏人物「${name}」吗？`)) return
      await vlApi.removeFavoritePerson(name)
      store.toast(`已取消收藏人物：${name}`)
    } else {
      await vlApi.addFavoritePerson({ name, role, scope: store.currentSpace })
      store.toast(`已收藏人物：${name}`)
    }
    favPersons.value = await vlApi.listFavoritePersons(store.currentSpace).catch(() => [])
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '人物收藏操作失败', 'error')
  }
}

async function onAddToCollection() {
  if (!detail.value || !targetColId.value) return
  addingToCol.value = true
  try {
    await vlApi.addCollectionItem(targetColId.value, detail.value.work_id)
    const colName = collections.value.find((c) => c.collection_id === targetColId.value)?.name || '片单'
    store.toast(`已加入片单「${colName}」`)
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '加入片单失败', 'error')
  } finally {
    addingToCol.value = false
  }
}

async function onToggleFavorite() {
  if (!detail.value || busy.value) return
  busy.value = true
  try {
    const next = !detail.value.is_favorite
    const r: any = await vlApi.setFavorite(detail.value.work_id, next)
    await refreshAfterAction(
      r?.auto_subscribed
        ? `已加入收藏，库里没资源已自动加入订阅：${r.auto_subscribe_number || ''}`
        : r?.auto_subscribe_error
          ? `已加入收藏，但自动订阅失败：${r.auto_subscribe_error}`
          : next
            ? '已加入我的收藏（不影响观影状态）'
            : '已取消收藏',
    )
  } catch (err: any) {
    store.toast(err?.message || '操作失败', 'error')
  } finally {
    busy.value = false
  }
}

const watchStatusMenuOpen = ref(false)
const currentWatchStatus = computed<'none' | 'want' | 'watching' | 'watched'>(() => {
  const d: any = detail.value
  if (!d) return 'none'
  const raw = String(d.watch_status || '').trim().toLowerCase()
  if (raw === 'want' || raw === 'watching' || raw === 'watched' || raw === 'none') return raw
  if (d.is_played) return 'watched'
  const b = String(d.watch?.bucket || '')
  if (b === 'watching') return 'watching'
  if (b === 'queued') return 'want'
  return 'none'
})
const watchStatusBtnLabel = computed(() => {
  const st = currentWatchStatus.value
  if (st === 'want') return '📌 待观看 ▾'
  if (st === 'watching') return '▶ 观看中 ▾'
  if (st === 'watched') return '✓ 已看完 ▾'
  return '＋ 想看 ▾'
})

async function onSetWatchStatus(nextStatus: 'none' | 'want' | 'watching' | 'watched') {
  if (!detail.value || busy.value) return
  watchStatusMenuOpen.value = false
  busy.value = true
  try {
    await vlApi.setWatchStatus(detail.value.work_id, nextStatus)
    const labelMap: Record<string, string> = {
      want: '已加入待观看（不影响收藏）',
      watching: '已标为观看中',
      watched: '已标为已看完',
      none: '已移出观影清单',
    }
    await refreshAfterAction(labelMap[nextStatus] || '已更新观影状态')
  } catch (err: any) {
    store.toast(err?.message || '更新观影状态失败', 'error')
  } finally {
    busy.value = false
  }
}

async function onTogglePlayed() {
  if (!detail.value || busy.value) return
  busy.value = true
  try {
    const next = !detail.value.is_played
    await vlApi.setPlayed(detail.value.work_id, next)
    await refreshAfterAction(next ? '已标为已观看' : '已标为未观看')
  } catch (err: any) {
    store.toast(err?.message || '操作失败', 'error')
  } finally {
    busy.value = false
  }
}

async function onSaveReviewPatch(
  patch: {
    personal_rating?: number
    rewatch_worthy?: boolean
    rewatch_count?: number
    personal_tags?: string[]
    personal_note?: string
    is_pinned?: boolean
  },
  msg?: string,
) {
  if (!detail.value || busy.value) return
  busy.value = true
  try {
    const r = await vlApi.updatePersonalReview(detail.value.work_id, patch)
    if (patch.personal_rating !== undefined) {
      detail.value.personal_rating = r?.personal_rating ?? (patch.personal_rating || null)
      if (r?.is_favorite !== undefined) detail.value.is_favorite = Boolean(r.is_favorite)
      rateSaveMsg.value = patch.personal_rating ? `已打分 ${patch.personal_rating} 分` : '已清除评分'
      store.notifyWorkMutated()
      await store.loadDashboard()
    } else {
      await refreshAfterAction(msg || '已保存')
    }
  } catch (err: any) {
    store.toast(err?.message || '保存失败', 'error')
  } finally {
    busy.value = false
  }
}

async function onToggleTag(tag: string) {
  const cur = [...personalTags.value]
  const next = cur.includes(tag) ? cur.filter((x) => x !== tag) : [...cur, tag]
  await onSaveReviewPatch({ personal_tags: next }, cur.includes(tag) ? `已移除标签「${tag}」` : `已添加标签「${tag}」`)
}

async function onAddCustomTag() {
  const t = customTagDraft.value.trim()
  if (!t) return
  customTagDraft.value = ''
  if (personalTags.value.includes(t)) return
  await onSaveReviewPatch({ personal_tags: [...personalTags.value, t] }, `已添加标签「${t}」`)
}

async function onWatchQueue(action: string, okText: string) {
  if (!detail.value || busy.value) return
  if (action === 'remove' && !window.confirm(`确定移出「${detail.value.title}」吗？`)) return
  busy.value = true
  try {
    await vlApi.watchQueueAction(detail.value.work_id, action)
    await refreshAfterAction(okText)
  } catch (err: any) {
    store.toast(err?.message || '操作失败', 'error')
  } finally {
    busy.value = false
  }
}

async function onToggleSubscription() {
  if (!detail.value || busy.value) return
  busy.value = true
  try {
    if (isAv.value) {
      const num = detail.value.av_meta?.canonical_code || detail.value.title
      await vlApi.pushAvdbSubscription({ number: num, title: detail.value.title, require_cnsub: true })
      await refreshAfterAction(`已推送至 AVDB 订阅：${num}`)
    } else if (mpSubActive.value) {
      await vlApi.cancelMpSubscribe(detail.value.work_id)
      await refreshAfterAction('已取消 MoviePilot 订阅')
    } else {
      await vlApi.pushMpSubscribe(detail.value.work_id)
      await refreshAfterAction('已加入 MoviePilot 订阅')
    }
  } catch (err: any) {
    store.toast(err?.message || '订阅操作失败', 'error')
  } finally {
    busy.value = false
  }
}

async function onSetMidnightTier(tier: 'art' | 'adult' | 'auto') {
  if (!detail.value || busy.value) return
  busy.value = true
  try {
    await vlApi.setMidnightTier(detail.value.work_id, tier)
    await refreshAfterAction(`已调整午夜质感分级：${tier === 'art' ? '艺术情色' : tier === 'adult' ? '感官三级' : '自动识别'}`)
  } catch (err: any) {
    store.toast(err?.message || '分级调整失败', 'error')
  } finally {
    busy.value = false
  }
}

async function onLockFilmSpace(sp: 'regular' | 'midnight') {
  if (!detail.value || busy.value) return
  busy.value = true
  try {
    await vlApi.confirmReview(detail.value.work_id, sp, `从作品详情页人工确认归属 ${spaceLabel(sp)}`)
    await refreshAfterAction(`已 L0 锁定归属「${spaceLabel(sp)}」空间`)
  } catch (err: any) {
    store.toast(err?.message || '调整空间失败', 'error')
  } finally {
    busy.value = false
  }
}

async function onSaveFilmCategory() {
  if (!detail.value || busy.value || !catDraft.value) return
  busy.value = true
  try {
    await vlApi.updateWorkCategory(detail.value.work_id, catDraft.value, catRegionDraft.value || undefined, true)
    await refreshAfterAction(`已手动锁定分类：${catDraft.value}`)
  } catch (err: any) {
    store.toast(err?.message || '修改分类失败', 'error')
  } finally {
    busy.value = false
  }
}

async function onConfirmAvSubCat() {
  if (!detail.value || busy.value) return
  busy.value = true
  try {
    await vlApi.confirmReview(detail.value.work_id, 'av', `详情页确认 AV 子类：${avSubCatDraft.value}`, avSubCatDraft.value)
    await refreshAfterAction(`已锁定 AV 子类：${avSubCatDraft.value}`)
  } catch (err: any) {
    store.toast(err?.message || '更新 AV 子类失败', 'error')
  } finally {
    busy.value = false
  }
}

async function loadStreams(refresh = false) {
  if (!detail.value) return
  streamsLoading.value = true
  try {
    streamsData.value = await vlApi.getWorkStreams(detail.value.work_id, refresh, includeAllAvStreams.value)
  } catch (err: any) {
    store.toast(err?.message || '读取播放线路失败', 'error')
  } finally {
    streamsLoading.value = false
  }
}

async function onToggleIncludeAllAvStreams() {
  includeAllAvStreams.value = !includeAllAvStreams.value
  await loadStreams(false)
}

async function onSetPreferredStream(streamKey: string) {
  if (!detail.value) return
  try {
    await vlApi.setPreferredStream(detail.value.work_id, streamKey)
    store.toast(streamKey ? '已设为该作品首选播放线路' : '已恢复全局排序')
    await loadStreams(true)
  } catch (err: any) {
    store.toast(err?.message || '设置首选线路失败', 'error')
  }
}

async function onAddBackupStream() {
  if (!detail.value || !backupForm.url.trim()) {
    store.toast('请输入备用直链 URL', 'error')
    return
  }
  try {
    await vlApi.addBackupStream(detail.value.work_id, {
      label: backupForm.label.trim() || '自定义备用线路',
      url: backupForm.url.trim(),
      quality: backupForm.quality.trim() || '备用直链',
    })
    backupForm.label = ''
    backupForm.url = ''
    backupForm.quality = ''
    store.toast('已添加自定义备用直链')
    await loadStreams(true)
  } catch (err: any) {
    store.toast(err?.message || '添加备用线路失败', 'error')
  }
}

async function onDeleteBackupStream(backupId: string) {
  if (!detail.value) return
  if (!window.confirm('确定删除这条自定义备用线路吗？')) return
  try {
    await vlApi.deleteBackupStream(detail.value.work_id, backupId)
    store.toast('已删除自定义备用线路')
    await loadStreams(true)
  } catch (err: any) {
    store.toast(err?.message || '删除备用线路失败', 'error')
  }
}

async function searchTmdb() {
  if (!detail.value) return
  maintPanel.value = 'tmdb'
  tmdbLoading.value = true
  try {
    const res = await vlApi.getTmdbCandidates(detail.value.work_id, tmdbQuery.value.trim(), tmdbYear.value)
    tmdbCandidates.value = res.candidates || res.items || []
  } catch (err: any) {
    store.toast(err?.message || '搜索 TMDB 失败', 'error')
  } finally {
    tmdbLoading.value = false
  }
}

async function onBindTmdb(tmdbId: string | number) {
  if (!detail.value) return
  busy.value = true
  try {
    await vlApi.bindWorkTmdb(detail.value.work_id, String(tmdbId))
    maintPanel.value = 'none'
    await refreshAfterAction(`已绑定 TMDB #${tmdbId}`)
  } catch (err: any) {
    store.toast(err?.message || '绑定 TMDB 失败', 'error')
  } finally {
    busy.value = false
  }
}

async function searchMergeTargets() {
  if (!detail.value || !mergeQuery.value.trim()) return
  mergeSearching.value = true
  try {
    const res = await vlApi.listWorks(store.currentSpace, { q: mergeQuery.value.trim(), page: 1, page_size: 15 })
    mergeCandidates.value = (res.items || []).filter((x) => x.work_id !== detail.value?.work_id)
  } catch (err: any) {
    store.toast(err?.message || '搜索合并目标失败', 'error')
  } finally {
    mergeSearching.value = false
  }
}

async function onMergeInto(target: any) {
  if (!detail.value) return
  if (!window.confirm(`确认将当前作品「${detail.value.title}」合并进「${target.title} (${target.year || ''})」吗？`)) return
  busy.value = true
  try {
    await vlApi.mergeWorkInto(detail.value.work_id, target.work_id)
    store.toast(`已合并进「${target.title}」`)
    store.notifyWorkMutated()
    store.openWork(target.work_id)
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '合并失败', 'error')
  } finally {
    busy.value = false
  }
}

async function onTombstone() {
  if (!detail.value || busy.value) return
  if (!window.confirm(`确认将《${detail.value.title}》移入墓碑回收站？下轮同步绝不加回，可随时恢复。`)) return
  busy.value = true
  try {
    await vlApi.tombstoneWork(detail.value.work_id)
    store.toast(`已移入墓碑：《${detail.value.title}》`)
    store.notifyWorkMutated()
    store.closeWork()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '移入回收站失败', 'error')
  } finally {
    busy.value = false
  }
}

function fmtSize(bytes?: number) {
  if (!bytes) return ''
  const gb = bytes / 1024 ** 3
  if (gb >= 1) return `${gb.toFixed(2)} GB`
  return `${(bytes / 1024 ** 2).toFixed(0)} MB`
}
</script>

<template>
  <Teleport to="body">
    <div v-if="store.activeWorkId" class="modal-mask" @click.self="store.closeWork()">
      <div class="modal-panel">
        <div v-if="loading && !detail" style="padding:56px;text-align:center" class="note">正在读取作品详情与多源资源…</div>

        <div v-else-if="detail" class="modal-scroll">
          <!-- 1:1 复原旧版沉浸式 Backdrop Hero + 内嵌 .detail-actions 操作栏 -->
          <div class="detail-hero">
            <div
              class="hero-bg"
              :style="{ backgroundImage: `url(${detail.backdrop_url || detail.poster_url})` }"
            />
            <div class="hero-grad" />
            <div class="hero-inner">
              <div class="detail-poster-wrap">
                <img :src="detail.poster_url" :alt="detail.title" class="detail-poster" />
              </div>

              <div style="flex:1;min-width:240px">
                <!-- AV 专属清爽标题（防止 4 行超长日文标题顶出弹窗裁切） -->
                <template v-if="isAv">
                  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                    <h2 class="hero-title" style="margin:0">{{ avHeadline }}</h2>
                    <button v-if="avCodeClean" type="button" class="btn ghost sm" style="height:24px;font-size:11px;padding:0 8px" @click="onCopyAvCode">
                      {{ copiedCode ? '✓ 已复制' : '复制番号' }}
                    </button>
                  </div>
                  <div
                    v-if="detail.title && detail.title !== avHeadline"
                    class="av-full-title"
                    :class="{ expanded: showFullAvTitle }"
                    title="点击展开/收起完整片名"
                    @click="showFullAvTitle = !showFullAvTitle"
                  >
                    {{ detail.title }}
                  </div>
                  <div class="hero-gold-line" style="margin-top:4px">
                    <span v-if="detail.rating">★ JavDB {{ Number(detail.rating).toFixed(1) }} · </span>
                    <span>{{ [detail.av_meta?.release_date || detail.year || '', avDurationMins, detail.av_meta?.primary_av_category || 'AV', detail.av_meta?.studio || ''].filter(Boolean).join(' · ') || 'AV 独立域作品' }}</span>
                  </div>
                  <div class="hero-personal-line">
                    ♥ 个人评分 {{ detail.personal_rating ? detail.personal_rating : '未评分' }}
                  </div>
                </template>
                <template v-else>
                  <h2 class="hero-title">
                    {{ detail.title }}
                    <span v-if="detail.year" style="opacity:.65;font-weight:400">({{ detail.year }})</span>
                  </h2>
                <div v-if="detail.original_title && detail.original_title !== detail.title" class="note" style="margin-bottom:3px">
                  {{ detail.original_title }}
                </div>

                <!-- 公众评分 / 影评 / 分级 / 片长 / 剧集完结状态（电影绝不显示连载中） -->
                <div class="hero-gold-line">
                  <span>{{ detail.rating ? `★ 公众评分 ${Number(detail.rating).toFixed(1)}` : '★ 公众评分 —' }}</span>
                  <span v-if="meta.critic_rating"> · 影评 {{ meta.critic_rating }}%</span>
                  <span v-if="meta.official_rating"> · {{ meta.official_rating }}</span>
                  <span v-if="runtimeMins"> · {{ runtimeMins }}</span>
                  <span v-if="tvAirStatusText"> · {{ tvAirStatusText }}</span>
                </div>

                <!-- 紫心个人评分 -->
                <div class="hero-personal-line">
                  ♥ 个人评分 {{ detail.personal_rating ? detail.personal_rating : '未评分' }}
                </div>

                <!-- 题材 / 地区 / 去重分类 -->
                <div class="note" style="margin-top:3px">
                  {{ genresText || '—' }} · {{ countryText || '—' }} · 分类：
                  <strong style="color:var(--text)">{{ categoryBreadcrumbs }}</strong>
                  <span v-if="(detail as any).category_lock_label"> ({{ (detail as any).category_lock_label }})</span>
                  <span v-else-if="detail.category_locked"> (已锁)</span>
                </div>
                </template>

                <!-- 可点击 TMDB / IMDb 外链 -->
                <div v-if="!isAv" class="note" style="margin-top:4px">
                  TMDB
                  <a
                    v-if="(detail as any).tmdb_id"
                    :href="`https://www.themoviedb.org/${detail.media_type === 'movie' ? 'movie' : 'tv'}/${(detail as any).tmdb_id}`"
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    <code>{{ (detail as any).tmdb_id }}</code> ↗
                  </a>
                  <code v-else>—</code>
                  · IMDb
                  <a
                    v-if="(detail as any).imdb_id"
                    :href="`https://www.imdb.com/title/${(detail as any).imdb_id}/`"
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    <code>{{ (detail as any).imdb_id }}</code> ↗
                  </a>
                  <code v-else>—</code>
                  <button
                    v-if="store.isAdmin"
                    type="button"
                    class="btn ghost sm"
                    style="height:21px;font-size:11px;padding:0 7px;margin-left:8px"
                    @click="openManualMetaEditor"
                  >
                    ✎ 改 TMDB / 元数据
                  </button>
                </div>

                <!-- 状态徽标（C25 全局统一口径：归属 + 资源可播性双维度） -->
                <div class="status-badges">
                  <span class="sbadge" :class="detail.asset_status === 'owned' ? 'ok' : 'unlib-intent'">
                    <b>{{ detail.asset_status === 'owned' ? '已入库' : '未入库' }}</b>
                    <template v-if="detail.asset_status !== 'owned'"> · VL 已记账（基本盘暂无）</template>
                  </span>
                  <span
                    v-if="(detail as any).provider_playable || (detail as any).provider_availability === 'available'"
                    class="sbadge srcok"
                  >
                    外服可播<template v-if="((detail as any).provider_sources || []).length">（{{ (detail as any).provider_sources.join(' / ') }}）</template>
                  </span>
                  <span v-else-if="(detail as any).provider_availability === 'missing'" class="sbadge warn">全服无源</span>
                  <span v-else-if="detail.asset_status !== 'owned'" class="sbadge">外服未探测</span>
                  <span v-if="detail.best_quality" class="sbadge">{{ detail.best_quality }}</span>
                  <span v-if="detail.watch?.bucket" class="sbadge purple">
                    {{ isAv ? '状态' : '追看' }} <b>{{ detail.watch.bucket === 'watching' ? '观看中' : detail.watch.bucket === 'queued' ? '待观看' : detail.watch.bucket === 'caught_up' ? '已追平' : detail.watch.bucket === 'snoozed' ? '已搁置' : '已看完' }}</b>
                  </span>
                  <span v-if="detail.watch?.bucket === 'watching' && detail.media_type !== 'movie'" class="sbadge">
                    已看 {{ detail.watch.ep_played || 0 }}/{{ detail.watch.ep_aired || 0 }} · 还差 {{ detail.watch.ep_remaining || 0 }} 集
                  </span>
                  <span v-if="detail.watch?.source_labels?.length" class="sbadge">
                    来源 {{ detail.watch.source_labels.join(' · ') }}
                  </span>
                </div>

                <!-- P1 观影状态与真正收藏双轨正交操作栏（对齐 Vela v1.4） -->
                <div class="detail-actions">
                  <div class="ws-dropdown">
                    <button
                      type="button"
                      class="btn sm"
                      :class="currentWatchStatus === 'none' ? 'ghost' : ''"
                      :disabled="busy"
                      title="想看 / 待观看 / 观看中 / 已看完（独立于收藏）"
                      @click="watchStatusMenuOpen = !watchStatusMenuOpen"
                    >
                      {{ watchStatusBtnLabel }}
                    </button>
                    <div v-if="watchStatusMenuOpen" class="ws-menu" @mouseleave="watchStatusMenuOpen = false">
                      <button
                        type="button"
                        class="ws-item"
                        :class="{ active: currentWatchStatus === 'want' }"
                        @click="onSetWatchStatus('want')"
                      >
                        📌 标为想看 / 待观看
                      </button>
                      <button
                        type="button"
                        class="ws-item"
                        :class="{ active: currentWatchStatus === 'watching' }"
                        @click="onSetWatchStatus('watching')"
                      >
                        ▶ 标为观看中
                      </button>
                      <button
                        type="button"
                        class="ws-item"
                        :class="{ active: currentWatchStatus === 'watched' }"
                        @click="onSetWatchStatus('watched')"
                      >
                        ✓ 标为已看完
                      </button>
                      <button
                        v-if="currentWatchStatus !== 'none'"
                        type="button"
                        class="ws-item danger"
                        @click="onSetWatchStatus('none')"
                      >
                        ✕ 移出观影清单
                      </button>
                    </div>
                  </div>

                  <button
                    type="button"
                    class="btn sm"
                    :class="detail.is_favorite ? '' : 'ghost'"
                    :disabled="busy"
                    title="真正收藏喜欢的作品（不自动进入待观看）"
                    @click="onToggleFavorite"
                  >
                    {{ detail.is_favorite ? '♥ 已收藏' : '♡ 收藏' }}
                  </button>

                  <button
                    v-if="showSubscribeBtn"
                    type="button"
                    class="btn sm"
                    :class="mpSubActive ? '' : 'ghost'"
                    :disabled="busy || (!isAv && detail.mp_configured === false)"
                    :title="!isAv && detail.mp_configured === false ? '尚未配置 MoviePilot 地址或 API Token' : ''"
                    @click="onToggleSubscription"
                  >
                    {{ isAv ? '＋ 加入 AVDB 订阅' : mpSubActive ? '✓ 已在MP订阅 · 取消' : '＋ 加入MP订阅' }}
                  </button>

                  <a
                    v-if="isAv && avdbJumpUrl"
                    :href="avdbJumpUrl"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="btn ghost sm"
                    style="text-decoration:none;display:inline-flex;align-items:center"
                    title="在新标签页打开本机 AVDB 查看详情与资源"
                  >
                    去 AVDB 查看 ↗
                  </a>

                  <button type="button" class="btn sm" :class="detail.is_played ? '' : 'ghost'" :disabled="busy" @click="onTogglePlayed">
                    {{ detail.is_played ? '✓ 已观看' : '○ 标为已看' }}
                  </button>

                  <template v-if="collections.length">
                    <select v-model="targetColId" class="select" style="height:30px;font-size:12px;max-width:165px">
                      <option v-for="c in collections" :key="c.collection_id" :value="c.collection_id">
                        {{ c.name }} ({{ (c as any).count ?? c.item_count ?? 0 }})
                      </option>
                    </select>
                    <button type="button" class="btn ghost sm" :disabled="addingToCol" @click="onAddToCollection">
                      加片单
                    </button>
                  </template>

                  <button
                    type="button"
                    class="btn sm"
                    :class="detail.is_pinned ? '' : 'ghost'"
                    :disabled="busy"
                    @click="onSaveReviewPatch({ is_pinned: !detail.is_pinned }, detail.is_pinned ? '已取消置顶' : '已分区置顶')"
                  >
                    {{ detail.is_pinned ? '▲ 已置顶' : '△ 分区置顶' }}
                  </button>

                  <!-- 智能追看状态按钮 -->
                  <template v-if="detail.watch && ['dismissed', 'snoozed'].includes(detail.watch.bucket)">
                    <button type="button" class="btn ghost sm" :disabled="busy" @click="onWatchQueue('resume', isAv ? '已恢复观看' : '已恢复追看')">
                      {{ isAv ? '恢复观看' : '恢复追看' }}
                    </button>
                  </template>
                  <template v-else-if="detail.watch && ['queued', 'watching', 'caught_up'].includes(detail.watch.bucket)">
                    <button type="button" class="btn ghost sm" :disabled="busy" @click="onWatchQueue('remove', isAv ? '已移出观看列表' : '已移出追看队列')">
                      {{ isAv ? '移出列表' : '移出追看' }}
                    </button>
                    <button type="button" class="btn ghost sm" :disabled="busy" @click="onWatchQueue('snooze', '已搁置')">搁置</button>
                  </template>
                  <template v-else>
                    <button type="button" class="btn ghost sm" :disabled="busy" @click="onWatchQueue('join', '已加入待观看')">加入待观看</button>
                  </template>

                  <!-- 午夜剧场专属质感分级 -->
                  <template v-if="detail.category === '午夜剧场'">
                    <button
                      type="button"
                      class="btn sm"
                      :class="(detail as any).midnight_tier === 'art' ? '' : 'ghost'"
                      :disabled="busy"
                      title="归为午夜艺术情色佳作"
                      @click="onSetMidnightTier('art')"
                    >
                      艺术情色
                    </button>
                    <button
                      type="button"
                      class="btn sm"
                      :class="(detail as any).midnight_tier === 'adult' ? '' : 'ghost'"
                      :disabled="busy"
                      title="归为午夜感官三级"
                      @click="onSetMidnightTier('adult')"
                    >
                      感官三级
                    </button>
                  </template>

                  <button type="button" class="btn ghost sm btn-close" @click="store.closeWork()">关闭</button>
                </div>
              </div>
            </div>
          </div>

          <!-- 1:1 复原旧版底部 4 标签页主体 -->
          <div class="modal-body">
            <div class="tabs">
              <button type="button" class="tab-item" :class="{ on: activeTab === 'intro' }" @click="switchTab('intro')">
                评分、简介与设置
              </button>
              <button type="button" class="tab-item" :class="{ on: activeTab === 'streams' }" @click="switchTab('streams')">
                播放线路与备用源
              </button>
              <button
                v-if="detail.episodes?.length || avSeriesInfo"
                type="button"
                class="tab-item"
                :class="{ on: activeTab === 'eps' }"
                @click="switchTab('eps')"
              >
                {{ avSeriesInfo ? `系列选集 · ${avSeriesInfo.name} (${avSeriesInfo.total} 集)` : `分季剧集 (${detail.episodes?.length || 0})` }}
              </button>
              <button
                v-if="detail.resources?.length"
                type="button"
                class="tab-item"
                :class="{ on: activeTab === 'res' }"
                @click="switchTab('res')"
              >
                归档记录 ({{ detail.resources.length }})
              </button>
            </div>

            <!-- Tab 1：评分、简介与设置 -->
            <div v-show="activeTab === 'intro'">
              <!-- AV 专属元信息条（严格去重，隐去内部识别轨技术词） -->
              <div v-if="isAv && detail.av_meta" class="av-box">
                <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
                  <span class="pill" :class="detail.av_meta.is_playable ? 'green' : 'amber'">
                    {{ detail.av_meta.is_playable ? '已入库可播' : '未入库 / 仅意向' }}
                  </span>
                  <span v-if="avCodeClean" class="pill pink">{{ avCodeClean }}</span>
                  <span class="pill">{{ detail.av_meta.primary_av_category }}</span>
                  <span v-for="t in avUniqueTags" :key="t" class="pill" :class="t === '中文字幕' ? 'blue' : 'purple'">{{ t }}</span>
                  <span v-if="detail.av_meta.studio" class="note" style="margin-left:auto">厂牌：{{ detail.av_meta.studio }}</span>
                </div>
              </div>

              <!-- 1:1 复原旧版 .rate-box 私人评分盒 -->
              <div class="rate-box">
                <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:10px">
                  <div style="font-size:13px;font-weight:600">
                    {{ isAv ? '我的评分（1~10 整分 · 9 分及以上或标「值得重刷」进「百看不厌」 · 仅本地保存）' : '我的评分（1~10 整分 · 9 分及以上或标「值得重刷」进「百看不厌」）' }}
                  </div>
                  <div style="display:flex;flex-direction:column;align-items:flex-end;gap:4px">
                    <div style="display:flex;gap:6px;align-items:center">
                      <button
                        type="button"
                        class="btn sm"
                        :class="detail.rewatch_worthy ? '' : 'ghost'"
                        :disabled="busy"
                        @click="onSaveReviewPatch({ rewatch_worthy: !detail.rewatch_worthy }, detail.rewatch_worthy ? '已移出百看不厌' : '已标为值得重刷')"
                      >
                        {{ detail.rewatch_worthy ? '★ 值得重刷' : '☆ 值得重刷' }}
                      </button>
                      <button
                        type="button"
                        class="btn ghost sm"
                        :disabled="busy"
                        @click="onSaveReviewPatch({ rewatch_count: (detail.rewatch_count || 0) + 1 }, `已记录观看 ${(detail.rewatch_count || 0) + 1} 次`)"
                      >
                        已刷 {{ detail.rewatch_count || 0 }} 次 (+1)
                      </button>
                    </div>
                    <div v-if="rateSaveMsg" style="font-size:11.5px;font-weight:600;color:#6ee7b7">{{ rateSaveMsg }}</div>
                  </div>
                </div>

                <div class="rate-nums">
                  <button
                    v-for="n in 10"
                    :key="n"
                    type="button"
                    class="rnum"
                    :class="{ on: detail.personal_rating === n }"
                    :disabled="busy"
                    @click="onSaveReviewPatch({ personal_rating: detail.personal_rating === n ? 0 : n })"
                  >
                    {{ n }}
                  </button>
                </div>

                <!-- 预设 & 自定义个人标签（三空间独立 + 自定义标签支持删除） -->
                <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:10px">
                  <span v-for="tg in allTagChips" :key="tg" class="ptag-wrap">
                    <button
                      type="button"
                      class="ptag"
                      :class="[currentSpaceKey, { on: personalTags.includes(tg) }]"
                      @click="onToggleTag(tg)"
                    >
                      {{ tg }}
                    </button>
                    <button
                      v-if="!currentPresetTags.includes(tg)"
                      type="button"
                      class="ptag-del"
                      title="删除该自定义标签"
                      @click.stop="onRemoveCustomTag(tg)"
                    >
                      ×
                    </button>
                  </span>
                  <input
                    v-model="customTagDraft"
                    class="input tag-input"
                    placeholder="+ 自定义标签回车"
                    @keydown.enter.prevent="onAddCustomTag"
                  />
                </div>

                <!-- 一句话短评 -->
                <div style="display:flex;gap:8px;margin-top:10px">
                  <input
                    v-model="personalNote"
                    class="input"
                    style="flex:1;height:32px;font-size:12.5px"
                    :placeholder="currentNotePlaceholder"
                    @keydown.enter.prevent="onSaveReviewPatch({ personal_note: personalNote }, '已保存个人短评')"
                  />
                  <button
                    type="button"
                    class="btn ghost sm"
                    :disabled="busy"
                    @click="onSaveReviewPatch({ personal_note: personalNote }, '已保存个人短评')"
                  >
                    保存短评
                  </button>
                </div>
              </div>

              <!-- 简介 -->
              <p class="note overview-p" style="white-space:pre-line">{{ cleanOverview }}</p>

              <!-- 演职员（两行左右滑动 · 点姓名看全集，点 ★ 收藏人物） -->
              <div v-if="peopleChips.length" style="margin-top:14px">
                <div class="note">
                  <strong>{{ isAv ? '女优 / 创作者' : '演职员' }}</strong>（两行左右滑动 · 点姓名看作品，点 ★ 收藏人物）
                </div>
                <div class="people-row" :style="{ '--pcols': peopleCols } as any">
                  <span v-for="p in peopleChips" :key="`${p.role}-${p.name}`" class="pchip">
                    <span class="pname" title="查看该人物全部作品" @click="jumpToPerson(p.name)">
                      {{ p.name }}
                      <span class="prole" :class="{ dir: p.role === '导演' }">{{ p.role }}</span>
                    </span>
                    <button
                      type="button"
                      class="pstar"
                      :class="{ on: isFavPerson(p.name) }"
                      :title="isFavPerson(p.name) ? '取消收藏人物' : '收藏该人物'"
                      @click.stop="onToggleFavPersonQuick(p.name, p.role)"
                    >
                      {{ isFavPerson(p.name) ? '★' : '☆' }}
                    </button>
                  </span>
                </div>
              </div>

              <div v-if="studiosText" class="note" style="margin-top:8px">
                <strong>出品：</strong>{{ studiosText }}
              </div>
              <div v-if="intakeTagsText" class="note" style="margin-top:4px">
                <strong>来源轨迹：</strong>{{ intakeTagsText }}
              </div>

              <!-- 底部紧凑分类与维护工具栏（管理员；严格影视 ↔ AV 域隔离） -->
              <div v-if="store.isAdmin" class="maint-bar">
                <template v-if="!isAv">
                  <span class="note">空间锁定</span>
                  <button type="button" class="btn ghost sm" :disabled="busy" @click="onLockFilmSpace('regular')">归常规</button>
                  <button
                    type="button"
                    class="btn sm"
                    style="background:rgba(167,139,250,.22);border-color:rgba(167,139,250,.55);color:#e9d5ff"
                    :disabled="busy"
                    @click="onLockFilmSpace('midnight')"
                  >
                    归午夜
                  </button>
                  <span class="note">分类</span>
                  <select v-model="catDraft" class="select" style="height:30px;font-size:12px">
                    <option v-for="c in FILM_CATEGORIES" :key="c" :value="c">{{ c }}</option>
                  </select>
                  <select v-model="catRegionDraft" class="select" style="height:30px;font-size:12px">
                    <option v-for="r in REGION_CATS" :key="r || 'empty'" :value="r">{{ r || '地区不限' }}</option>
                  </select>
                  <button type="button" class="btn ghost sm" :disabled="busy" @click="onSaveFilmCategory">手动修改并锁定分类</button>
                  <button type="button" class="btn ghost sm" @click="openManualMetaEditor(); maintPanel === 'tmdb' && searchTmdb()">
                    匹配 / 改 TMDB
                  </button>
                </template>
                <template v-else>
                  <span class="note">AV 子类锁定（严禁跨影视域）</span>
                  <select v-model="avSubCatDraft" class="select" style="height:30px;font-size:12px">
                    <option v-for="c in AV_SUB_CATS" :key="c" :value="c">{{ c }}</option>
                  </select>
                  <button type="button" class="btn sm" :disabled="busy" @click="onConfirmAvSubCat">确认 AV 子类</button>
                </template>

                <button type="button" class="btn ghost sm" @click="maintPanel = maintPanel === 'merge' ? 'none' : 'merge'">
                  合并重复
                </button>
                <button type="button" class="btn danger sm" :disabled="busy" @click="onTombstone">
                  移入墓碑回收站
                </button>
              </div>

              <!-- TMDB 手动改数据与候选绑定抽屉 -->
              <div v-if="maintPanel === 'tmdb'" class="adv-panel">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px">
                  <div style="font-size:12.5px;font-weight:700;color:#e2e8f0">手动修改 TMDB / IMDb 与基础元数据</div>
                  <button
                    v-if="geminiReady"
                    type="button"
                    class="btn ghost sm"
                    :disabled="aiMetaLoading"
                    @click="onAiSuggestMetadata"
                  >
                    {{ aiMetaLoading ? 'AI 识别中…' : 'AI 辅助识别建议' }}
                  </button>
                </div>

                <!-- AI 辅助识别建议草稿卡（纯只读建议，需人工点采用并点保存，严格遵守 C3） -->
                <div
                  v-if="geminiReady && (aiMetaErr || aiMetaDraft)"
                  style="margin-bottom:10px;padding:10px 12px;border-radius:10px;background:rgba(59,130,246,0.09);border:1px solid rgba(96,165,250,0.35)"
                >
                  <div v-if="aiMetaErr" class="note" style="color:#fca5a5">{{ aiMetaErr }}</div>
                  <template v-else-if="aiMetaDraft">
                    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px">
                      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:12.5px">
                        <span class="pill blue">AI 识别建议（草稿）</span>
                        <strong>{{ aiMetaDraft.canonical_title }}</strong>
                        <span v-if="aiMetaDraft.year" class="note">({{ aiMetaDraft.year }})</span>
                        <span class="pill">{{ aiMetaDraft.media_type === 'tv' ? '剧集' : '电影' }}</span>
                        <span class="pill">{{ aiMetaDraft.suggested_category }}</span>
                        <span
                          class="pill"
                          :class="aiMetaDraft.confidence === 'high' ? 'green' : aiMetaDraft.confidence === 'low' ? 'amber' : 'blue'"
                        >
                          置信度：{{ aiMetaDraft.confidence === 'high' ? '高' : aiMetaDraft.confidence === 'low' ? '低' : '中' }}
                        </span>
                      </div>
                    </div>
                    <div v-if="aiMetaDraft.original_title" class="note" style="margin-bottom:4px">
                      原名建议：{{ aiMetaDraft.original_title }} · 建议 TMDB 检索词：<code>{{ aiMetaDraft.tmdb_search_query }}</code>
                    </div>
                    <div v-if="aiMetaDraft.overview" class="note" style="margin-bottom:4px;color:var(--text2)">
                      简介建议：{{ aiMetaDraft.overview }}
                    </div>
                    <div v-if="aiMetaDraft.reasoning" class="note" style="margin-bottom:8px">
                      判断依据：{{ aiMetaDraft.reasoning }}
                    </div>
                    <div style="display:flex;gap:6px;flex-wrap:wrap">
                      <button type="button" class="btn sm" @click="applyAiDraftToForm">填入表单草稿（待保存）</button>
                      <button type="button" class="btn ghost sm" :disabled="tmdbLoading" @click="searchTmdbWithAiQuery">
                        用建议词搜 TMDB 候选
                      </button>
                    </div>
                  </template>
                </div>

                <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:6px;margin-bottom:8px">
                  <input v-model="manualMeta.tmdb_id" class="input" placeholder="TMDB ID（纯数字）" />
                  <input v-model="manualMeta.imdb_id" class="input" placeholder="IMDb ID（如 tt1234567）" />
                  <select v-model="manualMeta.media_type" class="select">
                    <option value="movie">形态：电影</option>
                    <option value="tv">形态：剧集</option>
                  </select>
                  <input v-model="manualMeta.title" class="input" placeholder="片名" />
                  <input v-model="manualMeta.original_title" class="input" placeholder="原名（可选）" />
                  <input v-model.number="manualMeta.year" type="number" class="input" placeholder="年份" />
                </div>
                <textarea
                  v-model="manualMeta.overview"
                  class="input"
                  rows="2"
                  placeholder="中文剧情简介（可选；勾选下方自动从 TMDB 刷新时以 TMDB 为准）"
                  style="width:100%;margin-bottom:8px;resize:vertical"
                />
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:12px;padding-bottom:10px;border-bottom:1px solid var(--border)">
                  <label style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer">
                    <input v-model="manualMeta.refresh_from_tmdb" type="checkbox" />
                    <span>保存后立即从 TMDB 拉取最新标题、简介与海报</span>
                  </label>
                  <button type="button" class="btn sm" :disabled="manualMetaBusy" @click="onSaveManualMeta">
                    {{ manualMetaBusy ? '保存中…' : '保存修改' }}
                  </button>
                </div>

                <div style="font-size:12.5px;font-weight:700;margin-bottom:6px;color:#cbd5e1">或按片名搜索 TMDB 候选一键绑定</div>
                <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">
                  <input v-model="tmdbQuery" class="input" placeholder="输入片名或纯数字 TMDB ID…" style="flex:1" @keyup.enter="searchTmdb" />
                  <input v-model.number="tmdbYear" type="number" class="input" placeholder="年份" style="width:90px" />
                  <button type="button" class="btn sm" :disabled="tmdbLoading" @click="searchTmdb">搜候选</button>
                </div>
                <div v-if="tmdbLoading" class="note">搜索 TMDB 中…</div>
                <div v-else-if="!tmdbCandidates.length" class="note">未找到候选，可简化片名或输入年份重试。</div>
                <div v-else style="display:flex;flex-direction:column;gap:6px">
                  <div v-for="c in tmdbCandidates.slice(0, 8)" :key="c.tmdb_id || c.id" class="res-row">
                    <div>
                      <strong>{{ c.title || c.name }}</strong>
                      <span v-if="c.year" class="note" style="margin-left:5px">({{ c.year }})</span>
                      <span class="pill blue" style="margin-left:6px">TMDB #{{ c.tmdb_id || c.id }}</span>
                    </div>
                    <button type="button" class="btn sm" @click="onBindTmdb(c.tmdb_id || c.id)">绑定</button>
                  </div>
                </div>
              </div>

              <!-- 合并重复作品抽屉 -->
              <div v-if="maintPanel === 'merge'" class="adv-panel">
                <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">
                  <input v-model="mergeQuery" class="input" placeholder="搜索要合并进的目标作品名…" style="flex:1" @keyup.enter="searchMergeTargets" />
                  <button type="button" class="btn sm" :disabled="mergeSearching" @click="searchMergeTargets">搜目标</button>
                </div>
                <div v-if="mergeSearching" class="note">搜索中…</div>
                <div v-else-if="mergeCandidates.length" style="display:flex;flex-direction:column;gap:6px">
                  <div v-for="t in mergeCandidates.slice(0, 8)" :key="t.work_id" class="res-row">
                    <div>
                      <strong>{{ t.title }}</strong>
                      <span v-if="t.year" class="note" style="margin-left:5px">({{ t.year }})</span>
                      <span class="pill" style="margin-left:6px">{{ t.category }}</span>
                    </div>
                    <button type="button" class="btn danger sm" @click="onMergeInto(t)">合并到此项</button>
                  </div>
                </div>
              </div>
            </div>

            <!-- Tab 2：播放线路与备用源 -->
            <div v-show="activeTab === 'streams'">
              <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:12px">
                <div class="note">
                  {{ isAv ? 'AV 线路按「基本盘优先 → 无码/破解 > 中字 > 分辨率」智能聚合' : '按服务器优先级自动探测可用线路（主线路 + 备用线路）' }}
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap">
                  <button
                    v-if="isAv && streamsData?.is_uncensored_work && ((streamsData?.av_hidden_censored_count || 0) > 0 || includeAllAvStreams)"
                    type="button"
                    class="btn sm"
                    :class="includeAllAvStreams ? '' : 'ghost'"
                    :disabled="streamsLoading"
                    @click="onToggleIncludeAllAvStreams"
                  >
                    {{ includeAllAvStreams ? '仅看无码线路（推荐）' : `显示全部版本（含 ${streamsData.av_hidden_censored_count} 条有码）` }}
                  </button>
                  <button type="button" class="btn ghost sm" :disabled="streamsLoading" @click="loadStreams(true)">
                    {{ streamsLoading ? '探测中…' : '重新探测全服' }}
                  </button>
                  <button v-if="store.isAdmin" type="button" class="btn ghost sm" @click="onSetPreferredStream('')">
                    恢复全局排序
                  </button>
                </div>
              </div>

              <div v-if="isAv && streamsData?.av_fallback_censored" class="alert-banner" style="margin-bottom:10px;border-color:rgba(245,158,11,.4);background:rgba(245,158,11,.08);color:#fde68a">
                ⚠️ 当前全服未找到无码线路，已临时为您兜底展示可用有码源。
              </div>

              <div v-if="streamsLoading" class="note">正在探测所有可用供源线路…</div>
              <div v-else-if="streamsData">
                <div v-if="!(streamsData.streams || streamsData.items || []).length" class="note" style="margin-bottom:10px">
                  当前暂无可用播放线路。
                </div>
                <div v-else style="display:flex;flex-direction:column;gap:6px;margin-bottom:12px">
                  <div
                    v-for="(st, idx) in (streamsData.streams || streamsData.items || [])"
                    :key="st.stream_key || st.id || idx"
                    class="res-row"
                  >
                    <div style="min-width:0;flex:1">
                      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                        <strong>{{ st.display_name || st.source_name || st.label || `线路 ${idx + 1}` }}</strong>
                        <span
                          v-for="tg in (st.av_tags || [])"
                          :key="tg"
                          class="pill"
                          :class="String(tg).includes('破解') || String(tg).includes('流出') || String(tg).includes('无码') ? 'pink' : tg === '中字' ? 'blue' : tg === '4K' ? 'green' : ''"
                        >
                          {{ tg }}
                        </span>
                        <span v-if="st.quality" class="pill blue">{{ st.quality }}</span>
                        <span v-if="st.is_preferred" class="pill green">当前首选</span>
                      </div>
                      <div v-if="st.file_name || st.url" class="note" style="word-break:break-all;margin-top:2px">
                        {{ st.file_name || st.url }}
                      </div>
                    </div>
                    <div style="display:flex;gap:6px">
                      <button
                        v-if="store.isAdmin && st.stream_key && !st.is_preferred"
                        type="button"
                        class="btn ghost sm"
                        @click="onSetPreferredStream(st.stream_key)"
                      >
                        设为首选
                      </button>
                      <button
                        v-if="store.isAdmin && st.backup_id"
                        type="button"
                        class="btn danger sm"
                        @click="onDeleteBackupStream(st.backup_id)"
                      >
                        删备用
                      </button>
                    </div>
                  </div>
                </div>

                <div v-if="store.isAdmin" style="margin-top:14px;padding-top:14px;border-top:1px solid var(--border)">
                  <div style="font-size:13px;font-weight:600;margin-bottom:8px">手动添加本片自定义直链备用</div>
                  <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
                    <input v-model="backupForm.label" class="input" placeholder="线路名（如：备用直链）" style="width:160px" />
                    <input v-model="backupForm.quality" class="input" placeholder="画质（如：4K DV）" style="width:120px" />
                    <input v-model="backupForm.url" class="input" placeholder="直链地址 http(s)://…" style="flex:1;min-width:200px" />
                    <button type="button" class="btn sm" @click="onAddBackupStream">添加直链备用</button>
                  </div>
                </div>
              </div>
            </div>

            <!-- Tab 3：分季剧集 / AV 同系列选集（V3.5.67 方案 C） -->
            <div v-show="activeTab === 'eps'">
              <template v-if="avSeriesInfo">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:10px">
                  <div style="font-size:13px;font-weight:700;color:var(--text)">
                    {{ avSeriesInfo.name }} · 共 {{ avSeriesInfo.total }} 集
                    <span class="note" style="font-weight:400;margin-left:6px">
                      已看 {{ avSeriesInfo.played_count }}/{{ avSeriesInfo.total }} · 点击任意集切换播放与详情
                    </span>
                  </div>
                </div>
                <div class="av-ep-grid" :class="{ portrait: avSeriesEpLayout.aspect === 'portrait' }">
                  <button
                    v-for="ep in avSeriesInfo.episodes"
                    :key="ep.work_id"
                    type="button"
                    class="av-ep-card"
                    :class="{ current: ep.is_current || ep.work_id === detail.work_id, done: ep.is_played }"
                    @click="onSelectAvSeriesEpisode(ep.work_id)"
                  >
                    <div
                      class="av-ep-thumb"
                      :class="{
                        portrait: avSeriesEpLayout.aspect === 'portrait',
                        ratio32: avSeriesEpLayout.aspect === 'landscape' && avSeriesEpLayout.ratio === '3:2',
                      }"
                    >
                      <img :src="avSeriesEpPosterUrl(ep.poster_url)" :alt="ep.title" loading="lazy" />
                      <span class="av-ep-num">{{ String(ep.episode_num).padStart(2, '0') }}</span>
                      <span v-if="ep.is_played" class="av-ep-done">✓ 已看</span>
                      <span v-else-if="ep.is_current || ep.work_id === detail.work_id" class="av-ep-cur">当前</span>
                    </div>
                    <div class="av-ep-title" :title="ep.title">{{ ep.title }}</div>
                  </button>
                </div>
              </template>
              <template v-else>
              <div v-if="seasonList.length > 1" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px">
                <button
                  v-for="sn in seasonList"
                  :key="sn"
                  type="button"
                  class="btn sm"
                  :class="activeSeason === sn ? '' : 'ghost'"
                  @click="activeSeason = sn"
                >
                  {{ sn === 0 ? '特别篇' : `第 ${sn} 季` }}
                </button>
              </div>
              <div class="ep-grid">
                <div v-for="ep in shownEpisodes" :key="ep.episode_id" class="ep-box" :class="{ done: ep.is_played }">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
                    <strong>S{{ String(ep.season).padStart(2, '0') }}E{{ String(ep.episode).padStart(2, '0') }}</strong>
                    <span v-if="ep.is_played" style="color:#a78bfa;font-size:11px;font-weight:700">✓ 已看</span>
                  </div>
                  <div class="note" style="font-size:11px;margin-top:2px">
                    {{
                      ep.air_status === 'unaired'
                        ? `未播${ep.premiere_date ? ` · ${ep.premiere_date}` : ''}`
                        : ep.is_placeholder
                          ? '已播缺集'
                          : ep.best_quality || '已登记'
                    }}
                  </div>
                  <div v-if="ep.title" class="note" style="font-size:11px;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">
                    {{ ep.title }}
                  </div>
                </div>
              </div>
              </template>
            </div>

            <!-- Tab 4：归档记录 -->
            <div v-show="activeTab === 'res'">
              <div style="display:flex;flex-direction:column;gap:8px">
                <div v-for="r in detail.resources || []" :key="r.resource_id" class="res-row">
                  <div style="min-width:0;flex:1">
                    <div style="font-size:12.5px;font-weight:600;color:var(--text);word-break:break-all">
                      {{ r.source_name || '未知来源' }} · {{ r.display_name || r.file_name || '—' }}
                    </div>
                    <div class="note" style="margin-top:2px;word-break:break-all">{{ r.file_name }}</div>
                  </div>
                  <div style="display:flex;gap:6px;align-items:center;flex-shrink:0">
                    <span v-if="r.height" class="pill">{{ r.height }}p</span>
                    <span v-if="r.dynamic_range" class="pill blue">{{ r.dynamic_range }}</span>
                    <span v-if="r.size_bytes" class="note">{{ fmtSize(r.size_bytes) }}</span>
                    <span v-if="r.availability" class="pill green">{{ r.availability }}</span>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.modal-mask {
  position: fixed;
  inset: 0;
  background: rgba(2, 6, 23, 0.78);
  backdrop-filter: blur(8px);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 18px;
  z-index: 60;
}
.modal-panel {
  width: min(940px, 100%);
  max-height: 92vh;
  background: #0c1220;
  border: 1px solid var(--border2);
  border-radius: 16px;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  box-shadow: 0 24px 64px rgba(0, 0, 0, 0.75);
}
.modal-scroll {
  overflow-y: auto;
  max-height: 92vh;
}
.detail-hero {
  position: relative;
  overflow: hidden;
  padding: 26px 28px 20px;
  border-bottom: 1px solid var(--border);
}
.hero-bg {
  position: absolute;
  inset: 0;
  background-size: cover;
  background-position: center 20%;
  filter: blur(2px) brightness(0.36);
  transform: scale(1.04);
}
.hero-grad {
  position: absolute;
  inset: 0;
  background: linear-gradient(180deg, rgba(12, 18, 32, 0.45) 0%, rgba(12, 18, 32, 0.94) 100%);
}
.hero-inner {
  position: relative;
  z-index: 1;
  display: flex;
  gap: 22px;
  align-items: flex-end;
  flex-wrap: wrap;
}
.detail-poster-wrap {
  position: relative;
  width: 142px;
  flex-shrink: 0;
}
.detail-poster {
  width: 142px;
  aspect-ratio: 2/3;
  object-fit: cover;
  border-radius: 11px;
  background: #111827;
  box-shadow: 0 14px 34px rgba(0, 0, 0, 0.65);
  display: block;
}
.hero-title {
  margin: 0 0 5px;
  font-size: 22px;
  font-weight: 800;
  color: #fff;
}
.hero-gold-line {
  color: #f5b942;
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 2px;
}
.hero-personal-line {
  color: #e9d5ff;
  font-size: 13.5px;
  font-weight: 700;
  line-height: 1.5;
  margin: 1px 0 6px;
  text-shadow: 0 1px 8px rgba(0, 0, 0, 0.65);
}
.status-badges {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 8px;
}
.sbadge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 11.5px;
  background: rgba(255, 255, 255, 0.08);
  color: var(--text2);
  border: 1px solid rgba(255, 255, 255, 0.14);
}
.sbadge.ok {
  background: rgba(52, 211, 153, 0.16);
  color: #6ee7b7;
  border-color: rgba(52, 211, 153, 0.35);
}
.sbadge.unlib-intent {
  background: #d97706;
  color: #fff;
  border-color: #d97706;
}
.sbadge.srcok {
  background: rgba(96, 165, 250, 0.16);
  color: #93c5fd;
  border-color: rgba(96, 165, 250, 0.35);
}
.sbadge.warn {
  background: rgba(248, 113, 113, 0.18);
  color: #fca5a5;
  border-color: rgba(248, 113, 113, 0.38);
}
.sbadge.purple {
  background: rgba(167, 139, 250, 0.18);
  color: #ddd6fe;
  border-color: rgba(167, 139, 250, 0.4);
}
.detail-actions {
  display: flex;
  gap: 7px;
  flex-wrap: wrap;
  margin-top: 14px;
  align-items: center;
}
.detail-actions .btn-close {
  margin-left: auto;
}
.modal-body {
  padding: 0 28px 28px;
}
.tabs {
  display: flex;
  gap: 20px;
  border-bottom: 1px solid var(--border);
  margin: 8px 0 18px;
}
.tab-item {
  background: 0;
  border: 0;
  color: var(--muted);
  padding: 10px 2px;
  font-size: 13.5px;
  cursor: pointer;
  border-bottom: 2px solid transparent;
  transition: color 0.14s, border-color 0.14s;
}
.tab-item:hover {
  color: var(--text);
}
.tab-item.on {
  color: var(--accent);
  border-bottom-color: var(--accent);
  font-weight: 600;
}
.av-box {
  background: rgba(244, 114, 182, 0.08);
  border: 1px solid rgba(244, 114, 182, 0.28);
  border-radius: 10px;
  padding: 10px 12px;
  margin-bottom: 14px;
}
.rate-box {
  background: var(--card2, rgba(255, 255, 255, 0.03));
  border: 1px solid var(--border);
  border-radius: 13px;
  padding: 15px 17px;
  margin-bottom: 16px;
}
.rate-nums {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  align-items: center;
}
.rnum {
  width: 32px;
  height: 32px;
  border-radius: 8px;
  border: 1px solid var(--border2);
  background: var(--card-solid);
  color: var(--text2);
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  transition: all 0.12s;
}
.rnum:hover {
  border-color: var(--purple);
  color: var(--purple);
}
.rnum.on {
  background: var(--purple);
  color: #111;
  border-color: var(--purple);
  font-weight: 800;
}
.ptag {
  height: 29px;
  padding: 0 11px;
  border-radius: 999px;
  border: 1px solid var(--border2);
  background: var(--card-solid);
  color: var(--muted);
  font-size: 12px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
}
.ptag:hover {
  color: var(--text);
  border-color: var(--border-hi);
}
.ptag.on {
  border-color: var(--accent);
  color: var(--accent);
  background: var(--accent-bg);
  font-weight: 600;
}
.tag-input {
  width: 136px;
  height: 28px;
  font-size: 11.5px;
  border-radius: 999px;
  padding: 0 11px;
}
.av-ep-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(168px, 1fr));
  gap: 10px;
}
.av-ep-grid.portrait {
  grid-template-columns: repeat(auto-fill, minmax(132px, 1fr));
}
.av-ep-card {
  display: flex;
  flex-direction: column;
  text-align: left;
  background: var(--card-solid);
  border: 1px solid var(--border);
  border-radius: 10px;
  overflow: hidden;
  padding: 0;
  cursor: pointer;
  color: var(--text);
  transition: border-color 0.14s, transform 0.14s;
}
.av-ep-card:hover {
  border-color: rgba(167, 139, 250, 0.7);
  transform: translateY(-2px);
}
.av-ep-card.current {
  border-color: #a78bfa;
  box-shadow: 0 0 0 1px rgba(167, 139, 250, 0.55);
}
.av-ep-card.done {
  opacity: 0.85;
}
.av-ep-thumb {
  position: relative;
  aspect-ratio: 16 / 9;
  background: #0b1220;
  overflow: hidden;
}
.av-ep-thumb.ratio32 {
  aspect-ratio: 3 / 2;
}
.av-ep-thumb.portrait {
  aspect-ratio: 2 / 3;
}
.av-ep-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.av-ep-num {
  position: absolute;
  left: 6px;
  bottom: 6px;
  padding: 2px 6px;
  border-radius: 6px;
  font-size: 10.5px;
  font-weight: 700;
  background: rgba(15, 23, 42, 0.86);
  color: #f8fafc;
}
.av-ep-done,
.av-ep-cur {
  position: absolute;
  right: 6px;
  top: 6px;
  padding: 2px 6px;
  border-radius: 6px;
  font-size: 10px;
  font-weight: 700;
}
.av-ep-done {
  background: rgba(16, 185, 129, 0.88);
  color: #ecfdf5;
}
.av-ep-cur {
  background: rgba(124, 58, 237, 0.92);
  color: #f5f3ff;
}
.av-ep-title {
  padding: 7px 8px;
  font-size: 11.5px;
  line-height: 1.35;
  color: var(--text2);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.overview-p {
  color: var(--text2);
  margin: 0;
  font-size: 13px;
  line-height: 1.72;
}
.people-row {
  display: grid;
  grid-template-rows: repeat(2, auto);
  grid-auto-flow: column;
  grid-auto-columns: max-content;
  gap: 7px 8px;
  overflow-x: auto;
  padding: 8px 2px 6px;
}
.pchip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 8px 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--border2);
  background: rgba(255, 255, 255, 0.04);
  font-size: 12px;
  color: var(--text2);
}
.pname {
  cursor: pointer;
}
.pname:hover {
  color: var(--accent);
}
.pstar {
  border: 0;
  background: transparent;
  color: var(--muted);
  font-size: 13px;
  cursor: pointer;
  padding: 0 2px;
  line-height: 1;
}
.pstar:hover,
.pstar.on {
  color: #facc15;
}
.maint-bar {
  display: flex;
  gap: 7px;
  flex-wrap: wrap;
  align-items: center;
  margin-top: 14px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
}
.adv-panel {
  margin-top: 12px;
  padding: 12px;
  border-radius: 11px;
  background: rgba(15, 23, 42, 0.72);
  border: 1px solid var(--border2);
}
.ep-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(154px, 1fr));
  gap: 8px;
}
.ep-box {
  background: var(--card-solid);
  border: 1px solid var(--border);
  border-radius: 9px;
  padding: 8px 10px;
  font-size: 12px;
}
.ep-box.done {
  border-color: rgba(167, 139, 250, 0.45);
}
.res-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  padding: 9px 12px;
  border-radius: 10px;
  background: var(--card-solid);
  border: 1px solid var(--border);
  flex-wrap: wrap;
}
.av-full-title { margin-top: 4px; font-size: 12.5px; color: #cbd5e1; line-height: 1.4; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; cursor: pointer; }
.av-full-title.expanded { -webkit-line-clamp: unset; display: block; }
.prole { margin-left: 5px; padding: 0 5px; border-radius: 4px; font-size: 10px; font-weight: 600; background: rgba(96,165,250,.14); color: #93c5fd; }
.prole.dir { background: rgba(148,163,184,.16); color: #94a3b8; }
.ptag-wrap { display: inline-flex; align-items: center; gap: 2px; }
.ptag.midnight.on { background: rgba(167,139,250,.22); border-color: rgba(167,139,250,.55); color: #e9d5ff; }
.ptag.av.on { background: rgba(244,114,182,.22); border-color: rgba(244,114,182,.55); color: #fbcfe8; }
.ptag-del { width: 18px; height: 18px; border-radius: 50%; border: 0; background: rgba(255,255,255,.06); color: #94a3b8; font-size: 12px; line-height: 1; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; }
.ptag-del:hover { background: rgba(248,113,113,.22); color: #fecaca; }
.ws-dropdown { position: relative; display: inline-flex; }
.ws-menu {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  min-width: 168px;
  z-index: 60;
  background: #141a29;
  border: 1px solid rgba(148, 163, 184, 0.25);
  border-radius: 10px;
  padding: 5px;
  box-shadow: 0 10px 28px rgba(0, 0, 0, 0.48);
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.ws-item {
  text-align: left;
  padding: 7px 10px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: #e2e8f0;
  font-size: 12.5px;
  cursor: pointer;
}
.ws-item:hover { background: rgba(148, 163, 184, 0.14); }
.ws-item.active { background: rgba(96, 165, 250, 0.2); color: #93c5fd; font-weight: 600; }
.ws-item.danger { color: #fca5a5; border-top: 1px solid rgba(148, 163, 184, 0.14); margin-top: 2px; padding-top: 8px; }
</style>
