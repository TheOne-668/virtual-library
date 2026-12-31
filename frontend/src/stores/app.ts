import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { vlApi } from '../api/client'
import type { AiSemanticSearchResponse, AuthMeResponse, DashboardPayload, Space, VlUserInfo } from '../types/vl'
import { thumbUrl } from '../utils/poster'

const SPACE_STORAGE_KEY = 'vl_v3_space'

export const useAppStore = defineStore('app', () => {
  const initialized = ref(false)
  const loadingAuth = ref(false)
  const loadingDashboard = ref(false)

  const authInfo = ref<AuthMeResponse | null>(null)
  const user = ref<VlUserInfo | null>(null)
  const allowedSpaces = ref<Space[]>([])
  const isAdmin = ref(false)
  const loginRequired = ref(false)

  const currentSpace = ref<Space>('regular')
  const dashboard = ref<DashboardPayload | null>(null)
  const appVersion = ref('')
  const dashboardCache = ref<Partial<Record<Space, DashboardPayload>>>({})
  let dashReqSeq = 0
  let prefetched = false
  const toasts = ref<Array<{ id: number; text: string; kind: 'info' | 'error' }>>([])
  const activeWorkId = ref<string | null>(null)
  const workMutatedTick = ref(0)
  const aiModalOpen = ref(false)
  const aiModalTab = ref<'chat' | 'recommend' | 'semantic'>('chat')
  const pendingAiSemantic = ref<AiSemanticSearchResponse | null>(null)

  function openWork(workId: string) {
    if (!workId) return
    activeWorkId.value = workId
  }

  function closeWork() {
    activeWorkId.value = null
  }

  function openAiAssistant(tab: 'chat' | 'recommend' | 'semantic' = 'chat') {
    if (!dashboard.value?.gemini?.ready) {
      toast('请先在「设置与维护 → 同步与配置」配置并保存 Gemini API Key', 'error')
      return
    }
    aiModalTab.value = tab
    aiModalOpen.value = true
  }

  function closeAiAssistant() {
    aiModalOpen.value = false
  }

  function setPendingAiSemantic(payload: AiSemanticSearchResponse) {
    pendingAiSemantic.value = payload
  }

  function consumePendingAiSemantic(): AiSemanticSearchResponse | null {
    const p = pendingAiSemantic.value
    pendingAiSemantic.value = null
    return p
  }

  function notifyWorkMutated() {
    workMutatedTick.value += 1
  }

  const isAuthenticated = computed(() => Boolean(user.value) || !loginRequired.value)
  const hasRegular = computed(() => allowedSpaces.value.includes('regular'))
  const hasMidnight = computed(() => allowedSpaces.value.includes('midnight'))
  const hasAv = computed(() => allowedSpaces.value.includes('av'))
  const kidsModeActive = computed(() =>
    Boolean(authInfo.value?.kids_mode_active || authInfo.value?.is_kids || user.value?.is_kids),
  )
  const kidsModeSource = computed(() => authInfo.value?.kids_mode_source || null)
  const hasParentPin = computed(() => Boolean(authInfo.value?.has_parent_pin))
  const kidsProfiles = computed(() => authInfo.value?.kids_profiles || [])
  const effectiveKidsPolicy = computed(
    () => authInfo.value?.effective_kids_policy || authInfo.value?.kids_policy || user.value?.kids_policy || null,
  )
  const kidsAgeTier = computed<'0-6' | '7-12' | '13+'>(() => {
    const raw = String(effectiveKidsPolicy.value?.age_tier || '7-12').trim()
    if (raw === '0-6' || raw === '3-6') return '0-6'
    if (raw === '13+') return '13+'
    return '7-12'
  })

  function toast(text: string, kind: 'info' | 'error' = 'info') {
    const id = Date.now() + Math.floor(Math.random() * 1000)
    toasts.value.push({ id, text, kind })
    window.setTimeout(() => {
      toasts.value = toasts.value.filter((t) => t.id !== id)
    }, 3400)
  }

  function clampSpace(desired: Space | null | undefined): Space {
    const allowed = allowedSpaces.value
    if (desired && allowed.includes(desired)) return desired
    if (allowed.length > 0) return allowed[0]
    return 'regular'
  }

  const preloadedImgs = new Set<string>()
  function preloadBoardImages(payload: DashboardPayload | null) {
    // v3.5.7：空闲时预载看板缩略图，切换模式图片秒显（并发由浏览器控制）
    const hb: any = (payload as any)?.home_board
    if (!hb) return
    const urls: string[] = []
    for (const lib of hb.libraries || []) if (lib.poster_url) urls.push(thumbUrl(lib.poster_url, 720))
    for (const x of [...(hb.recent || []), ...(hb.continue || [])]) {
      if (x.poster_url) urls.push(thumbUrl(x.poster_url, 360))
    }
    const run = () => {
      for (const u of urls) {
        if (preloadedImgs.has(u)) continue
        preloadedImgs.add(u)
        const im = new Image()
        im.decoding = 'async'
        im.src = u
      }
    }
    const ric = (window as any).requestIdleCallback as ((cb: () => void) => void) | undefined
    if (ric) ric(run)
    else window.setTimeout(run, 600)
  }

  function prefetchOtherSpaces(active: Space) {
    if (prefetched) return
    prefetched = true
    const others = allowedSpaces.value.filter((sp) => sp !== active && !dashboardCache.value[sp])
    if (!others.length) return
    window.setTimeout(() => {
      for (const sp of others) {
        vlApi
          .dashboard(sp)
          .then((res) => {
            dashboardCache.value = { ...dashboardCache.value, [sp]: res }
            preloadBoardImages(res)
          })
          .catch(() => {})
      }
    }, 450)
  }

  async function initAuth(force = false): Promise<boolean> {
    if (initialized.value && !force) return isAuthenticated.value
    loadingAuth.value = true
    try {
      const me = await vlApi.authMe()
      authInfo.value = me
      appVersion.value = String((me as any).version || appVersion.value || '')
      user.value = me.user
      loginRequired.value = Boolean(me.login_required)
      isAdmin.value = Boolean(me.is_admin)
      allowedSpaces.value = (me.allowed_spaces && me.allowed_spaces.length > 0
        ? me.allowed_spaces
        : me.user
          ? ['regular']
          : []) as Space[]

      const saved = window.localStorage.getItem(SPACE_STORAGE_KEY) as Space | null
      currentSpace.value = clampSpace(saved)
      window.localStorage.setItem(SPACE_STORAGE_KEY, currentSpace.value)
      initialized.value = true
      return isAuthenticated.value
    } catch {
      initialized.value = true
      user.value = null
      allowedSpaces.value = []
      isAdmin.value = false
      loginRequired.value = true
      return false
    } finally {
      loadingAuth.value = false
    }
  }

  async function loadDashboard(space?: Space) {
    const target = clampSpace(space ?? currentSpace.value)
    currentSpace.value = target
    window.localStorage.setItem(SPACE_STORAGE_KEY, target)
    // SWR 瞬切：先用缓存秒显，再后台静默拉最新（#24）
    const cached = dashboardCache.value[target]
    if (cached) {
      dashboard.value = cached
    }
    const seq = ++dashReqSeq
    loadingDashboard.value = !cached
    try {
      const fresh = await vlApi.dashboard(target)
      dashboardCache.value = { ...dashboardCache.value, [target]: fresh }
      if (seq === dashReqSeq && currentSpace.value === target) {
        dashboard.value = fresh
        if ((fresh as any).version) appVersion.value = String((fresh as any).version)
      }
      preloadBoardImages(fresh)
      prefetchOtherSpaces(target)
    } catch (err: any) {
      if (seq === dashReqSeq && !cached) {
        toast(err?.message || '看板加载失败', 'error')
      }
    } finally {
      if (seq === dashReqSeq) {
        loadingDashboard.value = false
      }
    }
  }

  async function switchSpace(space: Space) {
    if (!allowedSpaces.value.includes(space)) {
      toast('当前账号未获授权访问该空间', 'error')
      return
    }
    if (currentSpace.value === space) return
    currentSpace.value = space
    window.localStorage.setItem(SPACE_STORAGE_KEY, space)
    const cached = dashboardCache.value[space]
    if (cached) {
      dashboard.value = cached
    }
    // 后台刷新不阻塞 UI 切换
    void loadDashboard(space)
  }

  async function enterKidsMode(
    opts?: string | { targetKidsUserId?: string; ageTier?: string },
  ) {
    const payload =
      typeof opts === 'string'
        ? opts
          ? { target_kids_user_id: opts }
          : {}
        : {
            ...(opts?.targetKidsUserId ? { target_kids_user_id: opts.targetKidsUserId } : {}),
            ...(opts?.ageTier ? { age_tier: opts.ageTier } : {}),
          }
    await vlApi.enterKidsMode(payload)
    dashboardCache.value = {}
    prefetched = false
    await initAuth(true)
    currentSpace.value = 'regular'
    window.localStorage.setItem(SPACE_STORAGE_KEY, 'regular')
    await loadDashboard('regular')
    workMutatedTick.value += 1
  }

  async function updateKidsAgeTier(opts: { age_tier: string; pin?: string; password?: string; confirm?: boolean }) {
    await vlApi.updateKidsAgeTier(opts)
    dashboardCache.value = {}
    prefetched = false
    await initAuth(true)
    await loadDashboard('regular')
    workMutatedTick.value += 1
  }

  async function exitKidsMode(opts: { pin?: string; password?: string; confirm?: boolean }) {
    await vlApi.exitKidsMode(opts)
    dashboardCache.value = {}
    prefetched = false
    await initAuth(true)
    await loadDashboard(currentSpace.value)
    workMutatedTick.value += 1
  }

  async function logout() {
    try {
      await vlApi.logout()
    } catch {
      // ignore
    }
    user.value = null
    allowedSpaces.value = []
    isAdmin.value = false
    dashboard.value = null
    dashboardCache.value = {}
    prefetched = false
    initialized.value = false
  }

  return {
    initialized,
    loadingAuth,
    loadingDashboard,
    authInfo,
    user,
    allowedSpaces,
    isAdmin,
    loginRequired,
    isAuthenticated,
    hasRegular,
    hasMidnight,
    hasAv,
    kidsModeActive,
    kidsModeSource,
    hasParentPin,
    kidsProfiles,
    effectiveKidsPolicy,
    kidsAgeTier,
    currentSpace,
    dashboard,
    appVersion,
    toasts,
    activeWorkId,
    workMutatedTick,
    aiModalOpen,
    aiModalTab,
    pendingAiSemantic,
    openWork,
    closeWork,
    openAiAssistant,
    closeAiAssistant,
    setPendingAiSemantic,
    consumePendingAiSemantic,
    notifyWorkMutated,
    toast,
    initAuth,
    loadDashboard,
    switchSpace,
    enterKidsMode,
    updateKidsAgeTier,
    exitKidsMode,
    logout,
  }
})
