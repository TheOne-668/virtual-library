<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAppStore } from '../stores/app'
import { spaceLabel, type Space, type TopCategoryItem } from '../types/vl'
import logoUrl from '../assets/logo.png'

const store = useAppStore()
const route = useRoute()
const router = useRouter()
const isAv = computed(() => store.currentSpace === 'av')

/**
 * 1:1 复原旧版跨模块手风琴规则（老板 11:29/12:08/12:38/12:44/12:52 定稿）：
 * 1. 默认焦点：追看 + 我的双开，设置与维护合上，智能媒体库大类列表始终可见、二级地区全合上；
 * 2. 展开任一大类二级：大类单开（其余大类自动收起），同时自动合上追看/我的与设置与维护；
 *    大类二级全部合上后，自动恢复追看 + 我的双开；
 * 3. 展开设置与维护：自动合上追看/我的与所有大类二级，并进入同步与配置；
 *    合上设置与维护时，若智能媒体库无展开大类，自动恢复追看 + 我的双开（不跳页）；
 * 4. 手动展开追看或我的：合上所有大类二级与设置与维护，并切入对应默认子页（观看中 / 影视收藏）。
 */
const openGroups = reactive<Record<'watch' | 'my' | 'settings', boolean>>({
  watch: true,
  my: true,
  settings: false,
})
const openCatName = ref<string>('')

const totals = computed(() => store.dashboard?.totals)
const topCategories = computed(() => store.dashboard?.top_categories || [])
const smartPlaylists = computed(() => store.dashboard?.smart_playlists || [])
const watchGroupTotal = computed(() => (totals.value?.watching || 0) + (totals.value?.watchlist || 0))
const myGroupTotal = computed(() => (totals.value?.favorites || 0) + (totals.value?.favorite_persons || 0))
const showPendingReview = computed(
  () => store.currentSpace !== 'regular' && (totals.value?.pending_review || 0) > 0,
)

function focusSidebar(focus: 'watchmy' | 'smart' | 'settings', only?: 'watch' | 'my') {
  if (focus === 'smart') {
    openGroups.watch = false
    openGroups.my = false
    openGroups.settings = false
  } else if (focus === 'settings') {
    openGroups.watch = false
    openGroups.my = false
    openCatName.value = ''
    openGroups.settings = true
  } else {
    openCatName.value = ''
    openGroups.settings = false
    if (only) {
      openGroups[only] = true
    } else {
      openGroups.watch = true
      openGroups.my = true
    }
  }
}

function currentNavGroup(): 'watch' | 'my' | 'settings' | '' {
  if (route.name === 'watch' || route.name === 'history') return 'watch'
  if (
    route.name === 'persons' ||
    route.name === 'ratings' ||
    route.query.fav === '1' ||
    route.query.rewatch === '1'
  ) {
    return 'my'
  }
  if (
    route.path.startsWith('/settings') ||
    route.name === 'guide' ||
    route.name === 'missing' ||
    route.name === 'tombstones'
  ) {
    return 'settings'
  }
  return ''
}

function toggleNavGroup(g: 'watch' | 'my' | 'settings') {
  const wasClosed = !openGroups[g]
  if (wasClosed) {
    if (g === 'settings') {
      focusSidebar('settings')
    } else {
      focusSidebar('watchmy', g)
    }
    if (currentNavGroup() !== g) {
      if (g === 'watch') router.push({ path: '/watch', query: { bucket: 'watching' } })
      else if (g === 'my') router.push({ path: '/library', query: { fav: '1' } })
      else if (g === 'settings') router.push('/settings/center')
    }
  } else {
    openGroups[g] = false
    if (g === 'settings') {
      // 合上设置与维护后，若智能媒体库没有展开大类二级，自动恢复追看/我的双开（不跳页）
      if (!openCatName.value) {
        openGroups.watch = true
        openGroups.my = true
      }
    }
  }
}

function onClickTopCategory(cat: TopCategoryItem) {
  const hasKids = Boolean(cat.children && cat.children.length > 0)
  if (!hasKids) {
    // AV 分轨或无子地区大类：直接合上其他分组并筛选该分类
    openCatName.value = ''
    focusSidebar('smart')
    router.push({ path: '/library', query: { category: cat.name } })
    return
  }
  const wasClosed = openCatName.value !== cat.name
  if (wasClosed) {
    openCatName.value = cat.name
    focusSidebar('smart')
    const alreadyExact =
      route.path === '/library' &&
      route.query.category === cat.name &&
      !route.query.region &&
      !route.query.midnight_region &&
      !route.query.only_anim
    if (!alreadyExact) {
      router.push({ path: '/library', query: { category: cat.name } })
    }
  } else {
    openCatName.value = ''
    // 大类二级全部合上后恢复默认追看 + 我的双开
    focusSidebar('watchmy')
  }
}

function onClickCategoryChild(cat: TopCategoryItem, key: string) {
  openCatName.value = cat.name
  focusSidebar('smart')
  if (store.currentSpace === 'av') {
    // AV 二级分类直接按真实子类名筛选（如 有码 / 无码破解 / 日系素人 / 中文主播 / 韩国 BJ / VR专区）
    router.push({ path: '/library', query: { category: key, parent: cat.name } })
  } else if (cat.name === '午夜剧场') {
    router.push({ path: '/library', query: { category: cat.name, midnight_region: key } })
  } else if (cat.name === '动漫') {
    router.push({ path: '/library', query: { category: key } })
  } else if (key === 'anim') {
    router.push({ path: '/library', query: { category: '电影', only_anim: '1' } })
  } else {
    router.push({ path: '/library', query: { category: cat.name, region: key } })
  }
}

function isCatChildActive(cat: TopCategoryItem, key: string) {
  if (route.path !== '/library') return false
  if (store.currentSpace === 'av') return route.query.category === key
  if (cat.name === '动漫') return route.query.category === key
  if (cat.name === '午夜剧场') return route.query.category === '午夜剧场' && route.query.midnight_region === key
  if (key === 'anim') return route.query.category === '电影' && route.query.only_anim === '1'
  return route.query.category === cat.name && route.query.region === key
}

function onStandaloneNav(to: string | Record<string, any>) {
  focusSidebar('watchmy')
  router.push(to)
}

async function onSwitchSpace(sp: Space) {
  openCatName.value = ''
  // #3 切空间防串台：清空上个空间残留的分类/地区/片单/人物 URL 参数，回到目标空间干净首页
  const hasCrossSpaceQuery = Boolean(
    route.query.category ||
      route.query.parent ||
      route.query.region ||
      route.query.midnight_region ||
      route.query.only_anim ||
      route.query.smart ||
      route.query.collection ||
      route.query.person,
  )
  await store.switchSpace(sp)
  if (hasCrossSpaceQuery && (route.path === '/library' || route.path === '/')) {
    await router.replace('/')
  }
  if (currentNavGroup() !== 'settings') {
    focusSidebar('watchmy')
  } else {
    openGroups.settings = true
  }
}

async function onLogout() {
  await store.logout()
  router.replace({ name: 'login' })
}

function isLibRoot() {
  return (
    (route.name === 'home' || route.name === 'library') &&
    !route.query.fav &&
    !route.query.rewatch &&
    !route.query.category &&
    !route.query.region &&
    !route.query.midnight_region &&
    !route.query.only_anim &&
    !route.query.smart &&
    !route.query.collection &&
    !route.query.person
  )
}

// 根据路由同步焦点（刷新直达某子页时自动展开其所属分组）
watch(
  () => route.fullPath,
  () => {
    const grp = currentNavGroup()
    if (grp === 'settings') {
      focusSidebar('settings')
      return
    }
    const cat = typeof route.query.category === 'string' ? route.query.category : ''
    if (cat && cat !== '待审核') {
      const parentQ = typeof route.query.parent === 'string' ? route.query.parent : ''
      const parentAnime = ['国漫', '日漫', '欧美动漫'].includes(cat) ? '动漫' : parentQ || cat
      const matched = topCategories.value.find(
        (c) => c.name === parentAnime || (c.children || []).some((ch) => ch.key === cat),
      )
      if (matched && matched.children && matched.children.length > 0) {
        openCatName.value = matched.name
        focusSidebar('smart')
      }
    }
  },
  { immediate: true },
)
</script>

<template>
  <aside class="sidebar">
    <!-- 顶部品牌区 -->
    <div class="brand" role="button" title="点击查看虚拟 Emby 服总览看板" @click="onStandaloneNav('/board')">
      <img class="brand-logo" :src="logoUrl" alt="Virtual Library" />
      <div style="min-width:0">
        <div class="brand-name">Virtual Library</div>
        <div class="brand-sub">
          <span class="ver-pill">v{{ store.appVersion || store.dashboard?.version || '—' }}</span>
          <span>私人虚拟影院</span>
        </div>
      </div>
    </div>

    <!-- 三空间硬隔离胶囊条 -->
    <div
      v-if="store.allowedSpaces.length > 0"
      class="mode-seg"
      :style="{ gridTemplateColumns: `repeat(${store.allowedSpaces.length}, 1fr)` }"
      title="三空间硬隔离视角（常规 / 午夜 / AV 全站同步生效）：按 Esc 秒回常规空间"
    >
      <button
        v-for="sp in store.allowedSpaces"
        :key="sp"
        type="button"
        class="mode-btn"
        :class="{
          'on-normal': store.currentSpace === sp && sp === 'regular',
          'on-midnight': store.currentSpace === sp && sp === 'midnight',
          'on-av': store.currentSpace === sp && sp === 'av',
        }"
        @click="onSwitchSpace(sp)"
      >
        {{ spaceLabel(sp) }}
      </button>
    </div>

    <!-- 主可滚动导航区 -->
    <div class="side-scroll">
      <div class="nav-label">{{ isAv ? '发现与观看' : '发现与追看' }}</div>

      <button type="button" class="nav-btn" :class="{ on: isLibRoot() }" @click="onStandaloneNav('/')">
        <span class="nav-left">
          <svg class="nav-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9">
            <rect x="3" y="3" width="7" height="7" rx="1.5" />
            <rect x="14" y="3" width="7" height="7" rx="1.5" />
            <rect x="3" y="14" width="7" height="7" rx="1.5" />
            <rect x="14" y="14" width="7" height="7" rx="1.5" />
          </svg>
          <span>{{ isAv ? 'AV 首页' : '影院首页' }}</span>
        </span>
        <span class="nav-cnt">{{ totals?.works ?? 0 }}</span>
      </button>

      <!-- 追看折叠组 -->
      <button type="button" class="nav-btn nav-group-head" :aria-expanded="openGroups.watch" @click="toggleNavGroup('watch')">
        <span class="nav-left">
          <svg class="nav-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9">
            <circle cx="12" cy="12" r="10" />
            <polygon points="10 8 16 12 10 16 10 8" />
          </svg>
          <span>{{ isAv ? '观看队列' : '追看' }}</span>
        </span>
        <span class="nav-right">
          <span class="nav-cnt">{{ watchGroupTotal }}</span>
          <svg class="fold-chev" :class="{ open: openGroups.watch }" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
            <polyline points="6 9 12 15 18 9" />
          </svg>
        </span>
      </button>
      <div v-if="openGroups.watch" class="nav-sub">
        <RouterLink
          :to="{ path: '/watch', query: { bucket: 'watching' } }"
          class="nav-btn"
          :class="{ on: route.name === 'watch' && route.query.bucket !== 'queued' }"
        >
          <span class="nav-left">观看中</span>
          <span class="nav-cnt hi-blue">{{ totals?.watching ?? 0 }}</span>
        </RouterLink>
        <RouterLink
          :to="{ path: '/watch', query: { bucket: 'queued' } }"
          class="nav-btn"
          :class="{ on: route.name === 'watch' && route.query.bucket === 'queued' }"
        >
          <span class="nav-left">待观看</span>
          <span class="nav-cnt hi-blue">{{ totals?.watchlist ?? 0 }}</span>
        </RouterLink>
        <RouterLink to="/history" class="nav-btn" :class="{ on: route.name === 'history' }">
          <span class="nav-left">观看历史</span>
        </RouterLink>
      </div>

      <!-- 我的折叠组 -->
      <button type="button" class="nav-btn nav-group-head" :aria-expanded="openGroups.my" @click="toggleNavGroup('my')">
        <span class="nav-left">
          <svg class="nav-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9">
            <path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z" />
          </svg>
          <span>我的</span>
        </span>
        <span class="nav-right">
          <span class="nav-cnt">{{ myGroupTotal }}</span>
          <svg class="fold-chev" :class="{ open: openGroups.my }" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
            <polyline points="6 9 12 15 18 9" />
          </svg>
        </span>
      </button>
      <div v-if="openGroups.my" class="nav-sub">
        <RouterLink
          :to="{ path: '/library', query: { fav: '1' } }"
          class="nav-btn"
          :class="{ on: route.query.fav === '1' }"
        >
          <span class="nav-left">{{ isAv ? '作品收藏' : '影视收藏' }}</span>
          <span class="nav-cnt">{{ totals?.favorites ?? 0 }}</span>
        </RouterLink>
        <RouterLink to="/persons" class="nav-btn" :class="{ on: route.name === 'persons' }">
          <span class="nav-left">{{ isAv ? '女优收藏' : '人物收藏' }}</span>
          <span class="nav-cnt">{{ totals?.favorite_persons ?? 0 }}</span>
        </RouterLink>
        <RouterLink
          :to="{ path: '/library', query: { rewatch: '1' } }"
          class="nav-btn"
          :class="{ on: route.query.rewatch === '1' }"
        >
          <span class="nav-left">百看不厌</span>
          <span class="nav-cnt hi-gold">{{ totals?.rewatch ?? 0 }}</span>
        </RouterLink>
        <RouterLink to="/ratings" class="nav-btn" :class="{ on: route.name === 'ratings' }">
          <span class="nav-left">评分中心</span>
          <span class="nav-cnt hi-gold">{{ totals?.rated ?? 0 }}</span>
        </RouterLink>
      </div>

      <!-- 订阅中心 -->
      <button type="button" class="nav-btn" :class="{ on: route.name === 'subscriptions' }" @click="onStandaloneNav('/subscriptions')">
        <span class="nav-left">
          <svg class="nav-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9">
            <rect x="2" y="5" width="20" height="14" rx="2" />
            <polyline points="10 9 15 12 10 15 10 9" />
          </svg>
          <span>订阅中心</span>
        </span>
        <span class="nav-cnt">{{ totals?.subscriptions ?? 0 }}</span>
      </button>

      <button type="button" class="nav-btn" :class="{ on: route.name === 'collections' }" @click="onStandaloneNav('/collections')">
        <span class="nav-left">
          <svg class="nav-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9">
            <line x1="8" y1="6" x2="21" y2="6" />
            <line x1="8" y1="12" x2="21" y2="12" />
            <line x1="8" y1="18" x2="21" y2="18" />
            <circle cx="4" cy="6" r="1" />
            <circle cx="4" cy="12" r="1" />
            <circle cx="4" cy="18" r="1" />
          </svg>
          <span>我的片单</span>
        </span>
        <span class="nav-cnt">{{ totals?.collections ?? 0 }}</span>
      </button>

      <!-- 待审核（午夜/AV 独立分轨，常规不显示，0 隐藏） -->
      <button
        v-if="showPendingReview"
        type="button"
        class="nav-btn"
        :class="{ on: route.query.category === '待审核' }"
        @click="onStandaloneNav({ path: '/library', query: { category: '待审核' } })"
      >
        <span class="nav-left">
          <svg class="nav-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9">
            <circle cx="12" cy="12" r="10" />
            <polyline points="12 6 12 12 16 14" />
          </svg>
          <span>{{ store.currentSpace === 'av' ? 'AV 待审核' : '午夜待审核' }}</span>
        </span>
        <span class="nav-cnt hi-orange">{{ totals?.pending_review }}</span>
      </button>

      <!-- 智能媒体库（大类整行点击：展开二级同时自动合拢追看/我的与其他大类） -->
      <div class="nav-label">智能媒体库</div>
      <div v-if="topCategories.length === 0 && smartPlaylists.length === 0" class="note" style="padding:4px 12px;font-size:11.5px">
        {{ store.currentSpace === 'av' ? '接入 AV 源后自动按轨分组' : '暂无分类数据' }}
      </div>
      <template v-for="cat in topCategories" :key="cat.name">
        <button
          type="button"
          class="nav-btn"
          :class="{
            on: route.query.category === cat.name && !route.query.region && !route.query.midnight_region && !route.query.only_anim,
            'cat-midnight': cat.name === '午夜剧场',
            'cat-av': store.currentSpace === 'av',
          }"
          :aria-expanded="openCatName === cat.name"
          @click="onClickTopCategory(cat)"
        >
          <span class="nav-left">
            <svg v-if="cat.name === '午夜剧场'" class="nav-ico mid-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9">
              <rect x="3" y="11" width="18" height="11" rx="2" />
              <path d="M7 11V7a5 5 0 0 1 10 0v4" />
            </svg>
            <span>{{ cat.name }}</span>
          </span>
          <span class="nav-right">
            <span class="nav-cnt">{{ cat.count }}</span>
            <svg
              v-if="cat.children && cat.children.length > 0"
              class="fold-chev"
              :class="{ open: openCatName === cat.name }"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2.2"
            >
              <polyline points="6 9 12 15 18 9" />
            </svg>
          </span>
        </button>

        <div v-if="cat.children && cat.children.length > 0 && openCatName === cat.name" class="nav-sub">
          <button
            v-for="ch in cat.children"
            :key="ch.key"
            type="button"
            class="nav-btn"
            :class="{ on: isCatChildActive(cat, ch.key) }"
            @click="onClickCategoryChild(cat, ch.key)"
          >
            <span class="nav-left">{{ ch.name }}</span>
            <span class="nav-cnt">{{ ch.count }}</span>
          </button>
        </div>
      </template>

    </div>

    <!-- 底部固定系统维护区 -->
    <div class="side-sys">
      <template v-if="store.isAdmin">
        <button type="button" class="nav-btn nav-group-head" :aria-expanded="openGroups.settings" @click="toggleNavGroup('settings')">
          <span class="nav-left">
            <svg class="nav-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9">
              <polyline points="23 4 23 10 17 10" />
              <polyline points="1 20 1 14 7 14" />
              <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15" />
            </svg>
            <span>设置与维护</span>
          </span>
          <span class="nav-right">
            <span v-if="(totals?.missing_center_total || 0) > 0" class="nav-cnt hi-orange">{{ totals?.missing_center_total }}</span>
            <svg class="fold-chev" :class="{ open: openGroups.settings }" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
              <polyline points="6 9 12 15 18 9" />
            </svg>
          </span>
        </button>
        <div v-if="openGroups.settings" class="nav-sub">
          <RouterLink to="/settings/center" class="nav-btn" :class="{ on: route.name === 'settings-center' }">
            <span class="nav-left">同步与配置</span>
          </RouterLink>
          <RouterLink to="/settings/mapping" class="nav-btn" :class="{ on: route.name === 'settings-mapping' }">
            <span class="nav-left">映射设置</span>
          </RouterLink>
          <RouterLink to="/missing" class="nav-btn" :class="{ on: route.name === 'missing' }">
            <span class="nav-left">缺源中心</span>
            <span v-if="(totals?.missing_center_total || 0) > 0" class="nav-cnt hi-orange">{{ totals?.missing_center_total }}</span>
          </RouterLink>
          <RouterLink to="/tombstones" class="nav-btn" :class="{ on: route.name === 'tombstones' }">
            <span class="nav-left">墓碑回收站</span>
            <span class="nav-cnt">{{ totals?.tombstones ?? 0 }}</span>
          </RouterLink>
          <RouterLink to="/guide" class="nav-btn" :class="{ on: route.name === 'guide' }">
            <span class="nav-left">系统规则图解</span>
          </RouterLink>
        </div>
      </template>
      <RouterLink v-else to="/guide" class="nav-btn" :class="{ on: route.name === 'guide' }">
        <span class="nav-left">系统规则图解</span>
      </RouterLink>

      <!-- 极简底部状态脚栏 -->
      <div class="side-foot">
        <span class="side-foot-status"><span class="dot" /><span>服务运行正常</span></span>
        <span v-if="store.user" class="side-foot-user">
          <span :title="`可见空间：${store.allowedSpaces.map(spaceLabel).join(' / ')}`">
            {{ store.user.display_name || store.user.username }}
          </span>
          <button type="button" class="foot-logout" title="退出登录" @click="onLogout">退出</button>
        </span>
      </div>
    </div>
  </aside>
</template>

<style scoped>
.brand {
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 14px 14px 10px;
  cursor: pointer;
}
.brand-logo {
  width: 38px;
  height: 38px;
  border-radius: 50%;
  object-fit: cover;
  box-shadow: 0 4px 16px rgba(124, 58, 237, 0.35);
  flex-shrink: 0;
}
.brand-name {
  font-size: 15.5px;
  font-weight: 700;
  color: var(--text);
  line-height: 1.2;
}
.brand-sub {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 3px;
  font-size: 11px;
  color: var(--muted);
}
.ver-pill {
  padding: 1px 6px;
  border-radius: 6px;
  background: rgba(255, 255, 255, 0.08);
  color: var(--text2);
  font-weight: 600;
  font-size: 10.5px;
}
.mode-seg {
  display: grid;
  gap: 4px;
  margin: 4px 10px 8px;
  padding: 3px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid var(--border);
}
.mode-btn {
  border: 0;
  background: transparent;
  color: var(--muted);
  font-size: 11.5px;
  font-weight: 600;
  padding: 5px 0;
  border-radius: 7px;
  cursor: pointer;
  outline: none;
  transition: all 0.15s;
}
.mode-btn:hover {
  color: var(--text);
}
.mode-btn.on-normal {
  background: rgba(59, 130, 246, 0.24);
  color: #dbeafe;
  box-shadow: inset 0 0 0 1px rgba(96, 165, 250, 0.48);
}
.mode-btn.on-midnight {
  background: rgba(167, 139, 250, 0.22);
  color: #e9d5ff;
  box-shadow: inset 0 0 0 1px rgba(167, 139, 250, 0.45);
}
.mode-btn.on-av {
  background: rgba(244, 114, 182, 0.22);
  color: #fbcfe8;
  box-shadow: inset 0 0 0 1px rgba(244, 114, 182, 0.48);
}
.side-scroll {
  flex: 1;
  overflow-y: auto;
  padding: 2px 8px 12px;
}
.nav-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--muted);
  padding: 10px 10px 4px;
  letter-spacing: 0.3px;
}
.nav-btn {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 7px 10px;
  border: 0;
  border-radius: 9px;
  background: transparent;
  color: var(--text2);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  text-decoration: none;
  outline: none;
  transition: background 0.14s, color 0.14s;
}
.nav-btn:focus-visible {
  box-shadow: inset 0 0 0 1.5px rgba(96, 165, 250, 0.65);
}
.nav-btn:hover {
  background: rgba(255, 255, 255, 0.05);
  color: #fff;
}
.nav-btn.on {
  background: rgba(96, 165, 250, 0.16);
  color: #fff;
  font-weight: 600;
}
.nav-left {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.nav-right {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  flex-shrink: 0;
}
.nav-ico {
  width: 15px;
  height: 15px;
  color: var(--muted);
  flex-shrink: 0;
}
.nav-btn.on .nav-ico {
  color: var(--accent);
}
/* 1:1 复原旧版午夜剧场亮紫红 #e879f9 + 虚线分隔，以及 AV 玫瑰粉呼应 */
.nav-btn.cat-midnight {
  margin-top: 4px;
  border-top: 1px dashed var(--border);
  border-radius: 0 0 9px 9px;
  padding-top: 9px;
  color: #e879f9;
}
.nav-btn.cat-midnight .mid-ico {
  color: #e879f9;
}
.nav-btn.cat-midnight:hover,
.nav-btn.cat-midnight.on {
  color: #f0abfc;
  background: rgba(232, 121, 249, 0.14);
}
.nav-btn.cat-av {
  color: #f9a8d4;
}
.nav-btn.cat-av:hover,
.nav-btn.cat-av.on {
  color: #fbcfe8;
  background: rgba(244, 114, 182, 0.14);
}
.nav-cnt {
  font-size: 11.5px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.nav-cnt.hi-blue {
  color: #60a5fa;
  font-weight: 700;
}
.nav-cnt.hi-gold {
  color: #fbbf24;
  font-weight: 700;
}
.nav-cnt.hi-orange {
  color: #fb923c;
  font-weight: 700;
}
.fold-chev {
  width: 13px;
  height: 13px;
  color: var(--muted);
  transition: transform 0.16s ease;
}
.fold-chev.open {
  transform: rotate(180deg);
}
.nav-sub {
  padding-left: 18px;
  margin-bottom: 2px;
}
.side-sys {
  border-top: 1px solid var(--border);
  padding: 8px 8px 10px;
  background: rgba(0, 0, 0, 0.2);
}
.side-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 8px 10px 2px;
  font-size: 11px;
  color: var(--muted);
}
.side-foot-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #22c55e;
  box-shadow: 0 0 8px rgba(34, 197, 94, 0.7);
}
.side-foot-user {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.foot-logout {
  border: 0;
  background: transparent;
  color: var(--muted);
  font-size: 11px;
  cursor: pointer;
  padding: 0;
}
.foot-logout:hover {
  color: #f87171;
}
</style>
