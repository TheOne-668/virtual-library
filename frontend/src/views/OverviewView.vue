<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { vlApi } from '../api/client'
import FoldableCard from '../components/FoldableCard.vue'
import { useBtnFeedback } from '../composables/useBtnFeedback'
import { useAppStore } from '../stores/app'
import type { AiInsightsResponse } from '../types/vl'
import { posterUrlWithAspect, thumbUrl } from '../utils/poster'

const store = useAppStore()
const router = useRouter()
const fb = useBtnFeedback()

// 趋势追踪时间窗：30d / 12w / 12m
const hbTrend = ref<'30d' | '12w' | '12m'>('30d')

// Emby 源请求统计（1:1 复原旧版 + 默认折叠 + 按服务器优先级排序）
const statHours = ref<number>(24)
const statsLoading = ref(false)
const statsStatusMode = ref<'idle' | 'loading' | 'done' | 'fail'>('idle')
const statsStatusTxt = ref('')
const providerStats = ref<any>(null)
const resettingCircuitId = ref('')
const subBusyIds = reactive<Record<string, boolean>>({})
const subDoneIds = reactive<Record<string, boolean>>({})

// 同步与请求策略设置面板
const showPolicy = ref(false)
const syncPolicy = reactive({
  watch_interval_days: 1,
  today_watch_interval_hours: 4,
  sync_interval_hours: 24,
  event_notify_enabled: true,
  on_demand_query_enabled: true,
  auto_relogin_enabled: true,
})

const hb = computed<any>(() => store.dashboard?.home_board || null)
const hbOverview = computed<any>(() => hb.value?.overview || {})
const isAv = computed(() => store.currentSpace === 'av')
const geminiReady = computed(() => !isAv.value && Boolean(store.dashboard?.gemini?.ready))

// AI 观影画像报告（按需手动触发，绝不后台自动烧额度，AV 域硬隔离）
const aiInsightsLoading = ref(false)
const aiInsights = ref<AiInsightsResponse | null>(null)
const aiInsightsErr = ref('')

watch(
  () => store.currentSpace,
  () => {
    aiInsights.value = null
    aiInsightsErr.value = ''
  },
)

async function onGenerateAiInsights() {
  if (!geminiReady.value || aiInsightsLoading.value) return
  aiInsightsLoading.value = true
  aiInsightsErr.value = ''
  try {
    const res = (await vlApi.aiViewingInsights(store.currentSpace)) as AiInsightsResponse
    aiInsights.value = res
  } catch (err: any) {
    aiInsightsErr.value = err?.message || '生成观影画像失败，请稍后重试'
    store.toast(aiInsightsErr.value, 'error')
  } finally {
    aiInsightsLoading.value = false
  }
}

const modePillClass = computed(() =>
  store.currentSpace === 'av' ? 'pink' : store.currentSpace === 'midnight' ? 'purple' : 'blue',
)

function fmt(n: any): string {
  const num = Number(n || 0)
  return Number.isFinite(num) ? num.toLocaleString('zh-CN') : '0'
}

// 6 张克制暗色琉璃风 KPI 卡（AV 模式语义自动适配 AV 独立域）
const hbKpis = computed(() => {
  const o = hbOverview.value
  if (isAv.value) {
    return [
      { n: fmt(o.av_owned ?? o.movies), l: 'AV 作品（已入库）', s: o.av_intent ? `意向 ${fmt(o.av_intent)} 部` : 'AV 独立基本盘', tone: 'rose', icon: 'film' },
      { n: fmt(o.av_zh_sub ?? 0), l: '中文字幕', s: '已识别中字版本', tone: 'blue', icon: 'sub' },
      { n: fmt(o.av_actress_count ?? 0), l: '收录女优 / 创作者', s: '本地自动归集', tone: 'purple', icon: 'layers' },
      { n: fmt(o.play_count), l: '播放次数', s: 'AV 独立统计', tone: 'gold', icon: 'play' },
      { n: fmt(o.active_audience), l: '活跃观众', s: '', tone: 'green', icon: 'user' },
      { n: fmt(o.duration_hours), l: '播放时长（小时）', s: '', tone: 'teal', icon: 'clock' },
    ]
  }
  return [
    { n: fmt(o.movies), l: '电影（已入库）', s: `意向 ${fmt(o.movies_intent)} 部`, tone: 'blue', icon: 'film' },
    { n: fmt(o.series), l: '剧集（已入库）', s: `意向 ${fmt(o.series_intent)} 部`, tone: 'teal', icon: 'tv' },
    { n: fmt(o.episodes), l: '总集数（已入库）', s: `意向集数 ${fmt(o.episodes_intent)} 集`, tone: 'purple', icon: 'layers' },
    { n: fmt(o.play_count), l: '播放次数', s: '', tone: 'gold', icon: 'play' },
    { n: fmt(o.active_audience), l: '活跃观众', s: '', tone: 'green', icon: 'user' },
    { n: fmt(o.duration_hours), l: '播放时长（小时）', s: '', tone: 'rose', icon: 'clock' },
  ]
})

const hbLibraries = computed<any[]>(() => hb.value?.libraries || [])
const hbRecent = computed<any[]>(() => hb.value?.recent || [])
const hbContinue = computed<any[]>(() => hb.value?.continue || [])
const hbRanking = computed<any[]>(() => hb.value?.ranking || [])

// SVG 折线图计算（新增面积渐变填充）
const SVG_W = 640
const SVG_H = 190
const SVG_PL = 48
const SVG_PR = 14
const SVG_PT = 12
const SVG_PB = 26

const trendPoints = computed<Array<{ label: string; value: number }>>(() => {
  const arr = hb.value?.trends?.[hbTrend.value]
  return Array.isArray(arr) ? arr : []
})

const trendChart = computed(() => {
  const arr = trendPoints.value
  const maxV = Math.max(1, ...arr.map((x) => Number(x.value || 0)))
  const step0 = maxV / 4
  const mag = Math.pow(10, Math.floor(Math.log10(Math.max(0.0001, step0))))
  const norm = step0 / mag
  const mult = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10
  const yStep = Math.max(1, Math.round(mult * mag))
  const yMax = yStep * Math.ceil(maxV / yStep)
  const yTicks: number[] = []
  for (let v = 0; v <= yMax; v += yStep) yTicks.push(v)
  const tx = (i: number) => SVG_PL + (i * (SVG_W - SVG_PL - SVG_PR)) / Math.max(1, arr.length - 1)
  const ty = (v: number) => SVG_PT + (1 - v / yMax) * (SVG_H - SVG_PT - SVG_PB)
  const coords = arr.map((x, i) => ({ x: tx(i), y: ty(Number(x.value || 0)) }))
  const polyline = coords.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ')
  const baseY = ty(0).toFixed(1)
  const areaPath =
    coords.length > 1
      ? `M ${coords[0].x.toFixed(1)},${baseY} ` +
        coords.map((p) => `L ${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ') +
        ` L ${coords[coords.length - 1].x.toFixed(1)},${baseY} Z`
      : ''
  const xStep = Math.max(1, Math.ceil(arr.length / 6))
  const xLabels = arr
    .map((x, i) => ({ i, label: x.label, x: tx(i) }))
    .filter((_, i) => i % xStep === 0)
  return { maxV, yTicks, ty, polyline, areaPath, xLabels }
})

function yearTypeLine(x: any): string {
  const parts: string[] = []
  if (x.year) parts.push(String(x.year))
  if (isAv.value) {
    if (x.primary_av_category || x.category) {
      parts.push(String(x.primary_av_category || x.category))
    }
    return parts.join(' · ')
  }
  if (x.media_type === 'tv') {
    parts.push(x.episode_count ? `剧集 · ${x.episode_count} 集` : '剧集')
  } else if (x.media_type === 'movie') {
    parts.push('电影')
  }
  return parts.join(' · ')
}

function continueMeta(x: any): string {
  const yt = yearTypeLine(x)
  const tail = x.next_label ? `下集 ${x.next_label}` : x.last_label || '继续观看'
  return [yt, tail].filter(Boolean).join(' · ')
}

function goLibraryCat(name: string) {
  if (!name) {
    router.push('/library')
    return
  }
  router.push({ path: '/library', query: { category: name } })
}

async function onToggleFav(x: any) {
  if (!x.work_id) return
  try {
    const next = !x.is_favorite
    const r: any = await vlApi.setFavorite(x.work_id, next)
    x.is_favorite = next
    if (r?.auto_subscribed) store.toast(`已收藏，库里没资源已自动加入订阅：${r.auto_subscribe_number || x.title}`)
    else if (r?.auto_subscribe_error) store.toast(`已收藏，但自动订阅失败：${r.auto_subscribe_error}`, 'error')
    else store.toast(next ? `已收藏：${x.title}` : `已取消收藏：${x.title}`)
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '收藏失败', 'error')
  }
}

function isCardSub(x: any): boolean {
  if (x.work_id in subDoneIds) return Boolean(subDoneIds[x.work_id])
  return Boolean(x.is_subscribed)
}

async function onQuickSub(x: any) {
  if (!x.work_id || subBusyIds[x.work_id]) return
  subBusyIds[x.work_id] = true
  const currentlySub = isCardSub(x)
  try {
    if (isAv.value) {
      const avCode = String(x.canonical_code || x.number || '').trim() || (String(x.title || '').match(/\b([A-Za-z]{2,6}-\d{2,5}|FC2-PPV-\d{5,8})\b/i)?.[1] || String(x.title || '')).toUpperCase()
      if (currentlySub) {
        await vlApi.cancelAvdbSubscription(avCode)
        subDoneIds[x.work_id] = false
        store.toast(`已取消 AVDB 订阅：${avCode}`)
      } else {
        await vlApi.pushAvdbSubscription({ number: avCode, title: x.title, require_cnsub: true })
        subDoneIds[x.work_id] = true
        store.toast(`已推送 AVDB 订阅：${avCode}`)
      }
    } else {
      if (currentlySub) {
        await vlApi.cancelMpSubscribe(x.work_id)
        subDoneIds[x.work_id] = false
        store.toast(`已取消 MoviePilot 订阅：${x.title}`)
      } else {
        await vlApi.pushMpSubscribe(x.work_id)
        subDoneIds[x.work_id] = true
        store.toast(`已推送 MoviePilot 订阅：${x.title}`)
      }
    }
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || (currentlySub ? '取消订阅失败' : '推送订阅失败'), 'error')
  } finally {
    subBusyIds[x.work_id] = false
  }
}

// Emby 源请求统计计算（#23 按服务器优先级排序，MP/外部集成放末尾）
const statsBadgeText = computed(() => {
  const d = providerStats.value
  if (!d) return ''
  const t = d.totals || {}
  return `${d.window_label || ''} · 共 ${fmt(t.total)} 次 · 401 ${fmt(t.auth_error)} · 错误率 ${t.error_rate ?? 0}%`
})

const statsFullSummary = computed(() => {
  const d = providerStats.value
  if (!d) return ''
  const t = d.totals || {}
  const since = d.data_since ? ` · 记账自 ${String(d.data_since).replace('T', ' ').slice(5, 16)}` : ''
  return `${d.window_label || ''} · 共 ${fmt(t.total)} 次 · 成功 ${fmt(t.ok)} · 401 ${fmt(t.auth_error)} · 错误率 ${t.error_rate ?? 0}%${since}`
})

const statsAlerts = computed<any[]>(() => providerStats.value?.alerts || [])

const statSources = computed<any[]>(() => {
  const raw = (providerStats.value?.sources || []).filter((x: any) => x.kind !== 'emby' || Number(x.total || 0) > 0)
  // 按服务器优先级排序（与「接入外部 Emby 服务器」顺序一致；MP 放末尾）
  const orderMap = new Map<string, number>()
  const dashSrcs = store.dashboard?.sources || []
  dashSrcs.forEach((s: any, idx: number) => {
    if (s.source_id) orderMap.set(s.source_id, idx)
  })
  return [...raw].sort((a: any, b: any) => {
    const aMp = a.kind === 'mp' ? 1 : 0
    const bMp = b.kind === 'mp' ? 1 : 0
    if (aMp !== bMp) return aMp - bMp
    const ap = Number(a.provider_priority ?? 9999)
    const bp = Number(b.provider_priority ?? 9999)
    if (ap !== bp) return ap - bp
    const ao = orderMap.has(a.source_id) ? orderMap.get(a.source_id)! : 9999
    const bo = orderMap.has(b.source_id) ? orderMap.get(b.source_id)! : 9999
    return ao - bo
  })
})

function isCircuitOpen(x: any): boolean {
  const c = x.circuit || {}
  return Boolean(c.state && c.state !== 'closed')
}

function srcBadge(x: any): { cls: string; txt: string } {
  const c = x.circuit || {}
  const open = isCircuitOpen(x)
  const cls = open
    ? 'bad'
    : !x.provider_enabled
      ? 'off'
      : x.error_rate > 50 && x.total >= 20 && x.health_status !== 'ok'
        ? 'warn'
        : x.auth_error > 0 && c.consecutive_auth_failures > 0
          ? 'warn'
          : 'ok'
  const txt =
    x.kind === 'mp'
      ? '订阅中心'
      : open
        ? c.reason === 'auth'
          ? '🔴 token失效·熔断中'
          : '🔴 熔断中'
        : !x.provider_enabled
          ? '未启用'
          : x.total === 0
            ? '无请求'
            : x.error_rate > 50 && x.total >= 20 && x.health_status !== 'ok'
              ? '错误率高'
              : '正常'
  return { cls, txt }
}

function rateColor(rate: number): string {
  if (rate > 50) return 'var(--red)'
  if (rate > 10) return 'var(--gold)'
  return 'var(--green)'
}

function endpointsSummary(x: any): string {
  const ep = x.endpoints || {}
  const epN = (k: string) => Number((ep[k] || {}).total || 0)
  const parts = [
    `聚合 ${fmt(epN('items') + epN('episodes'))}（items ${fmt(epN('items'))}/episodes ${fmt(epN('episodes'))}）`,
    `测速 ${fmt(epN('test'))}`,
    `搜索 ${fmt(epN('search'))}`,
    `重登 ${fmt(epN('relogin'))}`,
  ]
  for (const k of Object.keys(ep)) {
    if (!['items', 'episodes', 'test', 'search', 'relogin'].includes(k) && epN(k) > 0) {
      parts.push(`${k === 'playback_info' ? '播放信息' : k} ${fmt(epN(k))}`)
    }
  }
  return parts.join(' · ')
}

function srcTrendBars(x: any): Array<{ label: string; total: number; ok: number; errors: number; auth_error: number; pct: number; isErr: boolean }> {
  const raw = statHours.value <= 24 ? x.hourly || [] : x.daily || []
  const maxT = Math.max(1, ...raw.map((t: any) => Number(t.total || 0)))
  return raw.map((t: any) => ({
    label: String(t.label || ''),
    total: Number(t.total || 0),
    ok: Number(t.ok || 0),
    errors: Number(t.errors || 0),
    auth_error: Number(t.auth_error || 0),
    pct: Math.max(4, Math.round((Number(t.total || 0) * 100) / maxT)),
    isErr: Number(t.errors || 0) > 0 && Number(t.errors || 0) >= Number(t.ok || 0),
  }))
}

async function loadStats(manual = false) {
  if (!store.isAdmin) return
  if (statsLoading.value) return
  statsLoading.value = true
  statsStatusMode.value = 'loading'
  statsStatusTxt.value = manual ? '正在逐线测速（每服串行、限流防刷）…' : '正在刷新统计…'
  try {
    if (manual) {
      await fb.run(
        'refreshStats',
        async () => {
          try {
            const tr = await vlApi.testAllProviders()
            statsStatusTxt.value = `测速完成 ${tr.ok_servers ?? 0}/${tr.total_servers ?? 0} 台连通，正在刷新统计…`
          } catch (e: any) {
            statsStatusTxt.value = `测速失败（${e?.message || '未知错误'}），继续刷新统计…`
          }
          providerStats.value = await vlApi.getProviderStats(statHours.value, 1)
        },
        { loadingLabel: '测速刷新中…', okLabel: '✓ 已刷新', failLabel: '✕ 刷新失败' },
      )
    } else {
      providerStats.value = await vlApi.getProviderStats(statHours.value, 0)
    }
    statsStatusMode.value = 'done'
    statsStatusTxt.value = `已更新 ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`
  } catch (err: any) {
    statsStatusMode.value = 'fail'
    statsStatusTxt.value = `刷新失败：${err?.message || '读取统计失败'}`
  } finally {
    statsLoading.value = false
  }
}

async function onResetCircuit(x: any) {
  if (!window.confirm(`确认重置「${x.name}」的熔断？请先确认 token 已换好，重置后立即恢复探测。`)) return
  resettingCircuitId.value = x.source_id
  try {
    await vlApi.resetProviderCircuit(x.source_id)
    store.toast('熔断已重置，恢复探测')
    await loadStats(false)
  } catch (err: any) {
    store.toast(err?.message || '重置熔断失败', 'error')
  } finally {
    resettingCircuitId.value = ''
  }
}

async function loadPolicy() {
  if (!store.isAdmin) return
  try {
    const p = await vlApi.getSyncPolicy()
    if (p) {
      syncPolicy.watch_interval_days = Number(p.watch_interval_days ?? 1)
      syncPolicy.today_watch_interval_hours = Number(p.today_watch_interval_hours ?? 4)
      syncPolicy.sync_interval_hours = Number(p.sync_interval_hours ?? 24)
      syncPolicy.event_notify_enabled = p.event_notify_enabled !== false
      syncPolicy.on_demand_query_enabled = p.on_demand_query_enabled !== false
      syncPolicy.auto_relogin_enabled = p.auto_relogin_enabled !== false
    }
  } catch {
    // 忽略非关键失败
  }
}

async function onSavePolicy() {
  try {
    await fb.run(
      'savePolicy',
      async () => {
        await vlApi.saveSyncPolicy({ ...syncPolicy })
        store.toast('已保存同步与请求策略')
      },
      { loadingLabel: '保存中…', okLabel: '✓ 已保存', failLabel: '✕ 保存失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '保存策略失败', 'error')
  }
}

onMounted(async () => {
  if (!store.dashboard) {
    await store.loadDashboard()
  }
  await Promise.all([loadStats(false), loadPolicy()])
})
</script>

<template>
  <div>
    <!-- 虚拟 Emby 服看板（#1 暗色琉璃配色 + #3 AV 语义适配） -->
    <section class="home-board">
      <div v-if="!hb" class="note">虚拟 Emby 服看板数据加载中…</div>
      <template v-else>
        <div class="hb-head">
          <span class="hb-title">虚拟 Emby 服看板</span>
          <span class="pill" :class="modePillClass">{{ hb.mode_label || '' }}</span>
          <span class="note">{{ hb.date || '' }} · {{ hb.scope_label || '虚拟服口径' }}</span>
        </div>
        <div v-if="hb.note" class="hb-note">{{ hb.note }}</div>

        <!-- 6 张暗色琉璃风 KPI 卡（带微光底色与图标徽标） -->
        <div class="hb-kpis">
          <div v-for="k in hbKpis" :key="k.l" class="hb-kpi" :class="`tone-${k.tone}`">
            <div class="kpi-top">
              <div class="n">{{ k.n }}</div>
              <span class="kpi-ico">
                <svg v-if="k.icon === 'film'" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="4" width="20" height="16" rx="2" /><line x1="7" y1="4" x2="7" y2="20" /><line x1="17" y1="4" x2="17" y2="20" /></svg>
                <svg v-else-if="k.icon === 'tv'" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="7" width="20" height="14" rx="2" /><polyline points="17 2 12 7 7 2" /></svg>
                <svg v-else-if="k.icon === 'sub'" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="5" width="20" height="14" rx="2" /><line x1="6" y1="15" x2="12" y2="15" /><line x1="15" y1="15" x2="18" y2="15" /></svg>
                <svg v-else-if="k.icon === 'layers'" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="12 2 2 7 12 12 22 7 12 2" /><polyline points="2 17 12 22 22 17" /><polyline points="2 12 12 17 22 12" /></svg>
                <svg v-else-if="k.icon === 'play'" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10" /><polygon points="10 8 16 12 10 16 10 8" /></svg>
                <svg v-else-if="k.icon === 'user'" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2" /><circle cx="12" cy="7" r="4" /></svg>
                <svg v-else width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10" /><polyline points="12 6 12 12 16 14" /></svg>
              </span>
            </div>
            <div class="l">{{ k.l }}</div>
            <div v-if="k.s" class="s">{{ k.s }}</div>
          </div>
        </div>

        <!-- 我的媒体库（横版封面墙，常规/午夜/AV 三空间全覆盖） -->
        <div class="hb-sec">
          <h3 class="sec-h"><span class="sec-bar bar-blue" />我的媒体库</h3>
          <div v-if="!hbLibraries.length" class="note">当前视角暂无媒体库数据</div>
          <div v-else class="hb-libs">
            <div
              v-for="lib in hbLibraries"
              :key="lib.name"
              class="hb-lib"
              :title="lib.name"
              @click="goLibraryCat(lib.category || lib.name)"
            >
              <img
                v-if="lib.poster_url"
                :src="thumbUrl(lib.poster_url, 720)"
                :alt="lib.name"
                loading="eager"
                decoding="async"
                fetchpriority="high"
                @error="($event.target as HTMLImageElement).style.display = 'none'"
              />
              <template v-if="lib.has_custom || !lib.poster_url">
                <div class="hb-lib-t">{{ lib.name }}</div>
                <div class="hb-lib-c">{{ fmt(lib.count) }} 部</div>
              </template>
            </div>
          </div>
        </div>

        <!-- 最近入库 + 继续播放（左右等高并列，含 MP 风格悬浮介绍与左下搜索/右下收藏） -->
        <div class="hb-row">
          <div class="hb-sec">
            <h3 class="sec-h"><span class="sec-bar bar-teal" />最近入库</h3>
            <div v-if="!hbRecent.length" class="note">暂无最近入库</div>
            <div v-else class="hb-posters">
              <div
                v-for="x in hbRecent"
                :key="x.work_id"
                class="hb-poster"
                :title="x.title || ''"
                @click="store.openWork(x.work_id)"
              >
                <div class="hb-img-wrap">
                  <img
                    :src="isAv ? posterUrlWithAspect(x.poster_url, { width: 360, isAv: true, aspect: 'portrait' }) : thumbUrl(x.poster_url, 360)"
                    :alt="x.title"
                    loading="lazy"
                    decoding="async"
                  />
                  <span v-if="x.is_played" class="mini-tick">✓</span>
                  <span v-if="x.rating || x.personal_rating" class="mini-score-wrap">
                    <span v-if="x.rating" class="mini-score" :title="isAv ? 'JavDB 评分' : '公众评分'">★ {{ Number(x.rating).toFixed(1) }}</span>
                    <span v-if="x.personal_rating" class="mini-score my" title="我的个人评分">♥ {{ x.personal_rating }}</span>
                  </span>
                  <div class="hb-hover">
                    <div v-if="x.year" class="hb-h-y">{{ x.year }}</div>
                    <div class="hb-h-t">{{ x.title }}</div>
                    <div v-if="x.overview" class="hb-h-ov">{{ x.overview }}</div>
                    <div class="hb-h-acts">
                      <button
                        type="button"
                        class="hb-ico-btn"
                        :class="{ done: isCardSub(x) }"
                        :title="isCardSub(x) ? '已订阅 · 点击取消订阅' : isAv ? '推 AVDB 订阅' : '推 MoviePilot 订阅'"
                        @click.stop="onQuickSub(x)"
                      >
                        <svg v-if="isCardSub(x)" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12" /></svg>
                        <svg v-else width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><circle cx="11" cy="11" r="7.5" /><line x1="20" y1="20" x2="16.4" y2="16.4" /></svg>
                      </button>
                      <button
                        type="button"
                        class="hb-ico-btn heart"
                        :class="{ on: x.is_favorite }"
                        @click.stop="onToggleFav(x)"
                      >
                        <svg width="15" height="15" viewBox="0 0 24 24" :fill="x.is_favorite ? 'currentColor' : 'none'" stroke="currentColor" stroke-width="2.1"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z" /></svg>
                      </button>
                    </div>
                  </div>
                </div>
                <div class="t">{{ x.title || '' }}</div>
                <div class="m">{{ yearTypeLine(x) }}</div>
              </div>
            </div>
          </div>

          <div class="hb-sec">
            <h3 class="sec-h"><span class="sec-bar bar-purple" />继续播放</h3>
            <div v-if="!hbContinue.length" class="note">暂无继续播放</div>
            <div v-else class="hb-posters">
              <div
                v-for="x in hbContinue"
                :key="x.work_id"
                class="hb-poster"
                :title="x.title || ''"
                @click="store.openWork(x.work_id)"
              >
                <div class="hb-img-wrap">
                  <img
                    :src="isAv ? posterUrlWithAspect(x.poster_url, { width: 360, isAv: true, aspect: 'portrait' }) : thumbUrl(x.poster_url, 360)"
                    :alt="x.title"
                    loading="lazy"
                    decoding="async"
                  />
                  <span v-if="x.is_played" class="mini-tick">✓</span>
                  <span v-if="x.rating || x.personal_rating" class="mini-score-wrap">
                    <span v-if="x.rating" class="mini-score" :title="isAv ? 'JavDB 评分' : '公众评分'">★ {{ Number(x.rating).toFixed(1) }}</span>
                    <span v-if="x.personal_rating" class="mini-score my" title="我的个人评分">♥ {{ x.personal_rating }}</span>
                  </span>
                  <div class="hb-hover">
                    <div v-if="x.year" class="hb-h-y">{{ x.year }}</div>
                    <div class="hb-h-t">{{ x.title }}</div>
                    <div v-if="x.overview" class="hb-h-ov">{{ x.overview }}</div>
                    <div class="hb-h-acts">
                      <button
                        type="button"
                        class="hb-ico-btn"
                        :class="{ done: isCardSub(x) }"
                        :title="isCardSub(x) ? '已订阅 · 点击取消订阅' : isAv ? '推 AVDB 订阅' : '推 MoviePilot 订阅'"
                        @click.stop="onQuickSub(x)"
                      >
                        <svg v-if="isCardSub(x)" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12" /></svg>
                        <svg v-else width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><circle cx="11" cy="11" r="7.5" /><line x1="20" y1="20" x2="16.4" y2="16.4" /></svg>
                      </button>
                      <button
                        type="button"
                        class="hb-ico-btn heart"
                        :class="{ on: x.is_favorite }"
                        @click.stop="onToggleFav(x)"
                      >
                        <svg width="15" height="15" viewBox="0 0 24 24" :fill="x.is_favorite ? 'currentColor' : 'none'" stroke="currentColor" stroke-width="2.1"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z" /></svg>
                      </button>
                    </div>
                  </div>
                </div>
                <div class="t">{{ x.title || '' }}</div>
                <div class="m">{{ continueMeta(x) }}</div>
              </div>
            </div>
          </div>
        </div>

        <!-- 趋势追踪（含面积渐变填充）+ 观影排行榜（左右等高并列） -->
        <div class="hb-row">
          <div class="hb-sec">
            <div class="hb-trend-head">
              <h3 class="sec-h" style="margin:0"><span class="sec-bar bar-gold" />趋势追踪</h3>
              <div style="display:flex;gap:5px">
                <button
                  v-for="opt in [
                    { k: '30d', l: '30天' },
                    { k: '12w', l: '12周' },
                    { k: '12m', l: '12月' },
                  ]"
                  :key="opt.k"
                  type="button"
                  class="rpill"
                  :class="{ on: hbTrend === opt.k }"
                  @click="hbTrend = opt.k as any"
                >
                  {{ opt.l }}
                </button>
              </div>
            </div>

            <svg :viewBox="`0 0 ${SVG_W} ${SVG_H}`" style="width:100%;height:auto;display:block">
              <defs>
                <linearGradient id="vlTrendArea" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stop-color="#60a5fa" stop-opacity="0.34" />
                  <stop offset="100%" stop-color="#60a5fa" stop-opacity="0.01" />
                </linearGradient>
              </defs>
              <template v-for="v in trendChart.yTicks" :key="v">
                <line
                  :x1="SVG_PL"
                  :x2="SVG_W - SVG_PR"
                  :y1="trendChart.ty(v).toFixed(1)"
                  :y2="trendChart.ty(v).toFixed(1)"
                  :stroke="v === 0 ? 'rgba(255,255,255,.18)' : 'rgba(255,255,255,.07)'"
                  stroke-width="1"
                />
                <text
                  :x="SVG_PL - 7"
                  :y="(trendChart.ty(v) + 4).toFixed(1)"
                  fill="#98989f"
                  font-size="11"
                  text-anchor="end"
                >
                  {{ fmt(v) }}
                </text>
              </template>
              <path v-if="trendChart.areaPath" :d="trendChart.areaPath" fill="url(#vlTrendArea)" />
              <polyline
                v-if="trendChart.polyline"
                :points="trendChart.polyline"
                fill="none"
                stroke="#60a5fa"
                stroke-width="2.2"
                stroke-linecap="round"
                stroke-linejoin="round"
              />
              <text
                v-for="xl in trendChart.xLabels"
                :key="xl.i"
                :x="xl.x.toFixed(0)"
                :y="SVG_H - 6"
                fill="#98989f"
                font-size="11"
                text-anchor="middle"
              >
                {{ xl.label }}
              </text>
            </svg>
            <div class="note" style="margin-top:4px">播放次数趋势 · 峰值 {{ fmt(trendChart.maxV) }}</div>
          </div>

          <div class="hb-sec">
            <h3 class="sec-h"><span class="sec-bar bar-rose" />观影排行榜</h3>
            <div v-if="!hbRanking.length" class="note">暂无观影数据</div>
            <div v-else style="display:flex;flex-direction:column;gap:8px">
              <div v-for="(rk, idx) in hbRanking" :key="rk.name || idx" class="hb-rank-row">
                <div class="hb-rank-no">{{ idx + 1 }}</div>
                <div style="flex:1">
                  <strong>{{ rk.name }}</strong>
                  <div class="note">{{ fmt(rk.play_count) }} 次播放</div>
                </div>
                <strong>{{ fmt(rk.duration_hours) }} 小时</strong>
              </div>
            </div>
          </div>
        </div>
      </template>
    </section>

    <!-- AI 观影画像报告（仅常规 / 午夜空间且 Gemini 已就绪时展示，按需点击生成） -->
    <section v-if="geminiReady" class="card ai-insights-card" style="margin-bottom:16px">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
        <div>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <strong style="font-size:15.5px">AI 观影画像报告</strong>
            <span class="pill" :class="modePillClass">
              {{ store.currentSpace === 'midnight' ? '午夜影视域' : '常规影视域' }}
            </span>
            <span v-if="aiInsights?.persona_title" class="pill gold">{{ aiInsights.persona_title }}</span>
          </div>
          <div class="note" style="margin-top:3px">
            基于你的个人评分、百看不厌、观看记录与藏片结构生成深度影迷洞察（仅手动点击触发，不自动消耗额度）
          </div>
        </div>
        <button
          type="button"
          class="btn sm"
          :disabled="aiInsightsLoading"
          @click="onGenerateAiInsights"
        >
          {{ aiInsightsLoading ? '正在分析片库与口味…' : aiInsights ? '重新生成画像' : '生成本期观影画像' }}
        </button>
      </div>

      <div v-if="aiInsightsErr" class="note" style="color:#fca5a5;margin-top:10px">{{ aiInsightsErr }}</div>

      <div v-else-if="aiInsights" class="ai-ins-body">
        <div class="ai-ins-summary">
          {{ aiInsights.summary }}
        </div>

        <div v-if="aiInsights.taste_tags.length" style="display:flex;gap:6px;flex-wrap:wrap;margin-top:10px">
          <span v-for="tg in aiInsights.taste_tags" :key="tg" class="pill blue">{{ tg }}</span>
        </div>

        <div class="ai-ins-grid">
          <div v-if="aiInsights.highlights.length" class="ai-ins-col">
            <div class="ai-ins-sub">核心亮点与偏好</div>
            <div v-for="(h, idx) in aiInsights.highlights" :key="idx" class="ai-ins-item">
              <strong>{{ h.title }}</strong>
              <p>{{ h.detail }}</p>
            </div>
          </div>

          <div v-if="aiInsights.blind_spots.length" class="ai-ins-col">
            <div class="ai-ins-sub">值得探索的新方向</div>
            <div v-for="(b, idx) in aiInsights.blind_spots" :key="idx" class="ai-ins-item">
              <strong>{{ b.direction }}</strong>
              <p>{{ b.reason }}</p>
            </div>
          </div>
        </div>

        <div class="note" style="margin-top:10px">
          分析口径：{{ aiInsights.basis_label }} · 模型：{{ aiInsights.model }}
        </div>
      </div>
    </section>

    <!-- #2 Emby 源请求统计：默认折叠 + 标题栏摘要/告警胶囊 + #23 按服优先级排序 + 单行 5 列对齐 -->
    <FoldableCard
      v-if="store.isAdmin"
      fold-key="board-provider-stats"
      title="Emby 源请求统计"
      :badge="statsAlerts.length ? `告警 ${statsAlerts.length}` : statsBadgeText || '统计'"
      :badge-class="statsAlerts.length ? 'amber' : 'blue'"
      :default-closed="true"
    >
      <template #actions>
        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
          <select v-model.number="statHours" class="select" style="height:31px;font-size:12px" @change="loadStats(false)">
            <option :value="24">近 24 小时</option>
            <option :value="168">近 7 天</option>
            <option :value="720">近 30 天</option>
          </select>
          <button type="button" class="btn ghost sm" @click="showPolicy = !showPolicy">
            {{ showPolicy ? '收起同步设置' : '同步与请求设置' }}
          </button>
          <button
            type="button"
            class="btn ghost sm"
            :class="fb.btnClass('refreshStats')"
            :disabled="statsLoading"
            @click="loadStats(true)"
          >
            {{ fb.btnText('refreshStats', statsLoading ? '刷新中…' : '刷新统计') }}
          </button>
        </div>
      </template>

      <div v-if="statsFullSummary" class="note" style="margin-bottom:8px">{{ statsFullSummary }}</div>

      <!-- 同步与请求策略折叠区 -->
      <div v-if="showPolicy" class="policy-box">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px">
          <strong style="font-size:13.5px">同步与请求策略设置</strong>
          <button
            type="button"
            class="btn sm"
            :class="fb.btnClass('savePolicy')"
            :disabled="fb.isLoading('savePolicy')"
            @click="onSavePolicy"
          >
            {{ fb.btnText('savePolicy', '保存策略') }}
          </button>
        </div>
        <div class="bento-3" style="gap:10px;margin-bottom:10px">
          <label class="field">
            <span class="note">基本盘全量同步周期（小时）</span>
            <input v-model.number="syncPolicy.sync_interval_hours" type="number" min="1" max="168" class="input" />
          </label>
          <label class="field">
            <span class="note">常规追看巡检间隔（天）</span>
            <input v-model.number="syncPolicy.watch_interval_days" type="number" min="0" max="30" class="input" />
          </label>
          <label class="field">
            <span class="note">今日更新剧集巡检（小时）</span>
            <input v-model.number="syncPolicy.today_watch_interval_hours" type="number" min="0" max="72" class="input" />
          </label>
        </div>
        <div style="display:flex;gap:16px;flex-wrap:wrap;font-size:12.5px">
          <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
            <input v-model="syncPolicy.event_notify_enabled" type="checkbox" />
            <span>启用 Webhook 实时事件响应</span>
          </label>
          <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
            <input v-model="syncPolicy.on_demand_query_enabled" type="checkbox" />
            <span>播放缺源时按需实时探测供源池</span>
          </label>
          <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
            <input v-model="syncPolicy.auto_relogin_enabled" type="checkbox" />
            <span>供源 401 失效时自动用已存凭据重登</span>
          </label>
        </div>
      </div>

      <!-- 实时刷新状态进度条 -->
      <div v-if="statsStatusMode !== 'idle'" class="pvst-status show" :class="statsStatusMode">
        <span>{{ statsStatusTxt }}</span>
        <span class="track"><i class="fill" /></span>
        <button v-if="statsStatusMode === 'fail'" type="button" class="btn ghost sm" @click="loadStats(false)">重试</button>
      </div>

      <!-- 告警条 -->
      <div v-for="(a, idx) in statsAlerts" :key="idx" class="pvst-alert" :class="{ warn: a.level === 'warning' }">
        <strong>{{ a.level === 'critical' ? '🔴' : '🟡' }} {{ a.name }}</strong>：{{ a.message }}
      </div>

      <!-- 服务器请求统计卡片网格（按服务器优先级排序 + 5 列单行对齐） -->
      <div v-if="!providerStats && statsLoading" class="note">加载中…</div>
      <div v-else-if="!statSources.length" class="note">暂无统计数据（聚合/搜索/测速后此处显示）</div>
      <template v-else>
        <div class="pvst-grid">
          <div
            v-for="x in statSources"
            :key="x.source_id || x.name"
            class="pvst-card"
            :class="{ alert: isCircuitOpen(x) }"
          >
            <div class="pvst-head">
              <span class="pvst-name" :title="x.name">{{ x.name }}</span>
              <span class="pvst-badge" :class="srcBadge(x).cls">{{ srcBadge(x).txt }}</span>
            </div>

            <!-- 5 列等宽单行指标（不再折行错位） -->
            <div class="pvst-nums">
              <div class="pvst-num"><b>{{ fmt(x.total) }}</b><span>请求</span></div>
              <div class="pvst-num"><b style="color:var(--green)">{{ fmt(x.ok) }}</b><span>成功</span></div>
              <div class="pvst-num"><b :style="{ color: x.auth_error ? 'var(--red)' : 'inherit' }">{{ fmt(x.auth_error) }}</b><span>401/403</span></div>
              <div class="pvst-num"><b :style="{ color: rateColor(Number(x.error_rate || 0)) }">{{ x.error_rate ?? 0 }}%</b><span>错误率</span></div>
              <div class="pvst-num">
                <b>{{ x.avg_latency_ms || 0 }}<small style="font-size:10.5px;color:var(--muted)">ms</small></b>
                <span>平均延迟</span>
              </div>
            </div>

            <div class="pvst-bar">
              <i :style="{ width: `${Math.min(100, Number(x.error_rate || 0))}%`, background: rateColor(Number(x.error_rate || 0)) }" />
            </div>

            <div class="note" style="font-size:12px">
              峰值时段 {{ x.peak_hour || '-' }}（{{ fmt(x.peak_hour_total) }} 次）· 5xx {{ fmt(x.server_error) }} · 网络 {{ fmt((x.network_error || 0) + (x.timeout_error || 0)) }} · 近24h {{ fmt(x.last_24h?.total) }} 次/401 {{ fmt(x.last_24h?.auth_error) }}
            </div>
            <div class="note" style="font-size:12px;margin-top:2px">端点构成：{{ endpointsSummary(x) }}</div>

            <div v-if="isCircuitOpen(x)" class="note" style="color:#fca5a5;margin-top:4px">
              连续401 {{ x.circuit?.consecutive_auth_failures || 0 }} 次 · 熔断至 {{ String(x.circuit?.open_until || '').replace('T', ' ').slice(0, 16) }} 后自动探测
            </div>
            <div v-if="x.last_error" class="note" style="margin-top:4px;word-break:break-all">
              最近错误：{{ x.last_error }}
            </div>

            <div v-if="(x.lines && x.lines.length) || x.unassigned_total" class="pvst-lines">
              <div
                v-for="(L, li) in x.lines || []"
                :key="li"
                class="pvst-line"
                :class="L.bad ? 'bad' : L.state === 'ok' ? 'ok' : ''"
              >
                <span class="dot" />
                <b>{{ L.label }}</b>
                <span>{{ L.state_text }}{{ L.last_status ? ` · HTTP ${L.last_status}` : '' }}</span>
                <span v-if="L.latency_ms">{{ L.latency_ms }}ms</span>
                <span>{{ L.last_success_at ? `最近成功 ${L.last_success_at}` : '无成功记录' }}</span>
                <span :title="`累计共${L.cumulative_total || 0}次/错${L.cumulative_errors || 0}`">
                  本时段共{{ L.total || 0 }}次/错{{ L.errors || 0 }}
                </span>
              </div>
              <div v-if="x.unassigned_total" class="pvst-line">
                <span class="dot" />
                <b>未归线</b>
                <span>历史数据/无线路请求</span>
                <span>本时段共{{ x.unassigned_total }}次/错{{ x.unassigned_errors || 0 }}</span>
              </div>
            </div>

            <div class="pvst-trend">
              <template v-if="srcTrendBars(x).length">
                <i
                  v-for="(bar, bi) in srcTrendBars(x)"
                  :key="bi"
                  :class="{ err: bar.isErr }"
                  :style="{ height: `${bar.pct}%` }"
                  :title="`${bar.label} 共${bar.total} 成功${bar.ok} 401:${bar.auth_error}`"
                />
              </template>
              <span v-else class="note">暂无趋势数据</span>
            </div>
            <div v-if="srcTrendBars(x).length" class="note" style="display:flex;justify-content:space-between;font-size:11px;margin-top:3px">
              <span>{{ srcTrendBars(x)[0]?.label }}</span>
              <span>{{ statHours <= 24 ? '每小时趋势' : '每日趋势' }}</span>
              <span>{{ srcTrendBars(x)[srcTrendBars(x).length - 1]?.label }}</span>
            </div>

            <div v-if="isCircuitOpen(x)" style="margin-top:10px">
              <button
                type="button"
                class="btn ghost sm"
                :disabled="resettingCircuitId === x.source_id"
                @click="onResetCircuit(x)"
              >
                {{ resettingCircuitId === x.source_id ? '重置中…' : '换好 token 后重置熔断' }}
              </button>
            </div>
          </div>
        </div>
      </template>

      <!-- #8 说明统一放模块最底部并默认折叠 -->
      <details class="module-help-foot">
        <summary>请求统计与熔断口径说明（点开查看）</summary>
        <ul>
          <li>对每台外部 Emby 服的 API 请求量与 401 熔断状态实时记账；token 失效先用已存密码自动重登一次，失败才熔断告警。</li>
          <li>口径：基本盘 {{ syncPolicy.sync_interval_hours }} 小时全量 + 事件即时增量 · 今日播出每 {{ syncPolicy.today_watch_interval_hours }} 小时优先查新集 · 普通供源每 {{ syncPolicy.watch_interval_days }} 天一轮 · 点开详情/播放按需询问各源 · 有源缓存 30 天 / 缺源缓存 7 天。</li>
          <li>{{ providerStats?.scope_note || '按服务器优先级顺序展示' }} · 生成于 {{ String(providerStats?.generated_at || '').replace('T', ' ').slice(0, 19) }}</li>
        </ul>
      </details>
    </FoldableCard>
  </div>
</template>

<style scoped>
.home-board {
  margin: 0 0 16px;
}
.home-board .hb-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin: 2px 0 4px;
}
.home-board .hb-title {
  font-size: 22px;
  font-weight: 750;
}
.home-board .hb-note {
  color: var(--muted);
  font-size: 12px;
  line-height: 1.5;
  margin-bottom: 14px;
}

/* #1 6 张克制暗色琉璃风 KPI 卡 */
.hb-kpis {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 14px;
}
.hb-kpi {
  position: relative;
  overflow: hidden;
  border-radius: 14px;
  padding: 14px 16px;
  border: 1px solid var(--border);
  background: linear-gradient(155deg, rgba(255, 255, 255, 0.045) 0%, rgba(17, 22, 33, 0.92) 100%);
  transition: transform 0.16s ease, border-color 0.16s ease;
}
.hb-kpi:hover {
  transform: translateY(-2px);
}
.kpi-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.kpi-ico {
  width: 30px;
  height: 30px;
  border-radius: 9px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.hb-kpi .n {
  font-size: 26px;
  font-weight: 800;
  letter-spacing: -0.5px;
  line-height: 1.15;
}
.hb-kpi .l {
  font-size: 12px;
  color: var(--text2);
  margin-top: 6px;
}
.hb-kpi .s {
  font-size: 11px;
  color: var(--muted);
  margin-top: 2px;
}
.hb-kpi.tone-blue {
  background: radial-gradient(circle at 92% 12%, rgba(96, 165, 250, 0.18), transparent 62%), var(--card-solid);
  border-color: rgba(96, 165, 250, 0.28);
}
.hb-kpi.tone-blue .n { color: #dbeafe; }
.hb-kpi.tone-blue .kpi-ico { background: rgba(96, 165, 250, 0.16); color: #60a5fa; }

.hb-kpi.tone-teal {
  background: radial-gradient(circle at 92% 12%, rgba(45, 212, 191, 0.18), transparent 62%), var(--card-solid);
  border-color: rgba(45, 212, 191, 0.28);
}
.hb-kpi.tone-teal .n { color: #ccfbf1; }
.hb-kpi.tone-teal .kpi-ico { background: rgba(45, 212, 191, 0.16); color: #2dd4bf; }

.hb-kpi.tone-purple {
  background: radial-gradient(circle at 92% 12%, rgba(167, 139, 250, 0.2), transparent 62%), var(--card-solid);
  border-color: rgba(167, 139, 250, 0.3);
}
.hb-kpi.tone-purple .n { color: #ede9fe; }
.hb-kpi.tone-purple .kpi-ico { background: rgba(167, 139, 250, 0.16); color: #a78bfa; }

.hb-kpi.tone-gold {
  background: radial-gradient(circle at 92% 12%, rgba(245, 185, 66, 0.18), transparent 62%), var(--card-solid);
  border-color: rgba(245, 185, 66, 0.3);
}
.hb-kpi.tone-gold .n { color: #fef3c7; }
.hb-kpi.tone-gold .kpi-ico { background: rgba(245, 185, 66, 0.16); color: #f5b942; }

.hb-kpi.tone-green {
  background: radial-gradient(circle at 92% 12%, rgba(52, 211, 153, 0.18), transparent 62%), var(--card-solid);
  border-color: rgba(52, 211, 153, 0.28);
}
.hb-kpi.tone-green .n { color: #d1fae5; }
.hb-kpi.tone-green .kpi-ico { background: rgba(52, 211, 153, 0.16); color: #34d399; }

.hb-kpi.tone-rose {
  background: radial-gradient(circle at 92% 12%, rgba(244, 114, 182, 0.2), transparent 62%), var(--card-solid);
  border-color: rgba(244, 114, 182, 0.3);
}
.hb-kpi.tone-rose .n { color: #fce7f3; }
.hb-kpi.tone-rose .kpi-ico { background: rgba(244, 114, 182, 0.16); color: #f472b6; }

.hb-sec {
  background: linear-gradient(180deg, rgba(255, 255, 255, 0.036) 0%, rgba(17, 22, 33, 0.96) 100%);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 16px;
  margin-bottom: 14px;
  display: flex;
  flex-direction: column;
}
.sec-h {
  margin: 0 0 12px;
  font-size: 18px;
  font-weight: 800;
  color: #fff;
  display: flex;
  align-items: center;
  gap: 8px;
}
.sec-bar {
  width: 4px;
  height: 22px;
  border-radius: 99px;
  flex-shrink: 0;
}
.bar-blue { background: #60a5fa; }
.bar-teal { background: #2dd4bf; }
.bar-purple { background: #a78bfa; }
.bar-gold { background: #f5b942; }
.bar-rose { background: #f472b6; }

.hb-libs {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(168px, 1fr));
  gap: 12px;
}
.hb-lib {
  position: relative;
  border: 1px solid var(--border);
  border-radius: 12px;
  overflow: hidden;
  cursor: pointer;
  aspect-ratio: 16/9;
  background: #111;
  transition: border-color 0.14s, transform 0.14s;
}
.hb-lib:hover {
  border-color: var(--border-hi);
  transform: translateY(-2px);
}
.hb-lib img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.hb-lib .hb-lib-t {
  position: absolute;
  left: 12px;
  bottom: 10px;
  font-size: 17px;
  font-weight: 700;
  text-shadow: 0 1px 8px #000;
}
.hb-lib .hb-lib-c {
  position: absolute;
  right: 10px;
  bottom: 12px;
  font-size: 12px;
  color: #ddd;
  text-shadow: 0 1px 8px #000;
}
.hb-row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
  align-items: stretch;
}
.hb-posters {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(108px, 1fr));
  gap: 12px;
}
.hb-poster {
  cursor: pointer;
  min-width: 0;
}
.hb-img-wrap {
  position: relative;
  border-radius: 10px;
  overflow: hidden;
}
.hb-poster img {
  width: 100%;
  aspect-ratio: 2/3;
  object-fit: cover;
  border-radius: 10px;
  display: block;
  background: #1c1c1e;
}
.hb-poster .t {
  font-size: 13px;
  margin-top: 6px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.hb-poster .m {
  font-size: 11.5px;
  color: var(--muted);
  margin-top: 2px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.mini-tick {
  position: absolute;
  top: 5px;
  left: 5px;
  z-index: 4;
  width: 20px;
  height: 20px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.8);
  border: 1px solid rgba(74, 222, 128, 0.65);
  color: #4ade80;
  font-size: 10px;
  font-weight: 800;
  display: flex;
  align-items: center;
  justify-content: center;
}
.mini-score-wrap {
  position: absolute;
  top: 5px;
  right: 5px;
  z-index: 4;
  display: inline-flex;
  gap: 4px;
}
.mini-score {
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.82);
  border: 1px solid rgba(255, 255, 255, 0.12);
  color: #f5b942;
  font-size: 10.5px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
}
.mini-score.my {
  color: #e9d5ff;
  background: rgba(109, 40, 217, 0.86);
}
.hb-hover {
  position: absolute;
  inset: 0;
  z-index: 3;
  padding: 28px 8px 6px;
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  background: linear-gradient(180deg, rgba(9, 12, 19, 0.15) 0%, rgba(9, 12, 19, 0.92) 68%, rgba(9, 12, 19, 0.97) 100%);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.18s ease;
}
.hb-poster:hover .hb-hover {
  opacity: 1;
  pointer-events: auto;
}
.hb-h-y {
  font-size: 10px;
  color: rgba(226, 232, 240, 0.8);
}
.hb-h-t {
  font-size: 12px;
  font-weight: 700;
  color: #fff;
  line-height: 1.25;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.hb-h-ov {
  font-size: 10.5px;
  color: rgba(203, 213, 225, 0.86);
  line-height: 1.35;
  margin-top: 2px;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.hb-h-acts {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 5px;
}
.hb-ico-btn {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  border: 0;
  background: transparent;
  color: rgba(248, 250, 252, 0.92);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}
.hb-ico-btn:hover {
  background: rgba(255, 255, 255, 0.15);
}
.hb-ico-btn.done {
  color: #34d399;
}
.hb-ico-btn.heart.on {
  color: #f43f5e;
}
.hb-trend-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}
.rpill {
  height: 26px;
  padding: 0 10px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.03);
  color: var(--muted);
  font-size: 12px;
  cursor: pointer;
}
.rpill.on {
  background: var(--accent-bg);
  border-color: var(--border-hi);
  color: var(--accent);
  font-weight: 600;
}
.hb-rank-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.02);
}
.hb-rank-no {
  width: 28px;
  height: 28px;
  border-radius: 8px;
  background: rgba(88, 101, 242, 0.35);
  display: flex;
  align-items: center;
  justify-content: center;
  font-weight: 700;
}

/* Emby 源请求统计（5 列严格等宽单行不折行） */
.policy-box {
  background: var(--bg-elev);
  border: 1px solid var(--border2);
  border-left: 3px solid var(--accent);
  border-radius: 12px;
  padding: 12px 14px;
  margin-bottom: 12px;
}
.field {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.pvst-status {
  display: none;
  align-items: center;
  gap: 10px;
  margin: 6px 0 10px;
  font-size: 12.5px;
  color: var(--muted);
}
.pvst-status.show {
  display: flex;
}
.pvst-status .track {
  flex: 1;
  height: 6px;
  border-radius: 3px;
  background: rgba(255, 255, 255, 0.08);
  overflow: hidden;
}
.pvst-status .fill {
  display: block;
  height: 100%;
  width: 0;
  border-radius: 3px;
  background: #60a5fa;
  transition: width 0.35s ease;
}
.pvst-status.loading .fill {
  width: 70%;
  animation: pvstPulse 1.1s ease-in-out infinite;
}
.pvst-status.done {
  color: var(--green);
}
.pvst-status.done .fill {
  width: 100%;
  background: var(--green);
}
.pvst-status.fail {
  color: #fca5a5;
}
.pvst-status.fail .fill {
  width: 100%;
  background: var(--red);
}
@keyframes pvstPulse {
  0% { opacity: 0.45; }
  50% { opacity: 1; }
  100% { opacity: 0.45; }
}
.pvst-alert {
  border: 1px solid rgba(248, 113, 113, 0.4);
  background: rgba(248, 113, 113, 0.08);
  color: #fca5a5;
  border-radius: 12px;
  padding: 10px 12px;
  font-size: 12.5px;
  margin-bottom: 10px;
  line-height: 1.55;
}
.pvst-alert.warn {
  border-color: rgba(245, 185, 66, 0.4);
  background: rgba(245, 185, 66, 0.07);
  color: #fcd34d;
}
.pvst-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(310px, 1fr));
  gap: 12px;
}
.pvst-card {
  background: var(--card-solid);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
}
.pvst-card.alert {
  border-color: rgba(248, 113, 113, 0.55);
}
.pvst-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.pvst-name {
  font-weight: 700;
  font-size: 14.5px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.pvst-badge {
  flex: none;
  font-size: 11px;
  font-weight: 700;
  padding: 2px 8px;
  border-radius: 999px;
}
.pvst-badge.ok {
  background: rgba(52, 211, 153, 0.14);
  color: var(--green);
}
.pvst-badge.warn {
  background: rgba(245, 185, 66, 0.15);
  color: var(--gold);
}
.pvst-badge.bad {
  background: rgba(248, 113, 113, 0.16);
  color: var(--red);
}
.pvst-badge.off {
  background: rgba(255, 255, 255, 0.07);
  color: var(--muted);
}
.pvst-nums {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 6px;
  margin: 6px 0 2px;
}
.pvst-num {
  min-width: 0;
}
.pvst-num b {
  font-size: 16px;
  font-weight: 750;
  letter-spacing: -0.3px;
  white-space: nowrap;
}
.pvst-num span {
  display: block;
  font-size: 10.5px;
  color: var(--muted);
  margin-top: 2px;
  white-space: nowrap;
}
.pvst-bar {
  height: 6px;
  border-radius: 3px;
  background: rgba(255, 255, 255, 0.08);
  overflow: hidden;
  margin: 8px 0 6px;
}
.pvst-bar i {
  display: block;
  height: 100%;
  border-radius: 3px;
}
.pvst-lines {
  margin-top: 8px;
  border-top: 1px solid var(--border);
  padding-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.pvst-line {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  color: var(--muted);
  flex-wrap: wrap;
}
.pvst-line .dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: none;
  background: #64748b;
}
.pvst-line.ok .dot {
  background: var(--green);
}
.pvst-line.bad {
  color: #fca5a5;
}
.pvst-line.bad .dot {
  background: var(--red);
}
.pvst-line b {
  color: inherit;
  font-weight: 600;
}
.pvst-trend {
  display: flex;
  align-items: flex-end;
  gap: 2px;
  height: 44px;
  margin-top: auto;
  padding-top: 10px;
}
.pvst-trend i {
  flex: 1;
  min-height: 2px;
  border-radius: 2px 2px 0 0;
  background: rgba(96, 165, 250, 0.55);
}
.pvst-trend i.err {
  background: rgba(248, 113, 113, 0.75);
}
.ai-insights-card {
  border-left: 3px solid rgba(96, 165, 250, 0.65);
}
.ai-ins-body {
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--border);
}
.ai-ins-summary {
  font-size: 13.5px;
  line-height: 1.65;
  color: var(--text1);
  background: rgba(59, 130, 246, 0.08);
  padding: 11px 13px;
  border-radius: 10px;
}
.ai-ins-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 12px;
  margin-top: 12px;
}
.ai-ins-col {
  background: var(--bg-elev);
  border: 1px solid var(--border);
  border-radius: 11px;
  padding: 12px;
}
.ai-ins-sub {
  font-size: 12.5px;
  font-weight: 700;
  color: #93c5fd;
  margin-bottom: 8px;
}
.ai-ins-item {
  padding: 7px 0;
  border-top: 1px solid rgba(255, 255, 255, 0.06);
}
.ai-ins-item:first-of-type {
  border-top: none;
  padding-top: 0;
}
.ai-ins-item strong {
  display: block;
  font-size: 13px;
  margin-bottom: 3px;
}
.ai-ins-item p {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--text2);
}
@media (max-width: 1040px) {
  .hb-kpis {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 860px) {
  .hb-row {
    grid-template-columns: 1fr;
  }
  .hb-kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
