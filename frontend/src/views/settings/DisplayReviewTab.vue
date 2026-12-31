<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { coverScopePrefix, vlApi } from '../../api/client'
import { useBtnFeedback } from '../../composables/useBtnFeedback'
import { useAppStore } from '../../stores/app'
import { spaceLabel, spaceToAdultMode, type ReviewQueueItem, type Space } from '../../types/vl'
import { DEFAULT_LANDSCAPE_AV_CATEGORIES, FORCE_LANDSCAPE_AV_CATEGORIES } from '../../utils/poster'

const props = defineProps<{ section?: 'all' | 'review' | 'cover' }>()
const showSec = (k: 'review' | 'cover') => !props.section || props.section === 'all' || props.section === k
const store = useAppStore()
const fb = useBtnFeedback()
const loading = ref(false)
const items = ref<ReviewQueueItem[]>([])
const counts = ref({ pending_total: 0, midnight_grey_total: 0, av_pending_total: 0 })

const AV_SUB_CATS = [
  '日本有码', '无码破解', '无码流出', '原生无码', '日系素人', 'FC2',
  '国产传媒', '成人短剧', '探花约拍', '网红博主', '国产剧情', '私拍自拍', '中文主播', '韩国 BJ', '欧美主播',
  '欧美成人', '里番动漫', 'VR专区', 'R18综艺', '院线三级', '其他精选',
]
const avCatDrafts = reactive<Record<string, string>>({})

const hideCensoredAfterCracked = ref(false)
const avPosterMode = ref<'smart' | 'landscape' | 'portrait'>('smart')
const avLandscapeRatio = ref<'16:9' | '3:2'>('16:9')
const avCatOverrides = ref<Record<string, 'landscape' | 'portrait'>>({})
const savingAvDisplay = ref(false)

function isLockedLandscapeCat(cat: string): boolean {
  return FORCE_LANDSCAPE_AV_CATEGORIES.has(cat)
}

function effectiveCatAspect(cat: string): 'landscape' | 'portrait' {
  if (isLockedLandscapeCat(cat)) return 'landscape'
  if (avPosterMode.value === 'portrait') return 'portrait'
  if (avPosterMode.value === 'landscape') return 'landscape'
  const ov = avCatOverrides.value[cat]
  if (ov === 'landscape' || ov === 'portrait') return ov
  return DEFAULT_LANDSCAPE_AV_CATEGORIES.has(cat) ? 'landscape' : 'portrait'
}

// 1:1 复原旧版封面工坊：调用真实 Emby Views 接口拿一级真实 View Id + 紧凑等高 240×135 / 90×135 预览
const coverSaving = ref(false)
const coverStyle = reactive<{ primary: 'arch' | 'stack'; secondary: 'arch' | 'stack' }>({
  primary: 'arch',
  secondary: 'arch',
})

interface CoverTarget {
  id: string
  name: string
}

// V3.5.61 封面工坊模块级记忆缓存：Tab 切换秒显，仅写操作才递增版本号破浏览器缓存
const coverTargetsMemCache: Record<string, CoverTarget[]> = {}
let coverStyleMemCache: { primary: 'arch' | 'stack'; secondary: 'arch' | 'stack' } | null = null

const primaryTargets = ref<CoverTarget[]>([])
const secondaryTargets = ref<CoverTarget[]>([])

const coverZone = reactive({
  primary: {
    scope: 'shared',
    targetId: '',
    hasCustom: false,
    tag: '',
    bust: 0,
    busy: false,
    statusText: '加载一级库…',
  },
  secondary: {
    scope: 'shared',
    targetId: '',
    hasCustom: false,
    tag: '',
    bust: 0,
    busy: false,
    statusText: '加载二级子片单…',
  },
})

function coverPreviewUrl(level: 'primary' | 'secondary'): string {
  const z = coverZone[level]
  if (!z.targetId) return ''
  // 稳定版本锚点（风格 + 自定义图 tag + 写操作版本号），平时 100% 命中浏览器缓存
  const ver = `${coverStyle[level]}_${z.tag || 'auto'}${z.bust ? `_${z.bust}` : ''}`
  const previewW = level === 'primary' ? 480 : 360
  return vlApi.coverImageUrl(z.scope, z.targetId, level, ver, previewW)
}

const scopeOptions = computed(() => {
  const arr = [
    { value: 'shared', label: '三空间共用（shared）' },
    { value: 'regular', label: '仅常规空间（/regular）' },
    { value: 'midnight', label: '仅午夜空间（/midnight）' },
  ]
  if (store.hasAv) arr.push({ value: 'av', label: '仅 AV 空间（/AV）' })
  return arr
})

function scopeToSpace(scope: string): Space {
  if (scope === 'midnight') return 'midnight'
  if (scope === 'av') return 'av'
  return 'regular'
}

function isAvQueueItem(it: ReviewQueueItem): boolean {
  return it.classification_state === 'av' || it.primary_category === 'AV'
}

// 1:1 复原旧版 loadCoverTargets：一级从 ${prefix}/emby/Users/${username}/Views 拿真实 View Id！
async function loadCoverTargets(level?: 'primary' | 'secondary') {
  if (!level) {
    await Promise.all([loadCoverTargets('primary'), loadCoverTargets('secondary')])
    return
  }
  const z = coverZone[level]
  const cacheKey = `${level}:${z.scope}`
  const cached = coverTargetsMemCache[cacheKey]
  if (cached && cached.length) {
    if (level === 'primary') primaryTargets.value = cached
    else secondaryTargets.value = cached
    if (!cached.some((t) => t.id === z.targetId)) {
      z.targetId = cached[0].id
    }
    z.statusText = `共 ${cached.length} 个${level === 'primary' ? '一级库' : '二级子片单'}可更换封面`
    void refreshCoverStatus(level, false)
  }
  const seen = new Set<string>()
  const targets: CoverTarget[] = []
  try {
    if (level === 'primary') {
      const pref = coverScopePrefix(z.scope)
      const uname = encodeURIComponent(store.user?.username || 'TheOne')
      const res = await fetch(`${pref}/emby/Users/${uname}/Views`, { credentials: 'include' })
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const data = await res.json()
      for (const v of data?.Items || []) {
        const id = String(v?.Id || '')
        if (id && !seen.has(id)) {
          seen.add(id)
          targets.push({ id, name: String(v.Name || id) })
        }
      }
      primaryTargets.value = targets
    } else {
      const sp = scopeToSpace(z.scope)
      const subRes = await vlApi.getMappingSublists(sp).catch(() => ({ containers: [] }))
      for (const c of subRes?.containers || []) {
        for (const it of c.items || []) {
          const id = String(it?.id || '')
          if (id && !seen.has(id)) {
            seen.add(id)
            targets.push({ id, name: `${c.name} · ${it.name}` })
          }
        }
      }
      secondaryTargets.value = targets
    }
    if (targets.length) coverTargetsMemCache[cacheKey] = targets

    if (targets.length && !targets.some((t) => t.id === z.targetId)) {
      z.targetId = targets[0].id
    } else if (!targets.length) {
      z.targetId = ''
    }
    z.statusText = `共 ${targets.length} 个${level === 'primary' ? '一级库' : '二级子片单'}可更换封面`
    await refreshCoverStatus(level, false)
  } catch (err: any) {
    if (!cached?.length) {
      z.statusText = `目标加载失败：${err?.message || '未知错误'}`
    }
  }
}

async function refreshCoverStatus(level: 'primary' | 'secondary', forceBust = false) {
  const z = coverZone[level]
  if (forceBust) z.bust = Date.now()
  if (!z.targetId) {
    z.hasCustom = false
    z.tag = ''
    return
  }
  try {
    const st = await vlApi.getCustomCoverStatus(z.scope, z.targetId, level)
    z.hasCustom = Boolean(st?.has_custom)
    z.tag = String(st?.tag || '')
  } catch {
    z.hasCustom = false
    z.tag = ''
  }
}

async function onUploadCover(level: 'primary' | 'secondary', ev: Event) {
  const input = ev.target as HTMLInputElement
  const file = input?.files?.[0]
  if (!file) return
  const z = coverZone[level]
  if (!z.targetId) {
    store.toast('请先选择目标媒体库或子片单', 'error')
    return
  }
  if (file.size > 20 * 1024 * 1024) {
    store.toast('图片大小超过 20MB 限制', 'error')
    return
  }
  z.busy = true
  try {
    await vlApi.uploadCustomCover(z.scope, z.targetId, level, file)
    store.toast(`已上传自定义${level === 'primary' ? '一级横版' : '二级竖版'}封面`)
    await refreshCoverStatus(level, true)
  } catch (err: any) {
    store.toast(err?.message || '上传封面失败', 'error')
  } finally {
    z.busy = false
    input.value = ''
  }
}

async function onDeleteCover(level: 'primary' | 'secondary') {
  const z = coverZone[level]
  if (!z.targetId) return
  if (!window.confirm('确认删除该目标的自定义上传封面，恢复系统自动生成封面吗？')) return
  z.busy = true
  try {
    await fb.run(`del-${level}`, () => vlApi.deleteCustomCover(z.scope, z.targetId, level), {
      loadingLabel: '恢复中…',
      okLabel: '✓ 已恢复自研',
    })
    store.toast('已删除上传封面，恢复自研封面')
    await refreshCoverStatus(level, true)
  } catch (err: any) {
    store.toast(err?.message || '删除封面失败', 'error')
  } finally {
    z.busy = false
  }
}

async function onGenerateAll(level: 'primary' | 'secondary') {
  const targets = level === 'primary' ? primaryTargets.value : secondaryTargets.value
  const z = coverZone[level]
  if (!targets.length) {
    store.toast('当前没有可预热的封面目标', 'error')
    return
  }
  z.busy = true
  let done = 0
  let failed = 0
  const bust = Date.now()
  try {
    await fb.run(
      `gen-${level}`,
      async () => {
        for (const t of targets) {
          z.statusText = `正在生成 ${done + 1} / ${targets.length}：${t.name}`
          try {
            const res = await fetch(vlApi.coverImageUrl(z.scope, t.id, level, bust), { credentials: 'include' })
            if (!res.ok) failed += 1
            else await res.blob()
          } catch {
            failed += 1
          }
          done += 1
        }
        return { done, failed }
      },
      { loadingLabel: '生成中…', okLabel: () => `✓ 已生成 ${done - failed}/${targets.length}` },
    )
    z.statusText = `预热完成：成功 ${done - failed} / ${targets.length}${failed ? `，跳过 ${failed}` : ''}`
    z.bust = Date.now()
    store.toast(z.statusText)
  } finally {
    z.busy = false
  }
}

async function loadAll() {
  loading.value = true
  try {
    // 严格按当前空间传递 adult_mode（常规空间传 exclude 返回空，绝不漏午夜/AV）
    const [qRes, cRes, avDisp] = await Promise.all([
      showSec('review') ? vlApi.listReviewQueue(60, store.currentSpace) : Promise.resolve(null),
      showSec('cover') ? vlApi.getCoverStyle().catch(() => null) : Promise.resolve(null),
      showSec('review') && store.currentSpace === 'av' && store.hasAv
        ? vlApi.getAvDisplaySettings().catch(() => null)
        : Promise.resolve(null),
    ])
    if (qRes) {
      items.value = qRes.items || []
      for (const it of items.value) {
        if (isAvQueueItem(it) && !avCatDrafts[it.work_id]) {
          avCatDrafts[it.work_id] = it.primary_category && it.primary_category !== 'AV' ? it.primary_category : '日本有码'
        }
      }
      counts.value = qRes.counts || { pending_total: 0, midnight_grey_total: 0, av_pending_total: 0 }
    }
    if (coverStyleMemCache) {
      coverStyle.primary = coverStyleMemCache.primary
      coverStyle.secondary = coverStyleMemCache.secondary
    }
    if (cRes) {
      coverStyle.primary = cRes.primary === 'stack' ? 'stack' : 'arch'
      coverStyle.secondary = cRes.secondary === 'stack' ? 'stack' : 'arch'
      coverStyleMemCache = { primary: coverStyle.primary, secondary: coverStyle.secondary }
    }
    if (avDisp) {
      hideCensoredAfterCracked.value = Boolean(avDisp.hide_censored_after_cracked)
      avPosterMode.value = (avDisp.poster_layout_mode === 'landscape' || avDisp.poster_layout_mode === 'portrait') ? avDisp.poster_layout_mode : 'smart'
      avLandscapeRatio.value = avDisp.landscape_ratio === '3:2' ? '3:2' : '16:9'
      avCatOverrides.value = avDisp.category_overrides && typeof avDisp.category_overrides === 'object' ? { ...avDisp.category_overrides } : {}
    }
    if (showSec('cover')) {
      await loadCoverTargets()
    }
  } catch (err: any) {
    store.toast(err?.message || '加载复核与封面配置失败', 'error')
  } finally {
    loading.value = false
  }
}

async function saveAvDisplayAll(msg?: string) {
  savingAvDisplay.value = true
  try {
    const res = await vlApi.saveAvDisplaySettings({
      hide_censored_after_cracked: hideCensoredAfterCracked.value,
      poster_layout_mode: avPosterMode.value,
      landscape_ratio: avLandscapeRatio.value,
      category_overrides: avCatOverrides.value,
    })
    hideCensoredAfterCracked.value = Boolean(res.hide_censored_after_cracked)
    avPosterMode.value = (res.poster_layout_mode === 'landscape' || res.poster_layout_mode === 'portrait') ? res.poster_layout_mode : 'smart'
    avLandscapeRatio.value = res.landscape_ratio === '3:2' ? '3:2' : '16:9'
    avCatOverrides.value = res.category_overrides && typeof res.category_overrides === 'object' ? { ...res.category_overrides } : {}
    store.toast(msg || 'AV 展示与画幅策略已保存（Web 与 Vidora/Emby 同步生效）')
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '保存 AV 展示规则失败', 'error')
  } finally {
    savingAvDisplay.value = false
  }
}

async function onToggleHideCensored() {
  await saveAvDisplayAll(
    hideCensoredAfterCracked.value
      ? '已开启：同号有破解版时自动从「有码」隐藏'
      : '已关闭：同号双版同时在「有码」与「无码破解」展示',
  )
}

async function onToggleCatAspect(cat: string) {
  if (isLockedLandscapeCat(cat)) {
    store.toast(`「${cat}」已锁定横版展示，不可切换为竖版`)
    return
  }
  const cur = effectiveCatAspect(cat)
  const next: 'landscape' | 'portrait' = cur === 'landscape' ? 'portrait' : 'landscape'
  avCatOverrides.value = { ...avCatOverrides.value, [cat]: next }
  avPosterMode.value = 'smart'
  await saveAvDisplayAll(`「${cat}」已切为${next === 'landscape' ? '横版' : '竖版'}统一展示`)
}

async function onSaveCoverStyle() {
  coverSaving.value = true
  try {
    await fb.run('save-style', () => vlApi.saveCoverStyle(coverStyle.primary, coverStyle.secondary), {
      loadingLabel: '保存中…',
      okLabel: '✓ 已保存风格',
    })
    coverStyleMemCache = { primary: coverStyle.primary, secondary: coverStyle.secondary }
    coverZone.primary.bust = Date.now()
    coverZone.secondary.bust = Date.now()
    store.toast('已保存自研封面风格，播放器封面缓存已刷新')
  } catch (err: any) {
    store.toast(err?.message || '保存封面风格失败', 'error')
  } finally {
    coverSaving.value = false
  }
}

async function onConfirmFilm(item: ReviewQueueItem, sp: 'regular' | 'midnight') {
  try {
    await vlApi.confirmReview(item.work_id, sp, `复核台确认归属 ${spaceLabel(sp)}`)
    store.toast(`已确认「${item.title}」归属 ${spaceLabel(sp)}（L0 人工锁定，可随时撤销）`)
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '确认失败', 'error')
  }
}

async function onConfirmAv(item: ReviewQueueItem) {
  const cat = avCatDrafts[item.work_id] || '日本有码'
  try {
    await vlApi.confirmReview(item.work_id, 'av', `AV 复核台确认子类：${cat}`, cat)
    store.toast(`已确认 AV 作品「${item.title}」归入「${cat}」（L0 人工锁定）`)
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '确认失败', 'error')
  }
}

async function onUndo(item: ReviewQueueItem) {
  try {
    await vlApi.undoReview(item.work_id)
    store.toast(`已撤销「${item.title}」的人工复核锁定`)
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '撤销失败', 'error')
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
    <!-- 1. 严格空间隔离的复核台（2 列紧凑卡片网格 + 折叠说明） -->
    <div v-if="showSec('review')" class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:8px">
        <h2 class="card-title" style="margin:0">
          {{ store.currentSpace === 'av' ? 'AV 待审核队列（仅限 AV 独立域子类确认）' : '午夜灰区可逆复核台（常规 ↔ 午夜 · L0 优先保护）' }}
        </h2>
        <div style="display:flex;gap:8px">
          <RouterLink :to="{ path: '/library', query: { category: '待审核' } }" class="btn ghost sm">
            打开海报墙审核 →
          </RouterLink>
          <button type="button" class="btn ghost sm" :disabled="loading" @click="loadAll">刷新队列</button>
        </div>
      </div>

      <div v-if="store.currentSpace === 'regular'" class="note">
        当前处于「常规」纯净视角，不展示午夜或 AV 待复核条目。如需处理请切换至对应空间。
      </div>
      <template v-else>
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px">
          <span v-if="store.currentSpace === 'midnight'" class="pill purple">午夜待复核 {{ counts.midnight_grey_total }}</span>
          <span v-if="store.currentSpace === 'av'" class="pill pink">AV 待复核 {{ counts.av_pending_total }}</span>
        </div>

        <div v-if="loading && !items.length" class="note">加载中…</div>
        <div v-else-if="items.length === 0" class="note">当前空间没有待复核项，分类边界完全清晰。</div>
        <div v-else class="review-grid">
          <div v-for="it in items" :key="it.work_id" class="review-row">
            <div style="min-width:0;cursor:pointer" @click="store.openWork(it.work_id)">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                <strong>{{ it.title }}</strong>
                <span v-if="it.year" class="note">({{ it.year }})</span>
                <span class="pill" :class="isAvQueueItem(it) ? 'pink' : 'purple'">
                  {{ isAvQueueItem(it) ? 'AV 待审核' : (it.primary_category || '午夜灰区') }}
                </span>
              </div>
              <div class="note" style="margin-top:3px">{{ it.reason || '系统置信度处于灰区，等待人工确认' }}</div>
            </div>

            <div v-if="isAvQueueItem(it)" class="review-acts-av">
              <select v-model="avCatDrafts[it.work_id]" class="select" style="height:31px;font-size:12px">
                <option v-for="c in AV_SUB_CATS" :key="c" :value="c">{{ c }}</option>
              </select>
              <button type="button" class="btn sm" @click="onConfirmAv(it)">确认子类</button>
              <button v-if="it.can_undo" type="button" class="btn danger sm" @click="onUndo(it)">撤销</button>
            </div>
            <div v-else class="review-acts-film">
              <button type="button" class="btn ghost sm" @click="onConfirmFilm(it, 'regular')">归常规</button>
              <button
                type="button"
                class="btn sm"
                style="background:rgba(167,139,250,.22);border-color:rgba(167,139,250,.55);color:#e9d5ff"
                @click="onConfirmFilm(it, 'midnight')"
              >
                归午夜
              </button>
              <button
                type="button"
                class="btn danger sm"
                :style="!it.can_undo ? 'visibility:hidden;pointer-events:none' : ''"
                @click="onUndo(it)"
              >
                撤销
              </button>
            </div>
          </div>
        </div>
      </template>

      <details class="module-help-foot">
        <summary>复核与分轨规则说明（点开）</summary>
        <ol>
          <li>影视灰区仅允许在「常规 ↔ 午夜」之间判定，绝不出现 <code>归 AV</code>；L0 人工确认锁定后，自动扫描与分类器永不覆盖，且支持一键撤销。</li>
          <li>AV 独立域按 6 大一级（日系 AV / 国产成人 / 主播直播 / 欧美成人 / 里番动漫 / 特色专区）→ 二级手风琴分轨；AV 作品永久锁定在 AV 域内，严禁跨入常规或午夜。</li>
          <li>此处与侧栏「{{ store.currentSpace === 'av' ? 'AV 待审核' : '午夜待审核' }}」使用完全一致的活跃库统计口径。</li>
        </ol>
      </details>
    </div>

    <!-- 2. AV 同号双版去重策略（仅在 AV 空间展示，绝不混入午夜/常规） -->
    <div v-if="showSec('review') && store.currentSpace === 'av' && store.hasAv" class="card" style="border-left:3px solid rgba(244,114,182,.75)">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
        <div>
          <h2 class="card-title" style="margin:0 0 4px">AV 同号双版去重策略（洗版自动隐藏有码）</h2>
          <div class="note">
            开启后，当同一番号同时拥有「有码」与「无码破解」版本时，自动从「有码」分类隐藏（只在「无码破解」出现，总账 work_id 仍唯一）。
          </div>
        </div>
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;font-size:13px;font-weight:600">
          <input
            v-model="hideCensoredAfterCracked"
            type="checkbox"
            :disabled="savingAvDisplay"
            @change="onToggleHideCensored"
          />
          <span>{{ hideCensoredAfterCracked ? '已开启隐藏有码' : '已关闭（双版并存）' }}</span>
        </label>
      </div>

      <!-- C26 AV 容器统一画幅与异形图无损适配策略 -->
      <div style="margin-top:14px;padding-top:14px;border-top:1px solid var(--border)">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:10px">
          <div>
            <h2 class="card-title" style="margin:0 0 4px">AV 海报画幅统一策略（Web 端 & Vidora 虚拟库双端同步）</h2>
            <div class="note">
              同一子菜单内 100% 强制统一画幅绝不混排；遇到异形源图（如横版菜单混入竖图）自动由服务端「高斯模糊底图 + 居中完整叠放」无损适配不切脸。
            </div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            <select v-model="avPosterMode" class="select" :disabled="savingAvDisplay" @change="saveAvDisplayAll()">
              <option value="smart">按内容形态智能区分（推荐 · 原生无码/FC2/国产横屏/欧美/主播横版，日系封套/VR/里番等竖版）</option>
              <option value="landscape">AV 全域统一横版</option>
              <option value="portrait">AV 全域传统竖版（2:3）</option>
            </select>
            <select v-model="avLandscapeRatio" class="select" :disabled="savingAvDisplay || avPosterMode === 'portrait'" @change="saveAvDisplayAll()">
              <option value="16:9">横版比例：16:9（Vidora/Emby 最稳）</option>
              <option value="3:2">横版比例：3:2（贴合日系完整封面）</option>
            </select>
          </div>
        </div>

        <div v-if="avPosterMode === 'smart'" style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
          <span class="note" style="margin-right:4px">点击任意子类切换横/竖：</span>
          <button
            v-for="cat in AV_SUB_CATS"
            :key="cat"
            type="button"
            class="btn ghost sm"
            :disabled="savingAvDisplay || isLockedLandscapeCat(cat)"
            :title="isLockedLandscapeCat(cat) ? '已定死横版（不受覆盖影响）' : '点击切换横/竖'"
            :style="
              effectiveCatAspect(cat) === 'landscape'
                ? 'border-color:rgba(56,189,248,.45);color:#7dd3fc'
                : 'border-color:rgba(244,114,182,.45);color:#f9a8d4'
            "
            @click="onToggleCatAspect(cat)"
          >
            {{ cat }} · {{ isLockedLandscapeCat(cat) ? '🔒横' : effectiveCatAspect(cat) === 'landscape' ? '横' : '竖' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 3. 封面工坊（等高紧凑 240×135 / 90×135 预览 + 按钮反馈 + 底部折叠说明 #8 #9） -->
    <div v-if="showSec('cover')" class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:12px">
        <h2 class="card-title" style="margin:0">
          封面风格（自研）
          <span class="note" style="font-weight:400;margin-left:6px">
            一级{{ coverStyle.primary === 'arch' ? '月洞风' : '叠影风' }} · 二级{{ coverStyle.secondary === 'arch' ? '月洞风' : '叠影风' }}
          </span>
        </h2>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <select v-model="coverStyle.primary" class="select">
            <option value="arch">一级：月洞风</option>
            <option value="stack">一级：叠影风</option>
          </select>
          <select v-model="coverStyle.secondary" class="select">
            <option value="arch">二级：月洞风</option>
            <option value="stack">二级：叠影风</option>
          </select>
          <button
            type="button"
            class="btn sm"
            :class="fb.btnClass('save-style')"
            :disabled="coverSaving || fb.isLoading('save-style')"
            @click="onSaveCoverStyle"
          >
            {{ fb.btnText('save-style', '保存封面风格') }}
          </button>
        </div>
      </div>

      <div class="bento-2" style="align-items:stretch">
        <!-- 一级横版（固定 240×135 缩略图在左，控件在右） -->
        <div class="cover-panel">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px">
            <strong>一级虚拟媒体库封面（横版 1600×900）</strong>
            <span class="pill" :class="coverZone.primary.hasCustom ? 'green' : 'blue'">
              {{ coverZone.primary.hasCustom ? '自定义上传图' : '自研自动生成' }}
            </span>
          </div>
          <div class="cover-body-row">
            <div class="cover-thumb-wide">
              <img
                v-if="coverZone.primary.targetId"
                :src="coverPreviewUrl('primary')"
                alt="一级封面预览"
                decoding="async"
              />
              <span v-else class="note">无目标</span>
            </div>
            <div class="cover-ctrls">
              <select v-model="coverZone.primary.scope" class="select" @change="loadCoverTargets('primary')">
                <option v-for="o in scopeOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
              </select>
              <select v-model="coverZone.primary.targetId" class="select" @change="refreshCoverStatus('primary')">
                <option v-for="t in primaryTargets" :key="t.id" :value="t.id">{{ t.name }}</option>
              </select>
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                <label class="btn sm" style="cursor:pointer">
                  上传更换
                  <input type="file" accept="image/*" style="display:none" :disabled="coverZone.primary.busy" @change="onUploadCover('primary', $event)" />
                </label>
                <button
                  type="button"
                  class="btn ghost sm"
                  :class="fb.btnClass('gen-primary')"
                  :disabled="coverZone.primary.busy || fb.isLoading('gen-primary')"
                  @click="onGenerateAll('primary')"
                >
                  {{ fb.btnText('gen-primary', '一键生成全部') }}
                </button>
                <button
                  v-if="coverZone.primary.hasCustom"
                  type="button"
                  class="btn danger sm"
                  :class="fb.btnClass('del-primary')"
                  :disabled="coverZone.primary.busy || fb.isLoading('del-primary')"
                  @click="onDeleteCover('primary')"
                >
                  {{ fb.btnText('del-primary', '恢复自研') }}
                </button>
              </div>
              <div class="note">{{ coverZone.primary.statusText }}</div>
            </div>
          </div>
        </div>

        <!-- 二级竖版（固定 90×135 缩略图在左，控件在右 — 与左侧严格等高！） -->
        <div class="cover-panel">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px">
            <strong>二级片单与分区封面（竖版 900×1350）</strong>
            <span class="pill" :class="coverZone.secondary.hasCustom ? 'green' : 'purple'">
              {{ coverZone.secondary.hasCustom ? '自定义上传图' : '自研自动生成' }}
            </span>
          </div>
          <div class="cover-body-row">
            <div class="cover-thumb-tall">
              <img
                v-if="coverZone.secondary.targetId"
                :src="coverPreviewUrl('secondary')"
                alt="二级封面预览"
                decoding="async"
              />
              <span v-else class="note">无目标</span>
            </div>
            <div class="cover-ctrls">
              <select v-model="coverZone.secondary.scope" class="select" @change="loadCoverTargets('secondary')">
                <option v-for="o in scopeOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
              </select>
              <select v-model="coverZone.secondary.targetId" class="select" @change="refreshCoverStatus('secondary')">
                <option v-for="t in secondaryTargets" :key="t.id" :value="t.id">{{ t.name }}</option>
              </select>
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                <label class="btn sm" style="cursor:pointer">
                  上传更换
                  <input type="file" accept="image/*" style="display:none" :disabled="coverZone.secondary.busy" @change="onUploadCover('secondary', $event)" />
                </label>
                <button
                  type="button"
                  class="btn ghost sm"
                  :class="fb.btnClass('gen-secondary')"
                  :disabled="coverZone.secondary.busy || fb.isLoading('gen-secondary')"
                  @click="onGenerateAll('secondary')"
                >
                  {{ fb.btnText('gen-secondary', '一键生成全部') }}
                </button>
                <button
                  v-if="coverZone.secondary.hasCustom"
                  type="button"
                  class="btn danger sm"
                  :class="fb.btnClass('del-secondary')"
                  :disabled="coverZone.secondary.busy || fb.isLoading('del-secondary')"
                  @click="onDeleteCover('secondary')"
                >
                  {{ fb.btnText('del-secondary', '恢复自研') }}
                </button>
              </div>
              <div class="note">{{ coverZone.secondary.statusText }}</div>
            </div>
          </div>
        </div>
      </div>

      <details class="module-help-foot">
        <summary>封面风格说明（点开）</summary>
        <ol>
          <li>一级位置封面恒横版 <code>1600×900</code>，二级位置恒竖版 <code>900×1350</code>。</li>
          <li>二级升主后按一级横版显示，退回二级按竖版显示，层级跟当前位置走。</li>
          <li>均为自研生成：月洞风为拱龛海报加竖排标题，叠影风为三海报叠放；素材只取作品海报，不混子片单封面。</li>
          <li>常规 / 午夜 / AV 三空间各自样本独立渲染，空间专属上传封面优先于三空间共用。</li>
          <li>切换保存或上传后，播放器刷新即换图。</li>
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
.review-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(430px, 1fr));
  gap: 10px;
}
.review-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--card-solid);
  border: 1px solid var(--border);
}
.review-acts-film {
  display: grid;
  grid-template-columns: 62px 62px 52px;
  gap: 5px;
}
.review-acts-av {
  display: flex;
  gap: 5px;
  align-items: center;
}
.cover-panel {
  padding: 13px 14px;
  border-radius: 11px;
  background: var(--card-solid);
  border: 1px solid var(--border);
  display: flex;
  flex-direction: column;
}
.cover-body-row {
  display: flex;
  gap: 14px;
  align-items: flex-start;
}
.cover-thumb-wide {
  width: 240px;
  height: 135px;
  border-radius: 9px;
  overflow: hidden;
  background: #0b101d;
  border: 1px solid var(--border);
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}
.cover-thumb-tall {
  width: 90px;
  height: 135px;
  border-radius: 9px;
  overflow: hidden;
  background: #0b101d;
  border: 1px solid var(--border);
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}
.cover-thumb-wide img,
.cover-thumb-tall img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.cover-ctrls {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
@media (max-width: 680px) {
  .cover-body-row {
    flex-direction: column;
  }
  .review-grid {
    grid-template-columns: 1fr;
  }
}
</style>
