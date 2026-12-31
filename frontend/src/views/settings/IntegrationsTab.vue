<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { vlApi } from '../../api/client'
import { useBtnFeedback } from '../../composables/useBtnFeedback'
import { useAppStore } from '../../stores/app'
import { copyText } from '../../utils/clipboard'
import type {
  AiAdminProvider,
  AvdbConfig,
  FeedbackTicket,
  GeminiStatusResponse,
} from '../../types/vl'

const props = defineProps<{ section?: 'all' | 'mp' | 'avdb' | 'trakt' | 'tmdb' | 'gemini' }>()
const showSec = (k: 'mp' | 'avdb' | 'trakt' | 'tmdb' | 'gemini') => !props.section || props.section === 'all' || props.section === k
const store = useAppStore()
const fb = useBtnFeedback()

// MoviePilot
const rtRev = ref<number | undefined>(undefined)
const mpForm = reactive({
  mp_base_url: '',
  mp_api_token: '',
  mp_sync_interval_minutes: 60,
  has_token: false,
  source_label: '',
})

// AVDB
const avdbLoading = ref(false)
const avdbConfig = ref<AvdbConfig | null>(null)
const avdbWarning = ref('')
const avdbForm = reactive({
  base_url: '',
  username: '',
  password: '',
  enabled: true,
})

// Trakt
const traktStatus = ref<any>(null)
const showTraktAdv = ref(false)
const traktForm = reactive({
  username: '',
  auto_sync: true,
  writeback_enabled: true,
  sync_lists: false,
  client_id: '',
  client_secret: '',
})
const traktAuth = reactive({
  active: false,
  starting: false,
  device_code: '',
  user_code: '',
  verification_url: '',
  qr_svg: '',
  remainingSec: 0,
  statusText: '',
})
let pollTimer: ReturnType<typeof setInterval> | null = null
let tickTimer: ReturnType<typeof setInterval> | null = null

const traktAuthorized = computed(() => Boolean(traktStatus.value?.authorized))
const traktConfigured = computed(() => Boolean(traktStatus.value?.configured))

// TMDB（#13 1:1 复原旧版 _applyTmdbMissing 详细统计、实时 2s 轮询进度条、中文原因分布与按钮状态）
const tmdbKey = ref('')
const tmdbConfigured = ref(false)
const tmdbSource = ref('')
const tmdbStatus = ref<any>(null)
let tmdbPollTimer: ReturnType<typeof setInterval> | null = null

// Gemini AI（仅常规 / 午夜影视域，AV 独立域零外泄）
const geminiStatus = ref<GeminiStatusResponse | null>(null)
const geminiForm = reactive({
  api_key: '',
  base_url: '',
  model: 'gemini-3.5-flash-lite',
  custom_model: '',
  enabled: true,
})
const geminiPresetModels = computed(() =>
  geminiStatus.value?.preset_models?.length
    ? geminiStatus.value.preset_models
    : [
        { id: 'gemini-3.5-flash-lite', label: 'Gemini 3.5 Flash-Lite（推荐 · 极速/结构化 JSON）' },
        { id: 'gemini-3.6-flash', label: 'Gemini 3.6 Flash（主力均衡）' },
        { id: 'gemini-3.5-flash', label: 'Gemini 3.5 Flash（稳定备选）' },
        { id: 'gemini-3.5-pro', label: 'Gemini 3.5 Pro（深度推理）' },
      ],
)
const geminiEffectiveModel = computed(() =>
  geminiForm.model === '__custom__'
    ? geminiForm.custom_model.trim() || 'gemini-3.5-flash-lite'
    : geminiForm.model || 'gemini-3.5-flash-lite',
)
const geminiTestMsg = ref('')
const geminiTestOk = ref<boolean | null>(null)

// P2A AI 2.0 多模型服务商 + ChatGPT 设备码 OAuth + 脱敏反馈看板 + Notion + F-50 公告
const aiProviders = ref<AiAdminProvider[]>([])
const showAddProvider = ref(false)
const VENDOR_DEFAULTS: Record<string, { label: string; base_url: string; model: string }> = {
  gemini: { label: 'Gemini', base_url: 'https://generativelanguage.googleapis.com', model: 'gemini-2.5-flash' },
  openai: { label: 'OpenAI', base_url: 'https://api.openai.com/v1', model: 'gpt-4o-mini' },
  deepseek: { label: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', model: 'deepseek-chat' },
  claude: { label: 'Claude', base_url: 'https://api.anthropic.com', model: 'claude-3-5-haiku-latest' },
  openai_compat: { label: 'OpenAI 兼容中转', base_url: '', model: 'gpt-4o-mini' },
}
const newProvider = reactive({
  vendor: 'openai',
  label: 'OpenAI',
  base_url: 'https://api.openai.com/v1',
  model: 'gpt-4o-mini',
  api_key: '',
  is_default: false,
  supports_chat: true,
  supports_translate: true,
})
function onVendorChange() {
  const d = VENDOR_DEFAULTS[newProvider.vendor]
  if (d) {
    newProvider.label = d.label
    newProvider.base_url = d.base_url
    newProvider.model = d.model
  }
}

const chatgptAuth = reactive({
  active: false,
  starting: false,
  session_id: '',
  user_code: '',
  verification_url: '',
  remainingSec: 0,
  statusText: '',
  label: 'ChatGPT 设备码',
  model: 'gpt-5.1-codex',
})
let chatgptPollTimer: ReturnType<typeof setInterval> | null = null
let chatgptTickTimer: ReturnType<typeof setInterval> | null = null
function clearChatgptTimers() {
  if (chatgptPollTimer) { clearInterval(chatgptPollTimer); chatgptPollTimer = null }
  if (chatgptTickTimer) { clearInterval(chatgptTickTimer); chatgptTickTimer = null }
}

const feedbackTickets = ref<FeedbackTicket[]>([])
const feedbackSummary = ref<any>(null)
const feedbackStatusFilter = ref('')
const notionForm = reactive({
  enabled: false,
  configured: false,
  database_id: '',
  api_token: '',
})
const annForm = reactive({
  version: '',
  title: '',
  summary: '',
  vote_url: '',
  proposals: [] as Array<{ id: string; title: string; votes: number; status: string }>,
})
const mediaRootsText = ref('')
const aiActionLogs = ref<any[]>([])

const tmdbRunning = computed(() => Boolean(tmdbStatus.value?.running || tmdbStatus.value?.state?.running))
const tmdbPercent = computed(() => {
  const st = tmdbStatus.value?.state || {}
  if (st.percent != null) return Number(st.percent)
  const tot = Number(st.total || tmdbStatus.value?.remaining || 0)
  if (!tot) return 0
  return Math.round((1000 * Number(st.checked || 0)) / tot) / 10
})
const tmdbReasonsList = computed<Array<{ key: string; label: string; count: number }>>(() => {
  const raw = tmdbStatus.value?.reasons
  if (!raw || typeof raw !== 'object') return []
  return Object.entries(raw)
    .map(([key, val]: [string, any]) => {
      if (val && typeof val === 'object') {
        return { key, label: String(val.label || key), count: Number(val.count || 0) }
      }
      return { key, label: key, count: Number(val || 0) }
    })
    .filter((x) => x.count > 0)
})

const tmdbFinishedText = computed(() => {
  const fin = tmdbStatus.value?.state?.finished_at
  if (!fin) return ''
  const dt = new Date(fin)
  if (Number.isNaN(dt.getTime())) return String(fin).slice(0, 16)
  return dt.toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
})

function clearTraktTimers() {
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null }
  if (tickTimer) { clearInterval(tickTimer); tickTimer = null }
}
function clearTmdbTimer() {
  if (tmdbPollTimer) { clearInterval(tmdbPollTimer); tmdbPollTimer = null }
}
function startTmdbPoll() {
  if (tmdbPollTimer) return
  tmdbPollTimer = setInterval(async () => {
    try {
      const d = await vlApi.getTmdbEnrichStatus()
      tmdbStatus.value = d
      if (!d?.running && !(d?.state || {}).running) {
        clearTmdbTimer()
        store.toast(
          d?.remaining
            ? `TMDB 本轮补全结束，剩余 ${d.remaining} 部（已分类，退避后自动重试）`
            : 'TMDB 自动补全全部完成',
        )
      }
    } catch {
      // 忽略单次轮询失败
    }
  }, 2000)
}

function flattenRuntimeItems(rtCfg: any): Record<string, any> {
  const map: Record<string, any> = {}
  for (const grp of rtCfg?.groups || []) {
    for (const it of grp?.items || []) {
      if (it?.key) map[it.key] = it
    }
  }
  return map
}

async function loadAll() {
  avdbLoading.value = true
  try {
    const [rtCfg, trk, tmdbSt, gemSt, aiProvRes, fbRes, notionRes, annRes, rootsRes, actsRes] = await Promise.all([
      vlApi.getRuntimeConfig().catch(() => null),
      vlApi.getTraktStatus().catch(() => null),
      vlApi.getTmdbEnrichStatus().catch(() => null),
      vlApi.getGeminiStatus().catch(() => null),
      vlApi.listAdminAiProviders().catch(() => null),
      vlApi.listFeedbackTickets({ status: feedbackStatusFilter.value || undefined, limit: 40 }).catch(() => null),
      vlApi.getFeedbackNotionConfig().catch(() => null),
      vlApi.getCommunityAnnouncements().catch(() => null),
      vlApi.getAiMediaRoots().catch(() => null),
      vlApi.listAiActions(20).catch(() => null),
    ])
    if (rootsRes?.roots) mediaRootsText.value = rootsRes.roots.join('\n')
    if (actsRes?.items) aiActionLogs.value = actsRes.items
    if (aiProvRes?.providers) aiProviders.value = aiProvRes.providers
    if (fbRes?.items) {
      feedbackTickets.value = fbRes.items
      feedbackSummary.value = fbRes.summary || null
    }
    if (notionRes) {
      notionForm.enabled = Boolean(notionRes.enabled)
      notionForm.configured = Boolean(notionRes.configured)
      notionForm.database_id = String(notionRes.database_id || '')
    }
    if (annRes) {
      annForm.version = String(annRes.version || '')
      annForm.title = String(annRes.title || '')
      annForm.summary = String(annRes.summary || '')
      annForm.vote_url = String(annRes.vote_url || '')
      annForm.proposals = Array.isArray(annRes.proposals) ? annRes.proposals : []
    }
    if (rtCfg) {
      rtRev.value = typeof rtCfg.rev === 'number' ? rtCfg.rev : undefined
      const items = flattenRuntimeItems(rtCfg)
      if (items.mp_base_url) {
        mpForm.mp_base_url = String(items.mp_base_url.value || '')
        mpForm.source_label = String(items.mp_base_url.source || '')
      }
      if (items.mp_api_token) {
        mpForm.has_token = Boolean(items.mp_api_token.configured)
      }
      if (items.mp_sync_interval_minutes?.value) {
        mpForm.mp_sync_interval_minutes = Number(items.mp_sync_interval_minutes.value)
      }
      if (items.tmdb_api_key) {
        tmdbConfigured.value = Boolean(items.tmdb_api_key.configured)
        tmdbSource.value = String(items.tmdb_api_key.source || '')
      }
    }
    if (trk) {
      traktStatus.value = trk
      traktForm.username = String(trk.username || '')
      traktForm.auto_sync = trk.auto_sync !== false
      traktForm.writeback_enabled = trk.writeback_enabled !== false
      traktForm.sync_lists = Boolean(trk.sync_lists)
    }
    if (tmdbSt) {
      tmdbStatus.value = tmdbSt
      if (tmdbSt.running || tmdbSt.state?.running) startTmdbPoll()
    }
    if (gemSt) {
      geminiStatus.value = gemSt
      geminiForm.base_url = String(gemSt.base_url || '')
      geminiForm.enabled = gemSt.enabled !== false
      const m = String(gemSt.model || 'gemini-3.5-flash-lite')
      const presets = (gemSt.preset_models || []).map((x: any) => x.id)
      if (presets.includes(m)) {
        geminiForm.model = m
        geminiForm.custom_model = ''
      } else {
        geminiForm.model = '__custom__'
        geminiForm.custom_model = m
      }
      if (gemSt.last_test_ok === true) {
        geminiTestOk.value = true
        geminiTestMsg.value = gemSt.last_latency_ms
          ? `上次测试通过（延迟 ${gemSt.last_latency_ms} ms）`
          : '上次连通性测试通过'
      } else if (gemSt.last_test_ok === false && gemSt.last_test_error) {
        geminiTestOk.value = false
        geminiTestMsg.value = `上次测试失败：${gemSt.last_test_error}`
      }
    }

    if (store.hasAv) {
      const cfg = await vlApi.getAvdbConfig()
      avdbConfig.value = cfg
      avdbForm.base_url = cfg.base_url || ''
      avdbForm.username = cfg.username || ''
      avdbForm.enabled = cfg.enabled !== false
      if (cfg.configured) {
        const subs = await vlApi.listAvdbSubscriptions()
        avdbWarning.value = subs.javdb_account?.warning || ''
      }
    }
  } catch (err: any) {
    store.toast(err?.message || '加载外部集成状态失败', 'error')
  } finally {
    avdbLoading.value = false
  }
}

async function onSaveMp() {
  try {
    await fb.run(
      'saveMp',
      async () => {
        const values: Record<string, any> = {
          mp_sync_interval_minutes: mpForm.mp_sync_interval_minutes,
        }
        if (mpForm.mp_base_url.trim()) values.mp_base_url = mpForm.mp_base_url.trim()
        if (mpForm.mp_api_token.trim()) values.mp_api_token = mpForm.mp_api_token.trim()
        await vlApi.saveRuntimeConfig(values, [], rtRev.value)
        mpForm.mp_api_token = ''
        store.toast('已保存 MoviePilot 连接配置')
        await loadAll()
      },
      { loadingLabel: '保存中…', okLabel: '✓ 已保存', failLabel: '✕ 保存失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '保存 MoviePilot 配置失败', 'error')
  }
}

async function onSyncMp() {
  try {
    await fb.run(
      'syncMp',
      async () => {
        await vlApi.syncMpSubscriptions()
        store.toast('已触发 MoviePilot 订阅同步')
        await store.loadDashboard()
      },
      { loadingLabel: '同步中…', okLabel: '✓ 已同步', failLabel: '✕ 同步失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '触发 MoviePilot 同步失败', 'error')
  }
}

async function onSaveAvdb() {
  if (!avdbForm.base_url.trim() || !avdbForm.username.trim()) {
    store.toast('请填写 AVDB 地址和用户名', 'error')
    return
  }
  try {
    await fb.run(
      'saveAvdb',
      async () => {
        const res = await vlApi.saveAvdbConfig({
          base_url: avdbForm.base_url.trim(),
          username: avdbForm.username.trim(),
          password: avdbForm.password || undefined,
          enabled: avdbForm.enabled,
          test_login: true,
        })
        avdbConfig.value = res.config
        avdbForm.password = ''
        avdbWarning.value = res.javdb_account?.warning || ''
        store.toast('AVDB 接入测试通过并已加密保存')
      },
      { loadingLabel: '测试保存中…', okLabel: '✓ 已保存并连通', failLabel: '✕ 连接失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || 'AVDB 连接测试失败', 'error')
  }
}

async function onSyncAvdb() {
  try {
    await fb.run(
      'syncAvdb',
      async () => {
        const res = await vlApi.syncAvdbSubscriptions()
        avdbWarning.value = res.javdb_account?.warning || ''
        store.toast(`AVDB 同步完成：进行中 ${res.counts?.active_total ?? 0} 条，已完成 ${res.counts?.completed_total ?? 0} 条`)
        await store.loadDashboard()
      },
      { loadingLabel: '同步中…', okLabel: '✓ 同步完成', failLabel: '✕ 同步失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || 'AVDB 同步失败', 'error')
  }
}

async function onSaveTraktOptions() {
  try {
    await fb.run(
      'saveTrakt',
      async () => {
        traktStatus.value = await vlApi.saveTraktConfig({
          client_id: traktForm.client_id.trim() || undefined,
          client_secret: traktForm.client_secret.trim() || undefined,
          username: traktForm.username.trim(),
          auto_sync: traktForm.auto_sync,
          writeback_enabled: traktForm.writeback_enabled,
          sync_lists: traktForm.sync_lists,
        })
        traktForm.client_id = ''
        traktForm.client_secret = ''
        store.toast('已保存 Trakt 配置与同步策略')
      },
      { loadingLabel: '保存中…', okLabel: '✓ 已保存', failLabel: '✕ 保存失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '保存 Trakt 配置失败', 'error')
  }
}

async function onStartTraktDeviceAuth() {
  clearTraktTimers()
  traktAuth.starting = true
  try {
    const res = await vlApi.traktDeviceStart()
    traktAuth.active = true
    traktAuth.device_code = res.device_code
    traktAuth.user_code = res.user_code
    traktAuth.verification_url = res.verification_url || 'https://trakt.tv/activate'
    traktAuth.qr_svg = res.qr_svg || ''
    traktAuth.remainingSec = Number(res.expires_in || 600)
    traktAuth.statusText = '等待您在浏览器输入激活码并同意授权…'
    const intervalMs = Math.max(3000, Number(res.interval || 5) * 1000)

    tickTimer = setInterval(() => {
      traktAuth.remainingSec = Math.max(0, traktAuth.remainingSec - 1)
      if (traktAuth.remainingSec <= 0) {
        clearTraktTimers()
        traktAuth.statusText = '激活码已过期，请重新点击获取。'
      }
    }, 1000)

    pollTimer = setInterval(async () => {
      if (!traktAuth.device_code) return
      try {
        const p = await vlApi.traktDevicePoll(traktAuth.device_code)
        if (p?.status === 'authorized') {
          clearTraktTimers()
          traktAuth.active = false
          store.toast(`Trakt 授权成功（@${p.username || ''}），已自动触发全量同步`)
          await loadAll()
        } else if (p?.status === 'expired' || p?.status === 'denied') {
          clearTraktTimers()
          traktAuth.statusText = p.status === 'denied' ? '授权已取消' : '激活码已过期'
        }
      } catch {
        // 忽略单次轮询网络抖动
      }
    }, intervalMs)
  } catch (err: any) {
    store.toast(err?.message || '发起 Trakt 设备授权失败', 'error')
  } finally {
    traktAuth.starting = false
  }
}

let traktSyncTimer: ReturnType<typeof setInterval> | null = null
const traktSyncStartedAt = ref(0)
const traktSyncElapsed = ref(0)
const traktSyncRunning = computed(() => Boolean(traktStatus.value?.sync_state?.running))
const traktLastResult = computed(() => traktStatus.value?.last_result || null)

function clearTraktSyncTimer() {
  if (traktSyncTimer) {
    clearInterval(traktSyncTimer)
    traktSyncTimer = null
  }
}

function startTraktSyncPoll() {
  clearTraktSyncTimer()
  if (!traktSyncStartedAt.value) traktSyncStartedAt.value = Date.now()
  const tick = async () => {
    traktSyncElapsed.value = Math.max(0, Math.floor((Date.now() - traktSyncStartedAt.value) / 1000))
    try {
      const st = await vlApi.getTraktStatus()
      traktStatus.value = st
      if (!st?.sync_state?.running) {
        clearTraktSyncTimer()
        traktSyncStartedAt.value = 0
        const lr = st?.last_result || {}
        if (lr.ok) {
          store.toast(
            `Trakt 同步完成：新增 ${lr.works_created || 0}、单集已看 +${lr.episodes_played_synced || 0}、推出收藏 ${lr.collection_pushed || 0}/评分 ${lr.ratings_pushed || 0}`,
          )
        } else if (lr.error || st?.sync_state?.error) {
          store.toast(`Trakt 同步失败：${lr.error || st?.sync_state?.error}`, 'error')
        }
        void store.loadDashboard()
      }
    } catch {
      // 忽略单次轮询抖动
    }
  }
  traktSyncTimer = setInterval(tick, 2000)
  void tick()
}

async function copyCode(code: string) {
  const ok = await copyText(code)
  if (ok) {
    fb.setState('copyCode', 'ok', '✓ 已复制')
    store.toast(`已复制激活码：${code}`)
  } else {
    fb.setState('copyCode', 'fail', '✕ 请手动选中')
    store.toast(`自动复制被浏览器拦截，请手动复制：${code}`, 'error')
  }
}

async function onSyncTrakt() {
  try {
    traktSyncStartedAt.value = Date.now()
    traktSyncElapsed.value = 0
    await fb.run(
      'syncTrakt',
      async () => {
        const res = await vlApi.syncTraktNow()
        store.toast(res?.started === false ? 'Trakt 同步正在后台运行中…' : '已启动 Trakt 双向同步（仅常规/午夜，AV 零同步）')
        startTraktSyncPoll()
      },
      { loadingLabel: '启动中…', okLabel: '✓ 同步中', failLabel: '✕ 启动失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || 'Trakt 同步失败', 'error')
  }
}

async function onDisconnectTrakt() {
  if (!window.confirm('确定断开 Trakt 授权吗？（不会删除已导入的任何作品或记录）')) return
  try {
    await vlApi.disconnectTrakt()
    store.toast('已断开 Trakt 连接')
    await loadAll()
  } catch (err: any) {
    store.toast(err?.message || '断开失败', 'error')
  }
}

async function onSaveTmdb() {
  if (!tmdbKey.value.trim()) {
    store.toast('请输入 TMDB API Key', 'error')
    return
  }
  try {
    await fb.run(
      'saveTmdb',
      async () => {
        await vlApi.saveTmdbKey(tmdbKey.value.trim())
        tmdbKey.value = ''
        store.toast('TMDB API Key 已加密保存')
        await loadAll()
        await store.loadDashboard()
      },
      { loadingLabel: '保存中…', okLabel: '✓ Key 已保存', failLabel: '✕ 保存失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '保存 TMDB Key 失败', 'error')
  }
}

async function onTriggerTmdbEnrich() {
  try {
    await fb.run(
      'enrichTmdb',
      async () => {
        const res = await vlApi.triggerTmdbEnrich()
        if (res && typeof res === 'object') tmdbStatus.value = res
        store.toast(`已启动自动补全全部剩余 ${res?.remaining ?? tmdbStatus.value?.remaining ?? 0} 部，后台限流进行`)
        startTmdbPoll()
      },
      { loadingLabel: '启动中…', okLabel: '✓ 已启动补全', failLabel: '✕ 启动失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '启动补全失败', 'error')
  }
}

async function onSaveGemini() {
  try {
    await fb.run(
      'saveGemini',
      async () => {
        const payload: any = {
          base_url: geminiForm.base_url.trim(),
          model: geminiEffectiveModel.value,
          enabled: geminiForm.enabled,
        }
        if (geminiForm.api_key.trim()) payload.api_key = geminiForm.api_key.trim()
        const res = await vlApi.saveGeminiConfig(payload)
        geminiStatus.value = res
        geminiForm.api_key = ''
        store.toast(
          res?.ready
            ? 'Gemini AI 已加密保存并就绪！可从左侧边栏「AI 影视助手」随时聊电影'
            : 'Gemini AI 配置已加密保存',
        )
        await store.loadDashboard()
      },
      { loadingLabel: '保存中…', okLabel: '✓ 已保存', failLabel: '✕ 保存失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '保存 Gemini 配置失败', 'error')
  }
}

async function onTestGemini() {
  geminiTestMsg.value = ''
  geminiTestOk.value = null
  try {
    await fb.run(
      'testGemini',
      async () => {
        const res = await vlApi.testGeminiConnection({
          api_key: geminiForm.api_key.trim() || undefined,
          base_url: geminiForm.base_url.trim(),
          model: geminiEffectiveModel.value,
        })
        await loadAll()
        await store.loadDashboard()
        const unsavedNotice = !geminiStatus.value?.configured
          ? '（尚未保存密钥，请点击左侧蓝色「保存配置」以启用 AI 入口）'
          : ''
        geminiTestOk.value = true
        geminiTestMsg.value = `连通正常 · 模型 ${res.model} · 延迟 ${res.latency_ms} ms${unsavedNotice}`
        store.toast(`Gemini 连通测试成功（${res.latency_ms} ms）${unsavedNotice}`)
      },
      { loadingLabel: '测试中…', okLabel: '✓ 连通正常', failLabel: '✕ 连接失败' },
    )
  } catch (err: any) {
    geminiTestOk.value = false
    geminiTestMsg.value = err?.message || '连通性测试失败'
    store.toast(geminiTestMsg.value, 'error')
  }
}

async function onClearGeminiKey() {
  if (!window.confirm('确定清除已保存的 Gemini API Key 吗？清除后所有 AI 入口会自动隐藏，不影响其他功能。')) return
  try {
    const res = await vlApi.saveGeminiConfig({ clear_api_key: true })
    geminiStatus.value = res
    geminiForm.api_key = ''
    geminiTestMsg.value = ''
    geminiTestOk.value = null
    store.toast('已清除 Gemini API Key')
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '清除失败', 'error')
  }
}

async function onAddAiProvider() {
  if (!newProvider.label.trim() || !newProvider.api_key.trim()) {
    store.toast('请填写服务商名称与 API Key', 'error')
    return
  }
  try {
    await fb.run(
      'addAiProv',
      async () => {
        await vlApi.createAiProvider({
          vendor: newProvider.vendor,
          label: newProvider.label.trim(),
          base_url: newProvider.base_url.trim(),
          model: newProvider.model.trim(),
          api_key: newProvider.api_key.trim(),
          is_default: newProvider.is_default,
          supports_chat: newProvider.supports_chat,
          supports_translate: newProvider.supports_translate,
        })
        newProvider.api_key = ''
        showAddProvider.value = false
        store.toast('已加密保存新的 AI 服务商')
        await loadAll()
        await store.loadDashboard()
      },
      { loadingLabel: '保存中…', okLabel: '✓ 已添加', failLabel: '✕ 添加失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '添加 AI 服务商失败', 'error')
  }
}

async function onTestAiProvider(p: AiAdminProvider) {
  try {
    const res = await vlApi.testAiProvider(p.id)
    store.toast(`「${p.label}」连通正常（${res?.latency_ms ?? 0} ms）`)
    await loadAll()
  } catch (err: any) {
    store.toast(err?.message || `「${p.label}」测试失败`, 'error')
    await loadAll()
  }
}

async function onSetDefaultAiProvider(p: AiAdminProvider) {
  try {
    await vlApi.setDefaultAiProvider(p.id)
    store.toast(`已将「${p.label}」设为默认 AI 模型`)
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '切换默认失败', 'error')
  }
}

async function onDeleteAiProvider(p: AiAdminProvider) {
  if (!window.confirm(`确定删除 AI 服务商「${p.label}」吗？`)) return
  try {
    await vlApi.deleteAiProvider(p.id)
    store.toast(`已删除「${p.label}」`)
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '删除失败', 'error')
  }
}

async function onStartChatgptOAuth() {
  clearChatgptTimers()
  chatgptAuth.starting = true
  try {
    const res = await vlApi.chatgptOAuthStart({
      label: chatgptAuth.label.trim() || 'ChatGPT 设备码',
      model: chatgptAuth.model.trim() || 'gpt-5.1-codex',
    })
    chatgptAuth.active = true
    chatgptAuth.session_id = res.session_id
    chatgptAuth.user_code = res.user_code
    chatgptAuth.verification_url = res.verification_url || 'https://auth.openai.com/codex/device'
    chatgptAuth.remainingSec = Number(res.expires_in || 900)
    chatgptAuth.statusText = '等待您在浏览器登录 ChatGPT 并输入设备码确认…'
    const intervalMs = Math.max(4000, Number(res.interval || 5) * 1000)

    chatgptTickTimer = setInterval(() => {
      chatgptAuth.remainingSec = Math.max(0, chatgptAuth.remainingSec - 1)
      if (chatgptAuth.remainingSec <= 0) {
        clearChatgptTimers()
        chatgptAuth.statusText = '设备码已过期，请重新获取。'
      }
    }, 1000)

    chatgptPollTimer = setInterval(async () => {
      if (!chatgptAuth.session_id) return
      try {
        const p = await vlApi.chatgptOAuthPoll(chatgptAuth.session_id)
        if (p?.status === 'authorized') {
          clearChatgptTimers()
          chatgptAuth.active = false
          store.toast('ChatGPT 设备码授权成功，已加密托管并加入模型列表！')
          await loadAll()
          await store.loadDashboard()
        } else if (p?.status === 'expired' || p?.status === 'failed') {
          clearChatgptTimers()
          chatgptAuth.statusText = p?.error || '设备码授权已失效，请重试'
        }
      } catch {
        // 忽略单次轮询网络抖动
      }
    }, intervalMs)
  } catch (err: any) {
    store.toast(err?.message || '发起 ChatGPT 设备码授权失败', 'error')
  } finally {
    chatgptAuth.starting = false
  }
}

function onCancelChatgptOAuth() {
  clearChatgptTimers()
  chatgptAuth.active = false
}

async function reloadFeedbackTickets() {
  try {
    const res = await vlApi.listFeedbackTickets({
      status: feedbackStatusFilter.value || undefined,
      limit: 40,
    })
    feedbackTickets.value = res.items || []
    feedbackSummary.value = res.summary || null
  } catch (err: any) {
    store.toast(err?.message || '刷新工单失败', 'error')
  }
}

async function onChangeTicketStatus(t: FeedbackTicket, status: string) {
  try {
    await vlApi.updateFeedbackTicket(t.ticket_id, { status })
    t.status = status
    store.toast(`工单已更新为 ${status}`)
    await reloadFeedbackTickets()
  } catch (err: any) {
    store.toast(err?.message || '更新工单状态失败', 'error')
  }
}

async function onSaveNotionCfg() {
  try {
    await fb.run(
      'saveNotion',
      async () => {
        const res = await vlApi.saveFeedbackNotionConfig({
          enabled: notionForm.enabled,
          database_id: notionForm.database_id.trim(),
          api_token: notionForm.api_token.trim() || undefined,
        })
        notionForm.configured = Boolean(res?.configured)
        notionForm.api_token = ''
        store.toast('Notion 反馈同步配置已加密保存')
      },
      { loadingLabel: '保存中…', okLabel: '✓ 已保存', failLabel: '✕ 保存失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '保存 Notion 配置失败', 'error')
  }
}

async function onSaveAnnouncements() {
  if (!annForm.title.trim()) {
    store.toast('请输入公告标题', 'error')
    return
  }
  try {
    await fb.run(
      'saveAnn',
      async () => {
        await vlApi.saveCommunityAnnouncements({
          title: annForm.title.trim(),
          summary: annForm.summary.trim(),
          vote_url: annForm.vote_url.trim(),
          proposals: annForm.proposals,
        })
        store.toast('F-50 共创轻公告已更新（Vela 将自动同步）')
      },
      { loadingLabel: '保存中…', okLabel: '✓ 已发布', failLabel: '✕ 保存失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '发布公告失败', 'error')
  }
}

async function onSaveMediaRoots() {
  try {
    await fb.run(
      'saveRoots',
      async () => {
        const roots = mediaRootsText.value
          .split(/\r?\n/)
          .map((s) => s.trim())
          .filter(Boolean)
        const res = await vlApi.saveAiMediaRoots(roots)
        mediaRootsText.value = (res?.roots || []).join('\n')
        store.toast('已更新 AI L2 整理合法媒体根路径白名单')
      },
      { loadingLabel: '保存中…', okLabel: '✓ 已保存', failLabel: '✕ 保存失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '保存媒体根路径失败', 'error')
  }
}

async function onRollbackAuditAction(actionId: string) {
  try {
    await vlApi.rollbackAiAction(actionId)
    store.toast('已撤销该 AI 动作')
    await loadAll()
  } catch (err: any) {
    store.toast(err?.message || '撤销失败', 'error')
  }
}

onBeforeUnmount(() => {
  clearTraktTimers()
  clearTraktSyncTimer()
  clearTmdbTimer()
  clearChatgptTimers()
})
onMounted(loadAll)
</script>

<template>
  <div>
    <!-- 第一行：双轨订阅引擎（#9 去掉内层重复套框与重复大标题，全部按钮接入绿/红状态反馈） -->
    <div v-if="showSec('mp') || showSec('avdb')" :class="!props.section && store.hasAv ? 'bento-2' : ''">
      <div v-if="showSec('mp')" class="card">
        <div style="display:flex;flex-direction:column;gap:8px">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
            <span class="note">地址与 API Token（保存后立即生效）</span>
            <span class="pill" :class="mpForm.has_token && mpForm.mp_base_url ? 'green' : 'amber'">
              {{ mpForm.has_token && mpForm.mp_base_url ? `已配置 · ${mpForm.source_label || '在线'}` : '未配置' }}
            </span>
          </div>
          <input v-model="mpForm.mp_base_url" class="input" placeholder="MoviePilot 地址（如 http://192.168.1.100:3000）" />
          <div style="display:grid;grid-template-columns:1fr 110px;gap:8px">
            <input
              v-model="mpForm.mp_api_token"
              type="password"
              class="input"
              :placeholder="mpForm.has_token ? 'API Token 已配置（留空保持不变）' : 'MoviePilot API Token'"
            />
            <input
              v-model.number="mpForm.mp_sync_interval_minutes"
              type="number"
              min="5"
              max="1440"
              class="input"
              title="订阅同步间隔（分钟）"
              placeholder="间隔(分)"
            />
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:2px">
            <button type="button" class="btn sm" :class="fb.btnClass('saveMp')" :disabled="fb.isLoading('saveMp')" @click="onSaveMp">
              {{ fb.btnText('saveMp', '保存 MP 配置') }}
            </button>
            <button type="button" class="btn ghost sm" :class="fb.btnClass('syncMp')" :disabled="fb.isLoading('syncMp')" @click="onSyncMp">
              {{ fb.btnText('syncMp', '立即同步订阅') }}
            </button>
            <RouterLink to="/subscriptions" class="btn ghost sm">打开订阅中心</RouterLink>
          </div>
        </div>
        <details class="module-help-foot">
          <summary>MoviePilot 联动说明（点开查看）</summary>
          <ul>
            <li>负责常规与午夜影视的追剧订阅与缺集日历，只读同步不改写 MP 规则。</li>
            <li>AV 独立域永久物理隔离 MoviePilot。</li>
          </ul>
        </details>
      </div>

      <div v-if="showSec('avdb') && store.hasAv" class="card">
        <div v-if="avdbWarning" class="alert-banner">
          ⚠️ 上游 JavDB 提醒：{{ avdbWarning }}（已同步订阅清单仍可正常浏览）
        </div>

        <div v-if="avdbLoading" class="note">加载 AVDB 配置中…</div>
        <div v-else style="display:flex;flex-direction:column;gap:8px">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
            <span class="note">
              状态：
              <strong :style="{ color: avdbConfig?.configured ? 'var(--green)' : 'var(--muted)' }">
                {{ avdbConfig?.configured ? `已配置（${avdbConfig.health_status || 'ok'}）` : '未配置' }}
              </strong>
            </span>
            <label style="display:flex;align-items:center;gap:5px;font-size:12.5px;cursor:pointer">
              <input v-model="avdbForm.enabled" type="checkbox" />
              <span>启用 AVDB 联动</span>
            </label>
          </div>
          <input v-model="avdbForm.base_url" class="input" placeholder="AVDB 服务地址（如 http://192.168.1.100:8020）" />
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
            <input v-model="avdbForm.username" class="input" placeholder="AVDB 账号" />
            <input
              v-model="avdbForm.password"
              type="password"
              class="input"
              :placeholder="avdbConfig?.has_password ? '密码已保存（留空保持不变）' : 'AVDB 密码（加密存储）'"
            />
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:2px">
            <button type="button" class="btn sm" :class="fb.btnClass('saveAvdb')" :disabled="fb.isLoading('saveAvdb')" @click="onSaveAvdb">
              {{ fb.btnText('saveAvdb', '保存并测试登录') }}
            </button>
            <button
              v-if="avdbConfig?.configured"
              type="button"
              class="btn ghost sm"
              :class="fb.btnClass('syncAvdb')"
              :disabled="fb.isLoading('syncAvdb')"
              @click="onSyncAvdb"
            >
              {{ fb.btnText('syncAvdb', '立即同步') }}
            </button>
            <RouterLink to="/subscriptions" class="btn ghost sm">打开订阅中心</RouterLink>
          </div>
        </div>
        <details class="module-help-foot">
          <summary>AVDB 联动说明（点开查看）</summary>
          <ul>
            <li>通过 FastAPI HTTP 接口对接 AVDB（不直连数据库），自动与 AV 基本盘交叉查重。</li>
            <li>仅作用于 AV 独立域，与常规/午夜影视及 MoviePilot 彻底物理隔离。</li>
          </ul>
        </details>
      </div>
    </div>

    <!-- 第二行：Trakt + TMDB（#13 1:1 复原旧版详细 TMDB 刮削状态与进度条） -->
    <div v-if="showSec('trakt') || showSec('tmdb')" :class="!props.section ? 'bento-2' : ''">
      <div v-if="showSec('trakt')" class="card">
        <div v-if="traktAuth.active" class="oauth-box">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
            <div>
              <div class="note">1. 打开授权页面并输入下方 8 位激活码（剩余 {{ traktAuth.remainingSec }} 秒）：</div>
              <div style="display:flex;align-items:center;gap:10px;margin:6px 0">
                <code class="oauth-code">{{ traktAuth.user_code }}</code>
                <button type="button" class="btn ghost sm" @click="copyCode(traktAuth.user_code)">复制激活码</button>
                <a :href="traktAuth.verification_url" target="_blank" rel="noopener" class="btn sm">前往 Trakt 激活 ↗</a>
              </div>
              <div class="note">{{ traktAuth.statusText }}</div>
            </div>
            <div v-if="traktAuth.qr_svg" class="qr-box" v-html="traktAuth.qr_svg" />
          </div>
        </div>

        <div style="display:flex;flex-direction:column;gap:8px;margin-bottom:10px">
          <div style="display:flex;gap:14px;flex-wrap:wrap;font-size:12.5px">
            <label style="display:flex;align-items:center;gap:5px;cursor:pointer">
              <input v-model="traktForm.auto_sync" type="checkbox" />
              <span>定时自动增量同步（每天一次）</span>
            </label>
            <label style="display:flex;align-items:center;gap:5px;cursor:pointer">
              <input v-model="traktForm.writeback_enabled" type="checkbox" />
              <span>静默双向回写</span>
            </label>
            <label style="display:flex;align-items:center;gap:5px;cursor:pointer">
              <input v-model="traktForm.sync_lists" type="checkbox" />
              <span>同步我的片单</span>
            </label>
          </div>
          <div class="note">
            状态：
            <strong :style="{ color: traktAuthorized ? 'var(--green)' : 'var(--muted)' }">
              {{ traktAuthorized ? `已授权 @${traktStatus?.username || 'Trakt'}` : traktConfigured ? '待授权' : '未连接' }}
            </strong>
            <span v-if="traktStatus?.last_sync_at"> · 上次同步：{{ String(traktStatus.last_sync_at).replace('T', ' ').slice(0, 16) }}</span>
          </div>

          <!-- Trakt 实时同步进度详情与上次汇总（#10） -->
          <div v-if="traktSyncRunning" class="trakt-prog-box running">
            ⏳ Trakt 双向同步进行中
            <span v-if="traktStatus?.sync_state?.stage"> · {{ traktStatus.sync_state.stage }}</span>
            <span> · 已用时 {{ traktSyncElapsed }} 秒…</span>
          </div>
          <div v-else-if="traktLastResult && (traktLastResult.ok || traktLastResult.error)" class="trakt-prog-box" :class="traktLastResult.ok ? 'ok' : 'err'">
            <template v-if="traktLastResult.ok">
              ✓ 最近同步结果：新增作品 {{ traktLastResult.works_created || 0 }} · 单集已看 +{{ traktLastResult.episodes_played_synced || 0 }} · 推出收藏 {{ traktLastResult.collection_pushed || 0 }} · 推出评分 {{ traktLastResult.ratings_pushed || 0 }}
            </template>
            <template v-else>
              ✕ 最近同步异常：{{ traktLastResult.error }}
            </template>
          </div>
        </div>

        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <button
            v-if="!traktAuthorized"
            type="button"
            class="btn sm"
            :disabled="traktAuth.starting"
            @click="onStartTraktDeviceAuth"
          >
            {{ traktAuth.starting ? '获取激活码…' : '一键授权 Trakt' }}
          </button>
          <button
            v-if="traktAuthorized"
            type="button"
            class="btn sm"
            :class="fb.btnClass('syncTrakt')"
            :disabled="traktSyncRunning || fb.isLoading('syncTrakt')"
            data-tip="双向同步：拉取 Trakt 历史/逐集/想看/评分，并推出 VL 差集（AV 域零同步）"
            @click="onSyncTrakt"
          >
            {{ traktSyncRunning ? `同步中 (${traktSyncElapsed}s)…` : fb.btnText('syncTrakt', '立即同步') }}
          </button>
          <button
            type="button"
            class="btn ghost sm"
            :class="fb.btnClass('saveTrakt')"
            :disabled="fb.isLoading('saveTrakt')"
            @click="onSaveTraktOptions"
          >
            {{ fb.btnText('saveTrakt', '保存策略') }}
          </button>
          <button type="button" class="btn ghost sm" @click="showTraktAdv = !showTraktAdv">
            {{ showTraktAdv ? '收起自填凭据' : '高级：自填 Client ID' }}
          </button>
          <button v-if="traktAuthorized" type="button" class="btn danger sm" @click="onDisconnectTrakt">解绑</button>
        </div>

        <div v-if="showTraktAdv" style="margin-top:10px;padding-top:10px;border-top:1px solid var(--border);display:flex;flex-direction:column;gap:8px">
          <div class="note">默认已使用内置应用凭据，仅在需更换个人 Trakt App 时填写：</div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
            <input v-model="traktForm.client_id" class="input" placeholder="自定义 Client ID" />
            <input v-model="traktForm.client_secret" type="password" class="input" placeholder="自定义 Client Secret" />
          </div>
        </div>

        <details class="module-help-foot">
          <summary>Trakt 授权步骤与隔离说明（点开查看）</summary>
          <ol>
            <li>点「一键授权」后扫码或打开授权页，输入页面显示的 8 位码确认即可，无需自建应用或填密钥。</li>
            <li>授权完成后自动双向同步常规与午夜影视的历史、逐集、想看、评分与片单；AV 独立域永久禁止上传或同步至 Trakt。</li>
          </ol>
        </details>
      </div>

      <!-- #13 TMDB 自动刮削补全：1:1 复原旧版详细统计、实时进度条与中文原因胶囊 -->
      <div v-if="showSec('tmdb')" class="card">
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">
          <input
            v-model="tmdbKey"
            type="password"
            class="input"
            :placeholder="tmdbConfigured ? '已配置 TMDB API Key（输入新值即可替换，保存后不回显明文）' : '输入 TMDB API Key（加密保存）'"
            style="flex:1;min-width:200px"
          />
          <button
            type="button"
            class="btn ghost sm"
            :class="fb.btnClass('saveTmdb')"
            :disabled="fb.isLoading('saveTmdb')"
            @click="onSaveTmdb"
          >
            {{ fb.btnText('saveTmdb', '保存密钥') }}
          </button>
          <button
            type="button"
            class="btn sm"
            :class="fb.btnClass('enrichTmdb')"
            :disabled="tmdbRunning || fb.isLoading('enrichTmdb')"
            @click="onTriggerTmdbEnrich"
          >
            {{
              tmdbRunning
                ? '自动补全中…'
                : fb.btnText('enrichTmdb', `立即补全全部（剩余 ${tmdbStatus?.remaining ?? 0} 部）`)
            }}
          </button>
        </div>

        <div v-if="tmdbStatus" class="tmdb-stat-box">
          <div style="font-size:12.5px;color:var(--text2);line-height:1.68">
            未补全 <strong style="color:var(--text)">{{ tmdbStatus.remaining ?? 0 }}</strong> 部
            （缺 TMDB <strong>{{ tmdbStatus.no_tmdb_id ?? 0 }}</strong> 部：有 IMDb {{ tmdbStatus.no_tmdb_with_imdb ?? 0 }} 部；真缺 {{ tmdbStatus.no_tmdb_no_imdb ?? 0 }} 部 ·
            缺评分 {{ tmdbStatus.no_rating ?? 0 }} · 缺简介 {{ tmdbStatus.no_overview ?? 0 }} · 缺海报 {{ tmdbStatus.no_poster ?? 0 }}）
          </div>

          <div v-if="tmdbRunning" style="margin-top:8px">
            <div class="note" style="color:#93c5fd">
              自动补全中 <strong>{{ tmdbPercent }}%</strong>：已检查 {{ tmdbStatus.state?.checked ?? 0 }}/{{ tmdbStatus.state?.total ?? tmdbStatus.remaining ?? 0 }} 部，已补好 {{ tmdbStatus.state?.enriched ?? 0 }} 部，剩余 {{ tmdbStatus.remaining ?? 0 }} 部
            </div>
            <div class="tmdb-prog-track"><i :style="{ width: `${Math.min(100, tmdbPercent)}%` }" /></div>
          </div>
          <div v-else-if="tmdbFinishedText" class="note" style="margin-top:6px">
            上次补全本轮结束（{{ tmdbFinishedText }}）：检查 {{ tmdbStatus.state?.checked ?? 0 }} 部，补好 {{ tmdbStatus.state?.enriched ?? 0 }} 部
          </div>

          <div v-if="tmdbReasonsList.length && (tmdbStatus.remaining ?? 0) > 0" style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:8px">
            <span class="note">补不上原因（后台自动退避重试）：</span>
            <span v-for="r in tmdbReasonsList" :key="r.key" class="pill">
              {{ r.label }} <strong>{{ r.count }}</strong> 部
            </span>
          </div>
          <div v-if="tmdbStatus.configured === false" class="note" style="color:var(--amber);margin-top:6px">
            未配置 TMDB 接口密钥，自动补全未开启
          </div>
        </div>

        <details class="module-help-foot">
          <summary>TMDB 自动刮削补全说明（点开查看）</summary>
          <ul>
            <li>后台自动补全常规与午夜影视缺失的 TMDB ID、评分、中文简介、演职员与高清海报（已严格排除 AV 独立域，AV 零请求 TMDB）。</li>
            <li>暂无数据自动退避 7 天重试，网络抖动失败 1 小时自动重试。</li>
          </ul>
        </details>
      </div>
    </div>

    <!-- AI 2.0 多模型服务商 + ChatGPT 设备码托管 + 脱敏反馈看板（P2A） -->
    <div v-if="showSec('gemini')" class="card" :style="!props.section ? 'margin-top:14px' : ''">
      <div style="display:flex;flex-direction:column;gap:12px">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <div>
            <strong style="font-size:15px">AI 2.0 多模型网关 & ChatGPT 设备码托管</strong>
            <div class="note" style="margin-top:2px">
              所有密钥与 OAuth 令牌均经 Fernet 加密存于 NAS，Web 与 Vela 播放器共享同一套零密钥模型列表
            </div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
            <span class="pill" :class="aiProviders.some((p) => p.status === 'ready') || geminiStatus?.ready ? 'green' : ''">
              {{ aiProviders.length ? `已托管 ${aiProviders.length} 个服务商` : geminiStatus?.ready ? 'Gemini 已就绪' : '未配置' }}
            </span>
            <button type="button" class="btn sm" :disabled="chatgptAuth.starting" @click="onStartChatgptOAuth">
              {{ chatgptAuth.starting ? '获取设备码…' : 'ChatGPT 设备码授权' }}
            </button>
            <button type="button" class="btn ghost sm" @click="showAddProvider = !showAddProvider">
              {{ showAddProvider ? '收起添加' : '+ 添加模型服务商' }}
            </button>
          </div>
        </div>

        <!-- ChatGPT 设备码 OAuth 授权框（MoviePilot / Codex CLI 同款） -->
        <div v-if="chatgptAuth.active" class="oauth-box">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
            <div>
              <div class="note">
                1. 点击右侧链接登录 ChatGPT 账号并输入下方设备码（剩余 {{ chatgptAuth.remainingSec }} 秒）：
              </div>
              <div style="display:flex;align-items:center;gap:10px;margin:6px 0;flex-wrap:wrap">
                <code class="oauth-code">{{ chatgptAuth.user_code }}</code>
                <button type="button" class="btn ghost sm" @click="copyCode(chatgptAuth.user_code)">复制设备码</button>
                <a :href="chatgptAuth.verification_url" target="_blank" rel="noopener" class="btn sm">前往 OpenAI 授权 ↗</a>
                <button type="button" class="btn ghost sm" @click="onCancelChatgptOAuth">取消</button>
              </div>
              <div class="note">{{ chatgptAuth.statusText }}</div>
            </div>
          </div>
        </div>

        <!-- 新增多模型服务商表单 -->
        <div v-if="showAddProvider" class="tmdb-stat-box" style="display:flex;flex-direction:column;gap:8px">
          <div style="font-size:13px;font-weight:600">添加新的 AI 服务商（Gemini / OpenAI / DeepSeek / Claude / 兼容中转）</div>
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:8px">
            <select v-model="newProvider.vendor" class="select" @change="onVendorChange">
              <option value="gemini">Google Gemini</option>
              <option value="openai">OpenAI 官方</option>
              <option value="deepseek">DeepSeek</option>
              <option value="claude">Anthropic Claude</option>
              <option value="openai_compat">OpenAI 兼容中转 / 本地 Ollama</option>
            </select>
            <input v-model="newProvider.label" class="input" placeholder="显示名称（如 DeepSeek 极速）" />
            <input v-model="newProvider.model" class="input" placeholder="模型 ID（如 gpt-4o-mini）" />
          </div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
            <input v-model="newProvider.api_key" type="password" class="input" placeholder="API Key（加密保存，绝不回显）" />
            <input v-model="newProvider.base_url" class="input" placeholder="Base URL（兼容中转必填，官方可留默认）" />
          </div>
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
            <div style="display:flex;gap:14px;font-size:12.5px;flex-wrap:wrap">
              <label style="display:flex;align-items:center;gap:5px;cursor:pointer">
                <input v-model="newProvider.is_default" type="checkbox" />
                <span>设为默认模型</span>
              </label>
              <label style="display:flex;align-items:center;gap:5px;cursor:pointer">
                <input v-model="newProvider.supports_translate" type="checkbox" />
                <span>用于字幕翻译</span>
              </label>
            </div>
            <button type="button" class="btn sm" :class="fb.btnClass('addAiProv')" :disabled="fb.isLoading('addAiProv')" @click="onAddAiProvider">
              {{ fb.btnText('addAiProv', '加密保存服务商') }}
            </button>
          </div>
        </div>

        <!-- 已配置服务商列表 -->
        <div v-if="aiProviders.length" style="display:flex;flex-direction:column;gap:8px">
          <div
            v-for="p in aiProviders"
            :key="p.id"
            class="tmdb-stat-box"
            style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap"
          >
            <div style="min-width:0;flex:1">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                <strong>{{ p.label }}</strong>
                <span class="pill blue">{{ p.vendor }}</span>
                <span class="pill">{{ p.model }}</span>
                <span v-if="p.is_default" class="pill green">默认</span>
                <span class="pill" :class="p.status === 'ready' ? 'green' : 'amber'">{{ p.status }}</span>
                <span v-if="p.last_latency_ms" class="note">{{ p.last_latency_ms }} ms</span>
              </div>
              <div v-if="p.last_error" class="note" style="color:#fca5a5;margin-top:3px">
                最近异常：{{ p.last_error }}
              </div>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              <button type="button" class="btn ghost sm" @click="onTestAiProvider(p)">测试</button>
              <button v-if="!p.is_default" type="button" class="btn ghost sm" @click="onSetDefaultAiProvider(p)">设为默认</button>
              <button v-if="p.id !== 'gemini-default'" type="button" class="btn danger sm" @click="onDeleteAiProvider(p)">删除</button>
            </div>
          </div>
        </div>

        <!-- P2B AI 安全媒体根路径与动作审计日志 -->
        <details class="module-help-foot">
          <summary>AI 安全边界：L2 NAS 媒体根路径白名单与动作审计日志（{{ aiActionLogs.length }} 条）</summary>
          <div style="display:flex;flex-direction:column;gap:8px;margin-top:8px">
            <div class="note">仅允许 AI 在下方显式登记的目录内移动/归集文件（每行一个绝对路径，严禁物理删除源文件）：</div>
            <textarea
              v-model="mediaRootsText"
              class="input"
              rows="2"
              placeholder="/media/movies&#10;/media/tv"
            />
            <div>
              <button type="button" class="btn sm" :class="fb.btnClass('saveRoots')" :disabled="fb.isLoading('saveRoots')" @click="onSaveMediaRoots">
                {{ fb.btnText('saveRoots', '保存媒体根路径白名单') }}
              </button>
            </div>
            <div v-if="aiActionLogs.length" style="display:flex;flex-direction:column;gap:6px;margin-top:4px">
              <div
                v-for="a in aiActionLogs.slice(0, 10)"
                :key="a.action_id"
                class="tmdb-stat-box"
                style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap"
              >
                <div style="font-size:12.5px">
                  <span class="pill" :class="a.risk_level === 'L2' ? 'amber' : 'blue'">{{ a.risk_level }}</span>
                  <strong style="margin-left:6px">{{ a.title }}</strong>
                  <span class="pill" style="margin-left:6px">{{ a.status }}</span>
                </div>
                <button
                  v-if="a.status === 'applied' && a.reversible"
                  type="button"
                  class="btn ghost sm"
                  @click="onRollbackAuditAction(a.action_id)"
                >
                  撤销
                </button>
              </div>
            </div>
          </div>
        </details>

        <!-- 兼容旧版 Gemini 快捷配置折叠卡 -->
        <details class="module-help-foot" :open="!aiProviders.length">
          <summary>Gemini 默认快捷配置（兼容旧版入口，点开展开/收起）</summary>
          <div style="display:flex;flex-direction:column;gap:10px;margin-top:10px">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
              <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">
                <input v-model="geminiForm.enabled" type="checkbox" />
                <span><strong>启用默认 Gemini 配置</strong></span>
              </label>
              <span class="pill" :class="geminiStatus?.ready ? 'green' : geminiStatus?.configured ? 'amber' : ''">
                {{
                  geminiStatus?.ready
                    ? `● 已就绪 · ${geminiStatus.model}`
                    : geminiStatus?.configured
                      ? '已配置（已停用）'
                      : '未配置'
                }}
              </span>
            </div>

            <div style="display:flex;gap:8px;flex-wrap:wrap">
              <input
                v-model="geminiForm.api_key"
                type="password"
                class="input"
                style="flex:1;min-width:220px"
                :placeholder="
                  geminiStatus?.configured
                    ? `已加密保存（来源：${geminiStatus.key_source === 'env' ? '环境变量' : '页面配置'}，留空不修改）`
                    : '输入 Google AI Studio 的 Gemini API Key（AIza...）'
                "
              />
              <button
                v-if="geminiStatus?.configured && geminiStatus?.key_source === 'page'"
                type="button"
                class="btn ghost sm"
                @click="onClearGeminiKey"
              >
                清除密钥
              </button>
            </div>

            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px">
              <select v-model="geminiForm.model" class="select">
                <option v-for="m in geminiPresetModels" :key="m.id" :value="m.id">{{ m.label }}</option>
                <option value="__custom__">自定义模型名称…</option>
              </select>
              <input
                v-if="geminiForm.model === '__custom__'"
                v-model="geminiForm.custom_model"
                class="input"
                placeholder="输入模型 ID（如 gemini-2.5-flash）"
              />
              <input
                v-model="geminiForm.base_url"
                class="input"
                placeholder="可选 Base URL（留空默认官方 generativelanguage.googleapis.com）"
              />
            </div>

            <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
              <button
                type="button"
                class="btn sm"
                :class="fb.btnClass('saveGemini')"
                :disabled="fb.isLoading('saveGemini')"
                @click="onSaveGemini"
              >
                {{ fb.btnText('saveGemini', '保存配置') }}
              </button>
              <button
                type="button"
                class="btn ghost sm"
                :class="fb.btnClass('testGemini')"
                :disabled="fb.isLoading('testGemini')"
                @click="onTestGemini"
              >
                {{ fb.btnText('testGemini', '测试连通性') }}
              </button>
              <span
                v-if="geminiTestMsg"
                class="note"
                :style="{ color: geminiTestOk === true ? '#6ee7b7' : geminiTestOk === false ? '#fca5a5' : '' }"
              >
                {{ geminiTestMsg }}
              </span>
            </div>
          </div>
        </details>
      </div>
    </div>

    <!-- 脱敏反馈工单统计看板 + 可选 Notion 同步 + F-50 共创轻公告 -->
    <div v-if="showSec('gemini')" class="card" style="margin-top:14px">
      <div style="display:flex;flex-direction:column;gap:10px">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <div>
            <strong style="font-size:15px">脱敏反馈工单统计 & F-50 共创公告</strong>
            <div class="note" style="margin-top:2px">
              来自 VL Web 与 Vela 播放器的脱敏建议/Bug 自动归并统计热度，可选双写至 Notion 开发者看板
            </div>
          </div>
          <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
            <span v-if="feedbackSummary" class="pill blue">工单 {{ feedbackSummary.total ?? 0 }}</span>
            <span v-if="feedbackSummary" class="pill gold">总热度 {{ feedbackSummary.total_votes ?? 0 }} 票</span>
            <select v-model="feedbackStatusFilter" class="select" style="height:30px;font-size:12px" @change="reloadFeedbackTickets">
              <option value="">全部状态</option>
              <option value="new">待处理 (new)</option>
              <option value="planned">已规划 (planned)</option>
              <option value="in_progress">开发中 (in_progress)</option>
              <option value="done">已完成 (done)</option>
              <option value="wontfix">暂不处理 (wontfix)</option>
            </select>
            <button type="button" class="btn ghost sm" @click="reloadFeedbackTickets">刷新</button>
          </div>
        </div>

        <div v-if="!feedbackTickets.length" class="note" style="padding:8px 0">
          暂无脱敏反馈工单（在 AI 助手中点击「提建议 / 报 Bug」或直接对话提需求即可生成）
        </div>
        <div v-else style="display:flex;flex-direction:column;gap:7px">
          <div
            v-for="t in feedbackTickets"
            :key="t.ticket_id"
            class="tmdb-stat-box"
            style="display:flex;align-items:flex-start;justify-content:space-between;gap:10px;flex-wrap:wrap"
          >
            <div style="min-width:0;flex:1">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                <span class="pill" :class="t.kind === 'bug' ? 'pink' : 'blue'">{{ t.kind }}</span>
                <strong style="font-size:13px">{{ t.title }}</strong>
                <span class="pill gold">🔥 {{ t.votes_count }} 票</span>
                <span class="pill">{{ t.client }}</span>
                <span v-if="t.notion_page_id" class="pill green">Notion 已同步</span>
              </div>
              <div v-if="t.description" class="note" style="margin-top:4px;line-height:1.45">
                {{ t.description }}
              </div>
            </div>
            <select
              :value="t.status"
              class="select"
              style="height:28px;font-size:12px"
              @change="onChangeTicketStatus(t, ($event.target as HTMLSelectElement).value)"
            >
              <option value="new">待处理</option>
              <option value="planned">已规划</option>
              <option value="in_progress">开发中</option>
              <option value="done">已完成</option>
              <option value="wontfix">暂不处理</option>
            </select>
          </div>
        </div>

        <!-- 可选 Notion 开发者看板配置 -->
        <details class="module-help-foot">
          <summary>可选：Notion 开发者统计看板双写配置（{{ notionForm.configured ? '已配置' : '未启用' }}）</summary>
          <div style="display:flex;flex-direction:column;gap:8px;margin-top:8px">
            <label style="display:flex;align-items:center;gap:6px;font-size:12.5px;cursor:pointer">
              <input v-model="notionForm.enabled" type="checkbox" />
              <span>收到新脱敏工单时异步双写至 Notion 数据库</span>
            </label>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
              <input
                v-model="notionForm.api_token"
                type="password"
                class="input"
                :placeholder="notionForm.configured ? 'Notion Token 已加密保存（留空不修改）' : 'Notion Integration Token (ntn_...)'"
              />
              <input v-model="notionForm.database_id" class="input" placeholder="Notion Database ID" />
            </div>
            <div>
              <button type="button" class="btn sm" :class="fb.btnClass('saveNotion')" :disabled="fb.isLoading('saveNotion')" @click="onSaveNotionCfg">
                {{ fb.btnText('saveNotion', '保存 Notion 配置') }}
              </button>
            </div>
          </div>
        </details>

        <!-- F-50 共创轻公告编辑器 -->
        <details class="module-help-foot">
          <summary>F-50 共创轻公告配置（同步下发给 Vela 设置页轻条）</summary>
          <div style="display:flex;flex-direction:column;gap:8px;margin-top:8px">
            <input v-model="annForm.title" class="input" placeholder="公告标题（如 v1.6 共创提案投票中）" />
            <input v-model="annForm.summary" class="input" placeholder="一句话摘要" />
            <input v-model="annForm.vote_url" class="input" placeholder="可选：外部投票页链接（https://...）" />
            <div>
              <button type="button" class="btn sm" :class="fb.btnClass('saveAnn')" :disabled="fb.isLoading('saveAnn')" @click="onSaveAnnouncements">
                {{ fb.btnText('saveAnn', '发布 F-50 轻公告') }}
              </button>
            </div>
          </div>
        </details>
      </div>
    </div>
  </div>
</template>

<style scoped>
.trakt-prog-box {
  padding: 0;
  border-radius: 0;
  font-size: 12px;
  border: none;
  background: transparent;
  color: var(--text2);
}
.trakt-prog-box.running {
  border: none;
  background: transparent;
  color: #bfdbfe;
}
.trakt-prog-box.ok {
  border: none;
  background: transparent;
  color: #a7f3d0;
}
.trakt-prog-box.err {
  border: none;
  background: transparent;
  color: #fca5a5;
}
.oauth-box {
  padding: 12px 14px;
  border-radius: 10px;
  background: rgba(59, 130, 246, 0.1);
  border: 1px solid rgba(96, 165, 250, 0.45);
  margin-bottom: 12px;
}
.oauth-code {
  font-size: 20px;
  font-weight: 800;
  letter-spacing: 3px;
  padding: 4px 12px;
  border-radius: 8px;
  background: rgba(0, 0, 0, 0.4);
  color: #93c5fd;
}
.qr-box {
  width: 96px;
  height: 96px;
  border-radius: 8px;
  overflow: hidden;
  background: #fff;
  padding: 4px;
  flex-shrink: 0;
}
.qr-box :deep(svg) {
  width: 100%;
  height: 100%;
  display: block;
}
.tmdb-stat-box {
  padding: 10px 13px;
  border-radius: 10px;
  background: var(--bg-elev);
  border: 1px solid var(--border);
}
.tmdb-prog-track {
  height: 6px;
  border-radius: 3px;
  background: rgba(255, 255, 255, 0.08);
  overflow: hidden;
  margin-top: 6px;
}
.tmdb-prog-track i {
  display: block;
  height: 100%;
  border-radius: 3px;
  background: linear-gradient(90deg, #3b82f6, #60a5fa);
  transition: width 0.3s ease;
}
</style>
