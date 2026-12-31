<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { vlApi } from '../api/client'
import FoldableCard from '../components/FoldableCard.vue'
import PaginationBar from '../components/PaginationBar.vue'
import { useBtnFeedback } from '../composables/useBtnFeedback'
import { useAppStore } from '../stores/app'
import { spaceLabel, type CollectionSummary } from '../types/vl'
import { decodeFileName, thumbUrl } from '../utils/poster'

const store = useAppStore()
const fb = useBtnFeedback()
const isAv = computed(() => store.currentSpace === 'av')
const loading = ref(false)
const probing = ref(false)
const watchingNow = ref(false)
const savingWatch = ref(false)
const missingSpaceCache: Record<string, { res: any; cols: CollectionSummary[] }> = {}
let loadSeq = 0

const filterTab = ref<'all' | 'missing' | 'provider_playable' | 'unmatched' | 'stale'>('all')
const q = ref('')
const page = ref(1)
const pageSize = 40
const rawData = ref<any>(null)
const collections = ref<CollectionSummary[]>([])
const reprobingId = ref('')
const pushingMpId = ref('')

const watchCfg = reactive({
  watch_enabled: true,
  watch_interval_hours: 168,
  watch_scopes: ['watchlist', 'watching', 'subs_missing', 'missing'] as string[],
  watch_collection_ids: [] as string[],
  auto_mp_subscribe: false,
  auto_mp_subscribe_include_midnight: false,
  auto_mp_subscribe_max_per_run: 3,
  last_watch_probe_at: '',
  last_watch_summary: {} as any,
})

// TMDB 候选搜索与手动绑定抽屉
const matchWork = ref<any>(null)
const matchQuery = ref('')
const matchYear = ref<number | undefined>(undefined)
const matchManualId = ref('')
const matchLoading = ref(false)
const matchCandidates = ref<any[]>([])
const localCandidates = ref<any[]>([])
const bindingId = ref('')

const missingItems = computed<any[]>(() => rawData.value?.items || [])
const providerPlayableItems = computed<any[]>(() => rawData.value?.provider_playable_items || [])
const unmatchedItems = computed<any[]>(() => rawData.value?.unmatched_items || [])
const staleItems = computed<any[]>(() => rawData.value?.stale_items || [])
const allItems = computed<any[]>(() => {
  if (Array.isArray(rawData.value?.all_items) && rawData.value.all_items.length) return rawData.value.all_items
  return [
    ...missingItems.value.map((x: any) => ({ ...x, issue_types: x.issue_types || ['missing'] })),
    ...unmatchedItems.value.map((x: any) => ({ ...x, issue_types: x.issue_types || ['unmatched'] })),
    ...staleItems.value.map((x: any) => ({ ...x, issue_types: x.issue_types || ['stale'] })),
  ]
})

const shownItems = computed(() => {
  const base =
    filterTab.value === 'missing'
      ? missingItems.value
      : filterTab.value === 'provider_playable'
        ? providerPlayableItems.value
      : filterTab.value === 'unmatched'
        ? unmatchedItems.value
        : filterTab.value === 'stale'
          ? staleItems.value
          : allItems.value
  const kw = q.value.trim().toLowerCase()
  if (!kw) return base
  return base.filter((it: any) => String(it.title || it.canonical_title || '').toLowerCase().includes(kw))
})

const totalPages = computed(() => Math.max(1, Math.ceil(shownItems.value.length / pageSize)))
const pagedItems = computed(() => {
  const start = (page.value - 1) * pageSize
  return shownItems.value.slice(start, start + pageSize)
})

watch([filterTab, q, () => store.currentSpace], () => {
  page.value = 1
})

const watchIntervalLabel = computed(() => {
  if (!watchCfg.watch_enabled || !watchCfg.watch_interval_hours) return '已关闭'
  if (watchCfg.watch_interval_hours >= 24) return `每 ${Math.round(watchCfg.watch_interval_hours / 24)} 天`
  return `每 ${watchCfg.watch_interval_hours}h`
})

const lastProbeStr = computed(() => {
  if (!watchCfg.last_watch_probe_at) return '尚未执行'
  const dt = new Date(watchCfg.last_watch_probe_at)
  if (Number.isNaN(dt.getTime())) return watchCfg.last_watch_probe_at.slice(0, 16)
  return dt.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
})

const listTitle = computed(() => {
  if (filterTab.value === 'missing') return `全服真缺源列表（VL 未入库 · 无外服线 · 共 ${missingItems.value.length} 部）`
  if (filterTab.value === 'provider_playable') return `基本盘缺 · 外服可播列表（VL 未入库 · 其他服可直接播 · 共 ${providerPlayableItems.value.length} 部）`
  if (filterTab.value === 'unmatched') return `待匹配列表（无 TMDB/IMDb · 共 ${unmatchedItems.value.length} 部）`
  if (filterTab.value === 'stale') return `主服疑似断源列表（共 ${staleItems.value.length} 部）`
  return `全部问题列表（共 ${allItems.value.length} 部）`
})

const SCOPE_OPTS = [
  { key: 'watchlist', label: '待观看' },
  { key: 'watching', label: '观看中' },
  { key: 'subs_missing', label: '订阅中心未入库' },
  { key: 'missing', label: '全服缺源' },
]

function itemIssues(it: any): string[] {
  if (Array.isArray(it.issue_types) && it.issue_types.length) return it.issue_types
  if (it._kind) return [it._kind]
  return [filterTab.value === 'all' ? 'missing' : filterTab.value]
}

function fmtShortTime(raw?: string): string {
  if (!raw) return ''
  const dt = new Date(raw)
  if (Number.isNaN(dt.getTime())) return raw.slice(0, 16)
  return dt.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

function applyMissingPayload(res: any, cols: CollectionSummary[]) {
  rawData.value = res
  collections.value = Array.isArray(cols) ? cols : []
  const ws = res?.watch_settings
  if (ws) {
    watchCfg.watch_enabled = ws.watch_enabled !== false
    watchCfg.watch_interval_hours = Number(ws.watch_interval_hours ?? 168)
    watchCfg.watch_scopes = Array.isArray(ws.watch_scopes) ? [...ws.watch_scopes] : []
    watchCfg.watch_collection_ids = Array.isArray(ws.watch_collection_ids) ? [...ws.watch_collection_ids] : []
    watchCfg.auto_mp_subscribe = Boolean(ws.auto_mp_subscribe)
    watchCfg.auto_mp_subscribe_include_midnight = Boolean(ws.auto_mp_subscribe_include_midnight)
    watchCfg.auto_mp_subscribe_max_per_run = Number(ws.auto_mp_subscribe_max_per_run || 3)
    watchCfg.last_watch_probe_at = String(ws.last_watch_probe_at || '')
    watchCfg.last_watch_summary = ws.last_watch_summary || {}
  }
}

async function loadMissing() {
  const sp = store.currentSpace
  const seq = ++loadSeq
  const cached = missingSpaceCache[sp]
  if (cached) {
    applyMissingPayload(cached.res, cached.cols)
    loading.value = false
  } else {
    loading.value = true
  }
  try {
    const [res, cols] = await Promise.all([
      vlApi.getMissingCenter(sp),
      vlApi.listCollections(sp).catch(() => []),
    ])
    const cleanCols = Array.isArray(cols) ? cols : []
    missingSpaceCache[sp] = { res, cols: cleanCols }
    if (seq !== loadSeq || store.currentSpace !== sp) return
    applyMissingPayload(res, cleanCols)
  } catch (err: any) {
    if (seq === loadSeq && store.currentSpace === sp && !cached) {
      store.toast(err?.message || '读取缺源中心失败', 'error')
    }
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

function toggleScope(k: string) {
  if (watchCfg.watch_scopes.includes(k)) {
    watchCfg.watch_scopes = watchCfg.watch_scopes.filter((x) => x !== k)
  } else {
    watchCfg.watch_scopes = [...watchCfg.watch_scopes, k]
  }
}

function toggleWatchCol(id: string) {
  if (watchCfg.watch_collection_ids.includes(id)) {
    watchCfg.watch_collection_ids = watchCfg.watch_collection_ids.filter((x) => x !== id)
  } else {
    watchCfg.watch_collection_ids = [...watchCfg.watch_collection_ids, id]
  }
}

async function onSaveWatchCfg() {
  savingWatch.value = true
  try {
    await fb.run(
      'saveWatch',
      async () => {
        await vlApi.saveProviderSettings({
          watch_enabled: watchCfg.watch_enabled,
          watch_interval_hours: watchCfg.watch_interval_hours,
          watch_scopes: watchCfg.watch_scopes,
          watch_collection_ids: watchCfg.watch_collection_ids,
          auto_mp_subscribe: watchCfg.auto_mp_subscribe,
          auto_mp_subscribe_include_midnight: watchCfg.auto_mp_subscribe_include_midnight,
          auto_mp_subscribe_max_per_run: watchCfg.auto_mp_subscribe_max_per_run,
        })
        store.toast('已保存定时活跃盯源与自动补源策略')
        await loadMissing()
      },
      { loadingLabel: '保存中…', okLabel: '✓ 已保存', failLabel: '✕ 保存失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '保存盯源策略失败', 'error')
  } finally {
    savingWatch.value = false
  }
}

async function onRunWatchProbe() {
  watchingNow.value = true
  try {
    await fb.run(
      'watchProbe',
      async () => {
        await vlApi.runWatchProbeNow(80, true)
        store.toast('已触发活跃盯源轻巡检')
        await loadMissing()
      },
      { loadingLabel: '巡检中…', okLabel: '✓ 已完成', failLabel: '✕ 失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '触发活跃盯源失败', 'error')
  } finally {
    watchingNow.value = false
  }
}

async function onProbe() {
  probing.value = true
  try {
    await fb.run(
      'probeAll',
      async () => {
        await vlApi.probeMissingProviders()
        store.toast('已触发全库缺源重新探测')
        await loadMissing()
      },
      { loadingLabel: '探测中…', okLabel: '✓ 已探测', failLabel: '✕ 失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '触发探测失败', 'error')
  } finally {
    probing.value = false
  }
}

async function onReprobeSingle(it: any) {
  reprobingId.value = it.work_id
  try {
    await vlApi.getWorkStreams(it.work_id, true)
    store.toast(`已重新探测：${it.title || it.canonical_title}`)
    await loadMissing()
  } catch (err: any) {
    store.toast(err?.message || '重新探测失败', 'error')
  } finally {
    reprobingId.value = ''
  }
}

async function onSubscribe(it: any) {
  pushingMpId.value = it.work_id
  try {
    if (isAv.value) {
      const code = it.canonical_code || it.title || it.canonical_title
      await vlApi.pushAvdbSubscription({ number: code, title: it.title || it.canonical_title, require_cnsub: true })
      it.mp_subscribed = true
      store.toast(`已推送 AVDB 订阅：${code}`)
    } else {
      await vlApi.pushMpSubscribe(it.work_id)
      it.mp_subscribed = true
      store.toast(`已推送 MoviePilot 订阅：${it.title || it.canonical_title}`)
    }
    await loadMissing()
  } catch (err: any) {
    store.toast(err?.message || '推送订阅失败', 'error')
  } finally {
    pushingMpId.value = ''
  }
}

async function onToggleFav(it: any) {
  try {
    const next = !it.is_favorite
    const r: any = await vlApi.setFavorite(it.work_id, next)
    it.is_favorite = next
    if (r?.auto_subscribed) store.toast(`已收藏，库里没资源已自动加入订阅：${r.auto_subscribe_number || it.title}`)
    else if (r?.auto_subscribe_error) store.toast(`已收藏，但自动订阅失败：${r.auto_subscribe_error}`, 'error')
    else store.toast(next ? `已收藏：${it.title}` : `已取消收藏：${it.title}`)
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '收藏失败', 'error')
  }
}

async function openTmdbMatch(it: any) {
  matchWork.value = it
  matchQuery.value = it.title || it.canonical_title || ''
  matchYear.value = it.year ? Number(it.year) : undefined
  matchManualId.value = ''
  await searchTmdbCandidates()
}

async function searchTmdbCandidates() {
  if (!matchWork.value) return
  matchLoading.value = true
  try {
    const res = await vlApi.getTmdbCandidates(matchWork.value.work_id, matchQuery.value.trim(), matchYear.value)
    matchCandidates.value = res.candidates || res.items || []
    localCandidates.value = res.local_candidates || []
  } catch (err: any) {
    store.toast(err?.message || '搜索 TMDB 候选失败', 'error')
  } finally {
    matchLoading.value = false
  }
}

async function onBindTmdb(tmdbId: string | number) {
  if (!matchWork.value) return
  const cleanId = String(tmdbId).trim()
  if (!cleanId) return
  if (!window.confirm(`确认把《${matchWork.value.title || ''}》绑定到 TMDB:${cleanId}？绑定后将补全元数据，本地资源保留。`)) return
  bindingId.value = cleanId
  try {
    await vlApi.bindWorkTmdb(matchWork.value.work_id, cleanId)
    store.toast(`已为「${matchWork.value.title || matchWork.value.canonical_title}」绑定 TMDB #${cleanId}`)
    matchWork.value = null
    await loadMissing()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '绑定 TMDB 失败', 'error')
  } finally {
    bindingId.value = ''
  }
}

async function onMergeLocal(target: any) {
  if (!matchWork.value) return
  if (!window.confirm(`确认将《${matchWork.value.title}》合并进《${target.title}》吗？`)) return
  try {
    await vlApi.mergeWorkInto(matchWork.value.work_id, target.work_id)
    store.toast(`已合并进《${target.title}》`)
    matchWork.value = null
    await loadMissing()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '合并失败', 'error')
  }
}

watch(
  () => store.currentSpace,
  () => {
    loadMissing()
  },
)

onMounted(loadMissing)
</script>

<template>
  <div>
    <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:14px;flex-wrap:wrap">
      <div>
        <h1 style="margin:0 0 4px;font-size:22px">{{ spaceLabel(store.currentSpace) }} · 缺源中心</h1>
        <div class="note">
          {{
            isAv
              ? 'AV 独立域不依赖 TMDB/IMDb，仅监控 AV 基本盘与 AV 供源池的缺源/断源状态；缺源可一键推送 AVDB 订阅'
              : '统一入口：源池全无缺源 + 无 TMDB/IMDb 待匹配 + 主服疑似断源，分类筛选区分；主库未入库但源池有资源可播，绑定 TMDB 须人工确认'
          }}
        </div>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button type="button" class="btn ghost sm" :class="fb.btnClass('watchProbe')" :disabled="watchingNow" @click="onRunWatchProbe">
          {{ fb.btnText('watchProbe', '立即活跃盯源') }}
        </button>
        <button type="button" class="btn sm" :class="fb.btnClass('probeAll')" :disabled="probing" @click="onProbe">
          {{ fb.btnText('probeAll', '重新探测缺源') }}
        </button>
      </div>
    </div>

    <div class="mc-kpis">
      <div class="kpi clickable" :class="{ active: filterTab === 'all' }" @click="filterTab = 'all'">
        <div class="n">{{ allItems.length }}</div>
        <div class="l">全部问题{{ filterTab === 'all' ? ' · 当前' : '' }}</div>
      </div>
      <div class="kpi clickable" :class="{ active: filterTab === 'missing' }" @click="filterTab = 'missing'">
        <div class="n" style="color:#fb923c">{{ missingItems.length }}</div>
        <div class="l">全服真缺源{{ filterTab === 'missing' ? ' · 当前' : '' }}</div>
      </div>
      <div class="kpi clickable" :class="{ active: filterTab === 'provider_playable' }" @click="filterTab = 'provider_playable'">
        <div class="n" style="color:#2dd4bf">{{ providerPlayableItems.length }}</div>
        <div class="l">基本盘缺 · 外服可播{{ filterTab === 'provider_playable' ? ' · 当前' : '' }}</div>
      </div>
      <div v-if="!isAv" class="kpi clickable" :class="{ active: filterTab === 'unmatched' }" @click="filterTab = 'unmatched'">
        <div class="n" style="color:#facc15">{{ unmatchedItems.length }}</div>
        <div class="l">待匹配（无TMDB/IMDb）{{ filterTab === 'unmatched' ? ' · 当前' : '' }}</div>
      </div>
      <div class="kpi clickable" :class="{ active: filterTab === 'stale' }" @click="filterTab = 'stale'">
        <div class="n" style="color:#f87171">{{ staleItems.length }}</div>
        <div class="l">主服疑似断源{{ filterTab === 'stale' ? ' · 当前' : '' }}</div>
      </div>
      <div class="kpi">
        <div class="n">{{ watchIntervalLabel }}</div>
        <div class="l">定时活跃盯源{{ !isAv && watchCfg.auto_mp_subscribe ? ' · 自动推MP已开' : '' }}</div>
      </div>
      <div class="kpi">
        <div class="n">{{ lastProbeStr }}</div>
        <div class="l">上次轻巡检</div>
      </div>
    </div>

    <FoldableCard fold-key="mc-watch-cfg" title="定期「活跃盯源」轻巡检设置" :default-closed="true">
      <template #actions>
        <button type="button" class="btn sm" :class="fb.btnClass('saveWatch')" :disabled="savingWatch" @click="onSaveWatchCfg">
          {{ fb.btnText('saveWatch', '保存盯源设置') }}
        </button>
      </template>

      <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:center;margin-bottom:10px;font-size:13px">
        <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
          <input v-model="watchCfg.watch_enabled" type="checkbox" />
          <span>启用定时活跃盯源</span>
        </label>
        <select v-model.number="watchCfg.watch_interval_hours" class="select">
          <option :value="24">每天巡检一次</option>
          <option :value="72">每 3 天巡检一次</option>
          <option :value="168">每周巡检一次（7 天 · 推荐）</option>
          <option :value="336">每 2 周巡检一次</option>
          <option :value="0">仅手动触发（关闭定时）</option>
        </select>
        <span class="note">上次巡检：{{ lastProbeStr }}</span>
      </div>

      <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:center;margin-bottom:10px;font-size:12.5px">
        <span class="note" style="font-weight:600;color:var(--text2)">固定盯源范围：</span>
        <label v-for="s in SCOPE_OPTS" :key="s.key" style="display:flex;align-items:center;gap:5px;cursor:pointer">
          <input type="checkbox" :checked="watchCfg.watch_scopes.includes(s.key)" @change="toggleScope(s.key)" />
          <span>{{ s.label }}</span>
        </label>
      </div>

      <div v-if="collections.length" style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;font-size:12.5px">
        <span class="note" style="font-weight:600;color:var(--text2)">额外盯源片单：</span>
        <label v-for="c in collections" :key="c.collection_id" style="display:flex;align-items:center;gap:5px;cursor:pointer">
          <input type="checkbox" :checked="watchCfg.watch_collection_ids.includes(c.collection_id)" @change="toggleWatchCol(c.collection_id)" />
          <span>{{ c.name }}</span>
        </label>
      </div>

      <div v-if="!isAv" style="margin-top:12px;padding-top:12px;border-top:1px dashed var(--border);display:flex;gap:14px;flex-wrap:wrap;align-items:center;font-size:12.5px">
        <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
          <input v-model="watchCfg.auto_mp_subscribe" type="checkbox" />
          <strong>缺源自动推送 MoviePilot 订阅</strong>
        </label>
        <label style="display:flex;align-items:center;gap:5px;cursor:pointer">
          <input v-model="watchCfg.auto_mp_subscribe_include_midnight" type="checkbox" />
          <span>包含午夜剧场</span>
        </label>
        <span class="note">单次巡检最多推送：</span>
        <select v-model.number="watchCfg.auto_mp_subscribe_max_per_run" class="select" style="height:28px;font-size:12px">
          <option :value="1">1 部 / 次</option>
          <option :value="3">3 部 / 次（稳妥推荐）</option>
          <option :value="5">5 部 / 次</option>
          <option :value="10">10 部 / 次</option>
        </select>
        <span class="note" style="font-size:11.5px">（默认关闭 · 已有订阅自动防重 · 推送全留审计日志）</span>
      </div>
      <details class="module-help-foot">
        <summary>活跃盯源防封与缓存说明（点开查看）</summary>
        <ul>
          <li>只温和巡检活跃范围（单部间隔 1.2s 保护外服，绝不扫全库），外服新上架自动更新可用性并写入 30 天持久化缓存。</li>
        </ul>
      </details>
    </FoldableCard>

    <!-- TMDB 候选搜索与手动绑定面板 -->
    <div v-if="matchWork" class="card" style="border-color:var(--accent)">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:8px">
        <strong>待匹配 · 绑定 TMDB：《{{ matchWork.title || matchWork.canonical_title }}》</strong>
        <button type="button" class="btn ghost sm" @click="matchWork = null">关闭</button>
      </div>
      <div class="note" style="margin-bottom:10px">
        候选只推荐、不自动绑定；确认是同一部再点绑定，本地资源与收藏历史保留。
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">
        <input v-model="matchQuery" class="input" placeholder="搜索片名…" style="flex:2;min-width:200px" @keyup.enter="searchTmdbCandidates" />
        <input v-model.number="matchYear" type="number" class="input" placeholder="年份" style="width:100px" />
        <button type="button" class="btn sm" :disabled="matchLoading" @click="searchTmdbCandidates">
          {{ matchLoading ? '搜索中…' : '搜索候选' }}
        </button>
      </div>
      <div v-if="matchLoading" class="note">正在搜索候选…</div>
      <div v-else style="display:flex;flex-direction:column;gap:8px">
        <template v-if="localCandidates.length">
          <div class="note" style="color:var(--text)"><strong>库内同名已绑定作品</strong>（多为重复版本，确认同一部可合并资源）</div>
          <div v-for="lc in localCandidates" :key="lc.work_id" class="cand-row">
            <img v-if="lc.poster_url" :src="lc.poster_url" class="mc-thumb" />
            <div style="flex:1;min-width:0">
              <strong>{{ lc.title }}</strong> <span v-if="lc.year" class="note">({{ lc.year }})</span>
              <span v-if="lc.tmdb_id" class="mt" style="margin-left:5px">TMDB:{{ lc.tmdb_id }}</span>
              <div class="note" style="margin-top:2px">{{ (lc.reasons || []).join(' / ') }} · 本地资源 {{ lc.local_resource_count || 0 }} 条</div>
            </div>
            <button type="button" class="btn sm" @click="onMergeLocal(lc)">合并到此作品</button>
          </div>
        </template>
        <div v-if="!matchCandidates.length" class="note">TMDB 没搜到候选，可改片名/年份重试，或下方手动填 TMDB ID。</div>
        <div v-for="c in matchCandidates.slice(0, 10)" :key="c.tmdb_id || c.id" class="cand-row">
          <img
            v-if="c.poster_path || c.poster_url"
            :src="c.poster_url || `https://image.tmdb.org/t/p/w185${c.poster_path}`"
            class="mc-thumb"
          />
          <div style="flex:1;min-width:0">
            <div>
              <strong>{{ c.title || c.name }}</strong>
              <span v-if="c.year" class="note" style="margin-left:5px">({{ c.year }})</span>
              <span class="mt" style="margin-left:5px">TMDB:{{ c.tmdb_id || c.id }}</span>
              <span v-if="c.rating" class="mt" style="color:#f5b942;margin-left:4px">★ {{ Number(c.rating).toFixed(1) }}</span>
            </div>
            <div v-if="c.overview" class="note" style="margin-top:3px;line-height:1.45">{{ c.overview }}</div>
          </div>
          <button
            type="button"
            class="btn sm"
            :disabled="Boolean(c.conflict_title) || bindingId === String(c.tmdb_id || c.id)"
            @click="onBindTmdb(c.tmdb_id || c.id)"
          >
            {{ c.conflict_title ? '已占用' : bindingId === String(c.tmdb_id || c.id) ? '绑定中…' : '确认绑定' }}
          </button>
        </div>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:12px;padding-top:10px;border-top:1px dashed var(--border)">
        <span class="note">手动填 TMDB ID：</span>
        <input v-model="matchManualId" class="input" placeholder="纯数字 ID" style="width:160px" />
        <button type="button" class="btn ghost sm" :disabled="!matchManualId.trim()" @click="onBindTmdb(matchManualId)">确认绑定</button>
      </div>
    </div>

    <!-- 1:1 复原旧版双列带海报问题卡片列表 -->
    <div class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px">
        <h2 class="card-title" style="margin:0">{{ listTitle }}</h2>
        <span class="note">{{ isAv ? 'AV 独立域仅追踪缺源与疑似断源，缺源可一键推 AVDB 订阅' : '缺源可推 MP 订阅，待匹配可搜索绑定 TMDB' }}</span>
      </div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:12px">
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button type="button" class="btn sm" :class="filterTab === 'all' ? '' : 'ghost'" @click="filterTab = 'all'">全部问题 {{ allItems.length }}</button>
          <button type="button" class="btn sm" :class="filterTab === 'missing' ? '' : 'ghost'" @click="filterTab = 'missing'">缺源 {{ missingItems.length }}</button>
          <button v-if="!isAv" type="button" class="btn sm" :class="filterTab === 'unmatched' ? '' : 'ghost'" @click="filterTab = 'unmatched'">待匹配 {{ unmatchedItems.length }}</button>
          <button type="button" class="btn sm" :class="filterTab === 'stale' ? '' : 'ghost'" @click="filterTab = 'stale'">疑似断源 {{ staleItems.length }}</button>
        </div>
        <input v-model="q" class="input" :placeholder="isAv ? '筛选番号 / 片名…' : '筛选片名…'" style="width:200px" />
      </div>

      <div v-if="loading && !shownItems.length" class="note">正在加载问题列表…</div>
      <div v-else-if="shownItems.length === 0" class="note">
        {{ isAv ? '当前 AV 空间暂无缺源或疑似断源作品。' : '太棒了！当前视角下暂无缺源或待匹配作品。' }}
      </div>
      <template v-else>
      <div class="mc-grid">
        <div v-for="it in pagedItems" :key="`${it.work_id}-${itemIssues(it).join(',')}`" class="mc-card">
          <div class="mc-card-top" @click="store.openWork(it.work_id)">
            <div class="thumb-wrap">
              <img v-if="it.poster_url" :src="thumbUrl(it.poster_url, 240)" class="mc-thumb" loading="lazy" decoding="async" />
              <div v-else class="mc-thumb" />
            </div>
            <div style="flex:1;min-width:0">
              <div class="mc-title-line">
                <strong>{{ it.title || it.canonical_title }}</strong>
                <span v-if="it.year" class="note">{{ it.year }}{{ isAv ? '' : it.media_type === 'tv' ? ' · 剧集' : ' · 电影' }}</span>
                <span v-if="it.top_group || it.category || it.primary_category" class="mt">{{ it.top_group || it.category || it.primary_category }}</span>
                <span v-if="it.rating" class="mt" style="color:#f5b942">★ {{ Number(it.rating).toFixed(1) }}</span>
                <span v-if="it.asset_status && it.asset_status !== 'owned'" class="mt unlib-intent">未入库</span>
                <span v-if="itemIssues(it).includes('missing')" class="mt" style="color:#fb923c">缺源</span>
                <span v-if="itemIssues(it).includes('unmatched')" class="mt" style="color:#facc15">待匹配</span>
                <span v-if="itemIssues(it).includes('stale')" class="mt" style="color:#f87171">疑似断源</span>
                <span v-for="cn in it.collections || []" :key="cn" class="mt" style="color:var(--accent)">片单：{{ cn }}</span>
              </div>
              <div class="note" style="font-size:11.5px;margin-top:4px;line-height:1.5">
                <template v-if="!isAv">{{ it.tmdb_id ? `TMDB:${it.tmdb_id}` : '无TMDB' }}{{ it.imdb_id ? ` · ${it.imdb_id}` : '' }}</template>
                <template v-else>{{ it.canonical_code && !/^(EPISODIC|CREATOR|TITLE|HASH):/i.test(it.canonical_code) ? `番号：${it.canonical_code}` : 'AV 独立域' }}</template>
                <template v-if="!isAv && itemIssues(it).includes('unmatched')">
                  · {{ it.local_playable ? `本地资源可播（${it.local_resource_count || 1} 条）` : '本地暂无可用资源' }}
                </template>
                <template v-if="it.resource_files?.length"> · <span class="res-file" :title="decodeFileName(it.resource_files[0])">{{ decodeFileName(it.resource_files[0]) }}</span></template>
                <template v-if="it.checked_at"> · 上次探测 {{ fmtShortTime(it.checked_at) }}</template>
              </div>
            </div>
          </div>

          <div class="mc-card-actions">
            <button
              v-if="!isAv && itemIssues(it).includes('unmatched')"
              type="button"
              class="btn sm"
              @click="openTmdbMatch(it)"
            >
              搜索绑定 TMDB
            </button>
            <template v-if="itemIssues(it).includes('missing') || itemIssues(it).includes('stale')">
              <button
                v-if="it.mp_subscribed"
                type="button"
                class="btn ghost sm"
                disabled
                style="border-color:rgba(52,211,153,.45);color:#6ee7b7;cursor:default"
              >
                {{ isAv ? '已推 AVDB 订阅' : '已在 MP 订阅中' }}
              </button>
              <button
                v-else-if="isAv || rawData?.mp_configured !== false"
                type="button"
                class="btn sm"
                :disabled="pushingMpId === it.work_id"
                @click="onSubscribe(it)"
              >
                {{ pushingMpId === it.work_id ? '推送中…' : isAv ? '推 AVDB 订阅' : '推 MP 订阅' }}
              </button>
              <button
                type="button"
                class="btn ghost sm"
                :disabled="reprobingId === it.work_id"
                @click="onReprobeSingle(it)"
              >
                {{ reprobingId === it.work_id ? '探测中…' : '重新探测' }}
              </button>
              <button type="button" class="btn ghost sm" @click="store.openWork(it.work_id)">去绑备用源</button>
            </template>
          </div>
        </div>
      </div>
      <PaginationBar
        :page="page"
        :total-pages="totalPages"
        :total="shownItems.length"
        unit="部"
        @change="(p) => { page = p }"
      />
      </template>
    </div>
  </div>
</template>

<style scoped>
.res-file{display:inline-block;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;vertical-align:bottom}
.mc-kpis {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
  margin-bottom: 14px;
}
.kpi {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 13px 15px;
  transition: border-color 0.14s, background 0.14s;
}
.kpi.clickable {
  cursor: pointer;
}
.kpi.clickable:hover {
  border-color: var(--border-hi);
}
.kpi.active {
  border-color: var(--border-hi);
  background: rgba(96, 165, 250, 0.09);
}
.kpi .n {
  font-size: 20px;
  font-weight: 800;
  color: var(--text);
}
.kpi .l {
  font-size: 11.5px;
  color: var(--muted);
  margin-top: 3px;
}
.mc-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(430px, 1fr));
  gap: 10px;
}
.mc-card {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 10px;
  padding: 12px 14px;
  border-radius: 12px;
  background: var(--bg-elev);
  border: 1px solid var(--border);
  transition: border-color 0.14s;
}
.mc-card:hover {
  border-color: var(--border-hi);
}
.mc-card-top {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  cursor: pointer;
}
.thumb-wrap {
  position: relative;
  width: 52px;
  height: 76px;
  flex-shrink: 0;
}
.mc-thumb {
  width: 52px;
  height: 76px;
  border-radius: 7px;
  object-fit: cover;
  background: #111827;
  display: block;
}
.mini-tick {
  position: absolute;
  top: 4px;
  left: 4px;
  width: 17px;
  height: 17px;
  border-radius: 999px;
  background: #22c55e;
  color: #fff;
  font-size: 10px;
  font-weight: 800;
  display: flex;
  align-items: center;
  justify-content: center;
}
.mini-fav {
  position: absolute;
  bottom: 4px;
  right: 4px;
  width: 22px;
  height: 22px;
  border-radius: 999px;
  border: 0;
  background: rgba(15, 23, 42, 0.8);
  color: #e2e8f0;
  font-size: 11px;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  opacity: 0;
  transition: opacity 0.14s;
}
.mc-card:hover .mini-fav,
.mini-fav.on {
  opacity: 1;
}
.mini-fav.on {
  background: rgba(239, 68, 68, 0.92);
  color: #fff;
}
.mc-title-line {
  font-size: 14px;
  font-weight: 600;
  color: var(--text);
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.mt {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border);
  color: var(--text2);
}
.mt.unlib-intent {
  background: #d97706;
  border-color: #d97706;
  color: #fff;
  font-weight: 800;
}
.mc-card-actions {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  justify-content: flex-end;
  padding-top: 8px;
  border-top: 1px solid rgba(255, 255, 255, 0.05);
}
.cand-row {
  display: flex;
  gap: 10px;
  align-items: flex-start;
  padding: 9px 11px;
  border-radius: 10px;
  background: var(--bg-elev);
  border: 1px solid var(--border);
}
@media (max-width: 640px) {
  .mc-grid {
    grid-template-columns: 1fr;
  }
}
</style>
