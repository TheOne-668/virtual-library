<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { vlApi } from '../api/client'
import PosterCard from '../components/PosterCard.vue'
import { useAppStore } from '../stores/app'
import { spaceLabel, type WatchQueueResponse } from '../types/vl'
import { resolveAvContainerLayout } from '../utils/poster'

const store = useAppStore()
const route = useRoute()
const router = useRouter()
const bucket = ref<'watching' | 'queued'>(route.query.bucket === 'queued' ? 'queued' : 'watching')
const q = ref('')
const quickFilter = ref<string>('all')
const loading = ref(false)
const loadedOnce = ref(false)
const data = ref<WatchQueueResponse | null>(null)
const closedGroups = ref<Record<string, boolean>>({})
const queueSpaceCache: Record<string, WatchQueueResponse> = {}
let reqSeq = 0

const isAv = computed(() => store.currentSpace === 'av')
const avLayout = computed(() =>
  isAv.value
    ? resolveAvContainerLayout(store.dashboard?.av_display, '')
    : { aspect: 'portrait' as const, ratio: '16:9' as const },
)
const useLandscape = computed(() => isAv.value && avLayout.value.aspect === 'landscape')

const filterPills = computed(() => {
  if (isAv.value) {
    return bucket.value === 'queued'
      ? [
          { k: 'all', l: '全部' },
          { k: 'favorite', l: '收藏' },
          { k: 'playable', l: '只看可播' },
          { k: 'not_in_library', l: '未入库' },
        ]
      : [
          { k: 'all', l: '全部' },
          { k: 'favorite', l: '收藏' },
          { k: 'playable', l: '只看可播' },
        ]
  }
  return bucket.value === 'queued'
    ? [
        { k: 'all', l: '全部' },
        { k: 'movie', l: '电影' },
        { k: 'tv', l: '剧集' },
        { k: 'subscription', l: '订阅' },
        { k: 'favorite', l: '收藏' },
        { k: 'playable', l: '可播' },
        { k: 'not_in_library', l: '缺源' },
      ]
    : [
        { k: 'all', l: '全部' },
        { k: 'movie', l: '电影' },
        { k: 'tv', l: '剧集' },
        { k: 'subscription', l: '订阅' },
        { k: 'new', l: '有新集' },
        { k: 'waiting', l: '等待更新' },
      ]
})

const subtitleText = computed(() => {
  const c: any = data.value?.counts || {}
  if (isAv.value) {
    return bucket.value === 'queued'
      ? `AV 待看清单 · 共 ${data.value?.total ?? 0} 部`
      : `AV 观看中 · 共 ${data.value?.total ?? 0} 部`
  }
  if (bucket.value === 'queued') {
    const qg = c.queued_groups || {}
    return `订阅 / 收藏 / 想看 / 手动追踪且未开看 · 可立即看 ${qg.ready ?? 0} · 缺源 ${qg.not_in_library ?? 0} · 已暂停 ${qg.paused ?? 0}`
  }
  const wg = c.watching_groups || {}
  return `已开看未看完（含等待更新）· 有新集 ${wg.new ?? 0} · 继续看 ${wg.continue ?? 0} · 等待更新 ${c.caught_up ?? 0} · 久未看 ${wg.stale ?? 0}`
})

const filteredGroups = computed(() => {
  const groups = data.value?.groups || []
  const fk = quickFilter.value
  if (fk === 'all') return groups
  return groups
    .map((grp) => {
      const items = (grp.items || []).filter((w: any) => {
        if (fk === 'movie') return w.media_type === 'movie'
        if (fk === 'tv') return w.media_type === 'tv'
        if (fk === 'subscription') return Boolean(w.is_subscribed || (w.watch?.source_labels || []).some((s: string) => s.includes('订阅')))
        if (fk === 'favorite') return Boolean(w.is_favorite)
        if (fk === 'playable') return Boolean(w.in_library || w.provider_playable || w.provider_availability === 'available')
        if (fk === 'not_in_library') return !w.in_library
        if (fk === 'new') return grp.group === 'new' || grp.label.includes('新集')
        if (fk === 'waiting') return grp.group === 'caught_up' || grp.label.includes('等待')
        return true
      })
      return { ...grp, items, count: items.length }
    })
    .filter((g) => g.items.length > 0)
})

async function loadQueue(silent = false) {
  const sp = store.currentSpace
  const bk = bucket.value
  const kw = q.value.trim()
  const ck = `${sp}:${bk}`
  const seq = ++reqSeq
  const cached = !kw ? queueSpaceCache[ck] : undefined
  if (cached) {
    data.value = cached
    loadedOnce.value = true
    loading.value = false
  } else if (!silent && !loadedOnce.value) {
    loading.value = true
  }
  try {
    const res = await vlApi.getWatchQueue(sp, bk, kw)
    if (!kw) queueSpaceCache[ck] = res
    if (seq !== reqSeq || store.currentSpace !== sp) return
    data.value = res
    loadedOnce.value = true
    // 对齐左侧边栏观看中 / 待观看数字（避免 SWR 缓存导致边栏与列表计数差）
    if (store.dashboard?.totals && res?.counts) {
      const c: any = res.counts
      const wTotal = Number(c.watching_total ?? c.watching ?? (bk === 'watching' ? res.total : store.dashboard.totals.watching))
      const qTotal = Number(c.queued ?? (bk === 'queued' ? res.total : store.dashboard.totals.watchlist))
      if (Number.isFinite(wTotal)) store.dashboard.totals.watching = wTotal
      if (Number.isFinite(qTotal)) store.dashboard.totals.watchlist = qTotal
    }
  } catch (err: any) {
    if (seq === reqSeq && !cached) store.toast(err?.message || '读取追看队列失败', 'error')
  } finally {
    if (seq === reqSeq) loading.value = false
  }
}

function optimisticRemoveCard(workId: string) {
  const snap = data.value ? JSON.parse(JSON.stringify(data.value)) : null
  if (data.value?.groups) {
    data.value.groups = data.value.groups
      .map((g) => {
        const nextItems = (g.items || []).filter((it) => it.work_id !== workId)
        return { ...g, items: nextItems, count: nextItems.length }
      })
      .filter((g) => g.items.length > 0)
    data.value.total = Math.max(0, (data.value.total || 0) - 1)
  }
  return snap
}

async function onAction(workId: string, action: string, okMsg: string, title = '') {
  if (action === 'remove' && !window.confirm(`确定移出${title ? `「${title}」` : '该作品'}吗？`)) return
  const snap = optimisticRemoveCard(workId)
  store.toast(okMsg)
  try {
    await vlApi.watchQueueAction(workId, action)
    void loadQueue(true)
    void store.loadDashboard()
  } catch (err: any) {
    if (snap) data.value = snap
    store.toast(err?.message || '操作失败，已还原', 'error')
  }
}

async function onMarkPlayed(workId: string) {
  const snap = optimisticRemoveCard(workId)
  store.toast('已标记为看完')
  try {
    await vlApi.setPlayed(workId, true)
    void loadQueue(true)
    void store.loadDashboard()
  } catch (err: any) {
    if (snap) data.value = snap
    store.toast(err?.message || '操作失败，已还原', 'error')
  }
}

watch(
  () => [store.currentSpace, store.workMutatedTick, route.query.bucket],
  () => {
    bucket.value = route.query.bucket === 'queued' ? 'queued' : 'watching'
    quickFilter.value = 'all'
    loadQueue(true)
  },
)

onMounted(() => loadQueue(false))
</script>

<template>
  <div>
    <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:14px;flex-wrap:wrap">
      <div>
        <div style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap">
          <h1 style="margin:0;font-size:22px">{{ bucket === 'queued' ? '待观看' : '观看中' }}</h1>
          <span class="note">{{ data?.total ?? 0 }} 部 · {{ spaceLabel(store.currentSpace) }}</span>
        </div>
        <div class="note" style="margin-top:4px">{{ subtitleText }}</div>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <input v-model="q" class="input" :placeholder="isAv ? '筛选番号/片名…' : '筛选片名…'" style="width:190px" @keyup.enter="loadQueue(true)" />
        <button
          type="button"
          class="btn sm"
          :class="bucket === 'watching' ? '' : 'ghost'"
          @click="router.replace({ path: '/watch', query: { bucket: 'watching' } })"
        >
          观看中 ({{ data?.counts?.watching ?? 0 }})
        </button>
        <button
          type="button"
          class="btn sm"
          :class="bucket === 'queued' ? '' : 'ghost'"
          @click="router.replace({ path: '/watch', query: { bucket: 'queued' } })"
        >
          待观看 ({{ data?.counts?.queued ?? 0 }})
        </button>
      </div>
    </div>

    <!-- 快捷筛选胶囊条 -->
    <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px">
      <button
        v-for="p in filterPills"
        :key="p.k"
        type="button"
        class="btn ghost sm"
        :class="{ on: quickFilter === p.k }"
        @click="quickFilter = p.k"
      >
        {{ p.l }}
      </button>
    </div>

    <div v-if="loading && !loadedOnce" class="card" style="text-align:center;padding:36px"><span class="note">{{ isAv ? '加载观看列表中…' : '加载追看队列中…' }}</span></div>
    <div v-else-if="!filteredGroups.length" class="card" style="text-align:center;padding:40px">
      <div style="font-weight:700;margin-bottom:4px">当前筛选条件下暂无作品</div>
      <div class="note">在海报墙或详情弹窗中点击「加入待观看」即可追踪。</div>
    </div>
    <div v-else style="display:flex;flex-direction:column;gap:16px">
      <section v-for="grp in filteredGroups" :key="grp.group" class="card" style="margin-bottom:0">
        <!-- 整行标题栏均可点击折叠/展开 -->
        <div
          class="grp-head"
          role="button"
          tabindex="0"
          :aria-expanded="!closedGroups[grp.group]"
          @click="closedGroups[grp.group] = !closedGroups[grp.group]"
          @keydown.enter.prevent="closedGroups[grp.group] = !closedGroups[grp.group]"
        >
          <svg class="grp-chev" :class="{ closed: closedGroups[grp.group] }" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9" /></svg>
          <span class="grp-bar" />
          <h2 class="grp-title">{{ grp.label }}</h2>
          <span class="pill blue">{{ grp.count }} 部</span>
        </div>
        <div v-show="!closedGroups[grp.group]" class="queue-grid" :class="{ 'landscape-grid': useLandscape }">
          <div v-for="w in grp.items" :key="w.work_id" class="queue-item">
            <PosterCard
              :work="w"
              :show-progress-bar="bucket === 'watching'"
              :landscape="useLandscape"
              :landscape-ratio="avLayout.ratio"
              @select="store.openWork"
            />
            <div class="wq-acts">
              <button
                v-if="grp.group === 'paused'"
                type="button"
                class="wq-btn"
                @click="onAction(w.work_id, 'resume', isAv ? '已恢复观看' : '已恢复追看')"
              >
                恢复
              </button>
              <button
                v-else
                type="button"
                class="wq-btn"
                @click="onMarkPlayed(w.work_id)"
              >
                已看
              </button>
              <button
                v-if="grp.group !== 'paused'"
                type="button"
                class="wq-btn"
                @click="onAction(w.work_id, 'pause', '已搁置')"
              >
                搁置
              </button>
              <button
                type="button"
                class="wq-btn wq-btn-remove"
                @click="onAction(w.work_id, 'remove', '已移出队列', w.title)"
              >
                移出
              </button>
            </div>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.queue-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(148px, 1fr));
  gap: 16px 14px;
}
.queue-grid.landscape-grid {
  grid-template-columns: repeat(auto-fill, minmax(204px, 1fr));
}
.queue-item {
  display: flex;
  flex-direction: column;
}
/* 卡片底部暗调紧凑操作按钮（参考经典舒适视觉，焦点集中在海报与亮白片名） */
.wq-acts {
  display: flex;
  gap: 6px;
  margin-top: 7px;
  flex-wrap: wrap;
}
.wq-btn {
  height: 25px;
  padding: 0 9px;
  border-radius: 6px;
  border: 1px solid rgba(255, 255, 255, 0.09);
  background: rgba(255, 255, 255, 0.02);
  color: #64748b;
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  transition: color 0.14s, border-color 0.14s, background 0.14s;
}
.wq-btn:hover {
  color: #e2e8f0;
  border-color: rgba(255, 255, 255, 0.22);
  background: rgba(255, 255, 255, 0.06);
}
.wq-btn-remove:hover {
  color: #fca5a5;
  border-color: rgba(248, 113, 113, 0.38);
  background: rgba(248, 113, 113, 0.09);
}
.grp-head {
  display: flex;
  align-items: center;
  gap: 9px;
  width: 100%;
  margin: 0 0 12px;
  padding: 5px 6px;
  border-radius: 8px;
  background: transparent;
  color: var(--text);
  cursor: pointer;
  user-select: none;
  outline: none;
  transition: background 0.14s ease;
}
.grp-head:hover {
  background: rgba(255, 255, 255, 0.035);
}
.grp-chev {
  width: 18px;
  height: 18px;
  color: #94a3b8;
  flex-shrink: 0;
  transition: transform 0.16s ease;
}
.grp-chev.closed {
  transform: rotate(-90deg);
}
.grp-bar {
  width: 4px;
  height: 22px;
  border-radius: 3px;
  background: #38bdf8;
  flex-shrink: 0;
}
.grp-title {
  margin: 0;
  font-size: 18px;
  font-weight: 800;
  color: #f8fafc;
  letter-spacing: 0.2px;
}
</style>
