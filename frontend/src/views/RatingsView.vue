<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { vlApi } from '../api/client'
import CategorySelect from '../components/CategorySelect.vue'
import PaginationBar from '../components/PaginationBar.vue'
import { useAppStore } from '../stores/app'
import { spaceLabel, type RatingsSummary, type WorkListItem } from '../types/vl'

const store = useAppStore()
const summary = ref<RatingsSummary | null>(null)
const items = ref<WorkListItem[]>([])
const categoryCounts = ref<Record<string, number> | null>(null)
const total = ref(0)
const loading = ref(false)
const loadedOnce = ref(false)
let reqSeq = 0
const isAv = computed(() => store.currentSpace === 'av')
// 1:1 复原旧版默认进入「极速补打分」
const mode = ref<'unrated' | 'rated'>('unrated')
const tier = ref('all')
const scoreFilter = ref(0)
const categoryFilter = ref('')
const sortBy = ref('recent_played')
const q = ref('')
const page = ref(1)
const pageSize = 30
const noteDrafts = reactive<Record<string, string>>({})

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))

// 1 -> 10 升序柱图（复原旧版）
const orderedDist = computed(() => {
  const arr = [...(summary.value?.distribution || [])]
  arr.sort((a, b) => a.score - b.score)
  return arr
})

const maxDistCount = computed(() => Math.max(1, ...orderedDist.value.map((d) => d.count || 0)))

const biasText = computed(() => {
  if (isAv.value) return 'AV 独立域个人评分分布'
  const s = summary.value as any
  if (!s?.rated_count) return '暂无对比数据'
  const bias = Number(s.bias_vs_public ?? s.avg_diff ?? 0)
  if (bias > 0.05) return `平均比 TMDB 宽容 +${bias.toFixed(2)}`
  if (bias < -0.05) return `平均比 TMDB 严苛 ${bias.toFixed(2)}`
  return '与 TMDB 公共评分基本持平'
})

const hallCount = computed(() => {
  const s = summary.value as any
  return s?.hall_count ?? s?.tier_counts?.['10'] ?? 0
})

// 旧版黄色参考标尺（10分 / 9分 / 8分 / 7分参考：《...》）
const anchorLines = computed<Array<{ score: number; titles: string[] }>>(() => {
  const anc = (summary.value as any)?.anchors
  if (!anc || typeof anc !== 'object' || Array.isArray(anc)) return []
  return [10, 9, 8, 7]
    .filter((sc) => Array.isArray(anc[String(sc)]) && anc[String(sc)].length > 0)
    .map((sc) => ({ score: sc, titles: anc[String(sc)].slice(0, 3) }))
})

const tierDefs = computed(() => {
  const s = summary.value as any
  const tc = s?.tier_counts || {}
  return [
    { k: 'all', lb: '全部已评', cnt: s?.rated_count || 0, cls: '' },
    { k: '10', lb: '10分 · 殿堂', cnt: tc['10'] || 0, cls: 'gold' },
    { k: '9', lb: '9分 · 强推', cnt: tc['9'] || 0, cls: '' },
    { k: '8', lb: '8分 · 佳作', cnt: tc['8'] || 0, cls: 'green' },
    { k: '6_7', lb: '6–7分 · 尚可', cnt: tc['6_7'] || 0, cls: '' },
    { k: '1_5', lb: '1–5分 · 避雷', cnt: tc['1_5'] || 0, cls: 'pink' },
    { k: 'rewatch', lb: '重刷', cnt: s?.rewatch_count || 0, cls: 'gold' },
    { k: 'favorite', lb: '收藏', cnt: s?.favorite_count || 0, cls: 'green' },
  ]
})

function switchMode(next: 'unrated' | 'rated') {
  mode.value = next
  scoreFilter.value = 0
  sortBy.value = next === 'unrated' ? 'recent_played' : 'my_rating'
  page.value = 1
  loadAll()
}

function setTier(k: string) {
  mode.value = 'rated'
  tier.value = k
  scoreFilter.value = 0
  sortBy.value = 'my_rating'
  page.value = 1
  loadAll()
}

function toggleScoreBar(sc: number) {
  if (mode.value === 'rated' && scoreFilter.value === sc) {
    scoreFilter.value = 0
  } else {
    mode.value = 'rated'
    sortBy.value = 'my_rating'
    scoreFilter.value = sc
  }
  page.value = 1
  loadAll()
}

const ratingsSpaceCache: Record<string, { summary: any; items: WorkListItem[]; total: number; category_counts?: Record<string, number> | null }> = {}

async function loadAll(silent = false) {
  const sp = store.currentSpace
  const isDefault =
    !q.value.trim() && !scoreFilter.value && !categoryFilter.value && tier.value === 'all' && page.value === 1
  const ck = `${sp}:${mode.value}:${sortBy.value}`
  const seq = ++reqSeq
  const cached = isDefault ? ratingsSpaceCache[ck] : undefined
  if (cached) {
    summary.value = cached.summary
    items.value = cached.items
    total.value = cached.total
    categoryCounts.value = cached.category_counts || null
    for (const w of items.value) {
      noteDrafts[w.work_id] = w.personal_note || ''
    }
    loadedOnce.value = true
    loading.value = false
  } else if (!silent && !loadedOnce.value) {
    loading.value = true
  }
  try {
    const [sumRes, listRes] = await Promise.all([
      vlApi.getRatingsSummary(sp),
      vlApi.listRatingsWorks(sp, {
        mode: mode.value,
        tier: tier.value,
        score: scoreFilter.value || undefined,
        category: categoryFilter.value || undefined,
        sort_by: sortBy.value,
        q: q.value.trim() || undefined,
        page: page.value,
        page_size: pageSize,
      }),
    ])
    if (isDefault) {
      ratingsSpaceCache[ck] = {
        summary: sumRes,
        items: listRes.items || [],
        total: listRes.total || 0,
        category_counts: listRes.category_counts || null,
      }
    }
    if (seq !== reqSeq || store.currentSpace !== sp) return
    summary.value = sumRes
    items.value = listRes.items || []
    total.value = listRes.total || 0
    categoryCounts.value = listRes.category_counts || null
    for (const w of items.value) {
      noteDrafts[w.work_id] = w.personal_note || ''
    }
    loadedOnce.value = true
  } catch (err: any) {
    if (seq === reqSeq && !cached) store.toast(err?.message || '读取评分中心失败', 'error')
  } finally {
    if (seq === reqSeq) loading.value = false
  }
}

async function onQuickScore(w: WorkListItem, score: number) {
  try {
    await vlApi.quickRate(w.work_id, { personal_rating: score })
    store.toast(`已评分 ★ ${score}${score >= 9 ? ' · 已自动加入百看不厌' : score === 8 ? ' · 已自动收藏' : ''}`)
    await Promise.all([loadAll(true), store.loadDashboard()])
  } catch (err: any) {
    store.toast(err?.message || '打分失败', 'error')
  }
}

async function onQuickNote(w: WorkListItem) {
  const val = (noteDrafts[w.work_id] ?? '').trim()
  if (val === (w.personal_note || '').trim()) return
  try {
    await vlApi.quickRate(w.work_id, { personal_note: val })
    w.personal_note = val
    store.toast('已保存一句话短评')
  } catch (err: any) {
    store.toast(err?.message || '保存短评失败', 'error')
  }
}

async function onToggleRewatch(w: WorkListItem) {
  try {
    await vlApi.quickRate(w.work_id, { rewatch_worthy: !w.rewatch_worthy })
    store.toast(w.rewatch_worthy ? '已移出百看不厌' : '已加入百看不厌')
    await Promise.all([loadAll(true), store.loadDashboard()])
  } catch (err: any) {
    store.toast(err?.message || '操作失败', 'error')
  }
}

async function onToggleFav(w: WorkListItem) {
  try {
    const r: any = await vlApi.setFavorite(w.work_id, !w.is_favorite)
    if (r?.auto_subscribed) store.toast(`已加入收藏，库里没资源已自动加入订阅：${r.auto_subscribe_number || ''}`)
    else if (r?.auto_subscribe_error) store.toast(`已加入收藏，但自动订阅失败：${r.auto_subscribe_error}`, 'error')
    else store.toast(w.is_favorite ? '已取消收藏' : '已加入收藏')
    await Promise.all([loadAll(true), store.loadDashboard()])
  } catch (err: any) {
    store.toast(err?.message || '操作失败', 'error')
  }
}

function diffVal(w: any): number | null {
  if (w.diff != null) return Number(w.diff)
  if (!w.personal_rating || !w.rating) return null
  return Number((Number(w.personal_rating) - Number(w.rating)).toFixed(1))
}

watch(
  () => store.currentSpace,
  () => {
    page.value = 1
    loadAll(true)
  },
)

watch(
  () => store.workMutatedTick,
  () => {
    // C18：详情内修改评分/收藏后刷新当前页，不强行跳回第 1 页
    loadAll(true)
  },
)

onMounted(() => loadAll(false))
</script>

<template>
  <div>
    <!-- 1:1 复原旧版单行顶部栏 -->
    <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:14px;flex-wrap:wrap">
      <div>
        <h1 style="margin:0 0 4px;font-size:22px">评分中心</h1>
        <div class="note">
          {{
            isAv
              ? 'AV 独立域 · 1–10 整分制个人评分（9 分及以上自动进入「百看不厌」· 仅本地保存，绝不回写 Trakt）'
              : `${spaceLabel(store.currentSpace)} · 1–10 整分制（与 Trakt 100% 互通自动回写）· 9 分及以上自动进入「百看不厌」· 严格跟随当前视角模式`
          }}
        </div>
      </div>
      <div style="display:flex;gap:7px;flex-wrap:wrap;align-items:center">
        <button type="button" class="btn ghost sm" :class="{ on: mode === 'unrated' }" @click="switchMode('unrated')">
          极速补打分
        </button>
        <button type="button" class="btn ghost sm" :class="{ on: mode === 'rated' }" @click="switchMode('rated')">
          我的评分榜
        </button>
        <input v-model="q" class="input" :placeholder="isAv ? '搜索番号 / 女优 / 片名…' : '搜索片名…'" style="width:175px" @keyup.enter="page = 1; loadAll()" />
        <CategorySelect
          v-model="categoryFilter"
          :space="store.currentSpace"
          :top-categories="store.dashboard?.top_categories"
          :category-counts="categoryCounts"
          :total-count="categoryFilter ? null : total"
          @change="page = 1; loadAll()"
        />
        <select v-model="sortBy" class="select" @change="page = 1; loadAll()">
          <option value="my_rating">按个人评分</option>
          <option value="recent_played">按最近观看</option>
          <option value="diff_high">{{ isAv ? 'JavDB 低分但我超爱' : '大众低分但我超爱' }}</option>
          <option value="diff_low">{{ isAv ? 'JavDB 高分但我无感' : '大众高分但我无感' }}</option>
          <option value="rating">{{ isAv ? '按 JavDB 评分' : '按公共评分' }}</option>
          <option value="year">{{ isAv ? '按发行年份' : '按上映年份' }}</option>
        </select>
      </div>
    </div>

    <!-- 1:1 复原旧版 .rate-top 左右并列：左 2×2 KPI，右 1–10 金色柱状分布图 -->
    <div v-if="summary" class="rate-top">
      <div class="rate-kpis">
        <div class="rate-kpi clickable" @click="switchMode('rated')">
          <div class="v">{{ summary.rated_count ?? 0 }}</div>
          <div class="k">已评分作品</div>
        </div>
        <div class="rate-kpi">
          <div class="v" style="color:var(--purple)">{{ summary.avg_personal ? Number(summary.avg_personal).toFixed(2) : '—' }}</div>
          <div class="k">个人均分（1–10）</div>
        </div>
        <div class="rate-kpi clickable" @click="setTier('10')">
          <div class="v" style="color:#fde047">{{ hallCount }}</div>
          <div class="k">{{ isAv ? '10 分殿堂佳作' : '10 分殿堂神作' }}</div>
        </div>
        <div class="rate-kpi clickable" @click="switchMode('unrated')">
          <div class="v" style="color:var(--accent)">{{ summary.unrated_played_count ?? 0 }}</div>
          <div class="k">已看未评 · 去补分</div>
        </div>
      </div>

      <div class="rate-dist-card">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <span style="font-size:13px;font-weight:700;color:var(--text)">1–10 个人评分分布（点击任意柱子筛选）</span>
          <span class="note">{{ biasText }}</span>
        </div>
        <div class="rate-bars">
          <div
            v-for="d in orderedDist"
            :key="d.score"
            class="rate-bar-col"
            :class="{ on: mode === 'rated' && scoreFilter === d.score }"
            :title="`${d.score} 分：${d.count} 部（点击筛选）`"
            @click="toggleScoreBar(d.score)"
          >
            <span class="rate-bar-cnt">{{ d.count || '' }}</span>
            <div
              class="rate-bar-fill"
              :style="{ height: `${d.count > 0 ? Math.max(10, Math.round((d.count / maxDistCount) * 74)) : 4}px` }"
            />
            <span class="rate-bar-lbl">{{ d.score }}</span>
          </div>
        </div>
      </div>
    </div>

    <!-- 黄色评分标尺参考条 -->
    <div v-if="anchorLines.length" class="rate-anchors">
      <span v-for="al in anchorLines" :key="al.score">
        <strong style="color:#f5b942">{{ al.score }}分参考：</strong>{{ al.titles.map((t) => `《${t}》`).join(' ') }}
      </span>
    </div>

    <!-- 分档胶囊栏 -->
    <div class="rw-bar">
      <div class="rw-pills">
        <template v-if="mode === 'rated'">
          <button
            v-for="t in tierDefs"
            :key="t.k"
            type="button"
            class="rpill"
            :class="[t.cls, { on: !scoreFilter && tier === t.k }]"
            @click="setTier(t.k)"
          >
            {{ t.lb }} <span style="opacity:.7">{{ t.cnt }}</span>
          </button>
          <button v-if="scoreFilter > 0" type="button" class="rpill gold on" @click="toggleScoreBar(scoreFilter)">
            仅看 {{ scoreFilter }} 分 ×
          </button>
        </template>
        <span v-else class="note">
          {{
            isAv
              ? '极速补打分模式：点击右侧 1–10 任意数字即刻打分（9 分及以上自动加入百看不厌 · AV 独立域本地保存）'
              : '极速补打分模式：点击右侧 1–10 任意数字即刻打分并静默同步回 Trakt（9 分及以上自动加入百看不厌）'
          }}
        </span>
      </div>
      <span class="note">共 {{ total }} 部</span>
    </div>

    <!-- 1:1 复原旧版双列带海报极速评分卡片 .rate-list（#22 小缩略图不盖角标，#13 静默刷新不闪烁） -->
    <div v-if="loading && !loadedOnce" class="card"><span class="note">加载中…</span></div>
    <div v-else-if="items.length === 0" class="card">
      <span class="note">
        {{ mode === 'unrated' ? '太棒了！当前视角下所有已看作品都已评分完毕。' : '当前筛选条件下暂无作品。' }}
      </span>
    </div>
    <div v-else class="rate-list">
      <div v-for="w in items" :key="w.work_id" class="rate-row">
        <div class="rate-thumb" @click="store.openWork(w.work_id)">
          <img :src="w.poster_url" loading="lazy" />
        </div>

        <div class="rate-main">
          <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap">
            <span class="rate-title" @click="store.openWork(w.work_id)">{{ w.title }}</span>
            <span v-if="w.year" class="note">{{ w.year }}{{ isAv ? '' : w.media_type === 'tv' ? ' · 剧集' : ' · 电影' }}</span>
            <span class="mt">{{ isAv ? (w.av_meta?.primary_av_category || 'AV') : (w.category || w.top_group || '') }}</span>
            <span v-if="w.rating" class="note">{{ isAv ? 'JavDB' : 'TMDB' }} ★ {{ Number(w.rating).toFixed(1) }}</span>
            <span v-if="w.personal_rating" class="myr-pill">♥ {{ w.personal_rating }}</span>
            <span v-if="diffVal(w) !== null && diffVal(w)! >= 0.5" class="diff-pos">高公评 +{{ diffVal(w) }}</span>
            <span v-else-if="diffVal(w) !== null && diffVal(w)! <= -0.5" class="diff-neg">低公评 {{ diffVal(w) }}</span>
          </div>

          <div class="rate-btns">
            <button
              v-for="s in 10"
              :key="s"
              type="button"
              class="rq-btn"
              :class="{ ten: s === 10, on: w.personal_rating === s }"
              @click="onQuickScore(w, s)"
            >
              {{ s }}
            </button>
            <button
              type="button"
              class="btn sm"
              :class="w.rewatch_worthy ? '' : 'ghost'"
              style="height:25px;padding:0 8px;font-size:11.5px;margin-left:2px"
              @click="onToggleRewatch(w)"
            >
              {{ w.rewatch_worthy ? '✓ 重刷' : '重刷' }}
            </button>
            <button
              type="button"
              class="btn sm"
              :class="w.is_favorite ? '' : 'ghost'"
              style="height:25px;padding:0 8px;font-size:11.5px"
              @click="onToggleFav(w)"
            >
              {{ w.is_favorite ? '★ 收藏' : '收藏' }}
            </button>
          </div>

          <input
            v-model="noteDrafts[w.work_id]"
            class="rate-note-in"
            placeholder="一句话短评（回车或失焦自动保存）…"
            @keydown.enter.prevent="onQuickNote(w); ($event.target as HTMLInputElement).blur()"
            @blur="onQuickNote(w)"
          />
        </div>
      </div>
    </div>

    <PaginationBar
      :page="page"
      :total-pages="totalPages"
      :total="total"
      unit="部"
      @change="(p) => { page = p; loadAll() }"
    />
  </div>
</template>

<style scoped>
.rate-top {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(260px, 1.25fr);
  gap: 14px;
  margin-bottom: 14px;
}
@media (max-width: 900px) {
  .rate-top {
    grid-template-columns: 1fr;
  }
}
.rate-kpis {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 10px;
}
.rate-kpi {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 13px;
  padding: 14px 16px;
  transition: border-color 0.15s;
}
.rate-kpi.clickable {
  cursor: pointer;
}
.rate-kpi.clickable:hover {
  border-color: var(--border-hi);
}
.rate-kpi .v {
  font-size: 24px;
  font-weight: 800;
  color: var(--text);
  line-height: 1.2;
}
.rate-kpi .k {
  font-size: 12px;
  color: var(--muted);
  margin-top: 4px;
}
.rate-dist-card {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 13px;
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
}
.rate-bars {
  display: grid;
  grid-template-columns: repeat(10, 1fr);
  gap: 6px;
  align-items: end;
  height: 112px;
  padding-top: 12px;
}
.rate-bar-col {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  cursor: pointer;
  height: 100%;
  justify-content: flex-end;
}
.rate-bar-cnt {
  font-size: 10.5px;
  color: var(--muted);
  font-weight: 600;
}
.rate-bar-fill {
  width: 100%;
  border-radius: 5px 5px 2px 2px;
  background: linear-gradient(180deg, rgba(250, 204, 21, 0.85), rgba(245, 158, 11, 0.42));
  min-height: 4px;
  transition: all 0.16s;
}
.rate-bar-col:hover .rate-bar-fill {
  filter: brightness(1.2);
}
.rate-bar-col.on .rate-bar-fill {
  background: linear-gradient(180deg, #60a5fa, #3b82f6);
  box-shadow: 0 0 12px rgba(96, 165, 250, 0.45);
}
.rate-bar-lbl {
  font-size: 11px;
  color: var(--text2);
  font-weight: 700;
}
.rate-anchors {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
  padding: 10px 14px;
  border-radius: 11px;
  background: rgba(250, 204, 21, 0.06);
  border: 1px solid rgba(250, 204, 21, 0.2);
  margin-bottom: 12px;
  font-size: 12px;
  color: var(--text2);
}
.rw-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  background: rgba(255, 255, 255, 0.028);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 10px 14px;
  margin-bottom: 14px;
}
.rw-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  flex: 1;
}
.rpill {
  height: 28px;
  padding: 0 11px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.03);
  color: var(--muted);
  font-size: 12px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  transition: all 0.14s;
}
.rpill:hover {
  color: var(--text);
  border-color: var(--border2);
}
.rpill.on {
  background: var(--accent-bg);
  border-color: var(--border-hi);
  color: var(--accent);
  font-weight: 600;
}
.rpill.gold.on {
  background: rgba(245, 185, 66, 0.16);
  border-color: rgba(245, 185, 66, 0.5);
  color: #f5b942;
}
.rpill.green.on {
  background: rgba(52, 211, 153, 0.16);
  border-color: rgba(52, 211, 153, 0.5);
  color: #6ee7b7;
}
.rpill.pink.on {
  background: rgba(244, 114, 182, 0.16);
  border-color: rgba(244, 114, 182, 0.5);
  color: #fbcfe8;
}
.rate-list {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
@media (max-width: 980px) {
  .rate-list {
    grid-template-columns: 1fr;
  }
}
.rate-row {
  display: flex;
  gap: 12px;
  align-items: stretch;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 13px;
  padding: 11px 13px;
  transition: border-color 0.15s;
}
.rate-row:hover {
  border-color: var(--border-hi);
}
.rate-thumb {
  position: relative;
  width: 64px;
  height: 96px;
  border-radius: 8px;
  overflow: hidden;
  flex-shrink: 0;
  background: #111722;
  cursor: pointer;
  align-self: center;
}
.rate-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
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
.rate-row:hover .mini-fav,
.mini-fav.on {
  opacity: 1;
}
.mini-fav.on {
  background: rgba(239, 68, 68, 0.92);
  color: #fff;
}
.rate-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 7px;
}
.rate-title {
  font-weight: 700;
  font-size: 14.5px;
  color: var(--text);
  cursor: pointer;
}
.rate-title:hover {
  color: var(--accent);
}
.mt {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border);
  color: var(--text2);
}
.myr-pill {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  padding: 1px 8px;
  font-size: 11px;
  font-weight: 650;
  color: var(--purple);
  background: rgba(167, 139, 250, 0.16);
}
.rate-btns {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  align-items: center;
}
.rq-btn {
  width: 26px;
  height: 25px;
  border-radius: 6px;
  border: 1px solid var(--border2);
  background: rgba(255, 255, 255, 0.03);
  color: var(--text2);
  font-size: 11.5px;
  font-weight: 700;
  cursor: pointer;
  transition: all 0.12s;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.rq-btn:hover {
  border-color: rgba(250, 204, 21, 0.6);
  color: #f5b942;
  background: rgba(250, 204, 21, 0.1);
}
.rq-btn.on {
  background: linear-gradient(135deg, #facc15, #f59e0b);
  color: #111827;
  border-color: transparent;
  box-shadow: 0 0 10px rgba(250, 204, 21, 0.35);
}
.rq-btn.ten:hover,
.rq-btn.ten.on {
  background: linear-gradient(135deg, #fde047, #f97316);
  color: #111827;
  border-color: transparent;
}
.diff-pos {
  font-size: 11px;
  font-weight: 700;
  padding: 2px 7px;
  border-radius: 99px;
  background: rgba(52, 211, 153, 0.14);
  color: #6ee7b7;
  border: 1px solid rgba(52, 211, 153, 0.32);
}
.diff-neg {
  font-size: 11px;
  font-weight: 700;
  padding: 2px 7px;
  border-radius: 99px;
  background: rgba(148, 163, 184, 0.12);
  color: #94a3b8;
  border: 1px solid rgba(148, 163, 184, 0.25);
}
.rate-note-in {
  width: 100%;
  height: 28px;
  border-radius: 7px;
  border: 1px solid var(--border2);
  background: rgba(255, 255, 255, 0.03);
  color: var(--text);
  padding: 0 9px;
  font-size: 12px;
}
.rate-note-in:focus {
  outline: none;
  border-color: var(--border-hi);
}
</style>
