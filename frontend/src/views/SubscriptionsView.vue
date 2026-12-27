<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { vlApi } from '../api/client'
import PaginationBar from '../components/PaginationBar.vue'
import { useBtnFeedback } from '../composables/useBtnFeedback'
import { useAppStore } from '../stores/app'
import { spaceLabel, type AvdbActorSubscriptionItem, type AvdbSubscriptionsResponse } from '../types/vl'

const store = useAppStore()
const router = useRouter()
const fb = useBtnFeedback()
const loading = ref(false)
const loadedOnce = ref(false)
const syncing = ref(false)
const queryText = ref('')
const expandRest = ref(false)
const closedSecs = ref<Record<string, boolean>>({})
let reqSeq = 0

// MP 订阅状态
const mpItems = ref<any[]>([])
const mpConfigured = ref(true)
const mpTab = ref<'all' | 'today' | 'missing' | 'movie' | 'tv' | 'paused' | 'ended'>('all')

// AVDB 订阅状态（影片订阅 + 人物订阅双页签）
const avdbData = ref<AvdbSubscriptionsResponse | null>(null)
const avMode = ref<'movies' | 'actors'>('movies')
const avTab = ref<'all' | 'active' | 'completed' | 'owned_playable' | 'ledger_only' | 'untracked'>('all')
const avActorTab = ref<'all' | 'active' | 'paused' | 'owned'>('all')
const pushing = ref(false)
const pushForm = reactive({
  number: '',
  title: '',
  require_cnsub: true,
})
const pushingActor = ref(false)
const pushActorForm = reactive({
  actor_name: '',
  require_cnsub: true,
})

const isAvSpace = computed(() => store.currentSpace === 'av')

function todayDate(): Date {
  const now = new Date()
  return new Date(now.getFullYear(), now.getMonth(), now.getDate())
}

function todayStr() {
  const d = todayDate()
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

function parseYmd(ds?: string | null): Date | null {
  if (!ds) return null
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(ds))
  if (!m) return null
  return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]))
}

const WEEK_NAMES = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']

function relativeWeekLabel(target: Date): string {
  const td = todayDate()
  const diffDays = Math.round((target.getTime() - td.getTime()) / 86400000)
  if (diffDays === 0) return '今日'
  if (diffDays === 1) return '明天'
  const tdMon = (td.getDay() + 6) % 7
  const remainThisWeek = 6 - tdMon
  const wn = WEEK_NAMES[target.getDay()]
  if (diffDays > 0 && diffDays <= remainThisWeek) return wn
  if (diffDays > remainThisWeek && diffDays <= remainThisWeek + 7) return `下${wn}`
  return `${target.getMonth() + 1}/${target.getDate()}`
}

function relativeAgo(raw?: string | null): string {
  if (!raw) return ''
  const dt = new Date(raw)
  if (Number.isNaN(dt.getTime())) return ''
  const diffMin = Math.floor((Date.now() - dt.getTime()) / 60000)
  if (diffMin < 0) return ''
  if (diffMin < 60) return `${Math.max(1, diffMin)}分钟前`
  const diffH = Math.floor(diffMin / 60)
  if (diffH < 24) return `${diffH}小时前`
  const diffD = Math.floor(diffH / 24)
  if (diffD === 1) return '昨天'
  if (diffD <= 30) return `${diffD}天前`
  return ''
}

function isMpMovie(b: any) {
  return b.media_type === 'movie' || b.type === '电影'
}

function isMpPaused(b: any) {
  return b.state === 'S' || b.status === 'paused'
}

function isMpEnded(b: any) {
  return (
    b.status === 'ended' ||
    b.state_label === '已完结' ||
    (!isMpMovie(b) && !isMpPaused(b) && Number(b.unaired_eps || 0) === 0 && Number(b.max_aired || 0) > 0 && mpMiss(b) === 0)
  )
}

function mpMiss(b: any) {
  if (isMpMovie(b)) return b.in_library ? 0 : 1
  return Math.max(0, Number(b.lack_episode || 0) || Math.max(0, Number(b.max_aired || 0) - Number(b.max_have_ep || 0)))
}

/** 从 air_dates 计算剧集的今日态、下一集号与下一集播出日（对标 MpTtdLink 海报墙） */
function mpScheduleInfo(b: any) {
  const tdStr = todayStr()
  const td = todayDate()
  let latestEp = 0
  let latestDateStr = ''
  let nextEp = 0
  let nextDate: Date | null = null
  const airDates: Record<string, string> = b.air_dates || {}

  for (const [k, v] of Object.entries(airDates)) {
    const ep = Number(k)
    const ds = String(v || '').slice(0, 10)
    const d = parseYmd(ds)
    if (!ep || !d) continue
    if (ds <= tdStr && ep > latestEp) {
      latestEp = ep
      latestDateStr = ds
    }
    if (ds > tdStr && (!nextEp || ep < nextEp)) {
      nextEp = ep
      nextDate = d
    }
  }

  const isToday = Boolean(b.is_today || latestDateStr === tdStr || String(b.next_air_date || '').slice(0, 10) === tdStr)
  const diffDays = nextDate ? Math.round((nextDate.getTime() - td.getTime()) / 86400000) : 999
  const dayLabel = isToday ? '今日' : nextDate ? relativeWeekLabel(nextDate) : ''
  const nextLine = isMpMovie(b)
    ? b.release_date
      ? `上映 ${b.release_date}`
      : b.year
        ? `${b.year} 年上映`
        : ''
    : isMpEnded(b)
      ? '已完结'
      : nextEp > 0
        ? `下集·${b.season ? `S${String(b.season).padStart(2, '0')}` : ''}E${nextEp}${nextDate ? `  ${relativeWeekLabel(nextDate)}` : ''}`
        : '下集 待定'

  return { isToday, nextEp, nextDate, diffDays, dayLabel, nextLine }
}

function isMpToday(b: any) {
  if (isMpMovie(b) || isMpPaused(b)) return false
  return mpScheduleInfo(b).isToday
}

function isMpWeekly(b: any) {
  if (isMpMovie(b) || isMpPaused(b) || isMpEnded(b) || isMpToday(b)) return false
  return true
}

function mpRightTopBadge(b: any): { text: string; cls: string } | null {
  const miss = mpMiss(b)
  if (!isMpMovie(b) && miss > 0) return { text: `缺 ${miss} 集`, cls: 'miss' }
  if (isMpPaused(b)) return { text: '已暂停', cls: 'muted' }
  if (isMpEnded(b)) return { text: '已完结', cls: 'muted' }
  if (b.best_version) return { text: '洗版', cls: 'wash' }
  if (isMpMovie(b) && b.in_library && b.current_priority) return { text: '顶档', cls: 'top' }
  return null
}

function mpLeftTopBadge(b: any): { text: string; cls: string } | null {
  if (isMpMovie(b)) return { text: '电影', cls: 'dark' }
  const info = mpScheduleInfo(b)
  if (info.isToday) return { text: '今日', cls: 'today' }
  if (info.dayLabel) return { text: info.dayLabel, cls: 'week' }
  return null
}

function mpBottomRightBadge(b: any): { text: string; cls: string } | null {
  if (!isMpMovie(b) && Number(b.max_aired || 0) > Number(b.max_have_ep || 0)) {
    return { text: `新 E${b.max_aired}`, cls: 'new' }
  }
  const ago = relativeAgo(b.last_update || b.last_download_at || b.date)
  if (ago && (b.in_library || Number(b.max_have_ep || 0) > 0)) {
    return { text: `↓${ago}`, cls: 'ago' }
  }
  return null
}

function isMpLoved(b: any) {
  return Boolean(b.is_favorite && b.favorite_intent !== 'want')
}

function mpRow3(b: any) {
  const parts: string[] = []
  if (b.year) parts.push(String(b.year))
  if (Array.isArray(b.genres) && b.genres.length) {
    parts.push(b.genres.slice(0, 2).join(''))
  } else {
    parts.push(isMpMovie(b) ? '电影' : '剧集')
  }
  return parts.join(' · ')
}

const mpCounts = computed(() => {
  const arr = mpItems.value
  return {
    all: arr.length,
    today: arr.filter(isMpToday).length,
    missing: arr.filter((b) => mpMiss(b) > 0).length,
    movie: arr.filter(isMpMovie).length,
    tv: arr.filter((b) => !isMpMovie(b)).length,
    paused: arr.filter(isMpPaused).length,
    ended: arr.filter(isMpEnded).length,
  }
})

const filteredMpItems = computed(() => {
  const q = queryText.value.trim().toLowerCase()
  return mpItems.value.filter((b) => {
    if (mpTab.value === 'today' && !isMpToday(b)) return false
    if (mpTab.value === 'missing' && mpMiss(b) <= 0) return false
    if (mpTab.value === 'movie' && !isMpMovie(b)) return false
    if (mpTab.value === 'tv' && isMpMovie(b)) return false
    if (mpTab.value === 'paused' && !isMpPaused(b)) return false
    if (mpTab.value === 'ended' && !isMpEnded(b)) return false
    if (q) {
      const hay = `${b.name || b.title || ''} ${b.year || ''}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    return true
  })
})

const mpTodayItems = computed(() => filteredMpItems.value.filter(isMpToday))
const mpWeeklyItems = computed(() =>
  filteredMpItems.value
    .filter(isMpWeekly)
    .sort((a, b) => mpScheduleInfo(a).diffDays - mpScheduleInfo(b).diffDays),
)
const mpRestItems = computed(() =>
  filteredMpItems.value.filter((b) => !isMpToday(b) && !isMpWeekly(b)),
)
const mpRestPage = ref(1)
const mpRestPageSize = 24
const mpRestTotalPages = computed(() => Math.max(1, Math.ceil(mpRestItems.value.length / mpRestPageSize)))
const visibleRestItems = computed(() => {
  const start = (mpRestPage.value - 1) * mpRestPageSize
  return mpRestItems.value.slice(start, start + mpRestPageSize)
})
watch([mpTab, queryText, () => store.currentSpace], () => {
  mpRestPage.value = 1
})

const filteredAvdbItems = computed(() => {
  const raw = avdbData.value?.items || []
  const q = queryText.value.trim().toLowerCase()
  return raw.filter((item) => {
    if (avTab.value === 'active' && item.completed) return false
    if (avTab.value === 'completed' && !item.completed) return false
    if (avTab.value === 'owned_playable' && item.asset_state !== 'owned_playable') return false
    if (avTab.value === 'ledger_only' && item.asset_state !== 'ledger_only') return false
    if (avTab.value === 'untracked' && item.asset_state !== 'untracked') return false
    if (q) {
      const hay = `${item.number || ''} ${item.title || ''}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    return true
  })
})

const avPage = ref(1)
const avPageSize = 40
const avTotalPages = computed(() => Math.max(1, Math.ceil(filteredAvdbItems.value.length / avPageSize)))
const pagedAvdbItems = computed(() => {
  const start = (avPage.value - 1) * avPageSize
  return filteredAvdbItems.value.slice(start, start + avPageSize)
})
const avFailedImgs = reactive<Record<string, boolean>>({})

const avActorItems = computed<AvdbActorSubscriptionItem[]>(() => avdbData.value?.actor_items || [])
const avActorCounts = computed(() => {
  const arr = avActorItems.value
  return {
    all: arr.length,
    active: arr.filter((a) => a.subscription_state === 'active').length,
    paused: arr.filter((a) => a.subscription_state === 'paused').length,
    owned: arr.filter((a) => Number(a.owned_count || 0) > 0).length,
  }
})
const filteredAvdbActors = computed(() => {
  const q = queryText.value.trim().toLowerCase()
  return avActorItems.value.filter((a) => {
    if (avActorTab.value === 'active' && a.subscription_state !== 'active') return false
    if (avActorTab.value === 'paused' && a.subscription_state !== 'paused') return false
    if (avActorTab.value === 'owned' && Number(a.owned_count || 0) <= 0) return false
    if (q) {
      const hay = `${a.actor_name || ''} ${a.actor_id || ''}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    return true
  })
})
const avActorPage = ref(1)
const avActorPageSize = 36
const avActorTotalPages = computed(() => Math.max(1, Math.ceil(filteredAvdbActors.value.length / avActorPageSize)))
const pagedAvdbActors = computed(() => {
  const start = (avActorPage.value - 1) * avActorPageSize
  return filteredAvdbActors.value.slice(start, start + avActorPageSize)
})
const avFailedAvatars = reactive<Record<string, boolean>>({})

watch([avTab, avActorTab, avMode, queryText], () => {
  avPage.value = 1
  avActorPage.value = 1
})

const subsSpaceCache: Record<string, any> = {}

async function loadData(silent = false) {
  const sp = store.currentSpace
  const seq = ++reqSeq
  const cached = subsSpaceCache[sp]
  if (cached) {
    if (sp === 'av') {
      avdbData.value = cached
    } else {
      mpConfigured.value = cached.configured !== false
      mpItems.value = cached.items || []
    }
    loadedOnce.value = true
    loading.value = false
  } else if (!silent && !loadedOnce.value) {
    loading.value = true
  }
  try {
    if (sp === 'av') {
      const res = await vlApi.listAvdbSubscriptions()
      subsSpaceCache[sp] = res
      if (seq !== reqSeq || store.currentSpace !== sp) return
      avdbData.value = res
    } else {
      const res = await vlApi.listMpSubscriptions(sp)
      subsSpaceCache[sp] = res
      if (seq !== reqSeq || store.currentSpace !== sp) return
      mpConfigured.value = res.configured !== false
      mpItems.value = res.items || []
    }
    loadedOnce.value = true
  } catch (err: any) {
    if (seq === reqSeq && !cached) store.toast(err?.message || '读取订阅数据失败', 'error')
  } finally {
    if (seq === reqSeq) loading.value = false
  }
}

async function onSyncNow() {
  syncing.value = true
  try {
    await fb.run(
      'sync-subs',
      async () => {
        if (isAvSpace.value) {
          await vlApi.syncAvdbSubscriptions()
        } else {
          await vlApi.syncMpSubscriptions()
        }
      },
      { loadingLabel: '同步中…', okLabel: '✓ 已同步' },
    )
    store.toast(isAvSpace.value ? '已从 AVDB 拉取最新订阅清单' : '已触发 MoviePilot 同步')
    await loadData(true)
  } catch (err: any) {
    store.toast(err?.message || '同步失败', 'error')
  } finally {
    syncing.value = false
  }
}

async function onCancelMp(b: any) {
  if (!b.work_id) return
  try {
    await vlApi.cancelMpSubscribe(b.work_id)
    store.toast(`已取消 MoviePilot 订阅：${b.name || b.title}`)
    await loadData(true)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '取消订阅失败', 'error')
  }
}

async function onToggleMpFav(b: any) {
  if (!b.work_id) return
  const next = !isMpLoved(b)
  try {
    await vlApi.setFavorite(b.work_id, next)
    b.is_favorite = next
    b.favorite_intent = next ? 'loved' : ''
    store.toast(next ? `已收藏：${b.name || b.title}` : `已取消收藏：${b.name || b.title}`)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '切换收藏失败', 'error')
  }
}

async function onCancelAvdb(it: any) {
  const code = String(it.number || '').trim().toUpperCase()
  if (!code) return
  try {
    await vlApi.cancelAvdbSubscription(code)
    store.toast(`已取消 AVDB 订阅：${code}`)
    await loadData(true)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '取消 AVDB 订阅失败', 'error')
  }
}

async function onPushAvdb() {
  if (!pushForm.number.trim()) {
    store.toast('请输入番号（如 SSIS-123）', 'error')
    return
  }
  pushing.value = true
  try {
    const code = pushForm.number.trim().toUpperCase()
    await fb.run(
      'push-avdb',
      () =>
        vlApi.pushAvdbSubscription({
          number: code,
          title: pushForm.title.trim() || undefined,
          require_cnsub: pushForm.require_cnsub,
        }),
      { loadingLabel: '推送中…', okLabel: '✓ 已推送' },
    )
    store.toast(`已推送订阅至 AVDB：${code}`)
    pushForm.number = ''
    pushForm.title = ''
    await loadData(true)
  } catch (err: any) {
    store.toast(err?.message || '推送 AVDB 订阅失败', 'error')
  } finally {
    pushing.value = false
  }
}

async function onPushAvdbActor() {
  const name = pushActorForm.actor_name.trim()
  if (!name) {
    store.toast('请输入女优姓名（如 瀬戸環奈 / 彩月七緒）', 'error')
    return
  }
  pushingActor.value = true
  try {
    await fb.run(
      'push-avdb-actor',
      () =>
        vlApi.pushAvdbActorSubscription({
          actor_name: name,
          require_cnsub: pushActorForm.require_cnsub,
          uncensored_mode: 'allow',
          mode: 'priority',
        }),
      { loadingLabel: '订阅中…', okLabel: '✓ 已订阅' },
    )
    store.toast(`已订阅女优（自动优先级 · 优先无码）：${name}`)
    pushActorForm.actor_name = ''
    await loadData(true)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '推送 AVDB 女优订阅失败', 'error')
  } finally {
    pushingActor.value = false
  }
}

async function onCancelAvdbActor(a: AvdbActorSubscriptionItem) {
  const name = a.actor_name || a.actor_id
  if (!window.confirm(`确定取消 AVDB 女优订阅「${name}」吗？`)) return
  try {
    await vlApi.cancelAvdbActorSubscription(a.id ?? name)
    store.toast(`已取消 AVDB 女优订阅：${name}`)
    await loadData(true)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '取消 AVDB 女优订阅失败', 'error')
  }
}

function openActorWorks(name: string) {
  router.push({ path: '/library', query: { person: name } })
}

watch(
  () => store.currentSpace,
  () => {
    mpTab.value = 'all'
    avMode.value = 'movies'
    avTab.value = 'all'
    avActorTab.value = 'all'
    queryText.value = ''
    expandRest.value = false
    loadData(true)
  },
)

onMounted(() => loadData(false))
</script>

<template>
  <div>
    <!-- 顶部标题 + 筛选胶囊 -->
    <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:10px;flex-wrap:wrap">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <h1 style="margin:0;font-size:20px;font-weight:700">订阅中心</h1>
        <span v-if="isAvSpace" class="pill pink">AVDB</span>

        <template v-if="!isAvSpace">
          <button
            v-for="t in [
              { k: 'all', l: '全部', c: mpCounts.all },
              { k: 'today', l: '今日', c: mpCounts.today },
              { k: 'missing', l: '缺集', c: mpCounts.missing },
              { k: 'movie', l: '电影', c: mpCounts.movie },
              { k: 'tv', l: '剧集', c: mpCounts.tv },
              { k: 'paused', l: '暂停', c: mpCounts.paused },
              { k: 'ended', l: '已完结', c: mpCounts.ended },
            ]"
            :key="t.k"
            type="button"
            class="filter-pill"
            :class="{ on: mpTab === t.k }"
            @click="mpTab = t.k as any"
          >
            {{ t.l }} <span>{{ t.c }}</span>
          </button>
        </template>

        <template v-else-if="avdbData?.configured">
          <div class="av-mode-seg">
            <button type="button" class="av-seg-btn" :class="{ on: avMode === 'movies' }" @click="avMode = 'movies'">
              影片订阅 <span>{{ avdbData.items.length }}</span>
            </button>
            <button type="button" class="av-seg-btn" :class="{ on: avMode === 'actors' }" @click="avMode = 'actors'">
              人物订阅 <span>{{ avActorCounts.all }}</span>
            </button>
          </div>

          <template v-if="avMode === 'movies'">
            <button
              v-for="t in [
                { k: 'all', l: '全部', c: avdbData.items.length },
                { k: 'active', l: '追更中', c: avdbData.counts.active_total },
                { k: 'completed', l: '已完成', c: avdbData.counts.completed_total },
                { k: 'owned_playable', l: '已入库', c: avdbData.counts.owned_playable },
                { k: 'untracked', l: '未入库', c: avdbData.counts.untracked },
              ]"
              :key="t.k"
              type="button"
              class="filter-pill av"
              :class="{ on: avTab === t.k }"
              @click="avTab = t.k as any"
            >
              {{ t.l }} <span>{{ t.c }}</span>
            </button>
          </template>
          <template v-else>
            <button
              v-for="t in [
                { k: 'all', l: '全部女优', c: avActorCounts.all },
                { k: 'active', l: '追更中', c: avActorCounts.active },
                { k: 'paused', l: '已暂停', c: avActorCounts.paused },
                { k: 'owned', l: '库内已有', c: avActorCounts.owned },
              ]"
              :key="t.k"
              type="button"
              class="filter-pill av"
              :class="{ on: avActorTab === t.k }"
              @click="avActorTab = t.k as any"
            >
              {{ t.l }} <span>{{ t.c }}</span>
            </button>
          </template>
        </template>
      </div>

      <div style="display:flex;gap:8px;align-items:center">
        <input
          v-model="queryText"
          class="input"
          :placeholder="isAvSpace ? (avMode === 'actors' ? '搜索女优姓名…' : '搜索番号或标题…') : '搜索剧名…'"
          style="width:190px"
        />
        <button
          type="button"
          class="btn sm"
          :class="fb.btnClass('sync-subs')"
          :disabled="syncing || fb.isLoading('sync-subs')"
          @click="onSyncNow"
        >
          {{ fb.btnText('sync-subs', '立即同步') }}
        </button>
      </div>
    </div>

    <div class="note" style="margin-bottom:14px">
      {{ isAvSpace ? 'AV 独立域专属对接 AVDB · 实时比对 AV 基本盘入库状态，绝不混入 MoviePilot 常规影视' : `${spaceLabel(store.currentSpace)}影视订阅 · 与 MoviePilot 保持只读镜像联动，按空间严格隔离` }}
    </div>

    <!-- ============ AV 独立域：AVDB 订阅海报墙 ============ -->
    <template v-if="isAvSpace">
      <div v-if="avdbData && !avdbData.configured" class="card">
        <h2 class="card-title">尚未配置 AVDB 连接</h2>
        <div class="note" style="margin-bottom:10px">
          前往「设置与维护 → 同步与配置 → AVDB 订阅联动」录入 AVDB 地址与账号密码即可启用。
        </div>
        <RouterLink v-if="store.isAdmin" to="/settings/center" class="btn sm">前往配置 AVDB →</RouterLink>
      </div>

      <template v-else-if="avdbData">
        <div v-if="avdbData.config && avdbData.config.enabled === false" class="alert-banner" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
          <span>⚠️ <strong>AVDB 订阅联动当前处于「未启用」状态</strong>：同步、推订阅与女优库外全集已暂停，请前往设置勾选「启用 AVDB 联动」并保存。</span>
          <RouterLink v-if="store.isAdmin" to="/settings/center" class="btn sm">前往启用 AVDB →</RouterLink>
        </div>

        <div v-if="avdbData.javdb_account?.warning" class="alert-banner">
          ⚠️ <strong>上游 JavDB 提醒：</strong>{{ avdbData.javdb_account.warning }}（历史订阅与 VL 账本比对仍正常可用）
        </div>

        <!-- AVDB 影片订阅视图 -->
        <template v-if="avMode === 'movies'">
          <div v-if="store.isAdmin" class="card" style="padding:12px 14px">
            <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
              <strong style="font-size:12.5px">推送新番号至 AVDB：</strong>
              <input v-model="pushForm.number" class="input" placeholder="番号（如 SSIS-123）" style="width:160px" @keyup.enter="onPushAvdb" />
              <input v-model="pushForm.title" class="input" placeholder="备注标题（可选）" style="flex:1;min-width:170px" @keyup.enter="onPushAvdb" />
              <label style="display:flex;align-items:center;gap:5px;font-size:12px;cursor:pointer">
                <input v-model="pushForm.require_cnsub" type="checkbox" />
                <span>要中字</span>
              </label>
              <button
                type="button"
                class="btn sm"
                :class="fb.btnClass('push-avdb')"
                :disabled="pushing || fb.isLoading('push-avdb')"
                @click="onPushAvdb"
              >
                {{ fb.btnText('push-avdb', '+ 推送订阅') }}
              </button>
            </div>
          </div>

          <div v-if="loading && !loadedOnce" class="card"><span class="note">加载 AVDB 订阅海报墙…</span></div>
          <div v-else-if="filteredAvdbItems.length === 0" class="card"><span class="note">当前筛选条件下暂无影片订阅。</span></div>
          <template v-else>
            <div class="subs-grid">
              <article
                v-for="it in pagedAvdbItems"
                :key="`${it.id}-${it.number}`"
                class="subs-card"
                @click="it.work_id && store.openWork(it.work_id)"
              >
                <div class="subs-thumb">
                  <img
                    v-if="it.cover_url && !avFailedImgs[`${it.id}-${it.number}`]"
                    :src="it.cover_url"
                    :alt="it.number"
                    loading="lazy"
                    decoding="async"
                    @error="avFailedImgs[`${it.id}-${it.number}`] = true"
                  />
                  <div v-else class="subs-fallback">{{ it.number || 'AV' }}</div>
                  <div class="subs-fade" />

                  <span class="sb-pill tl" :class="it.completed ? 'muted' : it.subscription_state === 'source_error' ? 'miss' : 'week'">
                    {{ it.completed ? '已完成' : it.subscription_state === 'paused' ? '已暂停' : it.subscription_state === 'source_error' ? '源异常' : '追更中' }}
                  </span>
                  <span v-if="it.rating" class="sb-pill tr sb-score" title="JavDB 评分">★ {{ Number(it.rating).toFixed(1) }}</span>

                  <div class="sb-bl">
                    <span v-if="it.asset_state === 'owned_playable'" class="sb-pill top">已入库</span>
                    <span v-else class="sb-pill unlib">未入库</span>
                    <span v-if="it.require_cnsub" class="sb-pill today">中字</span>
                  </div>

                  <div class="subs-hover">
                    <div class="sh-y">{{ it.number }}</div>
                    <div class="sh-t">{{ it.title }}</div>
                    <div class="sh-ov">{{ it.last_error || it.release_date || '点击查看作品详情' }}</div>
                    <div class="sh-acts">
                      <button
                        v-if="!it.completed"
                        type="button"
                        class="sh-btn done"
                        title="已订阅 AVDB · 点击取消订阅"
                        @click.stop="onCancelAvdb(it)"
                      >
                        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12" /></svg>
                      </button>
                      <span v-else />
                    </div>
                  </div>
                </div>
                <div class="subs-meta">
                  <div class="subs-title" :title="it.title">{{ it.number }} · {{ it.title }}</div>
                  <div class="subs-sub">{{ it.release_date || '待定' }}</div>
                </div>
              </article>
            </div>
            <PaginationBar
              :page="avPage"
              :total-pages="avTotalPages"
              :total="filteredAvdbItems.length"
              unit="部"
              @change="(p) => { avPage = p }"
            />
          </template>
        </template>

        <!-- AVDB 人物（女优）订阅视图 -->
        <template v-else>
          <div v-if="store.isAdmin" class="card" style="padding:12px 14px">
            <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
              <strong style="font-size:12.5px">订阅新女优至 AVDB：</strong>
              <input
                v-model="pushActorForm.actor_name"
                class="input"
                placeholder="输入女优姓名（如 瀬戸環奈 / 彩月七緒）…"
                style="flex:1;min-width:210px;max-width:360px"
                @keyup.enter="onPushAvdbActor"
              />
              <label style="display:flex;align-items:center;gap:5px;font-size:12px;cursor:pointer">
                <input v-model="pushActorForm.require_cnsub" type="checkbox" />
                <span>要中字</span>
              </label>
              <span class="note">自动优先级 · 优先无码</span>
              <button
                type="button"
                class="btn sm"
                :class="fb.btnClass('push-avdb-actor')"
                :disabled="pushingActor || fb.isLoading('push-avdb-actor')"
                @click="onPushAvdbActor"
              >
                {{ fb.btnText('push-avdb-actor', '+ 订阅女优') }}
              </button>
            </div>
          </div>

          <div v-if="loading && !loadedOnce" class="card"><span class="note">加载 AVDB 人物订阅列表…</span></div>
          <div v-else-if="filteredAvdbActors.length === 0" class="card">
            <span class="note">
              {{ avActorCounts.all === 0 ? '当前尚未在 AVDB 订阅任何女优（可在上方输入姓名订阅，或点右上角「立即同步」拉取）。' : '当前筛选条件下暂无匹配女优。' }}
            </span>
          </div>
          <template v-else>
            <div class="actor-sub-grid">
              <article
                v-for="a in pagedAvdbActors"
                :key="`${a.id}-${a.actor_id || a.actor_name}`"
                class="actor-sub-card"
                @click="openActorWorks(a.actor_name)"
              >
                <div class="actor-sub-head">
                  <img
                    v-if="a.avatar_url && !avFailedAvatars[String(a.id || a.actor_name)]"
                    :src="a.avatar_url"
                    :alt="a.actor_name"
                    class="actor-sub-avatar"
                    loading="lazy"
                    decoding="async"
                    @error="avFailedAvatars[String(a.id || a.actor_name)] = true"
                  />
                  <div v-else class="actor-sub-avatar ph">{{ (a.actor_name || '?').slice(0, 1) }}</div>
                  <div style="min-width:0;flex:1">
                    <div class="actor-sub-name">{{ a.actor_name }}</div>
                    <div class="actor-sub-tags">
                      <span class="pill" :class="a.subscription_state === 'active' ? 'pink' : a.subscription_state === 'source_error' ? 'red' : ''">
                        {{ a.subscription_state === 'active' ? '追更中' : a.subscription_state === 'paused' ? '已暂停' : '源异常' }}
                      </span>
                      <span class="pill" :class="a.owned_count > 0 ? 'green' : ''">库内 {{ a.owned_count }} 部</span>
                      <span v-if="a.require_cnsub" class="pill blue">中字</span>
                      <span v-if="a.uncensored_mode === 'allow' || a.uncensored_mode === 'force'" class="pill purple">优先无码</span>
                    </div>
                  </div>
                </div>
                <div v-if="a.last_error" class="note actor-sub-err" :title="a.last_error">{{ a.last_error }}</div>
                <div class="actor-sub-acts" @click.stop>
                  <button type="button" class="btn ghost sm" style="flex:1" @click="openActorWorks(a.actor_name)">查看全部作品</button>
                  <button v-if="store.isAdmin" type="button" class="btn danger sm" @click="onCancelAvdbActor(a)">取消订阅</button>
                </div>
              </article>
            </div>
            <PaginationBar
              :page="avActorPage"
              :total-pages="avActorTotalPages"
              :total="filteredAvdbActors.length"
              unit="位"
              @change="(p) => { avActorPage = p }"
            />
          </template>
        </template>
      </template>
    </template>

    <!-- ============ 常规/午夜空间：1:1 对标 MpTtdLink 三大分组海报日历墙（#21） ============ -->
    <template v-else>
      <div v-if="loading && !loadedOnce" class="card"><span class="note">加载 MoviePilot 订阅墙…</span></div>
      <div v-else-if="!mpConfigured" class="card"><span class="note">尚未配置 MoviePilot 连接。</span></div>
      <div v-else-if="filteredMpItems.length === 0" class="card"><span class="note">本空间当前暂无 MoviePilot 订阅。</span></div>
      <template v-else>
        <!-- 一、今日更新 -->
        <section v-if="mpTodayItems.length > 0" class="subs-sec">
          <div class="sec-head sec-head-row" role="button" tabindex="0" :aria-expanded="!closedSecs.today" @click="closedSecs.today = !closedSecs.today" @keydown.enter.prevent="closedSecs.today = !closedSecs.today">
            <div class="sec-head-l">
              <svg class="grp-chev" :class="{ closed: closedSecs.today }" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9" /></svg>
              <span class="sec-bar blue" />
              <strong class="sec-title">今日更新</strong>
              <span class="pill">{{ mpTodayItems.length }} 部</span>
            </div>
            <span class="note">今天追这 {{ mpTodayItems.length }} 部</span>
          </div>
          <div v-show="!closedSecs.today" class="subs-grid">
            <article
              v-for="b in mpTodayItems"
              :key="b.id || b.name"
              class="subs-card is-today"
              @click="b.work_id && store.openWork(b.work_id)"
            >
              <div class="subs-thumb">
                <img v-if="b.poster_url || b.poster" :src="b.poster_url || b.poster" :alt="b.name || b.title" loading="lazy" />
                <div v-else class="subs-fallback">{{ (b.name || b.title || '?').slice(0, 1) }}</div>
                <div class="subs-fade" />

                <span v-if="mpLeftTopBadge(b)" class="sb-pill tl" :class="mpLeftTopBadge(b)!.cls">{{ mpLeftTopBadge(b)!.text }}</span>
                <span v-if="mpRightTopBadge(b)" class="sb-pill tr" :class="mpRightTopBadge(b)!.cls">{{ mpRightTopBadge(b)!.text }}</span>

                <div class="sb-bl">
                  <span v-if="b.max_have_ep > 0" class="sb-pill dark">库 {{ b.season ? `S${String(b.season).padStart(2, '0')}` : '' }}E{{ b.max_have_ep }}</span>
                  <span v-else class="sb-pill unlib">未入库</span>
                </div>
                <span v-if="mpBottomRightBadge(b)" class="sb-pill br" :class="mpBottomRightBadge(b)!.cls">{{ mpBottomRightBadge(b)!.text }}</span>
                <span v-else-if="isMpLoved(b)" class="rest-fav-dot" aria-hidden="true">
                  <svg width="10" height="10" viewBox="0 0 24 24" fill="currentColor"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z" /></svg>
                </span>

                <div class="subs-hover">
                  <div class="sh-y">{{ b.year || '' }} · 追更中</div>
                  <div class="sh-t">{{ b.name || b.title }}</div>
                  <div class="sh-ov">{{ b.overview || mpScheduleInfo(b).nextLine || '点击查看作品详情与线路' }}</div>
                  <div class="sh-acts">
                    <button type="button" class="sh-btn done" title="已订阅 MoviePilot · 点击取消订阅" @click.stop="onCancelMp(b)">
                      <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12" /></svg>
                    </button>
                    <button type="button" class="sh-btn heart" :class="{ on: isMpLoved(b) }" :title="isMpLoved(b) ? '已收藏 · 点击取消' : '加入收藏'" @click.stop="onToggleMpFav(b)">
                      <svg width="18" height="18" viewBox="0 0 24 24" :fill="isMpLoved(b) ? 'currentColor' : 'none'" stroke="currentColor" stroke-width="2.1"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z" /></svg>
                    </button>
                  </div>
                </div>
              </div>
              <div class="subs-meta">
                <div class="subs-title-row">
                  <span class="subs-title" :title="b.name || b.title">{{ b.name || b.title }}</span>
                </div>
                <div class="subs-line2">{{ mpScheduleInfo(b).nextLine }}</div>
                <div class="subs-line3">
                  <span v-if="b.rating" class="star-txt">★ {{ Number(b.rating).toFixed(1) }}</span>
                  <span v-if="b.rating && mpRow3(b)"> · </span>
                  <span>{{ mpRow3(b) }}</span>
                </div>
              </div>
            </article>
          </div>
        </section>

        <!-- 二、本周更新（追更中剧集，按下一集播出日排序） -->
        <section v-if="mpWeeklyItems.length > 0" class="subs-sec">
          <div class="sec-head sec-head-row" role="button" tabindex="0" :aria-expanded="!closedSecs.weekly" @click="closedSecs.weekly = !closedSecs.weekly" @keydown.enter.prevent="closedSecs.weekly = !closedSecs.weekly">
            <div class="sec-head-l">
              <svg class="grp-chev" :class="{ closed: closedSecs.weekly }" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9" /></svg>
              <span class="sec-bar purple" />
              <strong class="sec-title">本周更新</strong>
              <span class="pill">{{ mpWeeklyItems.length }} 部</span>
            </div>
            <span class="note">按下一集播出日排</span>
          </div>
          <div v-show="!closedSecs.weekly" class="subs-grid">
            <article
              v-for="b in mpWeeklyItems"
              :key="b.id || b.name"
              class="subs-card"
              @click="b.work_id && store.openWork(b.work_id)"
            >
              <div class="subs-thumb">
                <img v-if="b.poster_url || b.poster" :src="b.poster_url || b.poster" :alt="b.name || b.title" loading="lazy" />
                <div v-else class="subs-fallback">{{ (b.name || b.title || '?').slice(0, 1) }}</div>
                <div class="subs-fade" />

                <span v-if="mpLeftTopBadge(b)" class="sb-pill tl" :class="mpLeftTopBadge(b)!.cls">{{ mpLeftTopBadge(b)!.text }}</span>
                <span v-if="mpRightTopBadge(b)" class="sb-pill tr" :class="mpRightTopBadge(b)!.cls">{{ mpRightTopBadge(b)!.text }}</span>

                <div class="sb-bl">
                  <span v-if="b.max_have_ep > 0" class="sb-pill dark">库 E{{ b.max_have_ep }}</span>
                  <span v-else class="sb-pill unlib">未入库</span>
                </div>
                <span v-if="mpBottomRightBadge(b)" class="sb-pill br" :class="mpBottomRightBadge(b)!.cls">{{ mpBottomRightBadge(b)!.text }}</span>
                <span v-else-if="isMpLoved(b)" class="rest-fav-dot" aria-hidden="true">
                  <svg width="10" height="10" viewBox="0 0 24 24" fill="currentColor"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z" /></svg>
                </span>

                <div class="subs-hover">
                  <div class="sh-y">{{ b.year || '' }} · 追更中</div>
                  <div class="sh-t">{{ b.name || b.title }}</div>
                  <div class="sh-ov">{{ b.overview || mpScheduleInfo(b).nextLine || '点击查看作品详情与线路' }}</div>
                  <div class="sh-acts">
                    <button type="button" class="sh-btn done" title="已订阅 MoviePilot · 点击取消订阅" @click.stop="onCancelMp(b)">
                      <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12" /></svg>
                    </button>
                    <button type="button" class="sh-btn heart" :class="{ on: isMpLoved(b) }" :title="isMpLoved(b) ? '已收藏 · 点击取消' : '加入收藏'" @click.stop="onToggleMpFav(b)">
                      <svg width="18" height="18" viewBox="0 0 24 24" :fill="isMpLoved(b) ? 'currentColor' : 'none'" stroke="currentColor" stroke-width="2.1"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z" /></svg>
                    </button>
                  </div>
                </div>
              </div>
              <div class="subs-meta">
                <div class="subs-title-row">
                  <span class="subs-title" :title="b.name || b.title">{{ b.name || b.title }}</span>
                </div>
                <div class="subs-line2">{{ mpScheduleInfo(b).nextLine }}</div>
                <div class="subs-line3">
                  <span v-if="b.rating" class="star-txt">★ {{ Number(b.rating).toFixed(1) }}</span>
                  <span v-if="b.rating && mpRow3(b)"> · </span>
                  <span>{{ mpRow3(b) }}</span>
                </div>
              </div>
            </article>
          </div>
        </section>

        <!-- 三、电影 · 暂停与完结 -->
        <section v-if="mpRestItems.length > 0" class="subs-sec">
          <div class="sec-head sec-head-row" role="button" tabindex="0" :aria-expanded="!closedSecs.rest" @click="closedSecs.rest = !closedSecs.rest" @keydown.enter.prevent="closedSecs.rest = !closedSecs.rest">
            <div class="sec-head-l">
              <svg class="grp-chev" :class="{ closed: closedSecs.rest }" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9" /></svg>
              <span class="sec-bar slate" />
              <strong class="sec-title">电影 · 暂停与完结</strong>
              <span class="pill">{{ mpRestItems.length }} 部</span>
            </div>
          </div>
          <div v-show="!closedSecs.rest" class="subs-grid">
            <article
              v-for="b in visibleRestItems"
              :key="b.id || b.name"
              class="subs-card"
              @click="b.work_id && store.openWork(b.work_id)"
            >
              <div class="subs-thumb">
                <img v-if="b.poster_url || b.poster" :src="b.poster_url || b.poster" :alt="b.name || b.title" loading="lazy" />
                <div v-else class="subs-fallback">{{ (b.name || b.title || '?').slice(0, 1) }}</div>
                <div class="subs-fade" />

                <span v-if="mpLeftTopBadge(b)" class="sb-pill tl" :class="mpLeftTopBadge(b)!.cls">{{ mpLeftTopBadge(b)!.text }}</span>
                <span v-if="mpRightTopBadge(b)" class="sb-pill tr" :class="mpRightTopBadge(b)!.cls">{{ mpRightTopBadge(b)!.text }}</span>

                <div class="sb-bl">
                  <span v-if="!isMpMovie(b) && b.max_have_ep > 0" class="sb-pill dark">库 E{{ b.max_have_ep }}</span>
                  <span v-else-if="!b.in_library" class="sb-pill unlib">未入库</span>
                </div>
                <span v-if="mpBottomRightBadge(b)" class="sb-pill br" :class="mpBottomRightBadge(b)!.cls">{{ mpBottomRightBadge(b)!.text }}</span>
                <span v-else-if="isMpLoved(b)" class="rest-fav-dot" aria-hidden="true">
                  <svg width="10" height="10" viewBox="0 0 24 24" fill="currentColor"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z" /></svg>
                </span>

                <div class="subs-hover">
                  <div class="sh-y">{{ b.year || '' }} · {{ isMpMovie(b) ? '电影' : '剧集' }}</div>
                  <div class="sh-t">{{ b.name || b.title }}</div>
                  <div class="sh-ov">{{ b.overview || mpScheduleInfo(b).nextLine || '点击查看作品详情与线路' }}</div>
                  <div class="sh-acts">
                    <button type="button" class="sh-btn done" title="已订阅 MoviePilot · 点击取消订阅" @click.stop="onCancelMp(b)">
                      <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12" /></svg>
                    </button>
                    <button type="button" class="sh-btn heart" :class="{ on: isMpLoved(b) }" :title="isMpLoved(b) ? '已收藏 · 点击取消' : '加入收藏'" @click.stop="onToggleMpFav(b)">
                      <svg width="18" height="18" viewBox="0 0 24 24" :fill="isMpLoved(b) ? 'currentColor' : 'none'" stroke="currentColor" stroke-width="2.1"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z" /></svg>
                    </button>
                  </div>
                </div>
              </div>
              <div class="subs-meta">
                <div class="subs-title-row">
                  <span class="subs-title" :title="b.name || b.title">{{ b.name || b.title }}</span>
                </div>
                <div class="subs-line2">{{ mpScheduleInfo(b).nextLine }}</div>
                <div class="subs-line3">
                  <span v-if="b.rating" class="star-txt">★ {{ Number(b.rating).toFixed(1) }}</span>
                  <span v-if="b.rating && mpRow3(b)"> · </span>
                  <span>{{ mpRow3(b) }}</span>
                </div>
              </div>
            </article>
          </div>
          <PaginationBar
            v-show="!closedSecs.rest && mpRestItems.length > mpRestPageSize"
            :page="mpRestPage"
            :total-pages="mpRestTotalPages"
            :total="mpRestItems.length"
            unit="部"
            @change="(p) => { mpRestPage = p }"
          />
        </section>
      </template>
    </template>
  </div>
</template>

<style scoped>
.filter-pill {
  border: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.04);
  color: var(--text2);
  border-radius: 999px;
  padding: 4px 11px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.filter-pill span {
  opacity: 0.7;
  margin-left: 3px;
}
.filter-pill.on {
  background: rgba(139, 92, 246, 0.85);
  border-color: rgba(167, 139, 250, 0.8);
  color: #fff;
}
.filter-pill.av.on {
  background: rgba(219, 39, 119, 0.85);
  border-color: rgba(244, 114, 182, 0.8);
}
.subs-sec {
  margin-bottom: 24px;
}
.sec-head-row {
  cursor: pointer;
  user-select: none;
  padding: 5px 7px;
  margin: 0 -7px 10px;
  border-radius: 8px;
  outline: none;
  transition: background 0.14s ease;
}
.sec-head-row:hover {
  background: rgba(255, 255, 255, 0.04);
}
.sec-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
  font-size: 18px;
  color:#fff;
}
.sec-toggle{border:0;background:transparent;color:#fff;cursor:pointer;padding:2px 0;font:inherit;text-align:left}
.sec-title{font-size:18px;font-weight:800;color:#fff}
.grp-chev{width:18px;height:18px;color:#cbd5e1;flex-shrink:0;transition:transform .16s ease}
.grp-chev.closed{transform:rotate(-90deg)}
.sec-head-l {
  display: flex;
  align-items: center;
  gap: 8px;
}
.sec-bar {
  width: 4px;
  height: 22px;
  border-radius: 2px;
}
.sec-bar.blue { background: #3b82f6; }
.sec-bar.purple { background: #a855f7; }
.sec-bar.slate { background: #64748b; }

.subs-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
  gap: 18px 14px;
}
.subs-card {
  cursor: pointer;
  min-width: 0;
  transition: transform 0.18s ease;
}
.subs-card:hover {
  transform: translateY(-3px);
}
.subs-thumb {
  position: relative;
  aspect-ratio: 2 / 3;
  border-radius: 12px;
  overflow: hidden;
  background: linear-gradient(155deg, #1b2436 0%, #0d121d 100%);
  border: 1px solid rgba(255, 255, 255, 0.08);
  box-shadow: 0 8px 20px rgba(0, 0, 0, 0.42);
}
.subs-card.is-today .subs-thumb {
  border-color: rgba(96, 165, 250, 0.58);
  box-shadow: 0 0 0 1px rgba(96, 165, 250, 0.22), 0 8px 22px rgba(37, 99, 235, 0.2);
}
.subs-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.subs-fallback {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 20px;
  font-weight: 800;
  color: var(--muted);
}
.subs-fade {
  position: absolute;
  inset: 0;
  background: linear-gradient(180deg, rgba(0, 0, 0, 0.18) 0%, transparent 32%, transparent 66%, rgba(0, 0, 0, 0.78) 100%);
  pointer-events: none;
}

/* 统一全站圆润胶囊角标（height: 20px / 19px, border-radius: 999px） */
.sb-pill {
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  line-height: 1;
  white-space: nowrap;
  z-index: 4;
  transition: opacity 0.16s ease;
}
.sb-pill.tl { position: absolute; top: 7px; left: 7px; }
.sb-pill.tr { position: absolute; top: 7px; right: 7px; }
.sb-pill.br { position: absolute; right: 7px; bottom: 8px; height: 19px; }
.sb-bl {
  position: absolute;
  left: 7px;
  bottom: 8px;
  display: flex;
  gap: 4px;
  align-items: center;
  z-index: 4;
  transition: opacity 0.16s ease;
}
.sb-bl .sb-pill { height: 19px; }

.sb-pill.today { background: rgba(37, 99, 235, 0.92); color: #eff6ff; }
.sb-pill.sb-score { background: rgba(15, 23, 42, 0.82); color: #f5b942; border: 1px solid rgba(255, 255, 255, 0.12); }
.sb-pill.week { background: rgba(79, 70, 229, 0.88); color: #eef2ff; }
.sb-pill.wash { background: rgba(147, 51, 234, 0.88); color: #faf5ff; }
.sb-pill.top { background: rgba(16, 185, 129, 0.9); color: #ecfdf5; }
.sb-pill.miss { background: rgba(217, 119, 6, 0.92); color: #fffbeb; }
.sb-pill.unlib { background: #ea580c; color: #fff; }
.sb-pill.muted { background: rgba(15, 23, 42, 0.82); border: 1px solid rgba(148, 163, 184, 0.38); color: #e2e8f0; }
.sb-pill.dark { background: rgba(15, 23, 42, 0.82); border: 1px solid rgba(255, 255, 255, 0.16); color: #e2e8f0; }
.sb-pill.new { background: rgba(217, 119, 6, 0.92); color: #fffbeb; }
.sb-pill.ago { background: rgba(15, 23, 42, 0.82); border: 1px solid rgba(96, 165, 250, 0.42); color: #bfdbfe; }

.subs-card:hover .sb-bl,
.subs-card:hover .sb-pill.br,
.subs-card:hover .rest-fav-dot {
  opacity: 0;
}

.rest-fav-dot {
  position: absolute;
  right: 7px;
  bottom: 8px;
  z-index: 4;
  width: 19px;
  height: 19px;
  border-radius: 50%;
  background: rgba(239, 68, 68, 0.9);
  color: #fff;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.5);
  pointer-events: none;
  transition: opacity 0.16s ease;
}

/* 悬停暗色渐变层 */
.subs-hover {
  position: absolute;
  inset: 0;
  z-index: 5;
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  padding: 36px 10px 9px;
  background: linear-gradient(180deg, rgba(9, 12, 19, 0.12) 0%, rgba(9, 12, 19, 0.58) 40%, rgba(9, 12, 19, 0.96) 100%);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.2s ease;
}
.subs-card:hover .subs-hover {
  opacity: 1;
  pointer-events: auto;
}
.sh-y {
  font-size: 11px;
  color: rgba(203, 213, 225, 0.82);
  margin-bottom: 2px;
}
.sh-t {
  font-size: 13.5px;
  font-weight: 750;
  color: #fff;
  line-height: 1.3;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  margin-bottom: 4px;
}
.sh-ov {
  font-size: 11px;
  color: rgba(203, 213, 225, 0.86);
  line-height: 1.45;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  margin-bottom: 8px;
}
.sh-acts {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.sh-btn {
  width: 29px;
  height: 29px;
  border-radius: 50%;
  border: 0;
  background: transparent;
  color: rgba(248, 250, 252, 0.92);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: transform 0.14s, background 0.14s, color 0.14s;
}
.sh-btn:hover {
  background: rgba(255, 255, 255, 0.14);
  transform: scale(1.1);
}
.sh-btn.done { color: #34d399; }
.sh-btn.heart.on { color: #f43f5e; }

/* 卡下 3 行清爽排布（对标 MpTtdLink） */
.subs-meta {
  padding: 7px 2px 0;
}
.subs-title-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 5px;
}
.subs-title {
  font-size: 13px;
  font-weight: 650;
  color: var(--text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
.subs-line2 {
  font-size: 11.5px;
  color: var(--muted);
  margin-top: 2px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.subs-line3 {
  font-size: 11.5px;
  color: var(--muted);
  margin-top: 1px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.star-txt {
  color: #f5b942;
  font-weight: 700;
}

/* AVDB 影片 / 人物双页签分段器与女优订阅网格 */
.av-mode-seg {
  display: inline-flex;
  align-items: center;
  padding: 2px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(244, 114, 182, 0.35);
  gap: 2px;
}
.av-seg-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  border: 0;
  border-radius: 999px;
  padding: 4px 12px;
  font-size: 12.5px;
  font-weight: 650;
  background: transparent;
  color: var(--muted);
  cursor: pointer;
  transition: all 0.14s ease;
}
.av-seg-btn span {
  font-size: 11px;
  opacity: 0.85;
}
.av-seg-btn.on {
  background: rgba(236, 72, 153, 0.22);
  color: #fbcfe8;
  box-shadow: inset 0 0 0 1px rgba(244, 114, 182, 0.45);
}
.av-seg-btn:hover:not(.on) {
  color: var(--text);
}

.actor-sub-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 12px;
}
.actor-sub-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 13px 14px;
  border-radius: 13px;
  background: var(--card-solid);
  border: 1px solid rgba(244, 114, 182, 0.22);
  cursor: pointer;
  transition: border-color 0.14s ease, transform 0.14s ease;
}
.actor-sub-card:hover {
  border-color: rgba(244, 114, 182, 0.55);
  transform: translateY(-2px);
}
.actor-sub-head {
  display: flex;
  align-items: center;
  gap: 12px;
}
.actor-sub-avatar {
  width: 54px;
  height: 54px;
  border-radius: 50%;
  object-fit: cover;
  border: 1px solid rgba(244, 114, 182, 0.35);
  flex-shrink: 0;
  background: #161d2c;
}
.actor-sub-avatar.ph {
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 18px;
  font-weight: 700;
  color: #f472b6;
  background: linear-gradient(135deg, rgba(236, 72, 153, 0.18), rgba(167, 139, 250, 0.14));
}
.actor-sub-name {
  font-size: 15px;
  font-weight: 700;
  color: var(--text);
  margin-bottom: 5px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.actor-sub-tags {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
}
.actor-sub-err {
  font-size: 11.5px;
  color: #fca5a5;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.actor-sub-acts {
  display: flex;
  gap: 8px;
  margin-top: auto;
}
</style>
