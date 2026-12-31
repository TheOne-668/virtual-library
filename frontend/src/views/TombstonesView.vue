<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { vlApi } from '../api/client'
import PaginationBar from '../components/PaginationBar.vue'
import { useAppStore } from '../stores/app'
import { spaceLabel, spaceToAdultMode, type TombstoneItem } from '../types/vl'
import { thumbUrl } from '../utils/poster'

const store = useAppStore()
const loading = ref(false)
const tombstones = ref<TombstoneItem[]>([])
const totalInSpace = ref(0)
const purgedFingerprints = ref(0)
const tombSpaceCache: Record<string, any> = {}
let loadSeq = 0
const facets = reactive<{ by_reason: Record<string, number>; by_category: Record<string, number> }>({
  by_reason: {},
  by_category: {},
})

const q = ref('')
const reasonKind = ref('all')
const categoryFilter = ref('all')
const showPurgedFingerprints = ref(false)

const restoringId = ref('')
const batchBusy = ref(false)
const page = ref(1)
const pageSize = 30
const failedImgs = reactive<Record<string, boolean>>({})
const lightbox = ref<TombstoneItem | null>(null)
const selectedIds = ref<string[]>([])

const purgeModal = reactive<{
  open: boolean
  mode: 'single' | 'selected' | 'filtered'
  targetIds: string[]
  targetCount: number
  targetTitle: string
  allowReimport: boolean
  isFingerprintOnly: boolean
}>({
  open: false,
  mode: 'single',
  targetIds: [],
  targetCount: 0,
  targetTitle: '',
  allowReimport: false,
  isFingerprintOnly: false,
})

const REASON_LABELS: Record<string, string> = {
  empty_shell: 'Emby 空目录/合集壳',
  manual: '手动删除',
  batch: '批量清理',
  merged: '合并去重',
  other: '其他原因',
  purged_fingerprint: '已彻底清除（防复活屏蔽）',
}

function displayReason(tb: TombstoneItem): string {
  if (tb.is_purged_fingerprint) return '已彻底清除 · 防复活屏蔽中'
  const s = String(tb.reason || '').trim()
  if (!s) return '手动移入回收站'
  if (s.includes('自动清理 Emby 合集/目录空壳') || s.includes('空目录/合集壳')) {
    return '已隐藏 Emby 空目录/合集壳（0 字节无视频，未删源盘）'
  }
  return s
}

const reasonOptions = computed(() => {
  const order = ['empty_shell', 'manual', 'batch', 'merged', 'other', 'purged_fingerprint']
  return order
    .filter((k) => (facets.by_reason[k] || 0) > 0)
    .map((k) => ({ key: k, label: REASON_LABELS[k] || k, count: facets.by_reason[k] || 0 }))
})

const categoryOptions = computed(() => {
  return Object.entries(facets.by_category)
    .filter(([, cnt]) => cnt > 0)
    .sort((a, b) => b[1] - a[1])
    .map(([key, count]) => ({ key, count }))
})

const shown = computed(() => {
  const kw = q.value.trim().toLowerCase()
  return tombstones.value.filter((t) => {
    if (reasonKind.value !== 'all' && t.reason_kind !== reasonKind.value) return false
    if (categoryFilter.value !== 'all' && t.category_label !== categoryFilter.value) return false
    if (kw) {
      const hay = `${t.title || ''} ${t.canonical_code || ''} ${t.reason || ''} ${t.category_label || ''} ${t.work_id || ''}`.toLowerCase()
      if (!hay.includes(kw)) return false
    }
    return true
  })
})

const totalPages = computed(() => Math.max(1, Math.ceil(shown.value.length / pageSize)))
const pagedItems = computed(() => {
  const start = (page.value - 1) * pageSize
  return shown.value.slice(start, start + pageSize)
})

const selectedSet = computed(() => new Set(selectedIds.value))
const allPageSelected = computed(
  () => pagedItems.value.length > 0 && pagedItems.value.every((it) => selectedSet.value.has(it.tombstone_id)),
)
const restorableSelectedIds = computed(() => {
  const byId = new Map(tombstones.value.map((x) => [x.tombstone_id, x]))
  return selectedIds.value.filter((id) => {
    const it = byId.get(id)
    return it && !it.is_purged_fingerprint && !!it.work_id
  })
})

watch([q, reasonKind, categoryFilter], () => {
  page.value = 1
})

function applyTombPayload(res: any, resetPage: boolean) {
  tombstones.value = Array.isArray(res?.items) ? res.items : []
  totalInSpace.value = Number(res?.total_in_space ?? tombstones.value.length)
  purgedFingerprints.value = Number(res?.purged_fingerprints ?? 0)
  facets.by_reason = res?.facets?.by_reason || {}
  facets.by_category = res?.facets?.by_category || {}
  const valid = new Set(tombstones.value.map((x) => x.tombstone_id))
  selectedIds.value = selectedIds.value.filter((id) => valid.has(id))
  if (reasonKind.value !== 'all' && !(facets.by_reason[reasonKind.value] > 0)) {
    reasonKind.value = 'all'
  }
  if (categoryFilter.value !== 'all' && !(facets.by_category[categoryFilter.value] > 0)) {
    categoryFilter.value = 'all'
  }
  if (resetPage) page.value = 1
  else if (page.value > totalPages.value) page.value = totalPages.value
}

async function loadAll(resetPage = true) {
  const sp = store.currentSpace
  const ck = `${sp}:${showPurgedFingerprints.value ? 1 : 0}`
  const seq = ++loadSeq
  const cached = tombSpaceCache[ck]
  if (cached) {
    applyTombPayload(cached, resetPage)
    loading.value = false
  } else {
    loading.value = true
  }
  try {
    const res = await vlApi.listTombstonesEnriched(sp, {
      include_purged: showPurgedFingerprints.value,
      limit: 3000,
    })
    tombSpaceCache[ck] = res
    if (seq !== loadSeq || store.currentSpace !== sp) return
    applyTombPayload(res, resetPage)
  } catch (err: any) {
    if (seq === loadSeq && store.currentSpace === sp && !cached) {
      store.toast(err?.message || '读取墓碑回收站失败', 'error')
    }
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

function toggleSelect(id: string) {
  if (selectedSet.value.has(id)) {
    selectedIds.value = selectedIds.value.filter((x) => x !== id)
  } else {
    selectedIds.value = [...selectedIds.value, id]
  }
}

function toggleSelectPage() {
  const pageIds = pagedItems.value.map((x) => x.tombstone_id)
  if (allPageSelected.value) {
    const rm = new Set(pageIds)
    selectedIds.value = selectedIds.value.filter((id) => !rm.has(id))
  } else {
    selectedIds.value = Array.from(new Set([...selectedIds.value, ...pageIds]))
  }
}

function selectAllFiltered() {
  selectedIds.value = shown.value.map((x) => x.tombstone_id)
}

function clearSelection() {
  selectedIds.value = []
}

async function onRestore(tb: TombstoneItem) {
  restoringId.value = tb.tombstone_id
  try {
    await vlApi.restoreTombstone(tb.tombstone_id)
    store.toast(`已无损恢复：${tb.title || tb.work_id}`)
    await Promise.all([loadAll(false), store.loadDashboard()])
  } catch (err: any) {
    store.toast(err?.message || '恢复失败', 'error')
  } finally {
    restoringId.value = ''
  }
}

async function onBatchRestore() {
  const ids = restorableSelectedIds.value
  if (!ids.length) return
  batchBusy.value = true
  try {
    const res = await vlApi.restoreTombstonesBatch(ids)
    store.toast(`已批量无损恢复 ${res?.restored ?? ids.length} 项`)
    selectedIds.value = []
    await Promise.all([loadAll(false), store.loadDashboard()])
  } catch (err: any) {
    store.toast(err?.message || '批量恢复失败', 'error')
  } finally {
    batchBusy.value = false
  }
}

function openPurgeSingle(tb: TombstoneItem) {
  purgeModal.open = true
  purgeModal.mode = 'single'
  purgeModal.targetIds = [tb.tombstone_id]
  purgeModal.targetCount = 1
  purgeModal.targetTitle = tb.title || tb.canonical_code || tb.work_id || tb.tombstone_id
  purgeModal.isFingerprintOnly = !!tb.is_purged_fingerprint
  purgeModal.allowReimport = !!tb.is_purged_fingerprint
}

function openPurgeSelected() {
  if (!selectedIds.value.length) return
  const byId = new Map(tombstones.value.map((x) => [x.tombstone_id, x]))
  const allFp = selectedIds.value.every((id) => byId.get(id)?.is_purged_fingerprint)
  purgeModal.open = true
  purgeModal.mode = 'selected'
  purgeModal.targetIds = [...selectedIds.value]
  purgeModal.targetCount = selectedIds.value.length
  purgeModal.targetTitle = `已选中的 ${selectedIds.value.length} 项`
  purgeModal.isFingerprintOnly = allFp
  purgeModal.allowReimport = allFp
}

function openPurgeFiltered() {
  if (!shown.value.length) return
  const allFp = shown.value.every((x) => x.is_purged_fingerprint)
  purgeModal.open = true
  purgeModal.mode = 'filtered'
  purgeModal.targetIds = []
  purgeModal.targetCount = shown.value.length
  purgeModal.targetTitle = `当前筛选结果共 ${shown.value.length} 项`
  purgeModal.isFingerprintOnly = allFp
  purgeModal.allowReimport = allFp
}

async function confirmPurge() {
  batchBusy.value = true
  try {
    const payload =
      purgeModal.mode === 'filtered'
        ? {
            purge_filter: {
              adult_mode: spaceToAdultMode(store.currentSpace),
              reason_kind: reasonKind.value === 'all' ? '' : reasonKind.value,
              category: categoryFilter.value === 'all' ? '' : categoryFilter.value,
              q: q.value.trim(),
              include_purged: showPurgedFingerprints.value,
            },
            allow_reimport: purgeModal.allowReimport,
          }
        : {
            tombstone_ids: purgeModal.targetIds,
            allow_reimport: purgeModal.allowReimport,
          }
    const res = await vlApi.purgeTombstones(payload)
    purgeModal.open = false
    selectedIds.value = []
    const modeMsg = purgeModal.allowReimport
      ? `已彻底清除 ${res?.purged_tombstones ?? 0} 项并解除防复活`
      : `已彻底清除 ${res?.purged_tombstones ?? 0} 项（已保留防复活屏蔽指纹，后续同步不扫回）`
    store.toast(modeMsg)
    await Promise.all([loadAll(false), store.loadDashboard()])
  } catch (err: any) {
    store.toast(err?.message || '彻底清除失败', 'error')
  } finally {
    batchBusy.value = false
  }
}

watch(
  () => store.currentSpace,
  () => {
    reasonKind.value = 'all'
    categoryFilter.value = 'all'
    selectedIds.value = []
    loadAll(true)
  },
)

watch(showPurgedFingerprints, () => {
  selectedIds.value = []
  loadAll(true)
})

onMounted(() => loadAll(true))
</script>

<template>
  <div>
    <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:14px;flex-wrap:wrap">
      <div>
        <h1 style="margin:0 0 4px;font-size:22px">{{ spaceLabel(store.currentSpace) }} · 墓碑回收站</h1>
        <div class="note">
          自动同步永不删库；手动删除或空壳清理归入本空间回收站，可随时无损恢复或按分类快捷彻底清除（当前待处理 {{ totalInSpace }} 项<span v-if="purgedFingerprints > 0"> · 已永久屏蔽防复活指纹 {{ purgedFingerprints }} 条</span>）
        </div>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <input v-model="q" class="input" placeholder="筛选片名 / 番号 / 分类 / 原因…" style="width:230px" />
        <button
          v-if="purgedFingerprints > 0 || showPurgedFingerprints"
          type="button"
          class="btn sm"
          :class="showPurgedFingerprints ? 'primary' : 'ghost'"
          @click="showPurgedFingerprints = !showPurgedFingerprints"
        >
          {{ showPurgedFingerprints ? '隐藏防复活指纹' : `防复活指纹 (${purgedFingerprints})` }}
        </button>
        <button type="button" class="btn ghost sm" :disabled="loading" @click="loadAll(false)">刷新</button>
      </div>
    </div>

    <!-- 双维度快捷筛选栏（原因 + 空间作品分类） -->
    <div v-if="reasonOptions.length || categoryOptions.length" class="card tb-filters">
      <div v-if="reasonOptions.length" class="tb-filter-row">
        <span class="tb-filter-lbl">按来源</span>
        <div class="tb-pills">
          <button type="button" class="tb-pill" :class="{ active: reasonKind === 'all' }" @click="reasonKind = 'all'">
            全部 <span class="tb-cnt">{{ tombstones.length }}</span>
          </button>
          <button
            v-for="opt in reasonOptions"
            :key="opt.key"
            type="button"
            class="tb-pill"
            :class="{ active: reasonKind === opt.key }"
            @click="reasonKind = opt.key"
          >
            {{ opt.label }} <span class="tb-cnt">{{ opt.count }}</span>
          </button>
        </div>
      </div>
      <div v-if="categoryOptions.length" class="tb-filter-row">
        <span class="tb-filter-lbl">按分类</span>
        <div class="tb-pills">
          <button type="button" class="tb-pill" :class="{ active: categoryFilter === 'all' }" @click="categoryFilter = 'all'">
            全部分类
          </button>
          <button
            v-for="cat in categoryOptions"
            :key="cat.key"
            type="button"
            class="tb-pill"
            :class="{ active: categoryFilter === cat.key }"
            @click="categoryFilter = cat.key"
          >
            {{ cat.key }} <span class="tb-cnt">{{ cat.count }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- 批量操作工具条 -->
    <div v-if="shown.length > 0" class="tb-toolbar">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <button type="button" class="btn ghost sm" @click="toggleSelectPage">
          {{ allPageSelected ? '取消本页全选' : '全选本页' }}
        </button>
        <button v-if="shown.length > pagedItems.length" type="button" class="btn ghost sm" @click="selectAllFiltered">
          选中当前筛选全部 ({{ shown.length }})
        </button>
        <button v-if="selectedIds.length" type="button" class="btn ghost sm" @click="clearSelection">
          清空已选 ({{ selectedIds.length }})
        </button>
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <button
          v-if="restorableSelectedIds.length"
          type="button"
          class="btn ghost sm"
          :disabled="batchBusy"
          @click="onBatchRestore"
        >
          批量无损恢复 ({{ restorableSelectedIds.length }})
        </button>
        <button
          v-if="selectedIds.length"
          type="button"
          class="btn danger sm"
          :disabled="batchBusy"
          @click="openPurgeSelected"
        >
          批量彻底清除 ({{ selectedIds.length }})
        </button>
        <button
          type="button"
          class="btn danger ghost-danger sm"
          :disabled="batchBusy"
          @click="openPurgeFiltered"
        >
          一键清除当前筛选 ({{ shown.length }})
        </button>
      </div>
    </div>

    <div class="card">
      <div v-if="loading && !tombstones.length" class="note">正在加载墓碑列表…</div>
      <div v-else-if="shown.length === 0" class="note">
        {{ tombstones.length === 0 ? `当前「${spaceLabel(store.currentSpace)}」空间回收站为空。` : '当前筛选条件下没有匹配的墓碑条目。' }}
      </div>
      <template v-else>
        <div class="tb-grid">
          <div
            v-for="tb in pagedItems"
            :key="tb.tombstone_id"
            class="tb-row"
            :class="{ selected: selectedSet.has(tb.tombstone_id), purged: tb.is_purged_fingerprint }"
          >
            <label class="tb-check" @click.stop>
              <input
                type="checkbox"
                :checked="selectedSet.has(tb.tombstone_id)"
                @change="toggleSelect(tb.tombstone_id)"
              />
            </label>
            <div
              class="tb-thumb"
              :class="{ clickable: tb.poster_url }"
              title="点击放大"
              @click="tb.poster_url && (lightbox = tb)"
            >
              <img
                v-if="tb.poster_url && !failedImgs[tb.tombstone_id]"
                :src="thumbUrl(tb.poster_url, 240)"
                :alt="tb.title || ''"
                loading="lazy"
                decoding="async"
                @error="failedImgs[tb.tombstone_id] = true"
              />
              <div v-else class="tb-ph">{{ (tb.title || '?').slice(0, 1) }}</div>
            </div>
            <div style="min-width:0;flex:1">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                <strong class="tb-title">{{ tb.title || tb.work_id }}</strong>
                <span v-if="tb.year" class="note">({{ tb.year }})</span>
                <span v-if="tb.canonical_code" class="pill pill-code">{{ tb.canonical_code }}</span>
                <span v-if="tb.category_label" class="pill pill-cat">{{ tb.category_label }}</span>
              </div>
              <div style="margin-top:5px;display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                <span class="pill">{{ displayReason(tb) }}</span>
              </div>
              <div class="note" style="margin-top:4px;font-size:12px">
                移入时间：{{ (tb.created_at || '').replace('T', ' ').slice(0, 16) }}
              </div>
            </div>
            <div class="tb-actions">
              <button
                v-if="!tb.is_purged_fingerprint && tb.work_id"
                type="button"
                class="btn ghost sm"
                :disabled="restoringId === tb.tombstone_id || batchBusy"
                @click="onRestore(tb)"
              >
                {{ restoringId === tb.tombstone_id ? '恢复中…' : '无损恢复' }}
              </button>
              <button
                type="button"
                class="btn danger ghost-danger sm"
                :disabled="batchBusy"
                @click="openPurgeSingle(tb)"
              >
                {{ tb.is_purged_fingerprint ? '解除屏蔽' : '彻底清除' }}
              </button>
            </div>
          </div>
        </div>
        <PaginationBar
          :page="page"
          :total-pages="totalPages"
          :total="shown.length"
          unit="项"
          @change="(p) => { page = p }"
        />
      </template>
    </div>

    <!-- 彻底清除确认弹窗 -->
    <div v-if="purgeModal.open" class="tb-modal-mask" @click="!batchBusy && (purgeModal.open = false)">
      <div class="tb-modal" @click.stop>
        <h3 style="margin:0 0 8px;font-size:17px">
          {{ purgeModal.isFingerprintOnly ? '确认解除防复活屏蔽' : '确认彻底清除墓碑条目' }}
        </h3>
        <div class="note" style="line-height:1.6;margin-bottom:12px">
          即将处理 <strong style="color:var(--text)">{{ purgeModal.targetTitle }}</strong>（共 {{ purgeModal.targetCount }} 项）。
          <template v-if="!purgeModal.isFingerprintOnly">
            彻底清除将物理删除 VL 库内的作品主档、关联记录与海报缓存（不可无损恢复，<strong>不会删除外部 Emby 源盘文件</strong>）。
          </template>
          <template v-else>
            解除防复活指纹后，下次同步如再次扫描到该资源将允许重新入库。
          </template>
        </div>

        <label v-if="!purgeModal.isFingerprintOnly" class="tb-opt-box">
          <input v-model="purgeModal.allowReimport" type="checkbox" />
          <div>
            <div style="font-weight:600;color:var(--text);font-size:13px">同时解除防复活（允许下次同步重新入库）</div>
            <div class="note" style="font-size:12px;margin-top:2px">
              默认不勾选（推荐）：清除全部作品数据，仅保留极轻量屏蔽指纹，回收站不再显示且下轮同步绝不扫回；勾选则连同屏蔽指纹一并删掉。
            </div>
          </div>
        </label>

        <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:16px">
          <button type="button" class="btn ghost sm" :disabled="batchBusy" @click="purgeModal.open = false">取消</button>
          <button type="button" class="btn danger sm" :disabled="batchBusy" @click="confirmPurge">
            {{ batchBusy ? '处理中…' : (purgeModal.isFingerprintOnly ? '确认解除屏蔽' : '确认彻底清除') }}
          </button>
        </div>
      </div>
    </div>

    <div v-if="lightbox" class="tb-lightbox" @click="lightbox = null">
      <img :src="lightbox.poster_url" :alt="lightbox.title || ''" @click.stop />
      <div class="tb-lightbox-cap">{{ lightbox.title }}<span v-if="lightbox.year"> ({{ lightbox.year }})</span> · 点击空白关闭</div>
    </div>
  </div>
</template>

<style scoped>
.tb-filters {
  margin-bottom: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 14px;
}
.tb-filter-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  flex-wrap: wrap;
}
.tb-filter-lbl {
  font-size: 12px;
  color: var(--muted);
  padding-top: 5px;
  min-width: 44px;
  flex-shrink: 0;
}
.tb-pills {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  flex: 1;
}
.tb-pill {
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.03);
  color: var(--text-dim, #cbd5e1);
  font-size: 12px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  transition: all 0.15s ease;
}
.tb-pill:hover {
  border-color: rgba(96, 165, 250, 0.45);
  color: var(--text);
}
.tb-pill.active {
  background: rgba(59, 130, 246, 0.18);
  border-color: rgba(96, 165, 250, 0.65);
  color: #fff;
}
.tb-cnt {
  opacity: 0.78;
  font-variant-numeric: tabular-nums;
}
.tb-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.tb-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(460px, 1fr));
  gap: 12px;
}
.tb-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 14px;
  border-radius: 12px;
  background: var(--card-solid);
  border: 1px solid var(--border);
  transition: border-color 0.15s ease;
}
.tb-row.selected {
  border-color: rgba(96, 165, 250, 0.7);
  background: rgba(59, 130, 246, 0.07);
}
.tb-row.purged {
  opacity: 0.85;
  border-style: dashed;
}
.tb-check {
  display: flex;
  align-items: center;
  cursor: pointer;
  flex-shrink: 0;
}
.tb-check input {
  width: 16px;
  height: 16px;
  cursor: pointer;
  accent-color: #3b82f6;
}
.tb-thumb {
  width: 64px;
  height: 96px;
  border-radius: 8px;
  overflow: hidden;
  flex-shrink: 0;
  background: #111722;
  border: 1px solid rgba(255, 255, 255, 0.08);
}
.tb-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.tb-ph {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 18px;
  font-weight: 700;
  color: #64748b;
  background: linear-gradient(145deg, rgba(59, 130, 246, 0.14), rgba(167, 139, 250, 0.12));
}
.tb-title {
  color: var(--text);
  word-break: break-word;
}
.pill-code {
  background: rgba(236, 72, 153, 0.15);
  color: #f9a8d4;
  border-color: rgba(236, 72, 153, 0.35);
}
.pill-cat {
  background: rgba(59, 130, 246, 0.14);
  color: #93c5fd;
  border-color: rgba(59, 130, 246, 0.32);
}
.tb-actions {
  display: flex;
  flex-direction: column;
  gap: 6px;
  flex-shrink: 0;
}
.ghost-danger {
  background: rgba(239, 68, 68, 0.1);
  color: #fca5a5;
  border: 1px solid rgba(239, 68, 68, 0.32);
}
.ghost-danger:hover {
  background: rgba(239, 68, 68, 0.22);
  color: #fff;
}
.tb-modal-mask {
  position: fixed;
  inset: 0;
  z-index: 990;
  background: rgba(0, 0, 0, 0.72);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
}
.tb-modal {
  width: 100%;
  max-width: 480px;
  background: var(--card-solid, #111827);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 20px;
  box-shadow: 0 24px 64px rgba(0, 0, 0, 0.55);
}
.tb-opt-box {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 12px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.03);
  border: 1px solid var(--border);
  cursor: pointer;
}
.tb-opt-box input {
  margin-top: 3px;
  width: 16px;
  height: 16px;
  accent-color: #ef4444;
}
.tb-thumb.clickable {
  cursor: zoom-in;
}
.tb-lightbox {
  position: fixed;
  inset: 0;
  z-index: 999;
  background: rgba(0, 0, 0, 0.88);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 24px;
}
.tb-lightbox img {
  max-width: min(92vw, 720px);
  max-height: 84vh;
  object-fit: contain;
  border-radius: 12px;
  box-shadow: 0 20px 60px rgba(0, 0, 0, 0.6);
}
.tb-lightbox-cap {
  color: #e2e8f0;
  font-size: 14px;
}
@media (max-width: 640px) {
  .tb-grid {
    grid-template-columns: 1fr;
  }
}
</style>
