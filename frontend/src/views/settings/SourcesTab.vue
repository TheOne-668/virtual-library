<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { vlApi } from '../../api/client'
import { useBtnFeedback } from '../../composables/useBtnFeedback'
import { useAppStore } from '../../stores/app'
import type { SourceItem, SourceRole, SyncDomain } from '../../types/vl'

const props = defineProps<{ section?: 'all' | 'base' | 'nodes' | 'policy' }>()
const showSec = (k: 'base' | 'nodes' | 'policy') => !props.section || props.section === 'all' || props.section === k
const store = useAppStore()
const fb = useBtnFeedback()

const loading = ref(false)
const loadedOnce = ref(false)
const calibrating = ref(false)
const adding = ref(false)
const showAddForm = ref(false)
const sources = ref<SourceItem[]>([])
const providerMetaMap = ref<Record<string, any>>({})
const rtEmbyKeyDecryptFailed = ref(false)
const rtConfigRev = ref<number | undefined>(undefined)
const recoveryEmbyApiKey = ref('')
const savingRecoveryKey = ref(false)
const decryptFailedProviders = computed(() =>
  Object.values(providerMetaMap.value).filter((p: any) => Boolean(p?.secret_decrypt_failed)),
)
const showSecretLostBanner = computed(
  () => rtEmbyKeyDecryptFailed.value || decryptFailedProviders.value.length > 0,
)
const calibrateSummary = ref('')

// 全服进度同步实时状态轮询（#19 + V3.5.5 逐服进展/结束时间/耗时）
const progSyncState = ref<any>(null)
const nowMs = ref(Date.now())
let progSyncTimer: ReturnType<typeof setInterval> | null = null
let progClockTimer: ReturnType<typeof setInterval> | null = null

// 基本盘宪法总览
const baseSources = ref<any>(null)
const baseBusy = ref(false)
const selectedBaseKind = ref<'emby' | 'trakt_collection' | 'none'>('emby')
const selectedBaseRef = ref('')
const selectedAvBaseRef = ref('')

// 全局供源池线路策略 + 多级排序链 + 4 套预设
const policyBusy = ref(false)
const testingAll = ref(false)
const probingMissing = ref(false)
const providerPolicy = reactive({
  enabled: true,
  stream_mode: 'smart',
  smart_tailscale_mode: 'auto',
  cache_days: 30,
  missing_cache_days: 7,
  sort_strategy: 'server_first',
  sort_chain: ['server', 'resolution', 'hdr', 'bitrate'] as string[],
})

const SORT_PRESETS: Array<{ key: string; label: string; strategy: string; chain: string[] }> = [
  { key: 'server', label: '服务器优先', strategy: 'server_first', chain: ['server', 'resolution', 'hdr', 'source_type', 'hq', 'bitrate'] },
  { key: 'quality', label: '画质优先', strategy: 'quality_first', chain: ['resolution', 'hdr', 'source_type', 'hq', 'bitrate', 'server'] },
  { key: 'hybrid', label: '综合均衡', strategy: 'hybrid', chain: ['resolution', 'server', 'hdr', 'source_type', 'hq', 'bitrate'] },
  { key: '4k_server', label: '4K 优先再看服', strategy: 'custom', chain: ['is_4k', 'server', 'hdr', 'source_type', 'hq', 'bitrate'] },
]

// 完整 6 维旧版中文标签（修复 #10：不再出现裸 2/5 或英文 key）
const SORT_LABELS: Record<string, string> = {
  server: '服务器优先级',
  resolution: '分辨率 (4K>1080p)',
  hdr: '动态范围 (DV>HDR)',
  source_type: '规格 (REMUX>BluRay)',
  hq: '高码 HQ',
  bitrate: '码率 / 体积（上限内）',
  is_4k: '4K 优先',
  size: '体积',
}

// 拖拽状态（节点排序 + 跨影视/AV 域拖放 #15 / 排序链 / 多线路）
const dragSrcId = ref<string | null>(null)
const dragOverSrcId = ref<string | null>(null)
const dragOverDomain = ref<'film' | 'av' | null>(null)
const dragChainIdx = ref<number>(-1)
const dragOverChainIdx = ref<number>(-1)
const dragLineIdx = ref<number>(-1)
const dragOverLineIdx = ref<number>(-1)

interface DraftLine {
  name: string
  url: string
  enabled: boolean
  note: string
  route_mode?: string
  test_status?: string
  latency_ms?: number | null
  test_error?: string
  route_used?: string
}

// 单服高级编辑抽屉
const editingSourceId = ref<string | null>(null)
const editBusy = ref(false)
const editDraft = reactive({
  display_name: '',
  lines: [] as DraftLine[],
  relogin_user: '',
  relogin_pass: '',
})

const addForm = reactive({
  name: '',
  base_url: '',
  username: '',
  password: '',
  role: 'provider_stream' as SourceRole,
  default_sync_domain: 'film' as SyncDomain,
  set_as_default_base: false,
})

// 仅展示真正的 Emby 服务器节点，剔除 MoviePilot(kind='mp') / AVDB / Trakt 等外部集成源（#11）
const EMBY_KINDS = new Set(['emby', 'emby_provider', 'emby_favorites'])
const filmSources = computed(() =>
  sources.value.filter((s) => EMBY_KINDS.has(s.kind) && s.default_sync_domain !== 'av'),
)
const avSources = computed(() =>
  sources.value.filter((s) => EMBY_KINDS.has(s.kind) && s.default_sync_domain === 'av'),
)
const embyCandidates = computed(() => filmSources.value)

function roleLabel(role: SourceRole) {
  switch (role) {
    case 'owned_media':
      return '基本盘'
    case 'provider_stream':
      return '供源池'
    case 'ledger_index':
      return '仅记账'
    case 'integration':
      return '外部集成'
  }
}

function getScopeFlags(sourceId: string) {
  const pm = providerMetaMap.value[sourceId] || {}
  const raw: string[] = Array.isArray(pm.category_scope) ? pm.category_scope : ['all']
  const isAll = raw.includes('all')
  const regular = isAll || raw.some((x) => ['movie', 'tv', 'anime', 'doc_variety'].includes(x))
  const midnight = isAll || raw.includes('midnight')
  const av = raw.includes('av')
  return { regular, midnight, av }
}

async function onToggleScopeFlag(s: SourceItem, flag: 'regular' | 'midnight' | 'av') {
  const cur = getScopeFlags(s.source_id)
  const next = { ...cur, [flag]: !cur[flag] }
  const out: string[] = []
  if (next.regular) out.push('movie', 'tv', 'anime', 'doc_variety')
  if (next.midnight) out.push('midnight')
  if (next.av) out.push('av')
  if (!out.length) {
    store.toast('供源池至少需保留一个适用范围（常规 / 午夜 / AV）', 'error')
    return
  }
  try {
    await vlApi.updateProviderScope(s.source_id, out)
    store.toast(`已更新「${s.custom_name || s.name}」供源适用范围`)
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '更新供源范围失败', 'error')
  }
}

function clearProgSyncPoll() {
  if (progSyncTimer) {
    clearInterval(progSyncTimer)
    progSyncTimer = null
  }
  if (progClockTimer) {
    clearInterval(progClockTimer)
    progClockTimer = null
  }
}

function fmtSyncTime(iso?: string | null): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return String(iso).replace('T', ' ').slice(11, 19)
  const pad = (n: number) => String(n).padStart(2, '0')
  const now = new Date()
  const sameDay =
    d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()
  const hms = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  return sameDay ? hms : `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hms}`
}

function fmtSyncDur(sec?: number | null): string {
  if (sec == null || !Number.isFinite(Number(sec))) return ''
  const s = Math.max(0, Number(sec))
  if (s < 60) return `${s >= 10 ? s.toFixed(1) : s.toFixed(1)}s`
  const m = Math.floor(s / 60)
  const rem = Math.round(s % 60)
  return `${m}分${String(rem).padStart(2, '0')}秒`
}

function liveElapsedSec(startedIso?: string | null, fallback?: number | null): number {
  if (startedIso) {
    const t = new Date(startedIso).getTime()
    if (!Number.isNaN(t)) return Math.max(0, Math.floor((nowMs.value - t) / 1000))
  }
  return Math.max(0, Number(fallback || 0))
}

function srcSyncInfo(sourceId: string): any | null {
  const m = progSyncState.value?.sources
  if (!m || typeof m !== 'object') return null
  return m[sourceId] || null
}

async function pollProgSyncOnce() {
  try {
    const st = await vlApi.getProgressSyncStatus()
    progSyncState.value = st
    nowMs.value = Date.now()
    if (!st?.running && !st?.queued) {
      clearProgSyncPoll()
    }
  } catch {
    clearProgSyncPoll()
  }
}

function startProgSyncPoll() {
  clearProgSyncPoll()
  nowMs.value = Date.now()
  void pollProgSyncOnce()
  progSyncTimer = setInterval(() => {
    void pollProgSyncOnce()
  }, 1500)
  progClockTimer = setInterval(() => {
    nowMs.value = Date.now()
  }, 1000)
}

function syncOpenDrawerLines() {
  if (!editingSourceId.value) return
  const pm = providerMetaMap.value[editingSourceId.value]
  if (!pm || !Array.isArray(pm.lines)) return
  const byUrl = new Map<string, any>()
  for (const l of pm.lines) {
    byUrl.set(String(l.url || '').replace(/\/+$/, ''), l)
  }
  for (const dl of editDraft.lines) {
    const m = byUrl.get(String(dl.url || '').replace(/\/+$/, ''))
    if (m) {
      dl.test_status = m.test_status
      dl.latency_ms = m.latency_ms ?? null
      dl.test_error = m.test_error || m.last_error || ''
      dl.route_used = m.route_used || ''
      if (m.route_mode && !dl.route_mode) dl.route_mode = m.route_mode
    }
  }
}

function lineStatusMeta(ln: DraftLine): { text: string; cls: string; tip: string } {
  if (!ln.enabled) return { text: '已停用', cls: '', tip: '此线路已取消勾选启用' }
  if (ln.test_status === 'ok' && ln.latency_ms != null) {
    const ms = Math.round(Number(ln.latency_ms))
    const cls = ms < 300 ? 'green' : ms < 1200 ? 'amber' : 'red'
    const rt = ln.route_used === 'proxy' ? ' · 代理' : ln.route_used === 'direct' ? ' · 直连' : ''
    return { text: `${ms}ms`, cls, tip: `测速正常（${ms}ms${rt}）` }
  }
  if (ln.test_status && ln.test_status !== 'ok') {
    return { text: '异常', cls: 'red', tip: ln.test_error || `测速失败（${ln.test_status}）` }
  }
  return { text: '未测', cls: '', tip: '点击上方「测速」或「全服测速」即可测量该条线路延迟' }
}

async function loadSources(silent = false) {
  if (!silent && !loadedOnce.value) loading.value = true
  try {
    const [res, prov, bs, ps, rtCfg] = await Promise.all([
      vlApi.listSourceRoles(),
      vlApi.getProvidersOverview().catch(() => null),
      vlApi.getBaseSources().catch(() => null),
      showSec('nodes') ? vlApi.getProgressSyncStatus().catch(() => null) : Promise.resolve(null),
      showSec('nodes') ? vlApi.getRuntimeConfig().catch(() => null) : Promise.resolve(null),
    ])
    sources.value = res.items || []
    const pmap: Record<string, any> = {}
    for (const p of prov?.providers || []) {
      pmap[p.source_id] = p
    }
    providerMetaMap.value = pmap
    if (rtCfg) {
      rtConfigRev.value = typeof rtCfg.rev === 'number' ? rtCfg.rev : undefined
      let embyFailed = false
      for (const grp of rtCfg.groups || []) {
        for (const it of grp.items || []) {
          if (it?.key === 'emby_new_apikey' && it?.decrypt_failed) embyFailed = true
        }
      }
      rtEmbyKeyDecryptFailed.value = embyFailed
    }
    syncOpenDrawerLines()
    if (prov?.settings) {
      providerPolicy.enabled = prov.settings.enabled !== false
      providerPolicy.stream_mode = prov.settings.stream_mode || 'smart'
      providerPolicy.smart_tailscale_mode = prov.settings.smart_tailscale_mode || 'auto'
      providerPolicy.cache_days = Number(prov.settings.cache_days || prov.settings.cache_ttl_days || 30)
      providerPolicy.missing_cache_days = Number(prov.settings.missing_cache_days || 7)
      providerPolicy.sort_strategy = prov.settings.sort_strategy || 'server_first'
      if (Array.isArray(prov.settings.sort_chain) && prov.settings.sort_chain.length) {
        providerPolicy.sort_chain = [...prov.settings.sort_chain]
      }
    }
    if (bs) {
      baseSources.value = bs
      selectedBaseKind.value = bs.base?.kind || 'emby'
      selectedBaseRef.value = bs.base?.ref_source_id || ''
      selectedAvBaseRef.value = sources.value.find((x: any) => x.default_sync_domain === 'av' && x.is_default_base)?.source_id || ''
    }
    if (ps) {
      progSyncState.value = ps
      if (ps.running || ps.queued) startProgSyncPoll()
    }
    loadedOnce.value = true
  } catch (err: any) {
    store.toast(err?.message || '读取媒体源失败', 'error')
  } finally {
    loading.value = false
  }
}

async function onSaveRecoveryEmbyKey() {
  const key = recoveryEmbyApiKey.value.trim()
  if (!key) {
    store.toast('请先输入新的 Emby API Key', 'error')
    return
  }
  savingRecoveryKey.value = true
  try {
    await vlApi.saveRuntimeConfig({ emby_new_apikey: key }, [], rtConfigRev.value)
    recoveryEmbyApiKey.value = ''
    store.toast('Emby API Key 已加密保存，正在刷新节点状态', 'info')
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '保存 Emby API Key 失败', 'error')
  } finally {
    savingRecoveryKey.value = false
  }
}

function applySortPreset(p: (typeof SORT_PRESETS)[number]) {
  providerPolicy.sort_strategy = p.strategy
  providerPolicy.sort_chain = [...p.chain]
}

function isInteractiveTarget(ev: DragEvent): boolean {
  const el = ev.target as HTMLElement | null
  return Boolean(el?.closest('input,button,select,textarea,label,a'))
}

function latencyMeta(sourceId: string): { text: string; cls: string } {
  const pm = providerMetaMap.value[sourceId]
  if (!pm) return { text: '未测速', cls: '' }
  if (pm.in_cooldown || pm.health === 'cooldown') return { text: '熔断冷却', cls: 'red' }
  const ms = pm.last_latency_ms
  if (ms == null || ms === '') return { text: '未测速', cls: '' }
  const n = Number(ms)
  if (!Number.isFinite(n)) return { text: '未测速', cls: '' }
  if (n < 300) return { text: `${Math.round(n)}ms`, cls: 'green' }
  if (n < 1200) return { text: `${Math.round(n)}ms`, cls: 'amber' }
  return { text: `${Math.round(n)}ms`, cls: 'red' }
}

// 排序链横向拖拽（Safari + Chrome 兼容：必须写入 dataTransfer）
function onChainDragStart(ev: DragEvent, idx: number) {
  if (isInteractiveTarget(ev)) {
    ev.preventDefault()
    return
  }
  dragChainIdx.value = idx
  if (ev.dataTransfer) {
    ev.dataTransfer.effectAllowed = 'move'
    ev.dataTransfer.setData('text/plain', String(idx))
  }
}
function onChainDragOver(ev: DragEvent, idx: number) {
  ev.preventDefault()
  if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move'
  dragOverChainIdx.value = idx
}
function onChainDrop(ev: DragEvent, targetIdx: number) {
  const raw = ev.dataTransfer?.getData('text/plain')
  const from = dragChainIdx.value >= 0 ? dragChainIdx.value : raw ? Number(raw) : -1
  dragChainIdx.value = -1
  dragOverChainIdx.value = -1
  if (from < 0 || !Number.isFinite(from) || from === targetIdx) return
  const arr = [...providerPolicy.sort_chain]
  const [it] = arr.splice(from, 1)
  arr.splice(targetIdx, 0, it)
  providerPolicy.sort_chain = arr
  providerPolicy.sort_strategy = 'custom'
}

// 节点列表整行拖拽排序 + 跨影视/AV 域直接拖放划归（#15 #17）
function onSrcDragStart(ev: DragEvent, sourceId: string) {
  if (isInteractiveTarget(ev)) {
    ev.preventDefault()
    return
  }
  dragSrcId.value = sourceId
  if (ev.dataTransfer) {
    ev.dataTransfer.effectAllowed = 'move'
    ev.dataTransfer.setData('text/plain', sourceId)
  }
}
function onSrcDragOver(ev: DragEvent, sourceId: string, domain: 'film' | 'av') {
  ev.preventDefault()
  if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move'
  dragOverSrcId.value = sourceId
  dragOverDomain.value = domain
}
function onZoneDragOver(ev: DragEvent, domain: 'film' | 'av') {
  ev.preventDefault()
  if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move'
  dragOverDomain.value = domain
}
async function onSrcDrop(ev: DragEvent, list: SourceItem[], targetId: string | null, isAvGroup: boolean) {
  const fromId = dragSrcId.value || ev.dataTransfer?.getData('text/plain') || null
  dragSrcId.value = null
  dragOverSrcId.value = null
  dragOverDomain.value = null
  if (!fromId || fromId === targetId) return

  const dragged = sources.value.find((x) => x.source_id === fromId)
  if (!dragged) return
  const targetDomain: SyncDomain = isAvGroup ? 'av' : 'film'
  const crossedDomain = (dragged.default_sync_domain === 'av') !== isAvGroup

  if (crossedDomain) {
    // 跨域拖放：原地乐观改域并调用 updateSourceRole 自动加锁持久化
    dragged.default_sync_domain = targetDomain
    try {
      await vlApi.updateSourceRole(fromId, { default_sync_domain: targetDomain })
      store.toast(`已将「${dragged.custom_name || dragged.name}」拖入${isAvGroup ? 'AV 独立域' : '影视域'}（已自动锁定）`)
      await loadSources(true)
      void store.loadDashboard()
    } catch (err: any) {
      store.toast(err?.message || '跨域划归失败', 'error')
      await loadSources(true)
    }
    return
  }

  if (!targetId) return
  const ids = list.map((x) => x.source_id)
  const fromIdx = ids.indexOf(fromId)
  const toIdx = ids.indexOf(targetId)
  if (fromIdx < 0 || toIdx < 0) return
  const [picked] = ids.splice(fromIdx, 1)
  ids.splice(toIdx, 0, picked)

  const newFilmIds = isAvGroup ? filmSources.value.map((x) => x.source_id) : ids
  const newAvIds = isAvGroup ? ids : avSources.value.map((x) => x.source_id)
  const mergedIds = [...newFilmIds, ...newAvIds]

  const orderMap = new Map(mergedIds.map((id, i) => [id, i]))
  sources.value = [...sources.value].sort((a, b) => {
    const ia = orderMap.has(a.source_id) ? orderMap.get(a.source_id)! : 9999
    const ib = orderMap.has(b.source_id) ? orderMap.get(b.source_id)! : 9999
    return ia - ib
  })

  try {
    await vlApi.reorderProviders(mergedIds)
    store.toast('已保存拖动后的供源优先级顺序')
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '调整优先级失败', 'error')
    await loadSources(true)
  }
}

// 单服多线路拖拽排序（Safari 兼容）
function onLineDragStart(ev: DragEvent, idx: number) {
  if (isInteractiveTarget(ev)) {
    ev.preventDefault()
    return
  }
  dragLineIdx.value = idx
  if (ev.dataTransfer) {
    ev.dataTransfer.effectAllowed = 'move'
    ev.dataTransfer.setData('text/plain', String(idx))
  }
}
function onLineDragOver(ev: DragEvent, idx: number) {
  ev.preventDefault()
  if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move'
  dragOverLineIdx.value = idx
}
function onLineDrop(ev: DragEvent, targetIdx: number) {
  const raw = ev.dataTransfer?.getData('text/plain')
  const from = dragLineIdx.value >= 0 ? dragLineIdx.value : raw ? Number(raw) : -1
  dragLineIdx.value = -1
  dragOverLineIdx.value = -1
  if (from < 0 || !Number.isFinite(from) || from === targetIdx) return
  const arr = [...editDraft.lines]
  const [picked] = arr.splice(from, 1)
  arr.splice(targetIdx, 0, picked)
  editDraft.lines = arr
}

async function onSavePolicy() {
  policyBusy.value = true
  try {
    await fb.run(
      'save-policy',
      () =>
        vlApi.saveProviderSettings({
          stream_mode: providerPolicy.stream_mode,
          smart_tailscale_mode: providerPolicy.smart_tailscale_mode,
          cache_days: providerPolicy.cache_days,
          missing_cache_days: providerPolicy.missing_cache_days,
          sort_strategy: providerPolicy.sort_strategy,
          sort_chain: providerPolicy.sort_chain,
        }),
      { loadingLabel: '保存中…', okLabel: '✓ 已保存策略' },
    )
    store.toast('已保存跨服选线策略与排序链')
  } catch (err: any) {
    store.toast(err?.message || '保存策略失败', 'error')
  } finally {
    policyBusy.value = false
  }
}

async function onToggleInitialVisible() {
  if (!baseSources.value?.initial) return
  baseBusy.value = true
  try {
    const next = !baseSources.value.initial.visible
    await fb.run('init-vis', () => vlApi.setInitialSourceVisibility(next), {
      loadingLabel: '切换中…',
      okLabel: next ? '✓ 已恢复显示' : '✓ 已隐藏',
    })
    store.toast(next ? '已恢复显示初始冻结快照源' : '已隐藏初始冻结快照源（可随时恢复）')
    await loadSources()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '切换初始源可见性失败', 'error')
  } finally {
    baseBusy.value = false
  }
}

async function onDeleteInitial() {
  if (!window.confirm('确认永久删除初始冻结快照源吗？仅属它且无个人观影数据的作品将被软删除，有个人记录的作品会保留隐藏。')) return
  baseBusy.value = true
  try {
    await fb.run('init-del', () => vlApi.deleteInitialSource(), { loadingLabel: '删除中…', okLabel: '✓ 已删除' })
    store.toast('已删除初始冻结快照源')
    await loadSources()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '删除初始源失败', 'error')
  } finally {
    baseBusy.value = false
  }
}

async function onSelectBaseSource() {
  baseBusy.value = true
  try {
    await fb.run(
      'base-apply',
      () => vlApi.selectBaseSource(selectedBaseKind.value, selectedBaseKind.value === 'emby' ? selectedBaseRef.value : ''),
      { loadingLabel: '切换中…', okLabel: '✓ 已切换' },
    )
    store.toast('已切换影视基本盘来源')
    await loadSources()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '切换基本盘失败', 'error')
  } finally {
    baseBusy.value = false
  }
}

async function onSelectAvBaseSource() {
  if (!selectedAvBaseRef.value) { store.toast('请选择 AV 基本盘 Emby 节点', 'error'); return }
  baseBusy.value = true
  try {
    await fb.run('av-base-apply', () => vlApi.updateSourceRole(selectedAvBaseRef.value, { role: 'owned_media', default_sync_domain: 'av', is_default_base: true, enabled: true }), { loadingLabel: '切换中…', okLabel: '✓ 已切换' })
    store.toast('已切换 AV 基本盘来源')
    await loadSources(); await store.loadDashboard()
  } catch (err: any) { store.toast(err?.message || '切换 AV 基本盘失败', 'error') } finally { baseBusy.value = false }
}

function confirmRemoveLine(lidx: number) { if (window.confirm('确定移除这条线路吗？保存后生效。')) editDraft.lines.splice(lidx, 1) }
async function onSyncBaseNow() {
  baseBusy.value = true
  try {
    await fb.run('base-sync', () => vlApi.syncBaseSource(), { loadingLabel: '同步中…', okLabel: '✓ 已触发同步' })
    store.toast('已触发影视基本盘全量同步')
  } catch (err: any) {
    store.toast(err?.message || '触发基本盘同步失败', 'error')
  } finally {
    baseBusy.value = false
  }
}

function openAdvancedEditor(s: SourceItem) {
  if (editingSourceId.value === s.source_id) {
    editingSourceId.value = null
    return
  }
  editingSourceId.value = s.source_id
  const pm = providerMetaMap.value[s.source_id] || {}
  editDraft.display_name = s.custom_name || s.name || ''
  editDraft.relogin_user = pm.username || ''
  editDraft.relogin_pass = ''
  const rawLines = Array.isArray(pm.lines) && pm.lines.length
    ? pm.lines
    : pm.base_url
      ? [{ name: '主线路', url: pm.base_url, enabled: true, note: '' }]
      : []
  editDraft.lines = rawLines.map((l: any) => ({
    name: String(l.name || ''),
    url: String(l.url || ''),
    enabled: l.enabled !== false,
    note: String(l.note || ''),
    route_mode: l.route_mode || undefined,
    test_status: l.test_status || undefined,
    latency_ms: l.latency_ms ?? null,
    test_error: l.test_error || l.last_error || '',
    route_used: l.route_used || '',
  }))
}

async function onSaveDisplayName(sourceId: string) {
  editBusy.value = true
  try {
    await fb.run(`name:${sourceId}`, () => vlApi.updateProviderDisplayName(sourceId, editDraft.display_name.trim()), {
      loadingLabel: '保存中…',
      okLabel: '✓ 已保存',
    })
    store.toast('已更新节点自定义显示名')
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '更新显示名失败', 'error')
  } finally {
    editBusy.value = false
  }
}

async function onSaveLines(sourceId: string) {
  const valid = editDraft.lines
    .filter((l) => l.url.trim())
    .map((l) => ({
      name: l.name,
      url: l.url.trim(),
      enabled: l.enabled,
      note: l.note,
      ...(l.route_mode ? { route_mode: l.route_mode } : {}),
    }))
  if (!valid.length) {
    store.toast('请至少保留一条有效 URL 线路', 'error')
    return
  }
  editBusy.value = true
  try {
    await fb.run(`lines:${sourceId}`, () => vlApi.updateProviderLines(sourceId, valid), {
      loadingLabel: '保存中…',
      okLabel: '✓ 已保存线路',
    })
    store.toast('已保存多线路配置')
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '保存线路失败', 'error')
  } finally {
    editBusy.value = false
  }
}

async function onPromoteFastest(sourceId: string) {
  editBusy.value = true
  try {
    await fb.run(`fast:${sourceId}`, () => vlApi.promoteFastestProviderLine(sourceId), {
      loadingLabel: '优化中…',
      okLabel: '✓ 已置顶',
    })
    store.toast('已按测速结果将最快线路提为首选')
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '提升最快线路失败', 'error')
  } finally {
    editBusy.value = false
  }
}

async function onResetCircuit(sourceId: string) {
  editBusy.value = true
  try {
    await fb.run(`rst:${sourceId}`, () => vlApi.resetProviderCircuit(sourceId), {
      loadingLabel: '复位中…',
      okLabel: '✓ 已复位',
    })
    store.toast('已重置 401/异常熔断状态')
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '重置熔断失败', 'error')
  } finally {
    editBusy.value = false
  }
}

async function onRelogin(sourceId: string) {
  if (!editDraft.relogin_pass) {
    store.toast('请输入重新登录密码', 'error')
    return
  }
  editBusy.value = true
  try {
    await fb.run(
      `relogin:${sourceId}`,
      () => vlApi.reloginProvider(sourceId, editDraft.relogin_user.trim(), editDraft.relogin_pass),
      { loadingLabel: '重登中…', okLabel: '✓ 令牌已刷新' },
    )
    editDraft.relogin_pass = ''
    store.toast('重新登录成功并已刷新令牌')
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '重新登录失败', 'error')
  } finally {
    editBusy.value = false
  }
}

async function onClearPassword(sourceId: string) {
  if (!window.confirm('确认清除该节点保存的登录密码吗？（不影响当前有效 Token）')) return
  editBusy.value = true
  try {
    await fb.run(`clrpw:${sourceId}`, () => vlApi.clearProviderPassword(sourceId), {
      loadingLabel: '清除中…',
      okLabel: '✓ 已清除',
    })
    store.toast('已清除本地保存密码')
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '清除密码失败', 'error')
  } finally {
    editBusy.value = false
  }
}

async function onTestAll() {
  testingAll.value = true
  try {
    await fb.run('test-all', () => vlApi.testAllProviders(), { loadingLabel: '测速中…', okLabel: '✓ 全服测速完成' })
    store.toast('全服测速已完成')
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '测速失败', 'error')
  } finally {
    testingAll.value = false
  }
}

async function onProbeMissing() {
  probingMissing.value = true
  try {
    await fb.run('probe-miss', () => vlApi.probeMissingProviders(), { loadingLabel: '探测中…', okLabel: '✓ 已触发探测' })
    store.toast('已触发全库缺源探测')
  } catch (err: any) {
    store.toast(err?.message || '触发探测失败', 'error')
  } finally {
    probingMissing.value = false
  }
}

async function onCalibrate(dryRun: boolean) {
  calibrating.value = true
  try {
    const res = await fb.run(dryRun ? 'cal-dry' : 'cal-run', () => vlApi.calibrateSources(dryRun), {
      loadingLabel: dryRun ? '预览中…' : '校准中…',
      okLabel: (r) => (dryRun ? `✓ 预览(${r.changed_count}项)` : `✓ 已校准(${r.changed_count}项)`),
    })
    if (res) {
      calibrateSummary.value = `${dryRun ? '【干跑预览】' : '【已执行】'} 共扫描 ${res.total_sources} 个源，调整 ${res.changed_count} 项（已人工锁定的节点保持不变），清理无效缓存 ${res.purged_stream_caches} 条。`
      store.toast(dryRun ? '干跑预览完成' : '多源角色校准已完成')
      if (!dryRun) await loadSources(true)
    }
  } catch (err: any) {
    store.toast(err?.message || '校准失败', 'error')
  } finally {
    calibrating.value = false
  }
}

async function onUpdateRole(
  item: SourceItem,
  patch: Parameters<typeof vlApi.updateSourceRole>[1],
  okMsg: string,
  fbKey?: string,
) {
  try {
    if (fbKey) {
      await fb.run(fbKey, () => vlApi.updateSourceRole(item.source_id, patch), {
        loadingLabel: '…',
        okLabel: '✓ 已更新',
      })
    } else {
      await vlApi.updateSourceRole(item.source_id, patch)
    }
    store.toast(`${okMsg}（已自动人工锁定，校准不再覆盖）`)
    await loadSources(true)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '更新来源配置失败', 'error')
  }
}

async function onSyncSource(item: SourceItem) {
  try {
    await fb.run(`sync:${item.source_id}`, () => vlApi.syncSource(item.source_id), {
      loadingLabel: '扫库中',
      okLabel: '✓ 已启动',
    })
    store.toast(`已触发基本盘扫库同步：${item.name}`)
  } catch (err: any) {
    store.toast(err?.message || '触发同步失败', 'error')
  }
}

async function onTestOne(item: SourceItem) {
  try {
    const res = await fb.run(`test:${item.source_id}`, () => vlApi.testProvider(item.source_id), {
      loadingLabel: '测速中',
      okLabel: (r) => (r?.latency_ms ? `✓ ${Math.round(r.latency_ms)}ms` : r?.ok ? '✓ 正常' : '✕ 异常'),
    })
    if (res) {
      // 直接把每条线路最新延迟回写到内存与展开抽屉（#14，零闪烁）
      if (Array.isArray(res.lines) && providerMetaMap.value[item.source_id]) {
        providerMetaMap.value[item.source_id].lines = res.lines
        providerMetaMap.value[item.source_id].last_latency_ms = res.latency_ms ?? null
        syncOpenDrawerLines()
      }
      store.toast(`测速完成 ${item.name}：${res.latency_ms ? `${Math.round(res.latency_ms)}ms` : res.ok ? '连通正常' : '异常'}`)
    }
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '单服测速失败', 'error')
  }
}

async function onToggleProgressSync(item: SourceItem) {
  try {
    const next = !item.progress_sync
    await fb.run(`prog:${item.source_id}`, () => vlApi.toggleSourceProgressSync(item.source_id, next), {
      loadingLabel: '切换中',
      okLabel: next ? '✓ 进度:开' : '✓ 进度:关',
    })
    item.progress_sync = next
    store.toast(`${next ? '已开启' : '已关闭'} ${item.name} 收藏/历史与双向进度同步`)
    if (next) startProgSyncPoll()
    await loadSources(true)
  } catch (err: any) {
    store.toast(err?.message || '切换进度同步失败', 'error')
  }
}

async function onRunProgressSyncOne(item: SourceItem) {
  if (!item.progress_sync) {
    store.toast(`「${item.name}」进度同步开关未开启，请先点击「进度:关」开启`, 'error')
    return
  }
  try {
    const res = await fb.run(
      `progrun:${item.source_id}`,
      () => vlApi.runSingleSourceProgressSync(item.source_id),
      {
        loadingLabel: '同步中…',
        okLabel: '✓ 已触发',
      },
    )
    store.toast(res?.message || `已启动「${item.name}」单独进度同步`)
    if (res?.started || res?.queued || res?.running) {
      startProgSyncPoll()
    }
  } catch (err: any) {
    store.toast(err?.message || '单独同步进度失败', 'error')
  }
}

async function onRunProgressSyncAll() {
  try {
    await fb.run('prog-all', () => vlApi.runProgressSyncNow(), {
      loadingLabel: '启动中…',
      okLabel: '✓ 已启动进度同步',
    })
    store.toast('已触发全服收藏、历史与双向进度同步')
    startProgSyncPoll()
  } catch (err: any) {
    store.toast(err?.message || '触发同步失败', 'error')
  }
}

async function onDeleteSource(item: SourceItem) {
  if (!window.confirm(`确定移除媒体源「${item.name}」吗？（不会删除已入账的历史记录）`)) return
  try {
    await fb.run(`del:${item.source_id}`, () => vlApi.deleteSource(item.source_id), {
      loadingLabel: '移除中',
      okLabel: '✓ 已移除',
    })
    store.toast(`已移除：${item.name}`)
    await loadSources(true)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '删除失败', 'error')
  }
}

async function onAddEmby() {
  if (!addForm.name.trim() || !addForm.base_url.trim() || !addForm.username.trim()) {
    store.toast('请填写名称、服务器地址与用户名', 'error')
    return
  }
  adding.value = true
  try {
    const isBase = addForm.role === 'owned_media'
    await fb.run(
      'add-emby',
      () =>
        vlApi.addEmbySource({
          name: addForm.name.trim(),
          base_url: addForm.base_url.trim(),
          username: addForm.username.trim(),
          password: addForm.password,
          role: addForm.role,
          default_sync_domain: addForm.default_sync_domain,
          set_as_default_base: isBase ? addForm.set_as_default_base : false,
          mode: isBase ? 'base' : 'provider',
        }),
      { loadingLabel: '接入中…', okLabel: '✓ 接入成功' },
    )
    store.toast(`已成功接入：${addForm.name.trim()}`)
    addForm.name = ''
    addForm.base_url = ''
    addForm.username = ''
    addForm.password = ''
    addForm.set_as_default_base = false
    showAddForm.value = false
    await loadSources(true)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '添加外部 Emby 失败', 'error')
  } finally {
    adding.value = false
  }
}

onBeforeUnmount(clearProgSyncPoll)
onMounted(() => loadSources(false))
</script>

<template>
  <div>
    <!-- 一、影视基本盘构成宪法 -->
    <div v-if="showSec('base') && baseSources" class="card" style="border-left:3px solid rgba(91,124,250,.75)">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px">
        <div>
          <h2 class="card-title" style="margin:0 0 3px">影视基本盘构成与初始快照管理</h2>
          <div class="note">决定「常规/午夜」影视主库的基准资产来源；支持随时切换基本盘且零丢个人观看/评分/片单数据。</div>
        </div>
        <button
          type="button"
          class="btn ghost sm"
          :class="fb.btnClass('base-sync')"
          :disabled="baseBusy || fb.isLoading('base-sync')"
          @click="onSyncBaseNow"
        >
          {{ fb.btnText('base-sync', '立即同步基本盘') }}
        </button>
      </div>

      <div class="base-grid">
        <div class="sub-box base-box">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px">
            <strong>初始冻结快照源</strong>
            <span class="pill" :class="baseSources.initial?.exists ? (baseSources.initial?.visible ? 'green' : 'amber') : ''">
              {{ !baseSources.initial?.exists ? '已移除' : baseSources.initial?.visible ? '显示中' : '已隐藏' }}
            </span>
          </div>
          <div class="note" style="margin-bottom:8px">
            {{ baseSources.initial?.name || '初始建库快照' }} · 覆盖作品 {{ baseSources.initial?.works_count ?? 0 }} 部
          </div>
          <div v-if="baseSources.initial?.exists" style="display:flex;gap:6px;flex-wrap:wrap">
            <button
              type="button"
              class="btn ghost sm"
              :class="fb.btnClass('init-vis')"
              :disabled="baseBusy || fb.isLoading('init-vis')"
              @click="onToggleInitialVisible"
            >
              {{ fb.btnText('init-vis', baseSources.initial.visible ? '隐藏初始源' : '恢复显示初始源') }}
            </button>
            <button
              type="button"
              class="btn danger sm"
              :class="fb.btnClass('init-del')"
              :disabled="baseBusy || fb.isLoading('init-del')"
              @click="onDeleteInitial"
            >
              {{ fb.btnText('init-del', '删除初始源') }}
            </button>
          </div>
        </div>

        <div class="sub-box base-box">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px">
            <strong>常规/午夜基本盘来源</strong>
            <span class="pill blue">{{ baseSources.base?.label || baseSources.base?.kind || 'Emby 基本盘' }}</span>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:auto">
            <select v-model="selectedBaseKind" class="select">
              <option value="emby">指定 Emby 服务器</option>
              <option value="trakt_collection">Trakt Collection</option>
              <option value="none">不设基本盘</option>
            </select>
            <select v-if="selectedBaseKind === 'emby'" v-model="selectedBaseRef" class="select" style="flex:1;min-width:140px">
              <option value="">选择 Emby 节点…</option>
              <option v-for="c in embyCandidates" :key="c.source_id" :value="c.source_id">
                {{ c.custom_name || c.name }}
              </option>
            </select>
            <button
              type="button"
              class="btn sm"
              :class="fb.btnClass('base-apply')"
              :disabled="baseBusy || fb.isLoading('base-apply')"
              @click="onSelectBaseSource"
            >
              {{ fb.btnText('base-apply', '应用切换') }}
            </button>
          </div>
        </div>

        <div class="sub-box base-box">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px">
            <strong>AV 基本盘来源</strong>
            <span class="pill pink">AV 独立域</span>
          </div>
          <div class="note" style="margin-bottom:8px">决定 AV 空间基准资产来源，与常规/午夜物理隔离。</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:auto">
            <select v-model="selectedAvBaseRef" class="select" style="flex:1;min-width:140px">
              <option value="">选择 AV Emby 节点…</option>
              <option v-for="c in avSources" :key="c.source_id" :value="c.source_id">{{ c.custom_name || c.name }}{{ c.is_default_base ? '（当前）' : '' }}</option>
            </select>
            <button type="button" class="btn sm" :class="fb.btnClass('av-base-apply')" :disabled="baseBusy || fb.isLoading('av-base-apply')" @click="onSelectAvBaseSource">
              {{ fb.btnText('av-base-apply', '应用切换') }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 二、统一外部 Emby 接入与多源角色矩阵（支持同区拖动排序 + 跨影视/AV区拖放划归 + 每线测速 #11-#19） -->
    <div v-if="showSec('nodes')" class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:10px">
        <div>
          <h2 class="card-title">接入外部 Emby 服务器（拖动行调整优先级 · 跨区拖放切换影视/AV域）</h2>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <button
            type="button"
            class="btn ghost sm"
            :class="fb.btnClass('prog-all')"
            :disabled="fb.isLoading('prog-all')"
            data-tip="对所有开启「进度:开」的服单向拉取收藏/观看历史，并双向同步播放进度"
            @click="onRunProgressSyncAll"
          >
            {{ fb.btnText('prog-all', '全服进度同步') }}
          </button>
          <button
            type="button"
            class="btn ghost sm"
            :class="fb.btnClass('cal-dry')"
            :disabled="calibrating || fb.isLoading('cal-dry')"
            data-tip="仅预演检查节点角色与失效线路缓存，绝不改动任何配置或数据"
            @click="onCalibrate(true)"
          >
            {{ fb.btnText('cal-dry', '干跑预览校准') }}
          </button>
          <button
            type="button"
            class="btn ghost sm"
            :class="fb.btnClass('cal-run')"
            :disabled="calibrating || fb.isLoading('cal-run')"
            data-tip="按规则修正节点角色并清理失效线路缓存（人工改过的节点已加锁不受影响）"
            @click="onCalibrate(false)"
          >
            {{ fb.btnText('cal-run', '执行角色校准') }}
          </button>
          <button type="button" class="btn sm" @click="showAddForm = !showAddForm">
            {{ showAddForm ? '收起表单' : '+ 添加外部 Emby 服务器' }}
          </button>
        </div>
      </div>

      <!-- 全服进度同步实时进度条（#19 + V3.5.5 按序逐服可视化与耗时） -->
      <div v-if="progSyncState?.running || progSyncState?.queued" class="alert-banner" style="border:none;background:transparent;color:var(--text2);padding:0;border-radius:0">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <span>
            <span class="sync-pulse-dot" />
            全服按序进度同步中：
            <strong v-if="progSyncState.current_source_order && progSyncState.total_sources">
              第 {{ progSyncState.current_source_order }}/{{ progSyncState.total_sources }} 台 ·
            </strong>
            <strong>{{ progSyncState.current_source_name || progSyncState.current_source || '初始化列表' }}</strong>
            <span v-if="progSyncState.current_progress_text || progSyncState.stage_label">
              · {{ progSyncState.current_progress_text || progSyncState.stage_label }}
            </span>
            <span v-if="progSyncState.done_steps != null && progSyncState.total_steps">
              （{{ progSyncState.done_steps }}/{{ progSyncState.total_steps }} 步{{ progSyncState.percent != null ? ` · ${progSyncState.percent}%` : '' }}）
            </span>
          </span>
          <div style="display:flex;align-items:center;gap:8px">
            <span class="note">已用 {{ fmtSyncDur(liveElapsedSec(progSyncState.started_at, progSyncState.elapsed_seconds)) }}</span>
            <span v-if="progSyncState.queued" class="note">· 已有排队补跑</span>
          </div>
        </div>
        <div v-if="progSyncState.percent != null" style="height:4px;border-radius:99px;background:rgba(255,255,255,.12);margin-top:6px;overflow:hidden">
          <div :style="{ width: `${Math.min(100, Number(progSyncState.percent))}%`, height: '100%', background: '#34d399', transition: 'width .25s' }" />
        </div>
      </div>
      <div
        v-else-if="progSyncState?.finished_at && progSyncState?.sources && Object.keys(progSyncState.sources).length > 0"
        class="alert-banner"
        :style="
          progSyncState.partial
            ? 'border:none;background:transparent;color:#fde68a;padding:0;border-radius:0'
            : 'border:none;background:transparent;color:var(--text2);padding:0;border-radius:0'
        "
      >
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:12.5px">
          <span>
            {{ progSyncState.partial ? '⚠️ 上轮全服进度同步完成（部分服有异常）' : '✓ 上轮全服进度同步已全部完成' }}
            · 共 {{ Object.keys(progSyncState.sources).length }} 台服
            · 结束于 <strong>{{ fmtSyncTime(progSyncState.finished_at) }}</strong>
            <span v-if="progSyncState.duration_seconds != null"> · 总用时 <strong>{{ fmtSyncDur(progSyncState.duration_seconds) }}</strong></span>
          </span>
          <span class="note">各服详细进展与耗时见下方每行状态条</span>
        </div>
      </div>

      <div v-if="calibrateSummary" class="alert-banner" style="border-color:rgba(91,124,250,.45);background:rgba(91,124,250,.1);color:#bfdbfe">
        {{ calibrateSummary }}
      </div>

      <div
        v-if="showSecretLostBanner"
        class="alert-banner"
        style="border-color:rgba(248,113,113,.55);background:rgba(239,68,68,.14);color:#fecaca;margin-bottom:12px"
      >
        <div style="font-weight:700;margin-bottom:4px">⚠️ 密钥丢失，需要重新填写 Emby API Key</div>
        <div style="font-size:12.5px;line-height:1.55;margin-bottom:8px">
          检测到数据库中存在旧的加密凭据，但当前 <code>data/secrets/provider-password.key</code> 缺失或不匹配无法解密
          <template v-if="decryptFailedProviders.length > 0">
            （受影响节点：<strong>{{ decryptFailedProviders.map((p: any) => p.custom_name || p.name).join('、') }}</strong>）
          </template>。
          请先确认 docker-compose 已持久化挂载 <code>./data/secrets:/data/secrets</code>（<code>VL_SECRET_DIR=/data/secrets</code>），然后在下方重新填写 Emby API Key 保存（供源节点也可展开编辑重新登录）。
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <input
            v-model="recoveryEmbyApiKey"
            type="password"
            class="input"
            placeholder="粘贴新的主 Emby API Key（使用当前密钥重新加密保存）"
            style="min-width:260px;flex:1"
          />
          <button
            type="button"
            class="btn primary sm"
            :disabled="savingRecoveryKey || !recoveryEmbyApiKey.trim()"
            @click="onSaveRecoveryEmbyKey"
          >
            {{ savingRecoveryKey ? '保存中…' : '保存 Emby API Key' }}
          </button>
        </div>
      </div>

      <!-- 统一添加外部 Emby 表单 -->
      <div v-if="showAddForm" class="sub-box" style="margin-bottom:14px;border-color:var(--border-hi)">
        <div style="font-weight:700;margin-bottom:10px">新增外部 Emby 节点</div>
        <div class="bento-2" style="gap:10px;margin-bottom:10px">
          <input v-model="addForm.name" class="input" placeholder="显示名称（如：AV 主库 Emby / 守候直连）" />
          <input v-model="addForm.base_url" class="input" placeholder="服务器地址（如：http://192.168.1.100:8096）" />
          <input v-model="addForm.username" class="input" placeholder="Emby 用户名" />
          <input v-model="addForm.password" type="password" class="input" placeholder="Emby 密码（加密落库）" />
          <select v-model="addForm.role" class="select">
            <option value="owned_media">角色：基本盘（扫描建账 + 播放）</option>
            <option value="provider_stream">角色：供源池（仅按需选线播放）</option>
          </select>
          <select v-model="addForm.default_sync_domain" class="select">
            <option value="film">归属域：影视（常规 / 午夜）</option>
            <option value="av">归属域：AV 独立域</option>
          </select>
        </div>
        <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
          <label v-if="addForm.role === 'owned_media'" style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">
            <input v-model="addForm.set_as_default_base" type="checkbox" />
            <span>立即设为该域的「默认基本盘」（若为 AV 域将自动零丢账平滑切换旧默认盘）</span>
          </label>
          <span v-else class="note">供源池默认关闭全库扫描，仅在播放缺源或测速选线时调用。</span>
          <button
            type="button"
            class="btn sm"
            :class="fb.btnClass('add-emby')"
            :disabled="adding || fb.isLoading('add-emby')"
            @click="onAddEmby"
          >
            {{ fb.btnText('add-emby', '保存并测试接入') }}
          </button>
        </div>
      </div>

      <!-- 复用统一列表块渲染：一、影视域；二、AV 独立域（支持跨区直接拖放 #15） -->
      <template
        v-for="grp in [
          { key: 'film' as const, title: `一、影视域媒体源（常规 / 午夜 · 共 ${filmSources.length} 个）`, color: '#93c5fd', list: filmSources, isAvGroup: false },
          ...(store.hasAv ? [{ key: 'av' as const, title: `二、AV 独立域媒体源（物理隔离 · 共 ${avSources.length} 个）`, color: '#f472b6', list: avSources, isAvGroup: true }] : []),
        ]"
        :key="grp.key"
      >
        <div
          class="domain-drop-zone"
          :class="{
            'is-av-zone': grp.isAvGroup,
            'zone-over': dragSrcId && dragOverDomain === grp.key,
          }"
          @dragover="onZoneDragOver($event, grp.key)"
          @drop.prevent="onSrcDrop($event, grp.list, null, grp.isAvGroup)"
        >
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px">
            <div :style="{ fontSize: '13px', fontWeight: 700, color: grp.color }">{{ grp.title }}</div>
            <span v-if="dragSrcId && dragOverDomain === grp.key" class="pill" :class="grp.isAvGroup ? 'pink' : 'blue'">
              松手移入{{ grp.isAvGroup ? ' AV 独立域' : '影视域' }}
            </span>
          </div>
          <div v-if="loading && !loadedOnce" class="note">正在加载媒体源…</div>
          <div v-else-if="grp.list.length === 0" class="note" style="padding:10px 0">
            {{ grp.isAvGroup ? '尚未接入 AV 媒体源。可点击上方添加，或直接把上方节点拖入此区域。' : '暂无影视域媒体源（可将下方节点拖入此区域）' }}
          </div>
          <div v-else style="display:flex;flex-direction:column;gap:8px">
            <div
              v-for="(s, idx) in grp.list"
              :key="s.source_id"
              class="source-wrap"
              :class="{
                dragging: dragSrcId === s.source_id,
                'drag-over': dragOverSrcId === s.source_id,
                'is-syncing': srcSyncInfo(s.source_id)?.state === 'running',
              }"
              :style="grp.isAvGroup ? 'border-color:rgba(244,114,182,.26)' : ''"
              draggable="true"
              @dragstart="onSrcDragStart($event, s.source_id)"
              @dragover.stop="onSrcDragOver($event, s.source_id, grp.key)"
              @dragleave="dragOverSrcId === s.source_id && (dragOverSrcId = null)"
              @drop.stop.prevent="onSrcDrop($event, grp.list, s.source_id, grp.isAvGroup)"
              @dragend="dragSrcId = null; dragOverSrcId = null; dragOverDomain = null"
            >
              <div class="source-row">
                <div class="src-col-info">
                  <span class="drag-grip" title="按住上下拖动调整优先级，或跨区拖放切换影视/AV">⋮⋮</span>
                  <span class="pill" style="min-width:28px;text-align:center">#{{ idx + 1 }}</span>
                  <div style="min-width:0;flex:1">
                    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                      <strong>{{ s.custom_name || s.name }}</strong>
                      <!-- 基本盘突出品牌色（影视蓝 / AV粉），供源池统一沉稳中性灰（#16） -->
                      <span class="pill" :class="s.role === 'owned_media' ? (grp.isAvGroup ? 'pink' : 'blue') : ''">
                        {{ roleLabel(s.role) }}
                      </span>
                      <span v-if="s.is_default_base" class="pill green">{{ grp.isAvGroup ? 'AV 默认基本盘' : '默认基本盘' }}</span>
                      <span class="pill" :class="s.enabled ? 'green' : 'red'">{{ s.enabled ? '已启用' : '已停用' }}</span>
                      <span class="pill" :class="latencyMeta(s.source_id).cls">{{ latencyMeta(s.source_id).text }}</span>
                      <span v-if="(providerMetaMap[s.source_id]?.line_count || 0) > 1" class="pill">
                        {{ providerMetaMap[s.source_id].enabled_line_count }}/{{ providerMetaMap[s.source_id].line_count }} 条线路
                      </span>
                      <span v-if="(providerMetaMap[s.source_id]?.bad_line_count || 0) > 0" class="pill red">
                        异常 {{ providerMetaMap[s.source_id].bad_line_count }} 条
                      </span>
                      <span v-if="providerMetaMap[s.source_id]?.secret_decrypt_failed" class="pill red" title="密钥丢失，需要重新填写 Emby API Key">
                        密钥丢失，需重填 API Key
                      </span>
                      <span v-if="providerMetaMap[s.source_id]?.has_saved_password" class="pill" title="401 失效时自动静默重登">
                        已存密码
                      </span>
                    </div>

                    <div v-if="providerMetaMap[s.source_id]?.effective_public_url || providerMetaMap[s.source_id]?.last_error" class="src-subline">
                      <code v-if="providerMetaMap[s.source_id]?.effective_public_url" class="src-url">
                        {{ providerMetaMap[s.source_id].effective_public_url }}
                      </code>
                      <span v-if="providerMetaMap[s.source_id]?.last_error" class="src-err">
                        · 异常：{{ providerMetaMap[s.source_id].last_error }}
                      </span>
                    </div>

                    <!-- 供源池多选适用范围（常规 / 午夜 / AV）：解决 Porn服（直连）混合供源 -->
                    <div v-if="s.role === 'provider_stream'" class="scope-row" @click.stop>
                      <span class="note">供源适用范围：</span>
                      <label class="scope-chk">
                        <input type="checkbox" :checked="getScopeFlags(s.source_id).regular" @change="onToggleScopeFlag(s, 'regular')" />
                        <span>常规</span>
                      </label>
                      <label class="scope-chk">
                        <input type="checkbox" :checked="getScopeFlags(s.source_id).midnight" @change="onToggleScopeFlag(s, 'midnight')" />
                        <span>午夜</span>
                      </label>
                      <label v-if="store.hasAv" class="scope-chk">
                        <input type="checkbox" :checked="getScopeFlags(s.source_id).av" @change="onToggleScopeFlag(s, 'av')" />
                        <span>AV</span>
                      </label>
                    </div>

                    <!-- V3.5.5 每台服独立进度同步进展 / 结束时间 / 耗时条 -->
                    <div v-if="srcSyncInfo(s.source_id)" class="src-sync-line" :class="`st-${srcSyncInfo(s.source_id).state}`">
                      <template v-if="srcSyncInfo(s.source_id).state === 'running'">
                        <span class="sync-pulse-dot sm" />
                        <strong class="sync-st-label">正在同步</strong>
                        <span class="sync-st-detail">
                          {{ srcSyncInfo(s.source_id).progress_text || srcSyncInfo(s.source_id).stage_label || '拉取中…' }}
                        </span>
                        <span class="sync-st-meta">
                          · 步骤 {{ srcSyncInfo(s.source_id).done_steps || 0 }}/{{ srcSyncInfo(s.source_id).total_steps || 2 }}
                          · 已用 {{ fmtSyncDur(liveElapsedSec(srcSyncInfo(s.source_id).started_at, srcSyncInfo(s.source_id).elapsed_seconds)) }}
                        </span>
                      </template>
                      <template v-else-if="srcSyncInfo(s.source_id).state === 'pending'">
                        <span class="sync-st-meta">
                          ◷ 按序排队等待（第 {{ srcSyncInfo(s.source_id).order || '?' }} 位）
                        </span>
                      </template>
                      <template v-else-if="srcSyncInfo(s.source_id).state === 'done'">
                        <strong class="sync-st-ok">✓ 同步完成</strong>
                        <span v-if="srcSyncInfo(s.source_id).summary" class="sync-st-detail">{{ srcSyncInfo(s.source_id).summary }}</span>
                        <span class="sync-st-meta">
                          <span v-if="srcSyncInfo(s.source_id).finished_at">· 结束 {{ fmtSyncTime(srcSyncInfo(s.source_id).finished_at) }}</span>
                          <span v-if="srcSyncInfo(s.source_id).duration_seconds != null"> · 用时 {{ fmtSyncDur(srcSyncInfo(s.source_id).duration_seconds) }}</span>
                        </span>
                      </template>
                      <template v-else-if="srcSyncInfo(s.source_id).state === 'error'">
                        <strong class="sync-st-err">✕ 同步异常</strong>
                        <span class="sync-st-detail" :title="srcSyncInfo(s.source_id).error">{{ srcSyncInfo(s.source_id).error || '请求失败' }}</span>
                        <span class="sync-st-meta">
                          <span v-if="srcSyncInfo(s.source_id).finished_at">· 结束 {{ fmtSyncTime(srcSyncInfo(s.source_id).finished_at) }}</span>
                          <span v-if="srcSyncInfo(s.source_id).duration_seconds != null"> · 用时 {{ fmtSyncDur(srcSyncInfo(s.source_id).duration_seconds) }}</span>
                        </span>
                      </template>
                    </div>
                  </div>
                </div>

                <!-- 精简 7 槽严格对齐操作组（去划归按钮改跨区拖放 #15 + 全量悬浮说明 #18 + 禁用暗化 #11） -->
                <div class="src-col-acts">
                  <button
                    type="button"
                    class="btn ghost sm"
                    :class="fb.btnClass(`role:${s.source_id}`)"
                    :disabled="fb.isLoading(`role:${s.source_id}`)"
                    :data-tip="s.role === 'owned_media' ? '降级为供源池：不再全库扫描建账，仅参与播片选线' : '升级为基本盘：纳入全库扫描建账'"
                    @click="onUpdateRole(s, { role: s.role === 'owned_media' ? 'provider_stream' : 'owned_media' }, `已切换 ${s.name} 角色`, `role:${s.source_id}`)"
                  >
                    {{ fb.btnText(`role:${s.source_id}`, s.role === 'owned_media' ? '转供源' : '转基本盘') }}
                  </button>
                  <button
                    type="button"
                    class="btn ghost sm"
                    :class="fb.btnClass(`en:${s.source_id}`)"
                    :disabled="fb.isLoading(`en:${s.source_id}`)"
                    :data-tip="s.enabled ? '停用此服播放线路（仅停播片选线，不影响「进度:开」同步与历史账本）' : '启用此服播放线路参与播片选线'"
                    @click="onUpdateRole(s, { enabled: !s.enabled }, `${s.enabled ? '已停用线路' : '已启用线路'}：${s.name}`, `en:${s.source_id}`)"
                  >
                    {{ fb.btnText(`en:${s.source_id}`, s.enabled ? '停用' : '启用') }}
                  </button>
                  <button
                    type="button"
                    class="btn ghost sm"
                    :class="fb.btnClass(`prog:${s.source_id}`)"
                    :style="s.progress_sync ? 'border-color:rgba(52,211,153,.55);color:#6ee7b7;background:rgba(16,185,129,.12)' : ''"
                    :disabled="fb.isLoading(`prog:${s.source_id}`)"
                    :data-tip="s.progress_sync ? '已开启：独立同步此服的收藏、观看历史与双向播放进度（不受线路停用影响）' : '开启后独立同步此服的收藏、观看历史与双向播放进度（线路停用时也可用）'"
                    @click="onToggleProgressSync(s)"
                  >
                    {{ fb.btnText(`prog:${s.source_id}`, `进度:${s.progress_sync ? '开' : '关'}`) }}
                  </button>
                  <button
                    type="button"
                    class="btn ghost sm"
                    :class="fb.btnClass(`progrun:${s.source_id}`)"
                    :disabled="!s.progress_sync || fb.isLoading(`progrun:${s.source_id}`)"
                    :data-tip="s.progress_sync ? '立即单独同步此服的收藏、观看历史与播放进度（不受播片线路停用影响）' : '请先点击左侧「进度:关」开启后再单独同步此服进度'"
                    @click="onRunProgressSyncOne(s)"
                  >
                    {{
                      fb.btnText(
                        `progrun:${s.source_id}`,
                        srcSyncInfo(s.source_id)?.state === 'running'
                          ? '同步中…'
                          : srcSyncInfo(s.source_id)?.state === 'pending'
                            ? '排队中'
                            : '同步进度',
                      )
                    }}
                  </button>
                  <button
                    type="button"
                    class="btn ghost sm"
                    :class="fb.btnClass(`test:${s.source_id}`)"
                    :disabled="!s.enabled || fb.isLoading(`test:${s.source_id}`)"
                    data-tip="逐条实测该服全部启用线路的延迟与连通性（展开「线路/高级」可看每条线速度）"
                    @click="onTestOne(s)"
                  >
                    {{ fb.btnText(`test:${s.source_id}`, '测速') }}
                  </button>
                  <button
                    type="button"
                    class="btn ghost sm"
                    :class="fb.btnClass(`sync:${s.source_id}`)"
                    :disabled="!s.enabled || !s.scan_enabled || fb.isLoading(`sync:${s.source_id}`)"
                    :data-tip="s.scan_enabled ? '立即全库扫描此基本盘新片，并拉取收藏、已看与女优记录' : '供源池绝不扫全库；收藏/历史/进度请用「进度:开」同步'"
                    @click="s.scan_enabled && onSyncSource(s)"
                  >
                    {{ fb.btnText(`sync:${s.source_id}`, '扫库') }}
                  </button>
                  <button
                    type="button"
                    class="btn ghost sm"
                    :style="editingSourceId === s.source_id ? 'border-color:var(--accent);color:#bfdbfe' : ''"
                    data-tip="展开编辑自定义名、多线路 URL、每线测速速度、熔断复位与重登"
                    @click="openAdvancedEditor(s)"
                  >
                    线路/高级
                  </button>
                  <button
                    type="button"
                    class="btn danger sm"
                    :class="fb.btnClass(`del:${s.source_id}`)"
                    :disabled="fb.isLoading(`del:${s.source_id}`)"
                    data-tip="从列表移除此节点（已入账的历史作品与个人记录永久保留）"
                    @click="onDeleteSource(s)"
                  >
                    {{ fb.btnText(`del:${s.source_id}`, '移除') }}
                  </button>
                </div>
              </div>

              <!-- 单服高级编辑抽屉（含多线路拖拽排序 + 每线实时延迟状态 #14） -->
              <div v-if="editingSourceId === s.source_id" class="adv-drawer">
                <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px">
                  <span class="note">自定义显示名：</span>
                  <input v-model="editDraft.display_name" class="input" style="max-width:220px" />
                  <button
                    type="button"
                    class="btn ghost sm"
                    :class="fb.btnClass(`name:${s.source_id}`)"
                    :disabled="editBusy || fb.isLoading(`name:${s.source_id}`)"
                    @click="onSaveDisplayName(s.source_id)"
                  >
                    {{ fb.btnText(`name:${s.source_id}`, '保存名称') }}
                  </button>
                  <button
                    v-if="s.role === 'owned_media' && !s.is_default_base"
                    type="button"
                    class="btn ghost sm"
                    @click="onUpdateRole(s, { is_default_base: true }, `已将 ${s.name} 设为默认基本盘`)"
                  >
                    设为本域默认基本盘
                  </button>
                  <button
                    type="button"
                    class="btn ghost sm"
                    :class="fb.btnClass(`fast:${s.source_id}`)"
                    :disabled="editBusy || fb.isLoading(`fast:${s.source_id}`)"
                    data-tip="根据最新测速延迟自动把最快线路排到第一位"
                    @click="onPromoteFastest(s.source_id)"
                  >
                    {{ fb.btnText(`fast:${s.source_id}`, '最快线路置顶') }}
                  </button>
                  <button
                    type="button"
                    class="btn ghost sm"
                    :class="fb.btnClass(`rst:${s.source_id}`)"
                    :disabled="editBusy || fb.isLoading(`rst:${s.source_id}`)"
                    data-tip="解除该服的 401/连续异常熔断冷却，立即恢复调用"
                    @click="onResetCircuit(s.source_id)"
                  >
                    {{ fb.btnText(`rst:${s.source_id}`, '复位 401 熔断') }}
                  </button>
                  <button
                    type="button"
                    class="btn danger sm"
                    :class="fb.btnClass(`clrpw:${s.source_id}`)"
                    :disabled="editBusy || fb.isLoading(`clrpw:${s.source_id}`)"
                    data-tip="清空加密存储的自动重登密码（不影响当前有效 Token）"
                    @click="onClearPassword(s.source_id)"
                  >
                    {{ fb.btnText(`clrpw:${s.source_id}`, '清空已存密码') }}
                  </button>
                </div>

                <!-- 多线路编辑器（支持拖动调序 + 每条线独立显示延迟/异常 #14） -->
                <div style="margin-bottom:10px">
                  <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px">
                    <strong style="font-size:12.5px">多线路 URL 列表（拖动行调整主备顺序 · 点上方「测速」实时更新每线延迟）</strong>
                    <div style="display:flex;gap:6px">
                      <button
                        type="button"
                        class="btn ghost sm"
                        @click="editDraft.lines.push({ name: `线路 ${editDraft.lines.length + 1}`, url: '', enabled: true, note: '' })"
                      >
                        + 新增线路
                      </button>
                      <button
                        type="button"
                        class="btn sm"
                        :class="fb.btnClass(`lines:${s.source_id}`)"
                        :disabled="editBusy || fb.isLoading(`lines:${s.source_id}`)"
                        @click="onSaveLines(s.source_id)"
                      >
                        {{ fb.btnText(`lines:${s.source_id}`, '保存线路') }}
                      </button>
                    </div>
                  </div>
                  <div
                    v-for="(ln, lidx) in editDraft.lines"
                    :key="lidx"
                    class="line-drag-row"
                    :class="{ dragging: dragLineIdx === lidx, 'drag-over': dragOverLineIdx === lidx }"
                    draggable="true"
                    @dragstart="onLineDragStart($event, lidx)"
                    @dragover="onLineDragOver($event, lidx)"
                    @dragleave="dragOverLineIdx === lidx && (dragOverLineIdx = -1)"
                    @drop.prevent="onLineDrop($event, lidx)"
                    @dragend="dragLineIdx = -1; dragOverLineIdx = -1"
                  >
                    <span class="drag-grip" title="拖动调整线路顺序">⋮⋮</span>
                    <input v-model="ln.enabled" type="checkbox" title="启用此线路" />
                    <input v-model="ln.name" class="input" placeholder="线路名（如直连/反代）" style="width:124px" />
                    <input v-model="ln.url" class="input" placeholder="https://..." style="flex:1;min-width:190px" />
                    <input v-model="ln.note" class="input" placeholder="备注（可选）" style="width:110px" />
                    <span
                      class="pill line-speed-pill"
                      :class="lineStatusMeta(ln).cls"
                      :data-tip="lineStatusMeta(ln).tip"
                    >
                      {{ lineStatusMeta(ln).text }}
                    </span>
                    <button type="button" class="btn danger sm" @click="confirmRemoveLine(lidx)">删</button>
                  </div>
                </div>

                <!-- 重新登录刷新 Token -->
                <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;padding-top:8px;border-top:1px solid var(--border)">
                  <span class="note">令牌失效重登：</span>
                  <input v-model="editDraft.relogin_user" class="input" placeholder="用户名" style="width:150px" />
                  <input v-model="editDraft.relogin_pass" type="password" class="input" placeholder="新密码" style="width:160px" />
                  <button
                    type="button"
                    class="btn ghost sm"
                    :class="fb.btnClass(`relogin:${s.source_id}`)"
                    :disabled="editBusy || fb.isLoading(`relogin:${s.source_id}`)"
                    @click="onRelogin(s.source_id)"
                  >
                    {{ fb.btnText(`relogin:${s.source_id}`, '重新登录') }}
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      </template>

      <details class="module-help-foot">
        <summary>多源节点与双向隔离规则说明（点开）</summary>
        <ol>
          <li>任意节点均可双向切换「基本盘 ↔ 供源池」与「影视域 ↔ AV 独立域」（人工修改自动加锁，角色校准不会覆盖）。</li>
          <li>供源池支持多选适用范围（如 <code>Porn服（直连）</code> 可同时勾选「午夜 + AV」且绝不污染常规）。</li>
          <li>按住节点最左侧 <code>⋮⋮</code> 拖动手柄可实时排序，自动作为选线优先级与首页统计卡片展示顺序。</li>
        </ol>
      </details>
    </div>

    <!-- 三、跨服聚合选线策略 + 横向拖拽多级排序链 + 底部折叠说明（#8 #9 #10 #17） -->
    <div v-if="showSec('policy')" class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px">
        <h2 class="card-title" style="margin:0">跨服聚合与播放线路优先级</h2>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button
            type="button"
            class="btn ghost sm"
            :class="fb.btnClass('test-all')"
            :disabled="testingAll || fb.isLoading('test-all')"
            @click="onTestAll"
          >
            {{ fb.btnText('test-all', '全服测速') }}
          </button>
          <button
            type="button"
            class="btn ghost sm"
            :class="fb.btnClass('probe-miss')"
            :disabled="probingMissing || fb.isLoading('probe-miss')"
            @click="onProbeMissing"
          >
            {{ fb.btnText('probe-miss', '探测缺源') }}
          </button>
          <button
            type="button"
            class="btn sm"
            :class="fb.btnClass('save-policy')"
            :disabled="policyBusy || fb.isLoading('save-policy')"
            @click="onSavePolicy"
          >
            {{ fb.btnText('save-policy', '保存选线策略') }}
          </button>
        </div>
      </div>

      <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-bottom:12px">
        <select v-model="providerPolicy.stream_mode" class="select">
          <option value="smart">智能（局域网代理 · 外网 302）</option>
          <option value="proxy">流式代理（兼容性最佳）</option>
          <option value="redirect_302">302 直连（0 NAS 带宽）</option>
        </select>
        <select v-model="providerPolicy.smart_tailscale_mode" class="select">
          <option value="auto">Tailscale 智能（在家代理 · 外地 302）</option>
          <option value="proxy">Tailscale 固定代理</option>
          <option value="redirect_302">Tailscale 固定 302</option>
        </select>
        <select v-model.number="providerPolicy.cache_days" class="select">
          <option :value="7">命中缓存 7 天</option>
          <option :value="30">命中缓存 30 天（推荐）</option>
          <option :value="90">命中缓存 90 天</option>
        </select>
        <select v-model.number="providerPolicy.missing_cache_days" class="select">
          <option :value="3">缺源缓存 3 天</option>
          <option :value="7">缺源缓存 7 天</option>
          <option :value="14">缺源缓存 14 天</option>
        </select>
      </div>

      <!-- 4 套预设 + 可横向拖拽的多级排序链 -->
      <div class="sub-box">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px">
          <strong style="font-size:12.5px">多级选线排序链（按住胶囊左右拖动调序）</strong>
          <div style="display:flex;gap:5px;flex-wrap:wrap">
            <button
              v-for="p in SORT_PRESETS"
              :key="p.key"
              type="button"
              class="btn ghost sm"
              :class="{ on: providerPolicy.sort_strategy === p.strategy && JSON.stringify(providerPolicy.sort_chain) === JSON.stringify(p.chain) }"
              @click="applySortPreset(p)"
            >
              {{ p.label }}
            </button>
          </div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <div
            v-for="(dim, idx) in providerPolicy.sort_chain"
            :key="dim"
            class="chain-chip"
            :class="{ dragging: dragChainIdx === idx, 'drag-over': dragOverChainIdx === idx }"
            draggable="true"
            title="按住左右拖动调整优先级"
            @dragstart="onChainDragStart($event, idx)"
            @dragover="onChainDragOver($event, idx)"
            @dragleave="dragOverChainIdx === idx && (dragOverChainIdx = -1)"
            @drop.prevent="onChainDrop($event, idx)"
            @dragend="dragChainIdx = -1; dragOverChainIdx = -1"
          >
            <span class="drag-grip">⋮⋮</span>
            <span>{{ idx + 1 }}. {{ SORT_LABELS[dim] || dim }}</span>
          </div>
        </div>
      </div>

      <details class="module-help-foot">
        <summary>供源池与多级选线规则说明（点开）</summary>
        <ol>
          <li>供源池只管「哪里能播」，绝不扫描建账、绝不污染收藏库。</li>
          <li>线路缓存保留 30 天，失效自动四级自愈：同服换节点 → 跨服秒切 → 全失实时重查 → 静默修缓存。</li>
          <li>自带单服防狂扫限流、401 自动熔断与客户端设备透传；<code>高码 HQ</code> 优先挑 REMUX / 高码压制组，<code>规格</code> 按 REMUX &gt; BluRay &gt; WEB-DL 排序。</li>
          <li><strong>V3 同域红线</strong>：严格按每台供源池勾选的「常规 / 午夜 / AV」适用范围匹配，绝不跨空间串流。</li>
        </ol>
      </details>
    </div>
  </div>
</template>

<style scoped>
.inline-help {
  font-size: 12.5px;
  color: var(--muted);
}
.inline-help summary {
  cursor: pointer;
  user-select: none;
}
.inline-help ol {
  margin: 6px 0 0 18px;
  padding: 0;
  line-height: 1.65;
}
.sub-box {
  background: var(--card-solid);
  border: 1px solid var(--border);
  border-radius: 11px;
  padding: 12px 14px;
}
.domain-drop-zone {
  margin-top: 8px;
  padding: 6px;
  border-radius: 12px;
  border: 1.5px dashed transparent;
  transition: border-color 0.16s, background 0.16s;
}
.domain-drop-zone.is-av-zone {
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
}
.domain-drop-zone.zone-over {
  border-color: rgba(96, 165, 250, 0.72);
  background: rgba(59, 130, 246, 0.08);
}
.domain-drop-zone.is-av-zone.zone-over {
  border-color: rgba(244, 114, 182, 0.78);
  background: rgba(244, 114, 182, 0.08);
}
.source-wrap {
  border-radius: 10px;
  background: var(--card-solid);
  border: 1px solid var(--border);
  overflow: visible;
  cursor: grab;
  transition: border-color 0.15s, opacity 0.15s;
}
.source-wrap:active {
  cursor: grabbing;
}
.source-wrap:hover .drag-grip {
  opacity: 1;
  color: var(--text);
}
.source-wrap.dragging {
  opacity: 0.4;
  border-style: dashed;
}
.source-wrap.drag-over {
  border-color: var(--accent);
  box-shadow: 0 -2px 0 0 var(--accent);
}
/* 严格固定双列 Grid，右侧紧凑 8 槽单行等宽对齐（总宽 502px，移除稳居最右不掉行） */
.source-row {
  display: grid;
  grid-template-columns: minmax(220px, 1fr) auto;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
}
.src-col-info {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  min-width: 0;
}
.src-col-acts {
  display: grid;
  grid-template-columns: 68px 48px 72px 68px 50px 50px 70px 48px;
  gap: 4px;
  align-items: center;
}
.src-col-acts :deep(.btn) {
  padding-left: 4px;
  padding-right: 4px;
  font-size: 12px;
  white-space: nowrap;
  justify-content: center;
}
.line-speed-pill {
  min-width: 56px;
  justify-content: center;
  font-variant-numeric: tabular-nums;
}
.src-subline {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 4px;
  font-size: 11.5px;
  color: var(--muted);
}
.src-url {
  font-size: 11px;
  color: var(--text2);
  opacity: 0.78;
  word-break: break-all;
}
.src-err {
  color: #fca5a5;
}
.scope-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 5px;
  font-size: 12px;
}
.scope-chk {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
  color: var(--text2);
}
.drag-grip {
  color: var(--muted);
  opacity: 0.65;
  font-size: 14px;
  letter-spacing: -2px;
  user-select: none;
  cursor: grab;
  padding: 2px 3px;
}
.drag-grip:hover {
  opacity: 1;
  color: var(--text);
}
.adv-drawer {
  padding: 12px 14px;
  border-top: 1px dashed var(--border2);
  background: rgba(7, 9, 14, 0.52);
}
.line-drag-row {
  display: flex;
  gap: 6px;
  margin-bottom: 6px;
  flex-wrap: wrap;
  align-items: center;
  padding: 4px 6px;
  border-radius: 8px;
  border: 1px solid transparent;
  cursor: grab;
}
.line-drag-row:active {
  cursor: grabbing;
}
.chain-chip:active {
  cursor: grabbing;
}
.line-drag-row.dragging {
  opacity: 0.4;
}
.line-drag-row.drag-over {
  border-color: var(--accent);
  background: var(--accent-bg);
}
.chain-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 6px 11px;
  border-radius: 9px;
  background: var(--card2);
  border: 1px solid var(--border2);
  font-size: 12.5px;
  font-weight: 600;
  cursor: grab;
  user-select: none;
}
.chain-chip.dragging {
  opacity: 0.4;
}
.chain-chip.drag-over {
  border-color: var(--accent);
  background: var(--accent-bg);
}
@media (max-width: 1020px) {
  .source-row {
    grid-template-columns: 1fr;
  }
  .src-col-acts {
    display: flex;
    flex-wrap: wrap;
  }
}
.base-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;align-items:stretch}
.base-box{display:flex;flex-direction:column;height:100%}
@media(max-width:1100px){.base-grid{grid-template-columns:1fr}}

/* V3.5.5 逐服进度同步行内状态条与高亮 */
.source-wrap.is-syncing {
  /* 同步中不加框框高亮，只靠下方状态文字显示（哥哥 2026-12-26 定） */
}
.src-sync-line {
  margin-top: 6px;
  padding: 0;
  border-radius: 0;
  font-size: 12px;
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  background: transparent;
  border: none;
}
.src-sync-line.st-running,
.src-sync-line.st-pending {
  background: transparent;
  border: none;
  border-radius: 0;
  padding: 0;
}
.src-sync-line.st-done {
  background: transparent;
  border: none;
  border-radius: 0;
  padding: 0;
}
.src-sync-line.st-error {
  background: transparent;
  border: none;
  border-radius: 0;
  padding: 0;
}
.sync-st-label { color: #34d399; }
.sync-st-ok { color: var(--text2); }
.sync-st-err { color: #fca5a5; }
.sync-st-detail {
  color: var(--text2);
  max-width: 480px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sync-st-meta { color: var(--muted); }
.sync-pulse-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #34d399;
  margin-right: 4px;
  box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.65);
  animation: sync-pulse 1.4s infinite;
  vertical-align: middle;
}
.sync-pulse-dot.sm {
  width: 7px;
  height: 7px;
  margin-right: 0;
}
@keyframes sync-pulse {
  0% { box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.7); }
  70% { box-shadow: 0 0 0 7px rgba(52, 211, 153, 0); }
  100% { box-shadow: 0 0 0 0 rgba(52, 211, 153, 0); }
}
</style>
