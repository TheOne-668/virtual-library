import { createRouter, createWebHistory } from 'vue-router'
import { useAppStore } from '../stores/app'

// 首屏高频视图直载，二级与设置页按需懒加载分包，显著减小首屏体积与切换延迟（#24）
import LibraryView from '../views/LibraryView.vue'

const LoginView = () => import('../views/LoginView.vue')
const OverviewView = () => import('../views/OverviewView.vue')
const WatchQueueView = () => import('../views/WatchQueueView.vue')
const HistoryView = () => import('../views/HistoryView.vue')
const PersonsView = () => import('../views/PersonsView.vue')
const RatingsView = () => import('../views/RatingsView.vue')
const CollectionsView = () => import('../views/CollectionsView.vue')
const SubscriptionsView = () => import('../views/SubscriptionsView.vue')
const MissingCenterView = () => import('../views/MissingCenterView.vue')
const TombstonesView = () => import('../views/TombstonesView.vue')
const GuideView = () => import('../views/GuideView.vue')
const SyncCenterView = () => import('../views/settings/SyncCenterView.vue')
const MappingTab = () => import('../views/settings/MappingTab.vue')

// V3.5 全局路由滚动位置记忆（支持内部滚动容器 .main-area 与 window，返回上一页自动精准定位）
const SCROLL_POS_MAP = new Map<string, { mainTop: number; winTop: number }>()
let isPopNavigation = false

if (typeof window !== 'undefined') {
  window.addEventListener('popstate', () => {
    isPopNavigation = true
  })
}

function getMainScroller(): HTMLElement | null {
  return document.querySelector<HTMLElement>('main.main-area')
}

function saveRouteScroll(fullPath: string) {
  if (!fullPath) return
  const mainEl = getMainScroller()
  SCROLL_POS_MAP.set(fullPath, {
    mainTop: mainEl ? mainEl.scrollTop : 0,
    winTop: window.scrollY || document.documentElement.scrollTop || 0,
  })
}

function restoreRouteScroll(fullPath: string, shouldRestore: boolean) {
  const saved = shouldRestore ? SCROLL_POS_MAP.get(fullPath) : undefined
  const targetMain = saved?.mainTop ?? 0
  const targetWin = saved?.winTop ?? 0
  const apply = () => {
    const mainEl = getMainScroller()
    if (mainEl) mainEl.scrollTop = targetMain
    window.scrollTo({ top: targetWin, behavior: 'auto' })
  }
  requestAnimationFrame(() => {
    apply()
    if (shouldRestore && (targetMain > 0 || targetWin > 0)) {
      // 异步页面数据渲染完高度后二次补位，确保精准回到上次点开的片单/卡片位置
      for (const delay of [80, 220, 460]) {
        window.setTimeout(apply, delay)
      }
    }
  })
}

export const router = createRouter({
  history: createWebHistory('/'),
  routes: [
    { path: '/login', name: 'login', component: LoginView, meta: { public: true } },
    // 根路径 / 直接进影院首页海报墙（1:1 复原旧版首屏体验），点击左上角品牌 Logo 进虚拟服总览 /board
    { path: '/', name: 'home', component: LibraryView },
    { path: '/board', name: 'overview', component: OverviewView },
    { path: '/library', name: 'library', component: LibraryView },
    { path: '/watch', name: 'watch', component: WatchQueueView },
    { path: '/history', name: 'history', component: HistoryView },
    { path: '/persons', name: 'persons', component: PersonsView },
    { path: '/ratings', name: 'ratings', component: RatingsView },
    { path: '/collections', name: 'collections', component: CollectionsView },
    { path: '/subscriptions', name: 'subscriptions', component: SubscriptionsView },
    { path: '/missing', name: 'missing', component: MissingCenterView, meta: { requiresAdmin: true } },
    { path: '/tombstones', name: 'tombstones', component: TombstonesView, meta: { requiresAdmin: true } },
    { path: '/guide', name: 'guide', component: GuideView },
    // 1:1 复原旧版精简 2 个设置路由：单页折叠式「同步与配置」 + 独立「映射设置」
    { path: '/settings', redirect: '/settings/center' },
    { path: '/settings/center', name: 'settings-center', component: SyncCenterView, meta: { requiresAdmin: true } },
    { path: '/settings/mapping', name: 'settings-mapping', component: MappingTab, meta: { requiresAdmin: true } },
    // 兼容旧 V3 子路由书签
    { path: '/settings/sources', redirect: '/settings/center' },
    { path: '/settings/integrations', redirect: '/settings/center' },
    { path: '/settings/security', redirect: '/settings/center' },
    { path: '/settings/display', redirect: '/settings/center' },
    { path: '/settings/system', redirect: '/settings/center' },
    { path: '/v3', redirect: '/' },
    { path: '/v3/:pathMatch(.*)*', redirect: (to) => `/${to.params.pathMatch || ''}` },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
})

router.beforeEach(async (to, from) => {
  if (from?.fullPath) {
    saveRouteScroll(from.fullPath)
  }
  const store = useAppStore()
  if (!store.initialized) {
    await store.initAuth()
  }
  if (!to.meta.public && !store.isAuthenticated) {
    return { name: 'login', query: { redirect: to.fullPath } }
  }
  if (to.name === 'login' && store.isAuthenticated) {
    return { name: 'home' }
  }
  if (to.meta.requiresAdmin && !store.isAdmin) {
    store.toast('仅管理员可访问设置中心', 'error')
    return { name: 'home' }
  }
  return true
})

router.afterEach((to) => {
  const restore = isPopNavigation
  isPopNavigation = false
  restoreRouteScroll(to.fullPath, restore)
})
