<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { vlApi } from '../api/client'
import PaginationBar from '../components/PaginationBar.vue'
import { useAppStore } from '../stores/app'
import { spaceLabel, type HistoryItem } from '../types/vl'

const store = useAppStore()
const loading = ref(false)
const loadedOnce = ref(false)
let reqSeq = 0
const items = ref<HistoryItem[]>([])
const total = ref(0)
const stats = ref<any>(null)
const page = ref(1)
const pageSize = 40
const closedDays = reactive<Record<string, boolean>>({})
const isAv = computed(() => store.currentSpace === 'av')

// 6 维筛选（完全对齐旧版）
const f = reactive({
  q: '',
  media_type: '',
  category: '',
  genre: '',
  status: '',
  source: '',
  year: '' as string | number,
})

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))

const facetCategories = computed<Array<{ name: string; count: number }>>(() => stats.value?.facets?.categories || [])
const facetGenres = computed<Array<{ name: string; count: number }>>(() => stats.value?.facets?.genres || [])
const facetSources = computed<Array<{ name: string; count: number; sync_enabled?: boolean }>>(() => stats.value?.facets?.sources || [])
const yearChoices = computed<string[]>(() => stats.value?.years || [])

function formatDayHeader(rawDateStr: string) {
  if (!rawDateStr) return { key: 'none', label: '时间未知', week: '' }
  const dt = new Date(rawDateStr)
  if (Number.isNaN(dt.getTime())) {
    const key = rawDateStr.slice(0, 10) || 'none'
    return { key, label: key, week: '' }
  }
  const now = new Date()
  const key = `${dt.getFullYear()}-${dt.getMonth() + 1}-${dt.getDate()}`
  const todayMid = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  const dtMid = new Date(dt.getFullYear(), dt.getMonth(), dt.getDate()).getTime()
  const diffDays = Math.floor((todayMid - dtMid) / 86400000)
  const rel = diffDays === 0 ? '今天' : diffDays === 1 ? '昨天' : ''
  const week = '周' + '日一二三四五六'[dt.getDay()]
  const yPart = dt.getFullYear() !== now.getFullYear() ? `${dt.getFullYear()} 年 ` : ''
  const label = `${rel ? `${rel} · ` : ''}${yPart}${dt.getMonth() + 1} 月 ${dt.getDate()} 日`
  return { key, label, week }
}

function formatTime(raw?: string): string {
  if (!raw) return '—'
  const dt = new Date(raw)
  if (Number.isNaN(dt.getTime())) return raw.slice(11, 16) || '—'
  return dt.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
}

function cleanSource(raw?: string): string {
  return String(raw || '').replace(/\s*·\s*(在看中|已看完)\s*$/, '')
}

function sourceOptLabel(name: string): string {
  const m = /^Emby\((.+)\)$/.exec(name)
  return m ? `Emby · ${m[1]}` : name
}

function extraLine(it: any): string {
  const parts: string[] = []
  if (it.category && (!isAv.value || it.category !== 'AV')) parts.push(it.category)
  const yt = isAv.value
    ? String(it.year || '')
    : [it.year || '', it.media_type === 'tv' ? '剧集' : it.media_type === 'movie' ? '电影' : ''].filter(Boolean).join(' · ')
  if (yt) parts.push(yt)
  if (it.rating) parts.push(`★ ${Number(it.rating).toFixed(1)}`)
  if (it.runtime_min) parts.push(`${it.runtime_min} 分钟`)
  if (it.rewatch_count && it.rewatch_count > 1) parts.push(`看过 ${it.rewatch_count} 次`)
  return parts.join(' · ')
}

function dayTrueCount(key: string, fallback: number): number {
  const map = stats.value?.day_counts
  if (map && typeof map[key] === 'number') return map[key]
  return fallback
}

// 1:1 复原旧版按日期分组 + 可折叠多列卡片网格
const groupedByDay = computed(() => {
  const list: Array<{ key: string; label: string; week: string; rows: any[] }> = []
  const byKey = new Map<string, { key: string; label: string; week: string; rows: any[] }>()
  for (const it of items.value as any[]) {
    const info = formatDayHeader(it.watched_at || '')
    let grp = byKey.get(info.key)
    if (!grp) {
      grp = { key: info.key, label: info.label, week: info.week, rows: [] }
      byKey.set(info.key, grp)
      list.push(grp)
    }
    grp.rows.push(it)
  }
  return list
})

const historySpaceCache: Record<string, { items: any[]; total: number; stats: any }> = {}

async function loadHistory(silent = false) {
  const sp = store.currentSpace
  const isClean = !f.q.trim() && !f.media_type && !f.category && !f.genre && !f.status && !f.source && !f.year && page.value === 1
  const seq = ++reqSeq
  const cached = isClean ? historySpaceCache[sp] : undefined
  if (cached) {
    items.value = cached.items
    total.value = cached.total
    stats.value = cached.stats
    loadedOnce.value = true
    loading.value = false
  } else if (!silent && !loadedOnce.value) {
    loading.value = true
  }
  try {
    const res = await vlApi.listHistory(sp, {
      q: f.q.trim() || undefined,
      media_type: sp === 'av' ? undefined : f.media_type || undefined,
      category: f.category || undefined,
      genre: f.genre || undefined,
      status: f.status || undefined,
      source: f.source || undefined,
      year: f.year ? Number(f.year) : undefined,
      page: page.value,
      page_size: pageSize,
    })
    if (isClean) {
      historySpaceCache[sp] = { items: res.items || [], total: res.total || 0, stats: res.stats || null }
    }
    if (seq !== reqSeq || store.currentSpace !== sp) return
    items.value = res.items || []
    total.value = res.total || 0
    stats.value = res.stats || null
    loadedOnce.value = true
  } catch (err: any) {
    if (seq === reqSeq && !cached) store.toast(err?.message || '读取观看历史失败', 'error')
  } finally {
    if (seq === reqSeq) loading.value = false
  }
}

function resetFilters() {
  f.q = ''
  f.media_type = ''
  f.category = ''
  f.genre = ''
  f.status = ''
  f.source = ''
  f.year = ''
  page.value = 1
  loadHistory(true)
}

watch(
  () => store.currentSpace,
  () => {
    page.value = 1
    if (store.currentSpace === 'av') f.media_type = ''
    loadHistory(true)
  },
)

watch(
  () => store.workMutatedTick,
  () => {
    // C18：详情内操作后停留在当前页码，不强行跳回第 1 页
    loadHistory(true)
  },
)

onMounted(() => loadHistory(false))
</script>

<template>
  <div>
    <!-- 标题独立一行 + 筛选工具栏单行紧凑排布（#23） -->
    <div style="margin-bottom:10px">
      <h1 style="margin:0 0 4px;font-size:22px">观看历史</h1>
      <div class="note">
        {{
          isAv
            ? 'AV · 融合 AV 基本盘与 Vidora 实时播放，按日期时间轴回看观看记录（与 Trakt 物理隔离）'
            : `${spaceLabel(store.currentSpace)} · 融合 Trakt 历史 + Vidora 实时播放 + 外部 Emby 历史，按日期时间轴回看「啥时候看了啥」`
        }}
      </div>
    </div>

    <div class="hist-filter-row">
      <input v-model="f.q" class="input" :placeholder="isAv ? '搜索片名/番号…' : '搜索片名…'" style="width:180px" @keyup.enter="page = 1; loadHistory(true)" />
      <select v-if="!isAv" v-model="f.media_type" class="select" @change="page = 1; loadHistory(true)">
        <option value="">全部类型</option>
        <option value="movie">电影</option>
        <option value="tv">剧集/单集</option>
      </select>
      <select v-model="f.category" class="select" @change="page = 1; loadHistory(true)">
        <option value="">全部类别</option>
        <option v-for="c in facetCategories" :key="c.name" :value="c.name">{{ c.name }} ({{ c.count }})</option>
      </select>
      <select v-model="f.genre" class="select" @change="page = 1; loadHistory(true)">
        <option value="">全部题材</option>
        <option v-for="g in facetGenres" :key="g.name" :value="g.name">{{ g.name }} ({{ g.count }})</option>
      </select>
      <select v-model="f.status" class="select" @change="page = 1; loadHistory(true)">
        <option value="">全部状态</option>
        <option value="watching">在看中</option>
        <option value="finished">已看完</option>
        <option value="unrated">已看未评分</option>
      </select>
      <select v-model="f.source" class="select" @change="page = 1; loadHistory(true)">
        <option value="">全部来源</option>
        <option v-for="s in facetSources" :key="s.name" :value="s.name">
          {{ sourceOptLabel(s.name) }}{{ s.sync_enabled === false ? ' · 未同步' : '' }} ({{ s.count }})
        </option>
      </select>
      <select v-model="f.year" class="select" @change="page = 1; loadHistory(true)">
        <option value="">全部年份</option>
        <option v-for="y in yearChoices" :key="y" :value="y">{{ y }} 年</option>
      </select>
      <button type="button" class="btn ghost sm" @click="resetFilters">清空</button>
    </div>

    <!-- 顶部统计条（AV 模式去除电影/剧集概念，#23） -->
    <div v-if="stats" style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px">
      <span class="tl-stat"><b>{{ stats.total ?? total }}</b> 条记录</span>
      <span class="tl-stat"><b>{{ stats.works ?? 0 }}</b> 部作品</span>
      <span v-if="!isAv" class="tl-stat"><b>{{ stats.movies ?? 0 }}</b> 电影</span>
      <span v-if="!isAv" class="tl-stat"><b>{{ stats.tv ?? 0 }}</b> 剧集</span>
      <span class="tl-stat"><b>{{ stats.this_month ?? 0 }}</b> 本月观看</span>
      <span class="tl-stat"><b>{{ stats.unrated ?? 0 }}</b> 已看未评分</span>
    </div>

    <!-- 可折叠日期分组 + 双列卡片（#13 静默刷新不闪烁，#20 真实当日总数，#22 迷你缩略图不盖角标） -->
    <div v-if="loading && !loadedOnce" class="card"><span class="note">加载观看历史中…</span></div>
    <div v-else-if="groupedByDay.length === 0" class="card">
      <span class="note">
        {{
          isAv
            ? '暂无符合条件的 AV 观看记录。在设置页对 AV 基本盘点一次同步，或在播放器观看后会自动沉淀在此。'
            : '暂无符合条件的观影记录。绑定 Trakt 或观看影片后会自动按时间沉淀在此。'
        }}
      </span>
    </div>
    <div v-else class="tl-wrap">
      <template v-for="grp in groupedByDay" :key="grp.key">
        <div
          class="tl-month"
          :class="{ closed: closedDays[grp.key] }"
          title="点标题或空白处展开/收起"
          @click="closedDays[grp.key] = !closedDays[grp.key]"
        >
          <svg class="fold-chev" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
            <polyline points="6 9 12 15 18 9" />
          </svg>
          <span class="tl-bar" />
          <span>{{ grp.label }}</span>
          <span v-if="grp.week" class="tl-date-sub">{{ grp.week }}</span>
          <span class="tl-count">{{ dayTrueCount(grp.key, grp.rows.length) }} 条</span>
        </div>

        <div v-show="!closedDays[grp.key]" class="tl-grid">
          <div
            v-for="(it, idx) in grp.rows"
            :key="`${it.work_id}-${idx}`"
            class="tl-row"
            @click="it.work_id && store.openWork(it.work_id)"
          >
            <div class="thumb-wrap">
              <img v-if="it.poster_url" :src="it.poster_url" class="tl-thumb" loading="lazy" />
              <div v-else class="tl-thumb" />
            </div>

            <div class="tl-main">
              <div class="tl-title">
                <span class="tl-name">{{ it.title }}</span>
                <span v-if="it.episode_label" class="tl-badge ep">
                  {{ it.episode_label }}<template v-if="it.episode_count > 1"> · {{ it.episode_count }}集</template>
                </span>
                <span v-else-if="it.season != null && it.episode != null" class="tl-badge ep">
                  S{{ String(it.season).padStart(2, '0') }}E{{ String(it.episode).padStart(2, '0') }}
                </span>
                <template v-if="it.status === '在看中' || it.status === '观看中'">
                  <span class="tl-badge watch">观看中</span>
                  <span v-if="it.progress_pct" class="tl-badge watch">{{ it.progress_pct }}%</span>
                </template>
                <span v-else-if="it.status" class="tl-badge fin">已看完</span>
                <span v-if="it.personal_rating" class="tl-badge myr" title="我的个人评分">♥ {{ it.personal_rating }}</span>
              </div>

              <div class="tl-sub">{{ extraLine(it) }}</div>
              <div v-if="it.genres?.length" class="tl-genres">{{ it.genres.slice(0, 3).join(' · ') }}</div>

              <div v-if="(it.status === '在看中' || it.status === '观看中') && it.progress_pct" class="tl-prog">
                <i :style="{ width: `${Math.min(100, Number(it.progress_pct))}%` }" />
              </div>

              <div class="tl-foot">
                <span class="tl-source">{{ cleanSource(it.source) ? `来源：${cleanSource(it.source)}` : '' }}</span>
                <span class="tl-time">{{ formatTime(it.watched_at) }}</span>
              </div>
            </div>
          </div>
        </div>
      </template>

      <PaginationBar
        :page="page"
        :total-pages="totalPages"
        :total="total"
        unit="条记录"
        @change="(p) => { page = p; loadHistory() }"
      />
    </div>
  </div>
</template>

<style scoped>
.hist-filter-row {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: nowrap;
  overflow-x: auto;
  padding-bottom: 4px;
  margin-bottom: 12px;
}
.hist-filter-row > * {
  flex-shrink: 0;
}
.tl-stat {
  padding: 8px 14px;
  border-radius: 11px;
  background: var(--card);
  border: 1px solid var(--border);
  font-size: 12px;
  color: var(--muted);
}
.tl-stat b {
  font-size: 16px;
  color: var(--text);
  margin-right: 4px;
}
.tl-wrap {
  display: block;
}
.tl-month {
  font-size: 17px;
  font-weight: 800;
  color: #fff;
  margin: 20px 0 10px;
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  user-select: none;
}
.tl-month:first-child {
  margin-top: 2px;
}
.tl-bar{width:4px;height:21px;border-radius:3px;background:#38bdf8;flex-shrink:0}
.tl-month .fold-chev {
  width: 18px;
  height: 18px;
  color: #cbd5e1;
  transition: transform 0.16s ease;
  flex-shrink: 0;
}
.tl-month.closed .fold-chev {
  transform: rotate(-90deg);
}
.tl-date-sub {
  font-size: 12px;
  font-weight: 500;
  color: var(--muted);
}
.tl-count {
  font-size: 11px;
  font-weight: 600;
  color: var(--muted);
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 1px 8px;
}
.tl-month::after {
  content: '';
  flex: 1;
  height: 1px;
  background: var(--border);
}
.tl-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(430px, 1fr));
  gap: 10px;
}
.tl-row {
  display: flex;
  align-items: stretch;
  gap: 13px;
  padding: 12px 14px;
  border-radius: 13px;
  cursor: pointer;
  background: var(--card);
  border: 1px solid var(--border);
  transition: background 0.12s, border-color 0.12s;
  min-height: 104px;
}
.tl-row:hover {
  background: var(--hover);
  border-color: var(--border-hi);
}
.thumb-wrap {
  position: relative;
  width: 54px;
  height: 80px;
  flex-shrink: 0;
  align-self: center;
}
.tl-thumb {
  width: 54px;
  height: 80px;
  border-radius: 8px;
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
.tl-row:hover .mini-fav,
.mini-fav.on {
  opacity: 1;
}
.mini-fav.on {
  background: rgba(239, 68, 68, 0.92);
  color: #fff;
}
.tl-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.tl-title {
  font-size: 15px;
  font-weight: 650;
  color: var(--text);
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  line-height: 1.35;
}
.tl-name {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 100%;
}
.tl-badge {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  padding: 1px 8px;
  font-size: 11px;
  font-weight: 650;
  line-height: 1.55;
  white-space: nowrap;
}
.tl-badge.watch {
  color: var(--accent);
  background: var(--accent-bg);
}
.tl-badge.fin {
  color: #34d399;
  background: rgba(52, 211, 153, 0.13);
}
.tl-badge.ep {
  color: var(--accent);
  background: rgba(96, 165, 250, 0.1);
}
.tl-badge.myr {
  color: var(--purple);
  background: rgba(167, 139, 250, 0.16);
}
.tl-sub {
  font-size: 12px;
  color: var(--muted);
  margin-top: 5px;
  line-height: 1.55;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.tl-genres {
  font-size: 12px;
  color: var(--muted);
  opacity: 0.82;
  margin-top: 1px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.tl-prog {
  height: 4px;
  border-radius: 2px;
  background: var(--border);
  margin-top: 8px;
  overflow: hidden;
}
.tl-prog i {
  display: block;
  height: 100%;
  background: var(--accent);
  border-radius: 2px;
}
.tl-foot {
  margin-top: auto;
  padding-top: 8px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  font-size: 12px;
  color: var(--muted);
}
.tl-source {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.tl-time {
  color: var(--text2);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
@media (max-width: 640px) {
  .tl-grid {
    grid-template-columns: 1fr;
  }
  .tl-row {
    padding: 11px 12px;
    min-height: 96px;
  }
}
</style>
