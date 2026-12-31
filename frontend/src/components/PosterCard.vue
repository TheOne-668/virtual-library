<script setup lang="ts">
import { computed, ref } from 'vue'
import { vlApi } from '../api/client'
import { useAppStore } from '../stores/app'
import type { WorkListItem } from '../types/vl'
import { cleanActresses, extractShortAvCode, formatAvDisplayTitle } from '../utils/avTitle'
import { posterUrlWithAspect } from '../utils/poster'

const props = defineProps<{
  work: WorkListItem
  compact?: boolean
  showProgressBar?: boolean
  landscape?: boolean
  landscapeRatio?: '16:9' | '3:2'
}>()

const emit = defineEmits<{
  (e: 'select', workId: string): void
}>()

const store = useAppStore()
const imgFailed = ref(false)
const favBusy = ref(false)
const localFav = ref<boolean | null>(null)
const subBusy = ref(false)
const localSub = ref<boolean | null>(null)

const isAv = computed(
  () => Boolean(props.work.av_meta) || props.work.classification_state === 'av' || props.work.category === 'AV',
)

const shortAvCode = computed(() => extractShortAvCode(props.work.av_meta))
const validActresses = computed(() => cleanActresses(props.work.av_meta?.actresses))
const isAvSeriesCard = computed(() => isAv.value && Number(props.work.av_series_count || 0) >= 2 && Boolean(props.work.av_series_name))
// AV 剧集折叠卡主标题直显干净系列名；单部保持主演在前、番号在后（#6）；影视保持原标题
const displayTitle = computed(() => {
  if (isAvSeriesCard.value) return String(props.work.av_series_name || props.work.title)
  return isAv.value ? formatAvDisplayTitle(props.work.title, props.work.av_meta) : props.work.title
})

const isSubscribed = computed(() => {
  if (localSub.value !== null) return localSub.value
  return Boolean((props.work as any).is_subscribed)
})

const avPlayable = computed(() => {
  if (props.work.av_meta) return props.work.av_meta.is_playable
  return props.work.asset_status === 'owned'
})
const showPlayedTick = computed(() => Boolean(props.work.is_played || props.work.is_finished))
const isLoved = computed(() => {
  if (localFav.value !== null) return localFav.value
  return Boolean(props.work.is_favorite && props.work.favorite_intent !== 'want')
})
const isWant = computed(() => {
  if (localFav.value !== null) return false
  return Boolean(props.work.is_favorite && props.work.favorite_intent === 'want')
})
const progressBarPct = computed(() => {
  const p = Number(props.work.progress_pct ?? (props.work.watch as any)?.progress_pct ?? 0)
  if (p > 0 && p < 100) return Math.max(4, Math.min(100, p))
  if (props.showProgressBar && !showPlayedTick.value) return p >= 100 ? 100 : 12
  return 0
})
const inProg = computed(() => progressBarPct.value > 0 && !showPlayedTick.value)
const isUnlib = computed(() => !isAv.value && !props.work.in_library)
const isProviderPlayable = computed(() => {
  const unlib = isAv.value ? !avPlayable.value : isUnlib.value
  if (!unlib) return false
  return Boolean(
    props.work.provider_playable ||
      props.work.provider_availability === 'available' ||
      Number(props.work.provider_line_count || 0) > 0,
  )
})
const providerPlayableTip = computed(() => {
  const srcs = props.work.provider_sources || []
  return srcs.length
    ? `外服可播 · 命中供源：${srcs.join('、')}`
    : '外服可播 · 基本盘未入库，但已启用的其他供源服有可播线路'
})
const effectivePosterUrl = computed(() =>
  posterUrlWithAspect(props.work.poster_url, {
    width: props.landscape ? 480 : 360,
    isAv: isAv.value,
    aspect: isAv.value ? (props.landscape ? 'landscape' : 'portrait') : undefined,
    ratio: props.landscapeRatio || '16:9',
  }),
)
const hasBottomTags = computed(() => {
  if (isAv.value) {
    return (
      isAvSeriesCard.value ||
      !avPlayable.value ||
      isProviderPlayable.value ||
      Boolean(props.work.av_meta?.has_zh_sub) ||
      Boolean(props.work.av_meta?.av_tags?.length)
    )
  }
  return isUnlib.value || isProviderPlayable.value || isWant.value || (props.work.rewatch_count || 0) >= 2 || props.work.rewatch_worthy
})

const yearTypeLine = computed(() => {
  if (isAvSeriesCard.value) {
    const cat = props.work.av_meta?.primary_av_category || '系列合集'
    const played = Number(props.work.av_series_played || 0)
    const epStr = played > 0 ? `已看 ${played}/${props.work.av_series_count} 集` : `共 ${props.work.av_series_count} 集`
    return [epStr, cat].filter(Boolean).join(' · ')
  }
  if (isAv.value) {
    // 主标题已含番号时，副标题去重仅展示年份 · 分类 · 厂牌（#6）
    const cat = props.work.av_meta?.primary_av_category || (props.work.category && props.work.category !== 'AV' ? props.work.category : 'AV')
    const studio = props.work.av_meta?.studio || ''
    const code = !displayTitle.value.includes(shortAvCode.value) ? shortAvCode.value : ''
    return [props.work.year || '', cat, studio || code].filter(Boolean).join(' · ')
  }
  const mt = props.work.media_type === 'movie' ? '电影' : props.work.media_type === 'tv' ? '电视剧' : ''
  const ep = props.work.media_type === 'tv' && props.work.episode_count ? `${props.work.episode_count}集` : ''
  return [props.work.year || '', mt, ep].filter(Boolean).join(' · ')
})

const hoverSubHead = computed(() => {
  if (isAv.value) {
    return [props.work.year || '', shortAvCode.value, props.work.av_meta?.primary_av_category || ''].filter(Boolean).join(' · ')
  }
  return props.work.year ? String(props.work.year) : props.work.media_type === 'tv' ? '剧集' : '电影'
})

const hoverSummary = computed(() => {
  const ov = String(props.work.overview || '').trim().replace(/\s{2,}/g, ' ')
  if (ov) return ov
  if (isAv.value && props.work.av_meta) {
    const parts: string[] = []
    if (validActresses.value.length) parts.push(`出演：${validActresses.value.slice(0, 4).join(' / ')}`)
    if (props.work.av_meta.studio) parts.push(`厂牌：${props.work.av_meta.studio}`)
    if (props.work.av_meta.av_tags?.length) parts.push(props.work.av_meta.av_tags.slice(0, 4).join(' · '))
    if (parts.length) return parts.join(' · ')
  }
  return props.work.personal_note || '点击查看作品详情与播放线路'
})

async function onToggleFav(ev: MouseEvent) {
  ev.stopPropagation()
  if (favBusy.value) return
  favBusy.value = true
  const next = !isLoved.value
  try {
    const r: any = await vlApi.setFavorite(props.work.work_id, next)
    localFav.value = next
    if (r?.auto_subscribed) {
      localSub.value = true
      store.toast(`已收藏，库里没资源已自动加入订阅：${r.auto_subscribe_number || displayTitle.value}`)
    } else if (r?.auto_subscribe_error) {
      store.toast(`已收藏，但自动订阅失败：${r.auto_subscribe_error}`, 'error')
    } else {
      store.toast(next ? `已收藏：${displayTitle.value}` : `已取消收藏：${displayTitle.value}`)
    }
    store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '切换收藏失败', 'error')
  } finally {
    favBusy.value = false
  }
}

async function onQuickSubscribe(ev: MouseEvent) {
  ev.stopPropagation()
  if (subBusy.value) return
  subBusy.value = true
  const currentlySub = isSubscribed.value
  try {
    if (isAv.value) {
      const code = shortAvCode.value || props.work.title
      if (currentlySub) {
        await vlApi.cancelAvdbSubscription(code)
        localSub.value = false
        store.toast(`已取消 AVDB 订阅：${code}`)
      } else {
        await vlApi.pushAvdbSubscription({
          number: code,
          title: props.work.title,
          require_cnsub: true,
        })
        localSub.value = true
        store.toast(`已推送 AVDB 订阅：${code}`)
      }
    } else {
      if (currentlySub) {
        await vlApi.cancelMpSubscribe(props.work.work_id)
        localSub.value = false
        store.toast(`已取消 MoviePilot 订阅：${props.work.title}`)
      } else {
        await vlApi.pushMpSubscribe(props.work.work_id)
        localSub.value = true
        store.toast(`已推送 MoviePilot 订阅：${props.work.title}`)
      }
    }
    store.loadDashboard()
  } catch (err: any) {
    store.toast(
      err?.message ||
        (currentlySub
          ? isAv.value
            ? '取消 AVDB 订阅失败'
            : '取消 MoviePilot 订阅失败'
          : isAv.value
            ? '推送 AVDB 订阅失败'
            : '推送 MoviePilot 订阅失败'),
      'error',
    )
  } finally {
    subBusy.value = false
  }
}
</script>

<template>
  <article
    class="poster"
    :class="{ compact, landscape: Boolean(landscape), 'ratio-32': Boolean(landscape) && landscapeRatio === '3:2' }"
    @click="emit('select', work.work_id)"
  >
    <div class="img">
      <div class="fallback-t">{{ work.title }}</div>
      <div v-if="work.year" class="fallback-y">{{ work.year }}</div>

      <img
        v-if="effectivePosterUrl && !imgFailed"
        :src="effectivePosterUrl"
        :alt="work.title"
        loading="lazy"
        decoding="async"
        @error="imgFailed = true"
      />
      <div class="img-vignette" />

      <!-- 左上角：已看深绿玻璃描边圆标（20px 等高，#1）与置顶标 -->
      <span v-if="showPlayedTick" class="played-tick" title="已观看">
        <svg width="10.5" height="10.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round">
          <polyline points="20 6 9 17 4 12" />
        </svg>
      </span>
      <span
        v-if="work.is_pinned"
        class="pin-badge"
        :style="showPlayedTick ? 'top:32px' : ''"
        title="已置顶"
      >
        置顶
      </span>

      <!-- 右上角：公众评分（AV 为 JavDB 评分，有才显）+ 紫心个人评分 -->
      <span v-if="work.rating || work.personal_rating" class="score-wrap">
        <span v-if="work.rating" class="score-badge" :title="isAv ? 'JavDB 评分' : '公众评分'">
          ★ {{ Number(work.rating).toFixed(1) }}
        </span>
        <span v-if="work.personal_rating" class="my-rating-badge" title="我的个人评分">
          ♥ {{ work.personal_rating }}
        </span>
      </span>

      <!-- 左下角常态标签（C25 统一：VL 未入库=橙色未入库，外服有线叠青绿「外服可播」；V3.5.67 方案 C 系列剧集胶囊） -->
      <div v-if="hasBottomTags" class="poster-bottom-tags">
        <template v-if="isAv">
          <span v-if="isAvSeriesCard" class="mt av-series-badge" :title="`同系列合集 · 共 ${work.av_series_count} 集，点击选集观看`">
            共 {{ work.av_series_count }} 集
          </span>
          <span v-if="!avPlayable" class="mt unlib-badge intent" title="VL 未入库 · 已记入 VL 账本，基本盘暂无资源">未入库</span>
          <span v-if="isProviderPlayable" class="mt ext-playable-badge" :title="providerPlayableTip">外服可播</span>
          <span v-if="work.av_meta?.has_zh_sub" class="mt av-zh">中字</span>
          <span v-if="work.av_meta?.av_tags?.includes('流出')" class="mt av-leak">流出</span>
        </template>
        <template v-else>
          <span v-if="isUnlib" class="mt unlib-badge intent" title="VL 未入库 · 已记入 VL 账本，基本盘暂无资源">未入库</span>
          <span v-if="isProviderPlayable" class="mt ext-playable-badge" :title="providerPlayableTip">外服可播</span>
          <span v-if="isWant" class="mt want-badge">想看</span>
          <span v-if="(work.rewatch_count || 0) >= 2" class="mt rw-badge">{{ work.rewatch_count }}刷</span>
          <span v-else-if="work.rewatch_worthy" class="mt rw-badge">重刷</span>
        </template>
      </div>

      <!-- MoviePilot 风格悬浮渐变介绍层：年份 + 片名 + 3行简介 + 左下双向订阅 + 右下收藏 -->
      <div class="hover-scrim">
        <div class="hs-body">
          <div v-if="hoverSubHead" class="hs-year">{{ hoverSubHead }}</div>
          <div class="hs-title">{{ displayTitle }}</div>
          <div class="hs-ov">{{ hoverSummary }}</div>
        </div>
        <div class="hs-actions">
          <button
            type="button"
            class="hs-ico-btn"
            :class="{ done: isSubscribed, busy: subBusy }"
            :disabled="subBusy"
            :title="
              isSubscribed
                ? isAv
                  ? '已订阅 AVDB · 点击取消订阅'
                  : '已订阅 MoviePilot · 点击取消订阅'
                : isAv
                  ? '推送至 AVDB 订阅'
                  : '推送至 MoviePilot 订阅'
            "
            @click="onQuickSubscribe"
          >
            <svg v-if="isSubscribed" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
              <polyline points="20 6 9 17 4 12" />
            </svg>
            <svg v-else width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round">
              <circle cx="11" cy="11" r="7.5" />
              <line x1="20" y1="20" x2="16.4" y2="16.4" />
            </svg>
          </button>

          <button
            type="button"
            class="hs-ico-btn heart"
            :class="{ on: isLoved }"
            :disabled="favBusy"
            :title="isLoved ? '已收藏 · 点击取消' : '加入收藏'"
            @click="onToggleFav"
          >
            <svg width="19" height="19" viewBox="0 0 24 24" :fill="isLoved ? 'currentColor' : 'none'" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round">
              <path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z" />
            </svg>
          </button>
        </div>
      </div>

      <!-- 已收藏常驻右下 19px 红底白心圆标（方案 A，#1） -->
      <span v-if="isLoved" class="rest-fav-dot" aria-hidden="true">
        <svg width="10" height="10" viewBox="0 0 24 24" fill="currentColor">
          <path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z" />
        </svg>
      </span>

      <!-- 在看绿色进度条 -->
      <div v-if="inProg" class="prog">
        <i :style="{ width: `${progressBarPct}%` }" />
      </div>
    </div>

    <div class="p-meta">
      <div class="p-title" :title="work.title">{{ displayTitle }}</div>
      <div class="p-sub">{{ yearTypeLine }}</div>
    </div>
  </article>
</template>

<style scoped>
.poster {
  cursor: pointer;
  position: relative;
  transition: transform 0.2s cubic-bezier(0.2, 0.8, 0.2, 1);
}
.poster:hover {
  transform: translateY(-4px);
}
.img {
  position: relative;
  aspect-ratio: 2 / 3;
  border-radius: 12px;
  overflow: hidden;
  background: linear-gradient(155deg, #1b2436 0%, #0e131e 100%);
  border: 1px solid rgba(255, 255, 255, 0.08);
  box-shadow: 0 8px 22px rgba(0, 0, 0, 0.42);
  transition: border-color 0.2s, box-shadow 0.2s;
}
.poster.landscape .img {
  aspect-ratio: 16 / 9;
}
.poster.landscape.ratio-32 .img {
  aspect-ratio: 3 / 2;
}
.poster:hover .img {
  border-color: rgba(96, 165, 250, 0.55);
  box-shadow: 0 14px 32px rgba(0, 0, 0, 0.65);
}
.fallback-t {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px 12px;
  text-align: center;
  font-size: 13px;
  font-weight: 700;
  color: rgba(255, 255, 255, 0.72);
  line-height: 1.4;
}
.fallback-y {
  position: absolute;
  bottom: 10px;
  left: 10px;
  font-size: 11px;
  color: var(--muted);
}
.img img {
  position: relative;
  z-index: 1;
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.img-vignette {
  position: absolute;
  inset: 0;
  z-index: 2;
  pointer-events: none;
  background: linear-gradient(180deg, rgba(0, 0, 0, 0.14) 0%, rgba(0, 0, 0, 0) 36%, rgba(0, 0, 0, 0.42) 100%);
}
/* 已看款 1：深绿玻璃描边，20px 严格与右上评分胶囊等高（#1） */
.played-tick {
  position: absolute;
  top: 7px;
  left: 7px;
  z-index: 6;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: rgba(15, 23, 42, 0.8);
  backdrop-filter: blur(6px);
  border: 1px solid rgba(74, 222, 128, 0.65);
  color: #4ade80;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.45);
  pointer-events: none;
}
.pin-badge {
  position: absolute;
  top: 7px;
  left: 7px;
  z-index: 6;
  padding: 2px 6px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 700;
  background: rgba(96, 165, 250, 0.9);
  color: #fff;
}
.score-wrap {
  position: absolute;
  top: 7px;
  right: 7px;
  z-index: 6;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 3px;
  pointer-events: none;
}
.score-badge {
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  background: rgba(15, 23, 42, 0.82);
  backdrop-filter: blur(6px);
  color: #f5b942;
  border: 1px solid rgba(255, 255, 255, 0.12);
  display: inline-flex;
  align-items: center;
  line-height: 1;
}
.my-rating-badge {
  height: 18px;
  padding: 0 6px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 700;
  background: rgba(109, 40, 217, 0.88);
  color: #f3e8ff;
  display: inline-flex;
  align-items: center;
  line-height: 1;
}
.poster-bottom-tags {
  position: absolute;
  left: 7px;
  right: 30px;
  bottom: 8px;
  z-index: 4;
  display: flex;
  gap: 4px;
  flex-wrap: wrap-reverse;
  align-content: flex-start;
  pointer-events: none;
  transition: opacity 0.16s ease;
}
.poster:hover .poster-bottom-tags {
  opacity: 0;
}
.mt {
  height: 19px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  line-height: 1;
}
.unlib-badge.intent {
  background: #d97706;
  color: #fff;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.45);
}
.unlib-badge.outside {
  background: rgba(71, 85, 105, 0.92);
  color: #e2e8f0;
  border: 1px solid rgba(148, 163, 184, 0.45);
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.42);
}
.ext-playable-badge {
  background: rgba(13, 148, 136, 0.92);
  color: #ecfeff;
  border: 1px solid rgba(45, 212, 191, 0.55);
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.42);
}
.want-badge {
  background: rgba(236, 72, 153, 0.88);
  color: #fff;
}
/* 蓝款 3：深蓝玻璃描边（#1） */
.rw-badge {
  background: rgba(15, 23, 42, 0.82);
  backdrop-filter: blur(6px);
  border: 1px solid rgba(96, 165, 250, 0.65);
  color: #93c5fd;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.42);
}
.av-zh {
  background: rgba(37, 99, 235, 0.88);
  color: #fff;
}
.av-leak {
  background: rgba(168, 85, 247, 0.88);
  color: #fff;
}
.av-series-badge {
  background: linear-gradient(135deg, rgba(124, 58, 237, 0.94), rgba(79, 70, 229, 0.94));
  color: #f5f3ff;
  border: 1px solid rgba(196, 181, 253, 0.55);
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.45);
}

/* MoviePilot 风格悬浮渐变介绍层 */
.hover-scrim {
  position: absolute;
  inset: 0;
  z-index: 5;
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  padding: 40px 11px 10px;
  background: linear-gradient(
    180deg,
    rgba(9, 12, 19, 0.1) 0%,
    rgba(9, 12, 19, 0.52) 38%,
    rgba(9, 12, 19, 0.91) 72%,
    rgba(9, 12, 19, 0.97) 100%
  );
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.2s ease;
}
.poster:hover .hover-scrim,
.poster:focus-within .hover-scrim {
  opacity: 1;
  pointer-events: auto;
}
.hs-body {
  margin-bottom: 9px;
}
.hs-year {
  font-size: 11.5px;
  font-weight: 600;
  color: rgba(226, 232, 240, 0.82);
  margin-bottom: 2px;
}
.hs-title {
  font-size: 14.5px;
  font-weight: 750;
  color: #fff;
  line-height: 1.3;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  margin-bottom: 4px;
}
.hs-ov {
  font-size: 11.5px;
  color: rgba(203, 213, 225, 0.88);
  line-height: 1.45;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.hs-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding-top: 4px;
}
.hs-ico-btn {
  width: 30px;
  height: 30px;
  border-radius: 50%;
  border: 0;
  background: transparent;
  color: rgba(248, 250, 252, 0.92);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: transform 0.14s, color 0.14s, background 0.14s;
}
.hs-ico-btn:hover {
  background: rgba(255, 255, 255, 0.14);
  color: #fff;
  transform: scale(1.1);
}
.hs-ico-btn.done {
  color: #34d399;
}
.hs-ico-btn.busy {
  opacity: 0.55;
  cursor: wait;
}
.hs-ico-btn.heart.on {
  color: #f43f5e;
}
/* 方案 A：19px 精致红底白心圆标（与左下角胶囊齐平，#1） */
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
.poster:hover .rest-fav-dot {
  opacity: 0;
}
.prog {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 6;
  height: 3.5px;
  background: rgba(255, 255, 255, 0.16);
}
.prog i {
  display: block;
  height: 100%;
  background: linear-gradient(90deg, #22c55e 0%, #4ade80 100%);
  box-shadow: 0 0 8px rgba(34, 197, 94, 0.55);
}
.p-meta {
  padding: 7px 2px 2px;
}
.p-title {
  font-size: 13.5px;
  font-weight: 650;
  color: #f8fafc;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.p-sub {
  font-size: 11.5px;
  color: #64748b;
  margin-top: 2px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>
