<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { vlApi } from '../api/client'
import { useAppStore } from '../stores/app'
import { spaceLabel, spaceToAdultMode, type CollectionSummary, type SmartPlaylistSummary } from '../types/vl'

const store = useAppStore()
const router = useRouter()
const isAv = computed(() => store.currentSpace === 'av')

const loading = ref(false)
const collections = ref<CollectionSummary[]>([])
const smartPlaylists = ref<SmartPlaylistSummary[]>([])
const templates = ref<any[]>([])
const creating = ref(false)

// 智能片单名称 / 简介 / 归属筛选（1:1 复原旧版）
const spSearchName = ref('')
const spSearchDesc = ref('')
const spAssignFilter = ref('__all')

const filteredSmartPlaylists = computed(() => {
  const nq = spSearchName.value.trim().toLowerCase()
  const dq = spSearchDesc.value.trim().toLowerCase()
  const af = spAssignFilter.value
  return smartPlaylists.value.filter((sp: any) => {
    if (nq && !String(sp.name || '').toLowerCase().includes(nq)) return false
    if (dq && !`${sp.desc || ''} ${sp.description || ''} ${sp.rule_summary || ''}`.toLowerCase().includes(dq)) return false
    if (af !== '__all') {
      const assigned = String(sp.container_key || sp.assignment || '')
      if (assigned !== af) return false
    }
    return true
  })
})

// 自定义片单新建 & 重命名
const form = reactive({
  name: '',
  description: '',
})
const renamingId = ref<string | null>(null)
const renameDraft = reactive({ name: '', description: '' })

// 豆瓣 / IMDb / 文本批量导入
const importBusy = ref(false)
const importUrl = ref('')
const importText = ref('')
const importColName = ref('')
const importTextColName = ref('')

// 智能片单可视化规则编辑器
const showSmartEditor = ref(false)
const editingSmartId = ref<string | null>(null)
const smartBusy = ref(false)
const previewCount = ref<number | null>(null)
const smartForm = reactive({
  name: '',
  desc: '',
  map_to_emby: true,
  media_type: '',
  category: '',
  region: '',
  genre: '',
  year_from: '' as string | number,
  year_to: '' as string | number,
  min_rating: '' as string | number,
  min_personal_rating: '' as string | number,
  played: '',
  favorite: false,
  rewatch_worthy: false,
  owned_only: false,
  sort_by: 'rating',
  limit: 80,
})

function buildSmartRule(): Record<string, any> {
  const rule: Record<string, any> = {}
  if (smartForm.media_type) rule.media_type = smartForm.media_type
  if (smartForm.category.trim()) rule.categories = smartForm.category.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
  if (smartForm.region.trim()) rule.regions = smartForm.region.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
  if (smartForm.genre.trim()) rule.genres = smartForm.genre.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
  if (smartForm.year_from) rule.year_min = Number(smartForm.year_from)
  if (smartForm.year_to) rule.year_max = Number(smartForm.year_to)
  if (smartForm.min_rating) rule.min_rating = Number(smartForm.min_rating)
  if (smartForm.min_personal_rating) rule.min_personal_rating = Number(smartForm.min_personal_rating)
  if (smartForm.played) rule.played = smartForm.played
  if (smartForm.favorite) rule.favorite_only = true
  if (smartForm.rewatch_worthy) rule.rewatch_only = true
  if (smartForm.owned_only) rule.owned_only = true
  if (smartForm.sort_by) rule.sort_by = smartForm.sort_by
  if (smartForm.limit) rule.limit = Number(smartForm.limit)
  return rule
}

function resetSmartForm() {
  editingSmartId.value = null
  previewCount.value = null
  smartForm.name = ''
  smartForm.desc = ''
  smartForm.map_to_emby = true
  smartForm.media_type = ''
  smartForm.category = ''
  smartForm.region = ''
  smartForm.genre = ''
  smartForm.year_from = ''
  smartForm.year_to = ''
  smartForm.min_rating = ''
  smartForm.min_personal_rating = ''
  smartForm.played = ''
  smartForm.favorite = false
  smartForm.rewatch_worthy = false
  smartForm.owned_only = false
  smartForm.sort_by = isAv.value ? 'personal_rating' : 'rating'
  smartForm.limit = 80
}

function openEditSmart(sp: any) {
  resetSmartForm()
  showSmartEditor.value = true
  editingSmartId.value = sp.id
  smartForm.name = sp.name || ''
  smartForm.desc = sp.desc || sp.description || ''
  smartForm.map_to_emby = sp.map_to_emby !== false
  const r = sp.rule || {}
  smartForm.media_type = r.media_type || ''
  smartForm.category = Array.isArray(r.categories) ? r.categories.join(',') : r.category || ''
  smartForm.region = Array.isArray(r.regions) ? r.regions.join(',') : r.region || ''
  smartForm.genre = Array.isArray(r.genres) ? r.genres.join(',') : r.genre || ''
  smartForm.year_from = r.year_min || ''
  smartForm.year_to = r.year_max || ''
  smartForm.min_rating = r.min_rating || ''
  smartForm.min_personal_rating = r.min_personal_rating || ''
  smartForm.played = r.played || ''
  smartForm.favorite = Boolean(r.favorite_only)
  smartForm.rewatch_worthy = Boolean(r.rewatch_only)
  smartForm.owned_only = Boolean(r.owned_only)
  smartForm.sort_by = r.sort_by || 'rating'
  smartForm.limit = Number(r.limit || 80)
}

async function onPreviewSmart() {
  smartBusy.value = true
  try {
    const res = await vlApi.previewSmartPlaylist(buildSmartRule())
    previewCount.value = res.total ?? res.items?.length ?? 0
    store.toast(`规则实时预览命中 ${previewCount.value} 部作品`)
  } catch (err: any) {
    store.toast(err?.message || '规则预览失败', 'error')
  } finally {
    smartBusy.value = false
  }
}

async function onSaveSmart() {
  if (!smartForm.name.trim()) {
    store.toast('请输入智能片单名称', 'error')
    return
  }
  smartBusy.value = true
  try {
    const payload = {
      name: smartForm.name.trim(),
      desc: smartForm.desc.trim(),
      rule: buildSmartRule(),
      map_to_emby: smartForm.map_to_emby,
    }
    if (editingSmartId.value) {
      await vlApi.updateSmartPlaylist(editingSmartId.value, payload)
      store.toast(`已更新智能片单：${payload.name}`)
    } else {
      await vlApi.createSmartPlaylist(payload)
      store.toast(`已创建智能片单：${payload.name}`)
    }
    showSmartEditor.value = false
    resetSmartForm()
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '保存智能片单失败', 'error')
  } finally {
    smartBusy.value = false
  }
}

async function onEnableTemplate(tpl: any) {
  smartBusy.value = true
  try {
    await vlApi.createSmartPlaylist({
      name: tpl.name,
      desc: tpl.desc || tpl.description || '',
      rule: tpl.rule || {},
      map_to_emby: true,
      template_key: tpl.key || tpl.template_key || '',
    })
    store.toast(`已一键启用智能片单模板：${tpl.name}`)
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '启用模板失败', 'error')
  } finally {
    smartBusy.value = false
  }
}

async function onDeleteSmart(sp: SmartPlaylistSummary) {
  if (!window.confirm(`确定删除智能片单「${sp.name}」吗？`)) return
  try {
    await vlApi.deleteSmartPlaylist(sp.id)
    store.toast(`已删除智能片单：${sp.name}`)
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '删除智能片单失败', 'error')
  }
}

async function onImportUrl() {
  if (!importUrl.value.trim()) {
    store.toast('请输入豆瓣 / IMDb / Trakt 片单链接', 'error')
    return
  }
  importBusy.value = true
  try {
    const res = await vlApi.importUrlList(importUrl.value.trim(), importColName.value.trim())
    store.toast(`链接导入完成：收录 ${res.added ?? res.total ?? 0} 部作品`)
    importUrl.value = ''
    importColName.value = ''
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '链接导入失败', 'error')
  } finally {
    importBusy.value = false
  }
}

async function onImportText() {
  if (!importText.value.trim()) {
    store.toast('请输入片名清单（每行一部）', 'error')
    return
  }
  importBusy.value = true
  try {
    const res = await vlApi.importTextList(importText.value, importTextColName.value.trim())
    store.toast(`文本批量收录完成：匹配 ${res.added ?? res.total ?? 0} 部`)
    importText.value = ''
    importTextColName.value = ''
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '文本收录失败', 'error')
  } finally {
    importBusy.value = false
  }
}

const colsSpaceCache: Record<string, { collections: CollectionSummary[]; smartPlaylists: SmartPlaylistSummary[]; templates: any[] }> = {}
let colsSeq = 0

async function loadAll() {
  const sp = store.currentSpace
  const seq = ++colsSeq
  const cached = colsSpaceCache[sp]
  if (cached) {
    collections.value = cached.collections
    smartPlaylists.value = cached.smartPlaylists
    templates.value = cached.templates
    loading.value = false
  } else {
    loading.value = true
  }
  try {
    const [cols, sps, tpls] = await Promise.all([
      vlApi.listCollections(sp),
      vlApi.listSmartPlaylists(sp),
      vlApi.listSmartPlaylistTemplates(sp).catch(() => []),
    ])
    const cleanCols = Array.isArray(cols) ? cols : []
    const cleanSps = Array.isArray(sps) ? sps : sps.items || []
    const cleanTpls = Array.isArray(tpls) ? tpls : (tpls as any)?.templates || (tpls as any)?.items || []
    colsSpaceCache[sp] = { collections: cleanCols, smartPlaylists: cleanSps, templates: cleanTpls }
    if (seq !== colsSeq || store.currentSpace !== sp) return
    collections.value = cleanCols
    smartPlaylists.value = cleanSps
    templates.value = cleanTpls
  } catch (err: any) {
    if (seq === colsSeq && !cached) store.toast(err?.message || '读取片单失败', 'error')
  } finally {
    if (seq === colsSeq) loading.value = false
  }
}

async function onCreate() {
  if (!form.name.trim()) {
    store.toast('请输入片单名称', 'error')
    return
  }
  creating.value = true
  try {
    await vlApi.createCollection({ name: form.name.trim(), description: form.description.trim() })
    store.toast(`已创建片单：${form.name.trim()}`)
    form.name = ''
    form.description = ''
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '创建片单失败', 'error')
  } finally {
    creating.value = false
  }
}

function startRename(c: CollectionSummary) {
  renamingId.value = c.collection_id
  renameDraft.name = c.name
  renameDraft.description = c.description || ''
}

async function onSaveRename(collectionId: string) {
  if (!renameDraft.name.trim()) return
  try {
    await vlApi.renameCollection(collectionId, {
      name: renameDraft.name.trim(),
      description: renameDraft.description.trim(),
    })
    store.toast('已更新片单名称与简介')
    renamingId.value = null
    await loadAll()
  } catch (err: any) {
    store.toast(err?.message || '重命名失败', 'error')
  }
}

async function onDelete(c: CollectionSummary) {
  if (!window.confirm(`确定删除片单「${c.name}」吗？（不会删除里面的作品）`)) return
  try {
    await vlApi.deleteCollection(c.collection_id)
    store.toast(`已删除片单：${c.name}`)
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '删除片单失败', 'error')
  }
}

function coversOf(x: any): string[] {
  const c = x?.covers || x?.cover_urls || []
  const arr = Array.isArray(c) ? c.filter(Boolean) : []
  if (arr.length) return arr.slice(0, 4)
  const one = x?.poster_url || x?.cover_url
  return one ? [one] : []
}

// 片单拖动排序（智能 + 自定义，持久化到后端，刷新/播放器同序）
const dragKind = ref<'smart' | 'custom' | ''>('')
const dragId = ref('')
const dragOverId = ref('')
function onDragStart(kind: 'smart' | 'custom', id: string, ev: DragEvent) {
  dragKind.value = kind
  dragId.value = id
  if (ev.dataTransfer) {
    ev.dataTransfer.effectAllowed = 'move'
    ev.dataTransfer.setData('text/plain', id)
  }
}
function onDragOver(kind: 'smart' | 'custom', id: string, ev: DragEvent) {
  if (dragKind.value !== kind || !dragId.value || dragId.value === id) return
  ev.preventDefault()
  dragOverId.value = id
}
async function persistBoxsetsOrder(kind: 'smart' | 'custom', orderedIds: string[]) {
  // 与 Vidora「我的片单」共用同一排序：只替换本类子序列，其余片单位置不动
  const prefix = kind === 'smart' ? 'uspl_' : ''
  const mine = orderedIds.map((id) => (kind === 'smart' ? `${prefix}${id}` : id))
  let merged = mine
  try {
    const cur = await vlApi.getBoxsetsOrder(store.currentSpace)
    const existing = (cur.items || []).map((it) => it.id)
    const mineSet = new Set(mine)
    let i = 0
    merged = existing.map((id) => (mineSet.has(id) ? mine[i++] : id))
    while (i < mine.length) merged.push(mine[i++])
  } catch { /* 取不到现序时按本类顺序保存 */ }
  await vlApi.reorderCollections({ order: merged, adult_mode: spaceToAdultMode(store.currentSpace) })
}
async function onDrop(kind: 'smart' | 'custom', targetId: string, ev: DragEvent) {
  ev.preventDefault()
  const srcId = dragId.value
  dragOverId.value = ''
  if (dragKind.value !== kind || !srcId || srcId === targetId) return
  try {
    if (kind === 'custom') {
      const arr = [...collections.value]
      const from = arr.findIndex((c) => c.collection_id === srcId)
      const to = arr.findIndex((c) => c.collection_id === targetId)
      if (from < 0 || to < 0) return
      const [moved] = arr.splice(from, 1)
      arr.splice(to, 0, moved)
      collections.value = arr
      await persistBoxsetsOrder('custom', arr.map((c: any) => c.emby_id || `col_${String(c.collection_id).replace(/-/g, '')}`))
    } else {
      const arr = [...smartPlaylists.value]
      const from = arr.findIndex((sp) => sp.id === srcId)
      const to = arr.findIndex((sp) => sp.id === targetId)
      if (from < 0 || to < 0) return
      const [moved] = arr.splice(from, 1)
      arr.splice(to, 0, moved)
      smartPlaylists.value = arr
      await vlApi.reorderSmartPlaylists(arr.map((sp) => sp.id))
      await persistBoxsetsOrder('smart', arr.map((sp) => sp.id))
    }
    store.toast('片单顺序已保存')
  } catch (err: any) {
    store.toast(err?.message || '保存片单顺序失败', 'error')
    await loadAll()
  } finally {
    dragKind.value = ''
    dragId.value = ''
  }
}
function onDragEnd() {
  dragKind.value = ''
  dragId.value = ''
  dragOverId.value = ''
}

watch(
  () => store.currentSpace,
  () => {
    loadAll()
  },
)

onMounted(loadAll)
</script>

<template>
  <div>
    <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:16px;flex-wrap:wrap">
      <div>
        <h1 style="margin:0 0 4px;font-size:22px">{{ isAv ? '我的片单' : '我的片单与外部导入' }}</h1>
        <div class="note">
          {{ isAv ? 'AV 独立域专属片单 · 支持智能规则与手动自定义片单，严格与影视空间隔离' : '「我的片单」含智能规则与手动自定义片单 · 可给片单设归属、同时在其他合集显示 · 支持豆瓣主页 RSS、豆列、IMDb、Trakt 与 AI 文本片单' }}
        </div>
      </div>
      <button type="button" class="btn sm" @click="resetSmartForm(); showSmartEditor = !showSmartEditor">
        {{ showSmartEditor ? '收起规则编辑器' : '+ 新建智能规则片单' }}
      </button>
    </div>

    <!-- 智能片单可视化规则编辑器 -->
    <div v-if="showSmartEditor" class="card" style="border-left:3px solid rgba(167,139,250,.75)">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px;flex-wrap:wrap">
        <h2 class="card-title" style="margin:0">{{ editingSmartId ? '编辑智能规则片单' : '创建智能规则片单' }}</h2>
        <div style="display:flex;gap:8px;align-items:center">
          <span v-if="previewCount !== null" class="pill purple">当前命中 {{ previewCount }} 部</span>
          <button type="button" class="btn ghost sm" :disabled="smartBusy" @click="onPreviewSmart">实时预览命中数</button>
          <button type="button" class="btn sm" :disabled="smartBusy" @click="onSaveSmart">保存智能片单</button>
        </div>
      </div>
      <div class="bento-3" style="gap:8px;margin-bottom:8px">
        <input v-model="smartForm.name" class="input" placeholder="片单名称" />
        <input v-model="smartForm.desc" class="input" placeholder="简介说明（可选）" />
        <select v-if="!isAv" v-model="smartForm.media_type" class="select">
          <option value="">形态：全部（电影 + 剧集）</option>
          <option value="movie">仅电影</option>
          <option value="tv">仅剧集</option>
        </select>
        <input v-model="smartForm.category" class="input" :placeholder="isAv ? '分类（逗号分隔，如：有码,无码流出,FC2）' : '分类（逗号分隔，如：电影,动漫）'" />
        <input v-if="!isAv" v-model="smartForm.region" class="input" placeholder="地区（逗号分隔，如：港台,日本）" />
        <input v-model="smartForm.genre" class="input" :placeholder="isAv ? '标签（逗号分隔，如：中文字幕,单体作品）' : '题材（逗号分隔，如：悬疑,科幻）'" />
        <input v-model="smartForm.year_from" type="number" class="input" placeholder="起始年份" />
        <input v-model="smartForm.year_to" type="number" class="input" placeholder="截止年份" />
        <input v-if="!isAv" v-model="smartForm.min_rating" type="number" step="0.1" class="input" placeholder="最低公评（如 8.0）" />
        <input v-model="smartForm.min_personal_rating" type="number" min="1" max="10" class="input" placeholder="最低个人评分（1-10）" />
        <select v-model="smartForm.played" class="select">
          <option value="">观看状态：不限</option>
          <option value="played">仅已看</option>
          <option value="unplayed">仅未看</option>
        </select>
        <div style="display:flex;gap:6px">
          <select v-model="smartForm.sort_by" class="select" style="flex:1">
            <option v-if="!isAv" value="rating">按公评排序</option>
            <option value="personal_rating">按个人评分</option>
            <option value="year">{{ isAv ? '按发行年份' : '按年份倒序' }}</option>
            <option value="added">按最近入库</option>
          </select>
          <input v-model.number="smartForm.limit" type="number" min="10" max="500" class="input" style="width:76px" />
        </div>
      </div>
      <div style="display:flex;gap:16px;flex-wrap:wrap;font-size:13px">
        <label style="display:flex;align-items:center;gap:5px;cursor:pointer"><input v-model="smartForm.favorite" type="checkbox" /><span>仅已收藏</span></label>
        <label style="display:flex;align-items:center;gap:5px;cursor:pointer"><input v-model="smartForm.rewatch_worthy" type="checkbox" /><span>仅百看不厌</span></label>
        <label style="display:flex;align-items:center;gap:5px;cursor:pointer"><input v-model="smartForm.owned_only" type="checkbox" /><span>仅已入库可播</span></label>
        <label style="display:flex;align-items:center;gap:5px;cursor:pointer"><input v-model="smartForm.map_to_emby" type="checkbox" /><span>1:1 映射进 Vidora / Emby</span></label>
      </div>
    </div>

    <!-- 旧版样式：智能片单推荐模板（海报拼图横卡） -->
    <div v-if="templates.length > 0" class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:10px">
        <h2 class="card-title" style="margin:0">智能片单推荐模板（按你的片库实时算命中数 · 一键启用或改参数）</h2>
        <span class="note">原 11 个固定冗余合集已全部迁移至此，按需开启不占屏</span>
      </div>
      <div class="tpl-grid">
        <div v-for="tpl in templates" :key="tpl.key || tpl.name" class="tpl-card" :class="{ 'is-on': tpl.enabled }">
          <div class="pl-poster" :class="{ one: coversOf(tpl).length <= 1 }">
            <template v-if="coversOf(tpl).length"><img v-for="(u, i) in coversOf(tpl)" :key="i" :src="u" alt="" loading="lazy" /></template>
            <div v-else class="pl-empty">片单</div>
          </div>
          <div class="pl-body">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
              <div class="pl-title">{{ tpl.name }}</div>
              <span v-if="tpl.count !== undefined" class="pill blue pl-count">{{ tpl.count }} 部</span>
            </div>
            <div class="note" style="font-size:12px">{{ tpl.tagline || tpl.desc || tpl.description || '动态规则模板' }}</div>
            <div v-if="tpl.samples?.length" class="note" style="font-size:11px;opacity:.72;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{{ tpl.samples.join(' · ') }}</div>
            <div class="pl-actions">
              <span v-if="tpl.enabled" class="note" style="color:#34d399;font-size:12px;font-weight:600;padding:4px 0">✓ 已启用</span>
              <button v-else type="button" class="btn sm" :disabled="smartBusy" @click="onEnableTemplate(tpl)">一键启用</button>
              <button type="button" class="btn ghost sm" @click="openEditSmart(tpl)">改参数后启用</button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div class="bento-2 col-parallel">
    <!-- ② 我的智能规则片单（带名称/简介/归属筛选） -->
    <div class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px">
        <h2 class="card-title" style="margin:0">我的智能规则片单（动态归集 · 可调参数 · 可映射 Vidora）</h2>
        <span class="note">共 {{ filteredSmartPlaylists.length }} / {{ smartPlaylists.length }} 个</span>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px">
        <input v-model="spSearchName" class="input" placeholder="搜索智能片单名称…" style="flex:1 1 160px" />
        <input v-model="spSearchDesc" class="input" placeholder="搜索简介 / 规则说明…" style="flex:1 1 160px" />
        <select v-model="spAssignFilter" class="select">
          <option value="__all">全部归属</option>
          <option value="">仅我的片单</option>
          <template v-if="!isAv">
            <option value="chinese_movies">华语电影</option>
            <option value="foreign_movies">外语电影</option>
            <option value="subs">订阅中心</option>
            <option value="calendar">播出日历</option>
            <option value="midnight">午夜剧场</option>
          </template>
        </select>
      </div>
      <div v-if="loading && !filteredSmartPlaylists.length" class="note">加载中…</div>
      <div v-else-if="filteredSmartPlaylists.length === 0" class="note">暂无匹配的智能规则片单。</div>
      <div v-else class="sp-grid">
        <div
          v-for="sp in filteredSmartPlaylists"
          :key="sp.id"
          class="sp-card"
          :class="{ dragging: dragKind === 'smart' && dragId === sp.id, 'drag-over': dragKind === 'smart' && dragOverId === sp.id }"
          :draggable="!spSearchName && !spSearchDesc && spAssignFilter === '__all'"
          title="拖动排序"
          @dragstart="onDragStart('smart', sp.id, $event)"
          @dragover="onDragOver('smart', sp.id, $event)"
          @drop="onDrop('smart', sp.id, $event)"
          @dragend="onDragEnd"
        >
          <div class="pl-poster" :class="{ one: coversOf(sp).length <= 1 }">
            <template v-if="coversOf(sp).length"><img v-for="(u, i) in coversOf(sp)" :key="i" :src="u" alt="" loading="lazy" /></template>
            <div v-else class="pl-empty">片单</div>
          </div>
          <div class="pl-body">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
              <div class="pl-title">⚡ {{ sp.name }}</div>
              <span class="pill blue pl-count">{{ sp.count }} 部</span>
            </div>
            <div class="note" style="font-size:12px">{{ sp.rule_summary || sp.description || (sp as any).desc || '动态智能规则' }}</div>
            <div v-if="(sp as any).samples?.length" class="note" style="font-size:11.5px;opacity:.8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">命中样例：{{ (sp as any).samples.join(' / ') }}</div>
            <div class="pl-actions">
              <button type="button" class="btn ghost sm" @click="router.push({ path: '/library', query: { smart: sp.id } })">打开</button>
              <button type="button" class="btn ghost sm" @click="openEditSmart(sp)">调参数</button>
              <button type="button" class="btn danger sm" style="margin-left:auto" @click="onDeleteSmart(sp)">删除</button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- ③ 我的片单（仅自定义） -->
    <div class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:12px">
        <h2 class="card-title" style="margin:0">我的片单（仅自定义 · {{ collections.length }} 个）</h2>
        <div style="display:flex;gap:7px;flex-wrap:wrap;align-items:center">
          <input v-model="form.name" class="input" :placeholder="isAv ? '新片单名称（如：专属私藏 / 经典合集）' : '新片单名称（如：港片黄金年代）'" style="width:210px" />
          <input v-model="form.description" class="input" placeholder="简介（可选）" style="width:180px" />
          <button type="button" class="btn sm" :disabled="creating" @click="onCreate">{{ creating ? '创建中…' : '+ 新建片单' }}</button>
        </div>
      </div>
      <div v-if="loading && !collections.length" class="note">加载片单中…</div>
      <div v-else-if="collections.length === 0" class="note">当前空间暂无手动片单。</div>
      <div v-else class="col-grid">
        <div
          v-for="c in collections"
          :key="c.collection_id"
          class="col-card"
          :class="{ dragging: dragKind === 'custom' && dragId === c.collection_id, 'drag-over': dragKind === 'custom' && dragOverId === c.collection_id }"
          :draggable="renamingId !== c.collection_id"
          title="拖动排序"
          @dragstart="onDragStart('custom', c.collection_id, $event)"
          @dragover="onDragOver('custom', c.collection_id, $event)"
          @drop="onDrop('custom', c.collection_id, $event)"
          @dragend="onDragEnd"
        >
          <template v-if="renamingId === c.collection_id">
            <div style="display:flex;flex-direction:column;gap:6px">
              <input v-model="renameDraft.name" class="input" />
              <input v-model="renameDraft.description" class="input" placeholder="简介" />
              <div style="display:flex;gap:6px">
                <button type="button" class="btn sm" @click="onSaveRename(c.collection_id)">保存</button>
                <button type="button" class="btn ghost sm" @click="renamingId = null">取消</button>
              </div>
            </div>
          </template>
          <template v-else>
            <div class="pl-poster" :class="{ one: coversOf(c).length <= 1 }">
              <template v-if="coversOf(c).length"><img v-for="(u, i) in coversOf(c)" :key="i" :src="u" alt="" loading="lazy" /></template>
              <div v-else class="pl-empty">片单</div>
            </div>
            <div class="pl-body">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
                <div class="pl-title">{{ c.name }}</div>
                <span class="pill blue pl-count">{{ (c as any).count ?? c.item_count ?? c.items?.length ?? 0 }} 部</span>
              </div>
              <div class="note" style="font-size:12px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden">{{ c.description || '私人虚拟片单' }}</div>
              <div class="pl-actions">
                <button type="button" class="btn ghost sm" @click="router.push({ path: '/library', query: { collection: c.collection_id } })">打开</button>
                <button type="button" class="btn ghost sm" @click="startRename(c)">改名</button>
                <button type="button" class="btn danger sm" style="margin-left:auto" @click="onDelete(c)">删除</button>
              </div>
            </div>
          </template>
        </div>
      </div>
    </div>

    </div>

    <!-- ④ 外部导入（双卡首行等高对齐：豆瓣/IMDb 链接 + 文本/AI 批量收录） -->
    <div v-if="store.isAdmin && store.currentSpace !== 'av'" class="bento-2 col-parallel">
      <div class="card import-card"><h2 class="card-title">链接一键导入（豆瓣 / IMDb / Trakt）</h2><div class="note" style="margin-bottom:10px">支持豆瓣豆列、<b>豆瓣个人主页</b>、IMDb 与 Trakt 公开片单。</div>
        <div style="display:flex;flex-direction:column;gap:8px">
          <textarea v-model="importUrl" class="textarea import-row1" rows="3" placeholder="粘贴豆瓣片单 / IMDb List / Trakt 链接…" />
          <div style="display:flex;gap:8px">
            <input v-model="importColName" class="input" placeholder="导入目标片单名（可选）" style="flex:1" />
            <button type="button" class="btn sm" :disabled="importBusy" @click="onImportUrl">开始抓取导入</button>
          </div>
        </div>
      </div>

      <div class="card import-card"><h2 class="card-title">文本 / AI 片单批量收录</h2><div class="note" style="margin-bottom:10px">粘贴清单，每行一部，自动识别年份与 ID。</div>
        <div style="display:flex;flex-direction:column;gap:8px">
          <textarea v-model="importText" class="textarea import-row1" rows="3" placeholder="每行一部片名（可附年份，例：盗梦空间 2010）…" />
          <div style="display:flex;gap:8px">
            <input v-model="importTextColName" class="input" placeholder="存入片单名（可选）" style="flex:1" />
            <button type="button" class="btn sm" :disabled="importBusy" @click="onImportText">解析收录</button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 旧版（v2.6.7）自定义片单样式 1:1 */
.tpl-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(350px,1fr));gap:12px}
.tpl-card{background:var(--card2);border:1px solid var(--border);border-radius:13px;padding:14px;display:flex;flex-direction:row;gap:14px;transition:border-color .15s}
.tpl-card:hover{border-color:var(--border-hi)}
.tpl-card.is-on{border-color:rgba(52,211,153,.38);background:rgba(52,211,153,.04)}
.sp-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:12px}
.sp-card{background:var(--card2);border:1px solid var(--border);border-radius:13px;padding:14px;display:flex;flex-direction:row;gap:14px;transition:border-color .15s}
.sp-card:hover{border-color:var(--border-hi)}
.col-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:18px}
.col-card{background:var(--card2);border:1px solid var(--border);border-radius:14px;overflow:hidden;display:flex;flex-direction:row;gap:14px;padding:14px;transition:border-color .16s,transform .16s}
.col-card:hover{border-color:var(--border-hi);transform:translateY(-2px)}
.pl-poster{width:92px;aspect-ratio:2/3;flex-shrink:0;border-radius:10px;overflow:hidden;background:#0b0f17;display:grid;grid-template-columns:1fr 1fr;grid-template-rows:1fr 1fr;gap:2px;align-self:flex-start}
.pl-poster.one{grid-template-columns:1fr;grid-template-rows:1fr}
.pl-poster img{width:100%;height:100%;object-fit:cover;display:block;min-height:0}
.pl-poster .pl-empty{grid-column:1/-1;grid-row:1/-1;display:flex;align-items:center;justify-content:center;color:var(--muted);font-size:12px;background:linear-gradient(135deg,rgba(96,165,250,.18),rgba(167,139,250,.18))}
.pl-body{flex:1;min-width:0;display:flex;flex-direction:column;gap:6px}
.pl-title{font-weight:700;font-size:14px;color:var(--text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pl-count{flex-shrink:0;background:rgba(96,165,250,.15);color:#93c5fd}
.pl-actions{display:flex;gap:6px;align-items:center;margin-top:auto;padding-top:4px;flex-wrap:wrap}
.col-parallel{align-items:stretch;margin-bottom:14px}
.col-parallel>.card{height:100%;margin-bottom:0;box-sizing:border-box}
.sp-card,.col-card,.tpl-card{height:100%;box-sizing:border-box}
.sp-card[draggable="true"],.col-card[draggable="true"]{cursor:grab}
.sp-card.dragging,.col-card.dragging{opacity:.45}
.sp-card.drag-over,.col-card.drag-over{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.import-row1{height:76px;min-height:76px;resize:none}
</style>
