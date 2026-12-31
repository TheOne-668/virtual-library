<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { vlApi } from '../../api/client'
import { useBtnFeedback } from '../../composables/useBtnFeedback'
import { useAppStore } from '../../stores/app'
import { spaceLabel, spaceToAdultMode, type Space } from '../../types/vl'

// 按空间分桶的客户端 SWR 缓存（跨路由切回与切模式 0ms 秒显，后台静默刷新）
interface SpaceMappingCacheEntry {
  vRes?: any
  sRes?: any
}
const mappingSpaceCache: Partial<Record<Space, SpaceMappingCacheEntry>> = {}
let mappingPrefetchedFor = ''

const store = useAppStore()
const fb = useBtnFeedback()
const loading = ref(false)
const loadingSub = ref(false)
const saving = ref(false)
const savingSub = ref(false)
const mainDirty = ref(false)
const subDirty = ref(false)
let loadSeq = 0

interface MainViewItem {
  name: string
  original_name?: string
  display_name?: string
  rename_key: string
  group?: string
  count?: number
  sub_count?: number
  visible: boolean
  is_promoted?: boolean
  promoted_id?: string
  display_mode?: string // 'flat' | 'boxsets'
  supports_dual_mode?: boolean
  sublist_key?: string
  is_renamed?: boolean
}

interface SublistItem {
  id: string
  name: string
  original_name?: string
  display_name?: string
  is_renamed?: boolean
  kind?: string
  count?: number
  visible: boolean
  promoted?: boolean
  can_promote?: boolean
  auto_hidden?: boolean
}

interface SublistContainer {
  key: string
  name: string
  desc?: string
  active: boolean
  visible: boolean
  count: number
  items: SublistItem[]
}

const granularity = ref<'fine' | 'coarse'>('fine')
const mainItems = ref<MainViewItem[]>([])
const displayModes = ref<Record<string, string>>({})
const containers = ref<SublistContainer[]>([])
const activeSubKey = ref<string>('')
const renamingKey = ref<string | null>(null)
const renamingSubId = ref<string | null>(null)

// 整行拖拽状态（主映射 + 子列表）
const dragMainIdx = ref(-1)
const dragOverMainIdx = ref(-1)
const dragSubIdx = ref(-1)
const dragOverSubIdx = ref(-1)

const activeContainer = computed(() =>
  containers.value.find((c) => c.key === activeSubKey.value) || containers.value[0] || null,
)
const previewVisibleItems = computed(() => mainItems.value.filter((it) => it.visible))

function isBoxMode(it: MainViewItem): boolean {
  return (displayModes.value[it.name] || it.display_mode) === 'boxsets'
}

function itemCountLabel(it: MainViewItem): string {
  const isBox = isBoxMode(it)
  if (isBox && (it.sub_count || 0) > 0) {
    if (it.name === '自定义片单') return `${it.sub_count} 个子片单`
    return `${it.sub_count} 组 · ${it.count ?? 0} 部`
  }
  return `${it.count ?? 0} 部`
}

function subKindLabel(kind?: string): string {
  if (kind === 'custom') return '我的片单'
  if (kind === 'smart_rule') return '智能规则片单'
  if (kind === 'sublist') return '子片单'
  return '智能情景合集'
}

function applyViewsData(vRes: any) {
  granularity.value = vRes?.granularity === 'coarse' ? 'coarse' : 'fine'
  displayModes.value = { ...(vRes?.display_modes || {}) }
  mainItems.value = (vRes?.items || []).map((x: any) => ({
    ...x,
    rename_key: x.rename_key || x.promoted_id || x.name,
    display_name: x.display_name || x.name,
    visible: x.visible !== false,
  }))
  mainDirty.value = false
  renamingKey.value = null
}

function applySublistsData(sRes: any) {
  containers.value = (sRes?.containers || []).map((c: any) => ({
    ...c,
    items: (c.items || []).map((it: any) => ({
      ...it,
      original_name: it.original_name || it.name,
      display_name: it.display_name || it.name,
    })),
  }))
  if (containers.value.length > 0 && !containers.value.some((c) => c.key === activeSubKey.value)) {
    activeSubKey.value = containers.value[0].key
  }
  subDirty.value = false
  renamingSubId.value = null
}

function prefetchOtherSpaces(currentSp: Space) {
  const key = `${currentSp}:${store.allowedSpaces.join(',')}`
  if (mappingPrefetchedFor === key) return
  mappingPrefetchedFor = key
  const others = store.allowedSpaces.filter((sp) => sp !== currentSp)
  if (!others.length) return
  window.setTimeout(() => {
    for (const sp of others) {
      if (mappingSpaceCache[sp]?.vRes && mappingSpaceCache[sp]?.sRes) continue
      void vlApi
        .getEmbyViews(sp)
        .then((vRes) => {
          mappingSpaceCache[sp] = { ...(mappingSpaceCache[sp] || {}), vRes }
          return vlApi.getMappingSublists(sp).catch(() => null)
        })
        .then((sRes) => {
          if (sRes) mappingSpaceCache[sp] = { ...(mappingSpaceCache[sp] || {}), sRes }
        })
        .catch(() => {})
    }
  }, 450)
}

async function loadAll(forceFresh = false) {
  const sp = store.currentSpace
  const seq = ++loadSeq
  const cached = !forceFresh ? mappingSpaceCache[sp] : undefined

  // SWR 瞬切：有缓存立即渲染，不清空不白屏
  if (cached?.vRes) {
    applyViewsData(cached.vRes)
    loading.value = false
  } else {
    loading.value = true
  }
  if (cached?.sRes) {
    applySublistsData(cached.sRes)
    loadingSub.value = false
  } else {
    loadingSub.value = true
  }

  // 主映射与子片单解耦并行：主映射先返回先渲染，不再被子片单阻塞
  const pViews = vlApi
    .getEmbyViews(sp)
    .then((vRes) => {
      mappingSpaceCache[sp] = { ...(mappingSpaceCache[sp] || {}), vRes }
      if (seq === loadSeq && store.currentSpace === sp && !mainDirty.value) {
        applyViewsData(vRes)
      }
    })
    .catch((err: any) => {
      if (seq === loadSeq && store.currentSpace === sp && !cached?.vRes) {
        store.toast(err?.message || '读取映射设置失败', 'error')
      }
    })
    .finally(() => {
      if (seq === loadSeq) loading.value = false
    })

  const pSubs = vlApi
    .getMappingSublists(sp)
    .then((sRes) => {
      mappingSpaceCache[sp] = { ...(mappingSpaceCache[sp] || {}), sRes }
      if (seq === loadSeq && store.currentSpace === sp && !subDirty.value) {
        applySublistsData(sRes)
      }
    })
    .catch(() => {
      if (seq === loadSeq && store.currentSpace === sp && !cached?.sRes) {
        applySublistsData({ containers: [] })
      }
    })
    .finally(() => {
      if (seq === loadSeq) loadingSub.value = false
    })

  await Promise.all([pViews, pSubs])
  if (seq === loadSeq && store.currentSpace === sp) {
    prefetchOtherSpaces(sp)
  }
}

function setDisplayMode(it: MainViewItem, mode: 'flat' | 'boxsets') {
  displayModes.value = { ...displayModes.value, [it.name]: mode }
  it.display_mode = mode
  mainDirty.value = true
}

function isInteractiveTarget(ev: DragEvent): boolean {
  const el = ev.target as HTMLElement | null
  return Boolean(el?.closest('input,button,select,textarea,label,a'))
}

function onMainDragStart(ev: DragEvent, idx: number) {
  if (isInteractiveTarget(ev)) {
    ev.preventDefault()
    return
  }
  dragMainIdx.value = idx
  if (ev.dataTransfer) {
    ev.dataTransfer.effectAllowed = 'move'
    ev.dataTransfer.setData('text/plain', String(idx))
  }
}
function onMainDragOver(ev: DragEvent, idx: number) {
  ev.preventDefault()
  if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move'
  dragOverMainIdx.value = idx
}
function onMainDrop(ev: DragEvent, targetIdx: number) {
  const raw = ev.dataTransfer?.getData('text/plain')
  const from = dragMainIdx.value >= 0 ? dragMainIdx.value : raw ? Number(raw) : -1
  dragMainIdx.value = -1
  dragOverMainIdx.value = -1
  if (from < 0 || !Number.isFinite(from) || from === targetIdx) return
  const arr = [...mainItems.value]
  const [picked] = arr.splice(from, 1)
  arr.splice(targetIdx, 0, picked)
  mainItems.value = arr
  mainDirty.value = true
}

function onSubDragStart(ev: DragEvent, idx: number) {
  if (isInteractiveTarget(ev)) {
    ev.preventDefault()
    return
  }
  dragSubIdx.value = idx
  if (ev.dataTransfer) {
    ev.dataTransfer.effectAllowed = 'move'
    ev.dataTransfer.setData('text/plain', String(idx))
  }
}
function onSubDragOver(ev: DragEvent, idx: number) {
  ev.preventDefault()
  if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move'
  dragOverSubIdx.value = idx
}
function onSubDrop(ev: DragEvent, targetIdx: number) {
  const c = activeContainer.value
  const raw = ev.dataTransfer?.getData('text/plain')
  const from = dragSubIdx.value >= 0 ? dragSubIdx.value : raw ? Number(raw) : -1
  dragSubIdx.value = -1
  dragOverSubIdx.value = -1
  if (!c || from < 0 || !Number.isFinite(from) || from === targetIdx) return
  const arr = [...c.items]
  const [picked] = arr.splice(from, 1)
  arr.splice(targetIdx, 0, picked)
  c.items = arr
  subDirty.value = true
}

function jumpToSublist(sublistKey: string) {
  if (!sublistKey) return
  activeSubKey.value = sublistKey
  requestAnimationFrame(() => {
    document.getElementById('sublistCard')?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  })
}

function sortMainBySidebar() {
  const weight: Record<string, number> = { 追看: 1, 我的: 2, 订阅中心: 3, 自定义片单: 4 }
  mainItems.value = [...mainItems.value].sort((a, b) => {
    const wa = weight[a.name] ?? (a.is_promoted ? 50 : 20)
    const wb = weight[b.name] ?? (b.is_promoted ? 50 : 20)
    return wa - wb
  })
  mainDirty.value = true
  store.toast('已按左侧菜单顺序重排（请点击「保存主映射设置」生效）')
}

async function onChangeGranularity() {
  await onSaveMain(false)
}

async function onSaveMain(reset = false) {
  if (reset && !window.confirm('确认重置当前空间的播放器主映射为默认排序与显隐吗？')) return
  saving.value = true
  try {
    const order = mainItems.value.map((x) => x.rename_key)
    const hidden = mainItems.value.filter((x) => !x.visible).map((x) => x.rename_key)
    const cleanNames: Record<string, string> = {}
    for (const it of mainItems.value) {
      const custom = (it.display_name || '').trim()
      if (custom && custom !== (it.original_name || it.name)) {
        cleanNames[it.rename_key] = custom
      }
    }
    await fb.run(
      reset ? 'reset-main' : 'save-main',
      () =>
        vlApi.saveEmbyViews({
          order: reset ? undefined : order,
          hidden: reset ? undefined : hidden,
          granularity: granularity.value,
          display_modes: reset ? undefined : displayModes.value,
          display_names: reset ? undefined : cleanNames,
          adult_mode: spaceToAdultMode(store.currentSpace),
          reset,
        }),
      { loadingLabel: reset ? '重置中…' : '保存中…', okLabel: reset ? '✓ 已恢复默认' : '✓ 已保存' },
    )
    store.toast(reset ? '已恢复默认映射配置' : `已保存「${spaceLabel(store.currentSpace)}」主映射设置`)
    delete mappingSpaceCache[store.currentSpace]
    await loadAll(true)
  } catch (err: any) {
    store.toast(err?.message || '保存映射设置失败', 'error')
  } finally {
    saving.value = false
  }
}

async function onSaveSublist() {
  const c = activeContainer.value
  if (!c) return
  savingSub.value = true
  try {
    const order = c.items.map((x) => x.id)
    const hidden = c.items.filter((x) => !x.visible).map((x) => x.id)
    const displayNames: Record<string, string> = {}
    for (const it of c.items) {
      const orig = (it.original_name || it.name || '').trim()
      const custom = (it.display_name || '').trim()
      // 空串或等于原名时传空串通知后端清除该项自定义名称，恢复默认原名
      displayNames[it.id] = custom && custom !== orig ? custom : ''
    }
    await fb.run(
      'save-sub',
      () => vlApi.saveMappingSublist(c.key, order, hidden, store.currentSpace, displayNames),
      {
        loadingLabel: '保存中…',
        okLabel: '✓ 已保存',
      },
    )
    store.toast(`已保存「${c.name}」子片单顺序、改名与显隐`)
    delete mappingSpaceCache[store.currentSpace]
    await loadAll(true)
  } catch (err: any) {
    store.toast(err?.message || '保存子列表失败', 'error')
  } finally {
    savingSub.value = false
  }
}

async function onTogglePromote(boxsetId: string, promoted: boolean, label: string) {
  try {
    await fb.run(`prom:${boxsetId}`, () => vlApi.togglePromoteBoxset(boxsetId, promoted, store.currentSpace), {
      loadingLabel: '处理中…',
      okLabel: promoted ? '✓ 已升主' : '✓ 已撤回',
    })
    store.toast(promoted ? `已将「${label}」升为主映射` : `已将「${label}」撤回至原合集内`)
    delete mappingSpaceCache[store.currentSpace]
    await loadAll(true)
  } catch (err: any) {
    store.toast(err?.message || '切换升主状态失败', 'error')
  }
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
    <!-- 1:1 复原旧版顶部标题与粒度下拉 -->
    <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:14px;flex-wrap:wrap;margin-bottom:16px">
      <div>
        <h1 style="margin:0 0 4px;font-size:22px">映射设置 · {{ spaceLabel(store.currentSpace) }}域</h1>
        <div class="note">
          主映射默认只有左侧一级菜单：二级收在各自一级合集内，支持整行拖动调序、显隐开关、平铺/合集双态切换与任意二级升为主映射（三空间完全独立）
        </div>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <select v-model="granularity" class="select" @change="onChangeGranularity">
          <option value="fine">分类粒度：精细主库（华语/外语/动画 · 国/日韩/欧美剧 · 国/日漫）</option>
          <option value="coarse">分类粒度：大类+地区二级（推荐 · 每大类可选平铺/合集）</option>
        </select>
        <button
          type="button"
          class="btn ghost sm"
          :class="fb.btnClass('reset-main')"
          :disabled="saving || fb.isLoading('reset-main')"
          @click="onSaveMain(true)"
        >
          {{ fb.btnText('reset-main', '恢复默认') }}
        </button>
      </div>
    </div>

    <!-- 1:1 复原 Vidora 首页实时顺序预览（.vm-preview + .vm-chip） -->
    <div class="card">
      <h2 class="card-title" style="margin-bottom:10px">Vidora 首页当前顺序预览（在 Vidora 刷新服务器即同步生效）</h2>
      <div class="vm-preview">
        <span v-for="(it, idx) in previewVisibleItems" :key="it.rename_key" class="vm-chip">
          <span style="color:var(--accent);font-weight:700">{{ idx + 1 }}</span>
          <span>{{ it.display_name || it.name }}</span>
          <span v-if="isBoxMode(it)" class="vm-tag">合集</span>
          <span v-else-if="it.is_promoted" class="vm-tag gold">片单</span>
          <span class="note" style="font-size:11px">{{ it.count ?? 0 }}</span>
        </span>
        <span v-if="previewVisibleItems.length === 0" class="note">当前所有映射库均已隐藏</span>
      </div>
    </div>

    <!-- 一、调整主映射顺序、呈现形态与显隐开关（1:1 复原整行拖拽 + 干净粗体 + 双态分段胶囊） -->
    <div class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:12px">
        <h2 class="card-title" style="margin:0">调整主映射顺序、呈现形态与显隐开关（按住任意行上下拖动）</h2>
        <div style="display:flex;align-items:center;gap:8px">
          <span v-if="mainDirty" class="pill amber">有未保存改动</span>
          <button type="button" class="btn ghost sm" @click="sortMainBySidebar">按左侧菜单排序</button>
          <button
            type="button"
            class="btn sm"
            :class="fb.btnClass('save-main')"
            :disabled="saving || fb.isLoading('save-main')"
            @click="onSaveMain(false)"
          >
            {{ fb.btnText('save-main', '保存主映射设置') }}
          </button>
        </div>
      </div>

      <div v-if="loading && !mainItems.length" class="note">加载中…</div>
      <div v-else style="display:flex;flex-direction:column;gap:8px">
        <div
          v-for="(it, idx) in mainItems"
          :key="it.rename_key"
          class="vm-row"
          :class="{
            'is-hidden': !it.visible,
            dragging: dragMainIdx === idx,
            'drag-over': dragOverMainIdx === idx,
          }"
          draggable="true"
          @dragstart="onMainDragStart($event, idx)"
          @dragover="onMainDragOver($event, idx)"
          @dragleave="dragOverMainIdx === idx && (dragOverMainIdx = -1)"
          @drop.prevent="onMainDrop($event, idx)"
          @dragend="dragMainIdx = -1; dragOverMainIdx = -1"
        >
          <div class="vm-left">
            <span class="drag-grip" title="按住上下拖动排序">⋮⋮</span>
            <span class="vm-idx">{{ idx + 1 }}</span>

            <!-- 按需改名：平时是干净粗体文字，点「改名」才原地变输入框 -->
            <template v-if="renamingKey === it.rename_key">
              <input
                v-model="it.display_name"
                class="input"
                style="height:30px;width:180px"
                :placeholder="it.original_name || it.name"
                @input="mainDirty = true"
                @keyup.enter="renamingKey = null"
                @blur="renamingKey = null"
              />
            </template>
            <template v-else>
              <strong style="font-size:14px">{{ it.display_name || it.name }}</strong>
              <span v-if="it.display_name && it.display_name !== (it.original_name || it.name)" class="note">
                (原名：{{ it.original_name || it.name }})
              </span>
            </template>

            <span v-if="it.group" class="vm-tag" :class="{ gold: it.is_promoted }">{{ it.group }}</span>
            <span class="note">{{ itemCountLabel(it) }}</span>
          </div>

          <div class="vm-right">
            <!-- 1:1 复原双态分段胶囊 [ 平铺大类 | 片单合集 ] -->
            <div v-if="it.supports_dual_mode" class="vm-mode-seg" title="切换该主映射在播放器中的呈现形态">
              <button type="button" :class="{ 'on-flat': !isBoxMode(it) }" @click="setDisplayMode(it, 'flat')">平铺大类</button>
              <button type="button" :class="{ 'on-box': isBoxMode(it) }" @click="setDisplayMode(it, 'boxsets')">片单合集</button>
            </div>
            <button
              v-if="isBoxMode(it) && it.sublist_key"
              type="button"
              class="btn ghost sm"
              title="跳转到下方编排该合集内部的子片单顺序"
              @click="jumpToSublist(it.sublist_key)"
            >
              子片单 ↓
            </button>
            <button
              v-if="it.is_promoted && it.promoted_id"
              type="button"
              class="btn ghost sm vm-btn-promote"
              title="撤回主映射，仅保留在原一级合集内"
              @click="onTogglePromote(it.promoted_id, false, it.display_name || it.name)"
            >
              撤回片单
            </button>
            <button
              type="button"
              class="btn ghost sm"
              @click="renamingKey = renamingKey === it.rename_key ? null : it.rename_key"
            >
              {{ renamingKey === it.rename_key ? '完成' : '改名' }}
            </button>
            <button
              type="button"
              class="btn ghost sm"
              :class="{ on: it.visible }"
              @click="it.visible = !it.visible; mainDirty = true"
            >
              {{ it.visible ? '显示中' : '已隐藏' }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 二、片单合集 · 内部子片单编排（整行拖拽 + 显隐 + 一键升为主映射） -->
    <div v-if="containers.length > 0 || loadingSub" id="sublistCard" class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:10px">
        <h2 class="card-title" style="margin:0">
          片单合集 · 内部子片单编排（按住拖拽调序 / 改名 / 显隐 / 升为主映射）
          <span v-if="loadingSub" class="note" style="font-weight:400;margin-left:8px">同步中…</span>
        </h2>
        <div style="display:flex;align-items:center;gap:8px">
          <span v-if="subDirty" class="pill amber">有未保存改动</span>
          <button
            type="button"
            class="btn sm"
            :class="fb.btnClass('save-sub')"
            :disabled="savingSub || fb.isLoading('save-sub')"
            @click="onSaveSublist"
          >
            {{ fb.btnText('save-sub', '保存当前合集设置') }}
          </button>
        </div>
      </div>

      <div class="sublist-tabs">
        <button
          v-for="c in containers"
          :key="c.key"
          type="button"
          class="sublist-tab"
          :class="{ on: activeSubKey === c.key, 'is-inactive': !c.active }"
          @click="activeSubKey = c.key"
        >
          <span>{{ c.name }}</span>
          <span class="st-tag">{{ c.count }}</span>
        </button>
      </div>

      <div v-if="activeContainer">
        <div v-if="activeContainer.desc" class="note" style="margin-bottom:10px">{{ activeContainer.desc }}</div>
        <div v-if="!activeContainer.items.length" class="note">该合集当前暂无子片单。</div>
        <div v-else style="display:flex;flex-direction:column;gap:8px">
          <div
            v-for="(sub, idx) in activeContainer.items"
            :key="sub.id"
            class="vm-row"
            :class="{
              'is-hidden': !sub.visible,
              dragging: dragSubIdx === idx,
              'drag-over': dragOverSubIdx === idx,
            }"
            draggable="true"
            @dragstart="onSubDragStart($event, idx)"
            @dragover="onSubDragOver($event, idx)"
            @dragleave="dragOverSubIdx === idx && (dragOverSubIdx = -1)"
            @drop.prevent="onSubDrop($event, idx)"
            @dragend="dragSubIdx = -1; dragOverSubIdx = -1"
          >
            <div class="vm-left">
              <span class="drag-grip" title="按住上下拖动排序">⋮⋮</span>
              <span class="vm-idx">{{ idx + 1 }}</span>

              <template v-if="renamingSubId === sub.id">
                <input
                  v-model="sub.display_name"
                  class="input"
                  style="height:30px;width:180px"
                  :placeholder="sub.original_name || sub.name"
                  @input="subDirty = true"
                  @keyup.enter="renamingSubId = null"
                  @blur="renamingSubId = null"
                />
              </template>
              <template v-else>
                <strong style="font-size:13.5px">{{ sub.display_name || sub.name }}</strong>
                <span
                  v-if="sub.display_name && sub.display_name !== (sub.original_name || sub.name)"
                  class="note"
                >
                  (原名：{{ sub.original_name || sub.name }})
                </span>
              </template>

              <span class="vm-tag">{{ subKindLabel(sub.kind) }}</span>
              <span v-if="sub.promoted" class="vm-tag gold">已升主映射 · 子菜单默认隐藏</span>
              <span class="note">{{ sub.count ?? 0 }} 部</span>
            </div>

            <div class="vm-right">
              <button
                v-if="sub.display_name && sub.display_name !== (sub.original_name || sub.name)"
                type="button"
                class="btn ghost sm"
                title="恢复为默认原名"
                @click="sub.display_name = sub.original_name || sub.name; subDirty = true"
              >
                恢复原名
              </button>
              <button
                type="button"
                class="btn ghost sm"
                @click="renamingSubId = renamingSubId === sub.id ? null : sub.id"
              >
                {{ renamingSubId === sub.id ? '完成' : '改名' }}
              </button>
              <button
                v-if="sub.can_promote"
                type="button"
                class="btn ghost sm"
                :class="{ 'vm-btn-promote': sub.promoted }"
                @click="onTogglePromote(sub.id, !sub.promoted, sub.display_name || sub.name)"
              >
                {{ sub.promoted ? '★ 已升主映射' : '+ 升为主映射' }}
              </button>
              <button
                type="button"
                class="btn ghost sm"
                :class="{ on: sub.visible }"
                @click="sub.visible = !sub.visible; subDirty = true"
              >
                {{ sub.visible ? '显示中' : '已隐藏' }}
              </button>
            </div>
          </div>
        </div>
      </div>

      <details class="module-help-foot">
        <summary>映射编排与升主规则说明（点开）</summary>
        <ol>
          <li>常规 / 午夜 / AV 三空间拥有完全独立的主映射排序、显隐、双态（平铺大类 / 片单合集）与重命名配置。</li>
          <li>按住任意行的 <code>⋮⋮</code> 拖动手柄即可上下排序，记得点击对应卡片右上角「保存」按钮使播放器刷新生效。</li>
          <li>将二级子片单点「+ 升为主映射」后，会直接出现在 Vidora 首页一级位置，并自动切换为横版封面。</li>
        </ol>
      </details>
    </div>
  </div>
</template>

<style scoped>
.vm-preview {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.vm-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 11px;
  border-radius: 9px;
  background: var(--card2);
  border: 1px solid var(--border2);
  font-size: 13px;
  font-weight: 600;
}
.vm-tag {
  font-size: 10.5px;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.08);
  color: var(--text2);
  font-weight: 600;
}
.vm-tag.gold {
  background: rgba(250, 204, 21, 0.16);
  color: #fde047;
}
.vm-row {
  display: grid;
  grid-template-columns: minmax(240px, 1fr) auto;
  align-items: center;
  gap: 12px;
  padding: 11px 14px;
  border-radius: 11px;
  background: var(--card2);
  border: 1px solid var(--border);
  cursor: grab;
  transition: border-color 0.15s, opacity 0.15s, background 0.15s;
}
.vm-row:active {
  cursor: grabbing;
}
.vm-row.is-hidden {
  opacity: 0.48;
  background: rgba(255, 255, 255, 0.02);
}
.vm-row.dragging {
  opacity: 0.38;
  border-style: dashed;
}
.vm-row.drag-over {
  border-color: var(--accent);
  box-shadow: 0 -2px 0 0 var(--accent);
  background: rgba(96, 165, 250, 0.08);
}
.vm-left {
  display: flex;
  align-items: center;
  gap: 9px;
  flex-wrap: wrap;
  min-width: 0;
}
.vm-right {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  justify-content: flex-end;
}
.drag-grip {
  color: var(--muted);
  opacity: 0.55;
  font-size: 15px;
  letter-spacing: -2px;
  user-select: none;
  padding: 0 2px;
}
.vm-row:hover .drag-grip {
  opacity: 1;
  color: var(--text2);
}
.vm-idx {
  width: 24px;
  height: 24px;
  border-radius: 7px;
  background: rgba(255, 255, 255, 0.06);
  color: var(--text2);
  font-size: 12px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.vm-mode-seg {
  display: inline-flex;
  border-radius: 8px;
  border: 1px solid var(--border2);
  background: var(--card-solid);
  overflow: hidden;
}
.vm-mode-seg button {
  border: none;
  background: transparent;
  color: var(--muted);
  font-size: 11.5px;
  font-weight: 600;
  padding: 5px 9px;
  cursor: pointer;
}
.vm-mode-seg button.on-flat {
  background: rgba(96, 165, 250, 0.22);
  color: #dbeafe;
}
.vm-mode-seg button.on-box {
  background: rgba(167, 139, 250, 0.24);
  color: #ede9fe;
}
.vm-btn-promote {
  border-color: rgba(250, 204, 21, 0.45) !important;
  color: #fde047 !important;
  background: rgba(250, 204, 21, 0.1) !important;
}
.sublist-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}
.sublist-tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 7px 12px;
  border-radius: 9px;
  border: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.03);
  color: var(--text2);
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
}
.sublist-tab:hover {
  border-color: var(--border2);
  color: var(--text);
}
.sublist-tab.on {
  background: rgba(96, 165, 250, 0.16);
  border-color: rgba(96, 165, 250, 0.5);
  color: #bfdbfe;
}
.sublist-tab.is-inactive {
  opacity: 0.68;
}
.sublist-tab .st-tag {
  font-size: 10.5px;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.08);
  color: var(--muted);
}
.sublist-tab.on .st-tag {
  background: rgba(96, 165, 250, 0.22);
  color: #dbeafe;
}
@media (max-width: 820px) {
  .vm-row {
    grid-template-columns: 1fr;
  }
}
</style>
