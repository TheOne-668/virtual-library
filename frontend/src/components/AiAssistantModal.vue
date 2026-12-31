<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { vlApi } from '../api/client'
import { useAppStore } from '../stores/app'
import type {
  AiActionCard,
  AiPickItem,
  AiPublicProvider,
  AiRecommendResponse,
  AiSemanticSearchResponse,
  FeedbackCardDraft,
} from '../types/vl'
import { thumbUrl } from '../utils/poster'

const props = defineProps<{
  open: boolean
  initialTab?: 'chat' | 'recommend' | 'semantic'
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'apply-semantic', payload: AiSemanticSearchResponse): void
}>()

const store = useAppStore()
const activeTab = ref<'chat' | 'recommend' | 'semantic'>('chat')

// P2A 多模型服务商列表（零密钥公开视图）
const publicProviders = ref<AiPublicProvider[]>([])
const selectedProviderId = ref('')
const currentProvider = computed(
  () => publicProviders.value.find((p) => p.id === selectedProviderId.value) || publicProviders.value[0] || null,
)

async function loadPublicProviders() {
  try {
    const res = await vlApi.listPublicAiProviders()
    const list = (res?.providers || []).filter((p: any) => p && p.status !== 'disabled')
    publicProviders.value = list
    if (!selectedProviderId.value || !list.some((p: any) => p.id === selectedProviderId.value)) {
      const def = list.find((p: any) => p.is_default) || list[0]
      selectedProviderId.value = def ? def.id : ''
    }
  } catch {
    // 忽略降级
  }
}

watch(
  () => props.open,
  (v) => {
    if (v) {
      if (props.initialTab) activeTab.value = props.initialTab
      void loadPublicProviders()
    } else {
      stopChatStream()
    }
  },
)

const isMidnight = computed(() => store.currentSpace === 'midnight')
const isAv = computed(() => store.currentSpace === 'av')
const spaceLabel = computed(() => (isAv.value ? 'AV 独立空间' : isMidnight.value ? '午夜影视空间' : '常规影视空间'))
const spaceBadgeClass = computed(() => (isAv.value ? 'pink' : isMidnight.value ? 'purple' : 'blue'))

// --- Tab 0：自由聊片（多轮 SSE 流式对话 + 关联库内影片卡片 + 脱敏反馈卡） ---
interface ChatFeedbackState {
  kind: string
  title: string
  description: string
  redactedFields: string[]
  previewOpen: boolean
  previewLoading: boolean
  previewData: { title: string; description: string; space_hint: string; redacted_fields: string[] } | null
  submitting: boolean
  submitted: boolean
  submittedMsg: string
}

interface ChatActionState {
  card: AiActionCard
  status: string
  busy: boolean
  jobId: string
  progressPct: number
  resultMsg: string
}

interface ChatTurn {
  id: number
  role: 'user' | 'assistant'
  content: string
  streaming?: boolean
  modelLabel?: string
  picks?: AiPickItem[]
  followups?: string[]
  action?: ChatActionState | null
  feedback?: ChatFeedbackState | null
}
const chatMessages = ref<ChatTurn[]>([])
const chatInput = ref('')
const chatLoading = ref(false)
const chatErr = ref('')
const chatListRef = ref<HTMLDivElement | null>(null)
let chatAbortCtrl: AbortController | null = null

// 手动脱敏反馈弹窗条
const manualFeedbackOpen = ref(false)
const manualFb = reactive<ChatFeedbackState>({
  kind: 'feature',
  title: '',
  description: '',
  redactedFields: [],
  previewOpen: false,
  previewLoading: false,
  previewData: null,
  submitting: false,
  submitted: false,
  submittedMsg: '',
})

function buildFeedbackState(card: FeedbackCardDraft): ChatFeedbackState {
  return {
    kind: card.kind || 'feature',
    title: card.title || '',
    description: card.description || '',
    redactedFields: Array.isArray(card.redacted_fields) ? card.redacted_fields : [],
    previewOpen: false,
    previewLoading: false,
    previewData: null,
    submitting: false,
    submitted: false,
    submittedMsg: '',
  }
}

function openManualFeedback() {
  manualFeedbackOpen.value = !manualFeedbackOpen.value
  if (manualFeedbackOpen.value) {
    manualFb.submitted = false
    manualFb.submittedMsg = ''
    manualFb.previewOpen = false
    manualFb.previewData = null
  }
}

async function previewFeedbackCard(fbState: ChatFeedbackState) {
  if (!fbState.title.trim()) {
    store.toast('请先填写标题再预览脱敏数据', 'error')
    return
  }
  fbState.previewLoading = true
  try {
    const res = await vlApi.previewFeedback({
      kind: fbState.kind,
      title: fbState.title,
      description: fbState.description,
      space: store.currentSpace,
    })
    fbState.previewData = {
      title: res.sanitized.title,
      description: res.sanitized.description,
      space_hint: res.sanitized.space_hint,
      redacted_fields: res.redacted_fields || [],
    }
    fbState.redactedFields = res.redacted_fields || []
    fbState.previewOpen = true
  } catch (err: any) {
    store.toast(err?.message || '脱敏预览失败', 'error')
  } finally {
    fbState.previewLoading = false
  }
}

async function submitFeedbackCard(fbState: ChatFeedbackState) {
  if (!fbState.title.trim()) {
    store.toast('请填写反馈标题', 'error')
    return
  }
  fbState.submitting = true
  try {
    const res = await vlApi.submitFeedback({
      kind: fbState.kind,
      title: fbState.title,
      description: fbState.description,
      client: 'vl_web',
      app_version: store.dashboard?.version || '3.6.2',
      space: store.currentSpace,
    })
    fbState.submitted = true
    const ticket = res?.ticket || {}
    fbState.submittedMsg = res?.merged
      ? `已归并到同类工单（当前热度 ${ticket.votes_count || 2} 票）`
      : `已提交工单 #${String(ticket.ticket_id || '').slice(0, 12)}${ticket.notion_page_id ? ' · 已同步 Notion' : ''}`
    store.toast(fbState.submittedMsg)
  } catch (err: any) {
    store.toast(err?.message || '提交反馈失败', 'error')
  } finally {
    fbState.submitting = false
  }
}

async function confirmActionCard(st: ChatActionState) {
  if (st.busy || st.status !== 'pending') return
  if (st.card.risk_level === 'L2') {
    if (!window.confirm(`L2 高危操作确认：确定执行「${st.card.title}」吗？（不会物理删除源文件，支持一键回滚）`)) {
      return
    }
  }
  st.busy = true
  try {
    const res = await vlApi.confirmAiAction(st.card.action_id, store.currentSpace)
    if (res?.job_id) {
      st.jobId = String(res.job_id)
      st.status = 'running'
      st.resultMsg = res.message || '后台任务运行中…'
      const timer = setInterval(async () => {
        try {
          const j = await vlApi.getAiJob(st.jobId)
          st.progressPct = Number(j.progress_pct || 0)
          st.resultMsg = j.message || `进度 ${st.progressPct}%`
          if (j.status === 'completed' || j.status === 'failed') {
            clearInterval(timer)
            st.status = j.status === 'completed' ? 'applied' : 'failed'
            st.busy = false
            void store.loadDashboard()
          }
        } catch {
          clearInterval(timer)
          st.busy = false
        }
      }, 1000)
      return
    }
    st.status = 'applied'
    st.resultMsg = res?.message || '已执行完成（支持一键撤销）'
    store.toast(`已执行：${st.card.title}`)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '执行动作失败', 'error')
  } finally {
    if (st.status !== 'running') st.busy = false
  }
}

async function rollbackActionCard(st: ChatActionState) {
  if (st.busy || st.status !== 'applied') return
  st.busy = true
  try {
    await vlApi.rollbackAiAction(st.card.action_id)
    st.status = 'rolled_back'
    st.resultMsg = '已完整撤销本次操作'
    store.toast(`已撤销：${st.card.title}`)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '撤销失败', 'error')
  } finally {
    st.busy = false
  }
}

function stopChatStream() {
  if (chatAbortCtrl) {
    chatAbortCtrl.abort()
    chatAbortCtrl = null
  }
  chatLoading.value = false
  for (const m of chatMessages.value) {
    if (m.streaming) m.streaming = false
  }
}

onBeforeUnmount(() => {
  stopChatStream()
})

const CHAT_STARTERS = computed(() =>
  isAv.value
    ? [
        '按我收藏和打高分的偏好，从 AV 库里推荐几部中字未看作品',
        '帮我盘点下库里有哪些无码破解或高分日系 AV 值得先看',
        '帮我找找主播直播或探花约拍里收藏较多的系列合集',
      ]
    : isMidnight.value
      ? [
          '根据我午夜库的收藏，推荐几部氛围感最好的电影聊聊',
          '帮我盘点下库里评分最高、但我还没看过的艺术情色片',
          '今晚想看部慢节奏、摄影很美的外语片，有什么建议？',
        ]
      : [
          '按我给过 8 分以上的口味，今晚推荐一部我库里还没看的电影',
          '帮我聊聊我库里最值得二刷的科幻或悬疑佳作',
          '最近有什么口碑很稳、两小时内能看完的好电影？',
        ],
)

function scrollChatBottom() {
  void nextTick(() => {
    const el = chatListRef.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

function clearChat() {
  stopChatStream()
  chatMessages.value = []
  chatErr.value = ''
}

async function sendChat(customText?: string) {
  const txt = (customText ?? chatInput.value).trim()
  if (!txt || chatLoading.value) return
  if (!customText) chatInput.value = ''
  chatErr.value = ''
  chatMessages.value.push({
    id: Date.now() + Math.random(),
    role: 'user',
    content: txt,
  })
  const payloadMsgs = chatMessages.value.slice(-14).map((m) => ({
    role: m.role,
    content: m.content,
  }))
  const assistantTurn: ChatTurn = reactive({
    id: Date.now() + Math.random() + 1,
    role: 'assistant',
    content: '',
    streaming: true,
    picks: [],
    followups: [],
    feedback: null,
  })
  chatMessages.value.push(assistantTurn)
  scrollChatBottom()

  chatLoading.value = true
  chatAbortCtrl = new AbortController()
  try {
    await vlApi.aiChatStream(store.currentSpace, payloadMsgs, {
      providerId: selectedProviderId.value || undefined,
      signal: chatAbortCtrl.signal,
      onDelta: (delta) => {
        assistantTurn.content += delta
        scrollChatBottom()
      },
      onPicks: (picks) => {
        assistantTurn.picks = picks
        scrollChatBottom()
      },
      onActionCard: (card) => {
        assistantTurn.action = {
          card,
          status: card.status || 'pending',
          busy: false,
          jobId: '',
          progressPct: 0,
          resultMsg: '',
        }
        scrollChatBottom()
      },
      onFeedbackCard: (card) => {
        assistantTurn.feedback = buildFeedbackState(card)
        scrollChatBottom()
      },
      onDone: (meta) => {
        assistantTurn.streaming = false
        if (Array.isArray(meta?.followups)) assistantTurn.followups = meta.followups
        if (meta?.model) assistantTurn.modelLabel = String(meta.model)
        if (!assistantTurn.content.trim()) {
          assistantTurn.content = '我收到啦，可以再说说你更偏好的风格、分类或关键词吗？'
        }
        scrollChatBottom()
      },
      onError: (msg) => {
        chatErr.value = msg
      },
    })
  } catch (err: any) {
    if (err?.name === 'AbortError') {
      if (!assistantTurn.content.trim()) assistantTurn.content = '（已停止生成）'
    } else {
      chatErr.value = err?.message || '发送失败，请稍后重试'
      if (!assistantTurn.content.trim()) {
        chatMessages.value = chatMessages.value.filter((x) => x.id !== assistantTurn.id)
      }
    }
  } finally {
    assistantTurn.streaming = false
    chatLoading.value = false
    chatAbortCtrl = null
  }
}

function onChatKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
    ev.preventDefault()
    void sendChat()
  }
}

watch(
  () => store.currentSpace,
  () => {
    // 切换常规/午夜/AV 空间时重置对话与推荐上下文，严格防空间串台
    clearChat()
    recResult.value = null
    recErr.value = ''
    savedPlaylistId.value = ''
    semResult.value = null
    semErr.value = ''
  },
)

// --- Tab 1：私人选片顾问 + 一键建片单 ---
const recPrompt = ref('')
const recLimit = ref(8)
const recPlayableOnly = ref(true)
const recUnplayedOnly = ref(true)
const recLoading = ref(false)
const recResult = ref<AiRecommendResponse | null>(null)
const recErr = ref('')

const playlistName = ref('')
const savingPlaylist = ref(false)
const savedPlaylistId = ref('')
const selectedPickIds = ref<string[]>([])

const QUICK_PROMPTS = computed(() =>
  isAv.value
    ? [
        '挑几部日系 AV 里带中文字幕、还没看过的高分作品',
        '结合我收藏和高分记录，挑选风格相近的无码破解或无码流出',
        '找几部热门主播直播或探花约拍的精选合集',
        '挑几部国产传媒或网红博主里口碑不错的未看作品',
      ]
    : isMidnight.value
      ? [
          '挑几部氛围感强、摄影精致的艺术情色佳作，优先未看',
          '找节奏紧凑、剧情在线的港台或日韩午夜经典',
          '两小时内适合独处微醺欣赏的高分电影',
        ]
      : [
          '今晚想看一部节奏紧凑、两小时内的悬疑或犯罪佳片',
          '结合我给过 8 分以上的口味，推荐几部还没看的隐藏宝藏',
          '来几部 4K 高画质、适合大屏震撼视听的科幻或动作大片',
          '轻松解压、口碑不错的喜剧或治愈系电影',
        ],
)

async function runRecommend(customPrompt?: string) {
  const p = (customPrompt ?? recPrompt.value).trim()
  if (!p) {
    store.toast('请先描述你想看什么类型的作品', 'error')
    return
  }
  if (customPrompt) recPrompt.value = customPrompt
  recLoading.value = true
  recErr.value = ''
  savedPlaylistId.value = ''
  try {
    const res = (await vlApi.aiRecommend(store.currentSpace, {
      prompt: p,
      limit: recLimit.value,
      playable_only: recPlayableOnly.value,
      unplayed_only: recUnplayedOnly.value,
      provider_id: selectedProviderId.value || undefined,
    })) as AiRecommendResponse
    recResult.value = res
    selectedPickIds.value = (res.picks || []).map((x) => x.work_id)
    playlistName.value = res.suggested_playlist_name || `AI 选片 · ${p.slice(0, 12)}`
  } catch (err: any) {
    recErr.value = err?.message || 'AI 选片失败，请稍后重试'
  } finally {
    recLoading.value = false
  }
}

function togglePick(wid: string) {
  const idx = selectedPickIds.value.indexOf(wid)
  if (idx >= 0) selectedPickIds.value.splice(idx, 1)
  else selectedPickIds.value.push(wid)
}

function openPickWork(item: AiPickItem) {
  store.openWork(item.work_id)
}

async function onSaveAsPlaylist() {
  if (!selectedPickIds.value.length) {
    store.toast('请至少勾选 1 部作品', 'error')
    return
  }
  const name = playlistName.value.trim()
  if (!name) {
    store.toast('请输入片单名称', 'error')
    return
  }
  savingPlaylist.value = true
  try {
    const res = await vlApi.aiSavePlaylist(store.currentSpace, {
      name,
      description: recResult.value?.summary || `由 Gemini AI 根据「${recPrompt.value.trim()}」生成`,
      work_ids: selectedPickIds.value,
    })
    savedPlaylistId.value = res.collection_id
    store.toast(`已创建片单「${res.name}」（共 ${res.added_count} 部），将自动同步到 Vidora`)
    void store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '保存片单失败', 'error')
  } finally {
    savingPlaylist.value = false
  }
}

// --- Tab 2：自然语言语义找片 ---
const semQuery = ref('')
const semLoading = ref(false)
const semResult = ref<AiSemanticSearchResponse | null>(null)
const semErr = ref('')

const SEMANTIC_EXAMPLES = computed(() =>
  isAv.value
    ? [
        '2024 年后带中文字幕、还没看过的日系 AV',
        '无码破解分类里我收藏过但还没看的作品',
        '中文主播分类按最新入库排序',
        '已看过但我还没打分的 AV 作品',
      ]
    : [
        '2020 年后我收藏了但还没看过的日本高分剧',
        '评分 8 分以上、4K 画质、未看过的欧美电影',
        '90 年代港台经典高分电影，按公共评分排序',
        '已看过但我还没打分的作品',
      ],
)

async function runSemanticSearch(customQ?: string) {
  const q = (customQ ?? semQuery.value).trim()
  if (!q) {
    store.toast('请输入你想查找的描述', 'error')
    return
  }
  if (customQ) semQuery.value = customQ
  semLoading.value = true
  semErr.value = ''
  try {
    const res = (await vlApi.aiSemanticSearch(
      store.currentSpace,
      q,
      selectedProviderId.value || undefined,
    )) as AiSemanticSearchResponse
    semResult.value = res
  } catch (err: any) {
    semErr.value = err?.message || '语义解析失败，请稍后重试'
  } finally {
    semLoading.value = false
  }
}

function applySemantic() {
  if (!semResult.value) return
  emit('apply-semantic', semResult.value)
  emit('close')
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="ai-mask" @click.self="emit('close')">
      <div class="ai-modal">
        <div class="ai-head">
          <div style="min-width:0;flex:1">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <strong style="font-size:17px">{{ isAv ? 'AI 片库助手' : 'AI 影视助手' }}</strong>
              <span class="pill" :class="spaceBadgeClass">
                {{ spaceLabel }}
              </span>
              <select
                v-if="publicProviders.length"
                v-model="selectedProviderId"
                class="select ai-model-select"
                title="切换当前使用的 AI 模型（与 Vela 播放器共享）"
              >
                <option v-for="p in publicProviders" :key="p.id" :value="p.id">
                  {{ p.label }} · {{ p.model }}{{ p.is_default ? '（默认）' : '' }}
                </option>
              </select>
              <span v-else-if="store.dashboard?.gemini?.model" class="pill">
                {{ store.dashboard.gemini.model }}
              </span>
            </div>
            <div class="note" style="margin-top:3px">
              严格限定{{ spaceLabel }}内检索与对话，三空间零串台；支持实时流式输出与脱敏意见反馈
            </div>
          </div>
          <div style="display:flex;gap:6px;align-items:center;flex-shrink:0">
            <button type="button" class="btn ghost sm" @click="openManualFeedback">
              {{ manualFeedbackOpen ? '收起反馈' : '提建议 / 报 Bug' }}
            </button>
            <button type="button" class="btn ghost sm" @click="emit('close')">关闭</button>
          </div>
        </div>

        <!-- 手动脱敏反馈抽屉 -->
        <div v-if="manualFeedbackOpen" class="ai-fb-card" style="margin:10px 18px 0">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px">
            <strong style="font-size:13px">提交脱敏建议 / Bug 反馈给开发者</strong>
            <span class="note">自动剔除密钥、内网 IP、NAS 路径与敏感片名</span>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px">
            <select v-model="manualFb.kind" class="select" style="width:128px;height:32px;font-size:12px">
              <option value="feature">功能优化</option>
              <option value="bug">问题报错</option>
              <option value="ux">体验改进</option>
            </select>
            <input v-model="manualFb.title" class="input" style="flex:1;min-width:180px;height:32px" placeholder="一句话概括建议或问题…" />
          </div>
          <textarea
            v-model="manualFb.description"
            class="input"
            rows="2"
            placeholder="补充复现步骤或期望效果（提交前可明文自查脱敏结果）…"
          />
          <div v-if="manualFb.previewOpen && manualFb.previewData" class="ai-fb-preview">
            <div class="note" style="margin-bottom:4px">
              <strong>即将发送的脱敏数据</strong>
              <span v-if="manualFb.previewData.redacted_fields.length" style="color:#6ee7b7;margin-left:6px">
                已脱敏：{{ manualFb.previewData.redacted_fields.join('、') }}
              </span>
              <span v-else style="margin-left:6px">未检测到敏感信息</span>
            </div>
            <div>标题：{{ manualFb.previewData.title }}</div>
            <div v-if="manualFb.previewData.description">详情：{{ manualFb.previewData.description }}</div>
          </div>
          <div style="display:flex;gap:8px;align-items:center;justify-content:flex-end;margin-top:8px;flex-wrap:wrap">
            <span v-if="manualFb.submitted" class="note" style="color:#6ee7b7;margin-right:auto">
              ✓ {{ manualFb.submittedMsg }}
            </span>
            <button type="button" class="btn ghost sm" :disabled="manualFb.previewLoading" @click="previewFeedbackCard(manualFb)">
              {{ manualFb.previewLoading ? '检测中…' : '查看即将发送的脱敏数据' }}
            </button>
            <button type="button" class="btn sm" :disabled="manualFb.submitting || manualFb.submitted" @click="submitFeedbackCard(manualFb)">
              {{ manualFb.submitting ? '提交中…' : manualFb.submitted ? '已提交' : '确认提交' }}
            </button>
          </div>
        </div>

        <div class="ai-tabs">
          <button
            type="button"
            class="ai-tab"
            :class="{ active: activeTab === 'chat' }"
            @click="activeTab = 'chat'"
          >
            {{ isAv ? '自由聊片' : '自由聊电影' }}
          </button>
          <button
            type="button"
            class="ai-tab"
            :class="{ active: activeTab === 'recommend' }"
            @click="activeTab = 'recommend'"
          >
            私人选片 & 一键建片单
          </button>
          <button
            type="button"
            class="ai-tab"
            :class="{ active: activeTab === 'semantic' }"
            @click="activeTab = 'semantic'"
          >
            自然语言语义找片
          </button>
        </div>

        <div class="ai-body">
          <!-- Tab 0：自由聊电影（多轮对话） -->
          <div v-show="activeTab === 'chat'" class="ai-chat-wrap">
            <div ref="chatListRef" class="ai-chat-list">
              <div v-if="!chatMessages.length" class="ai-chat-empty">
                <div style="font-size:14px;font-weight:600;color:var(--text);margin-bottom:6px">
                  {{ isAv ? '嗨，我是你的 Gemini AV 片库对话助手' : '嗨，我是你的 Gemini 私人影迷助手' }}
                </div>
                <div class="note" style="margin-bottom:12px">
                  {{
                    isAv
                      ? '可以按番号、女优/主播、分类、中文字幕或收藏记录自由聊片与挑片，严格限定在 AV 空间内，支持连续多轮追问。'
                      : '可以直接和我聊电影、分析导演与口碑、按今晚心情从你的真实片库挑片，支持连续多轮追问。'
                  }}
                </div>
                <div class="ai-chips" style="margin-top:0">
                  <button
                    v-for="st in CHAT_STARTERS"
                    :key="st"
                    type="button"
                    class="ai-chip"
                    :disabled="chatLoading"
                    @click="sendChat(st)"
                  >
                    {{ st }}
                  </button>
                </div>
              </div>

              <div
                v-for="msg in chatMessages"
                :key="msg.id"
                class="ai-msg-row"
                :class="msg.role"
              >
                <div class="ai-bubble" :class="msg.role">
                  <div class="ai-bubble-text">
                    {{ msg.content }}<span v-if="msg.streaming" class="ai-cursor">▍</span>
                  </div>
                  <div v-if="msg.role === 'assistant' && !msg.streaming && msg.modelLabel" class="note" style="font-size:11px;margin-top:4px;opacity:0.75">
                    由 {{ msg.modelLabel }} 生成
                  </div>

                  <div v-if="msg.picks && msg.picks.length" class="ai-chat-picks">
                    <div
                      v-for="item in msg.picks"
                      :key="item.work_id"
                      class="ai-chat-pick"
                      @click="openPickWork(item)"
                    >
                      <img class="ai-chat-poster" :src="thumbUrl(item.poster_url, 180)" alt="" loading="lazy" />
                      <div style="min-width:0;flex:1">
                        <div class="ai-pick-title" style="font-size:12.5px">
                          <strong>{{ item.title }}</strong>
                          <span v-if="item.year" class="note">({{ item.year }})</span>
                          <span v-if="item.rating" class="pill gold">★ {{ item.rating }}</span>
                          <span v-if="item.match_tag" class="pill blue">{{ item.match_tag }}</span>
                        </div>
                        <div v-if="item.reason" class="note" style="margin-top:3px;line-height:1.45">{{ item.reason }}</div>
                      </div>
                    </div>
                  </div>

                  <!-- P2B 双域 ActionCard（分级确认 / 进度条 / 一键回滚） -->
                  <div v-if="msg.action" class="ai-act-card" :class="msg.action.card.risk_level === 'L2' ? 'l2' : ''" style="margin-top:10px">
                    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px">
                      <span class="pill" :class="msg.action.card.risk_level === 'L2' ? 'amber' : 'blue'">
                        {{ msg.action.card.risk_level === 'L2' ? 'L2 高危写' : 'L1 常规写' }}
                      </span>
                      <span class="pill">
                        {{ msg.action.card.target === 'vela_client' ? 'Vela 客户端设置' : 'VL 服务端动作' }}
                      </span>
                      <strong style="font-size:13px">{{ msg.action.card.title }}</strong>
                    </div>
                    <div v-if="msg.action.card.summary" class="note" style="margin-bottom:6px">
                      {{ msg.action.card.summary }}
                    </div>
                    <div v-if="msg.action.card.diff_items?.length" class="ai-diff-list">
                      <div v-for="(d, idx) in msg.action.card.diff_items" :key="idx" class="ai-diff-row">
                        <span class="note">{{ d.label }}：</span>
                        <span style="opacity:0.7;text-decoration:line-through">{{ d.before }}</span>
                        <span style="margin:0 5px">→</span>
                        <strong style="color:#93c5fd">{{ d.after }}</strong>
                      </div>
                    </div>
                    <div v-if="msg.action.status === 'running'" class="note" style="margin-top:6px;color:#93c5fd">
                      ⏳ 执行进度 {{ msg.action.progressPct }}% · {{ msg.action.resultMsg }}
                    </div>
                    <div v-else-if="msg.action.resultMsg" class="note" style="margin-top:6px;color:#6ee7b7">
                      ✓ {{ msg.action.resultMsg }}
                    </div>
                    <div style="display:flex;gap:6px;justify-content:flex-end;margin-top:8px;flex-wrap:wrap">
                      <button
                        v-if="msg.action.status === 'pending'"
                        type="button"
                        class="btn sm"
                        :disabled="msg.action.busy"
                        @click="confirmActionCard(msg.action)"
                      >
                        {{ msg.action.busy ? '执行中…' : '确认执行' }}
                      </button>
                      <button
                        v-if="msg.action.status === 'applied' && msg.action.card.reversible"
                        type="button"
                        class="btn ghost sm"
                        :disabled="msg.action.busy"
                        @click="rollbackActionCard(msg.action)"
                      >
                        {{ msg.action.busy ? '撤销中…' : '一键撤销' }}
                      </button>
                      <span v-if="msg.action.status === 'rolled_back'" class="pill">已撤销</span>
                    </div>
                  </div>

                  <!-- AI 识别到的可编辑脱敏反馈卡 -->
                  <div v-if="msg.feedback" class="ai-fb-card" style="margin-top:10px">
                    <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px;flex-wrap:wrap">
                      <strong style="font-size:12.5px">📋 已为你整理脱敏反馈卡（可编辑后提交）</strong>
                      <span v-if="msg.feedback.redactedFields.length" class="pill green">
                        已自动脱敏：{{ msg.feedback.redactedFields.join(' / ') }}
                      </span>
                    </div>
                    <div style="display:flex;gap:6px;margin-bottom:6px;flex-wrap:wrap">
                      <select v-model="msg.feedback.kind" class="select" style="width:110px;height:30px;font-size:12px">
                        <option value="feature">功能优化</option>
                        <option value="bug">问题报错</option>
                        <option value="ux">体验改进</option>
                      </select>
                      <input v-model="msg.feedback.title" class="input" style="flex:1;min-width:160px;height:30px;font-size:12px" />
                    </div>
                    <textarea v-model="msg.feedback.description" class="input" rows="2" style="font-size:12px" />
                    <div v-if="msg.feedback.previewOpen && msg.feedback.previewData" class="ai-fb-preview">
                      <div class="note" style="margin-bottom:3px"><strong>脱敏预览：</strong></div>
                      <div>标题：{{ msg.feedback.previewData.title }}</div>
                      <div>详情：{{ msg.feedback.previewData.description }}</div>
                    </div>
                    <div style="display:flex;gap:6px;justify-content:flex-end;align-items:center;margin-top:6px;flex-wrap:wrap">
                      <span v-if="msg.feedback.submitted" class="note" style="color:#6ee7b7;margin-right:auto">
                        ✓ {{ msg.feedback.submittedMsg }}
                      </span>
                      <button
                        type="button"
                        class="btn ghost sm"
                        :disabled="msg.feedback.previewLoading"
                        @click="previewFeedbackCard(msg.feedback)"
                      >
                        查看脱敏数据
                      </button>
                      <button
                        type="button"
                        class="btn sm"
                        :disabled="msg.feedback.submitting || msg.feedback.submitted"
                        @click="submitFeedbackCard(msg.feedback)"
                      >
                        {{ msg.feedback.submitting ? '提交中…' : msg.feedback.submitted ? '已提交' : '提交反馈' }}
                      </button>
                    </div>
                  </div>

                  <div v-if="msg.followups && msg.followups.length" class="ai-chips" style="margin-top:8px">
                    <button
                      v-for="fu in msg.followups"
                      :key="fu"
                      type="button"
                      class="ai-chip"
                      :disabled="chatLoading"
                      @click="sendChat(fu)"
                    >
                      {{ fu }}
                    </button>
                  </div>
                </div>
              </div>
            </div>

            <div v-if="chatErr" class="ai-err" style="margin-top:8px">{{ chatErr }}</div>

            <div class="ai-chat-input-bar">
              <textarea
                v-model="chatInput"
                class="input ai-chat-textarea"
                rows="2"
                :placeholder="
                  isAv
                    ? '随便聊：比如「找库里某位女优/主播未看的中字作品」「提个功能建议…」…（Enter 发送，Shift+Enter 换行）'
                    : '随便聊：比如「推荐几部类似盗梦空间但我没看过的」「提个优化建议…」…（Enter 发送，Shift+Enter 换行）'
                "
                @keydown="onChatKeydown"
              />
              <div style="display:flex;flex-direction:column;gap:6px">
                <button
                  v-if="chatLoading"
                  type="button"
                  class="btn danger sm ai-go-btn"
                  @click="stopChatStream"
                >
                  停止生成
                </button>
                <button
                  v-else
                  type="button"
                  class="btn sm ai-go-btn"
                  :disabled="!chatInput.trim()"
                  @click="sendChat()"
                >
                  发送
                </button>
                <button
                  v-if="chatMessages.length"
                  type="button"
                  class="btn ghost sm"
                  :disabled="chatLoading"
                  @click="clearChat"
                >
                  新对话
                </button>
              </div>
            </div>
          </div>

          <!-- Tab 1：选片顾问 -->
          <div v-show="activeTab === 'recommend'">
            <div class="ai-prompt-row">
              <textarea
                v-model="recPrompt"
                class="input ai-textarea"
                rows="2"
                :placeholder="
                  isAv
                    ? '例如：帮我从 AV 库里挑几部带中文字幕、未看过的高分日系或热门主播合集…'
                    : '例如：今晚想看一部节奏紧凑、两小时以内、类似我高分片单的悬疑电影…'
                "
                @keydown.ctrl.enter="runRecommend()"
                @keydown.meta.enter="runRecommend()"
              />
              <button type="button" class="btn ai-go-btn" :disabled="recLoading" @click="runRecommend()">
                {{ recLoading ? '挑片中…' : '开始选片' }}
              </button>
            </div>

            <div class="ai-opts">
              <label class="ai-chk">
                <input v-model="recPlayableOnly" type="checkbox" />
                <span>仅从已入库可播片源挑选</span>
              </label>
              <label class="ai-chk">
                <input v-model="recUnplayedOnly" type="checkbox" />
                <span>优先未观看</span>
              </label>
              <label class="ai-chk">
                <span>数量</span>
                <select v-model.number="recLimit" class="select" style="height:28px;font-size:12px">
                  <option :value="5">5 部</option>
                  <option :value="8">8 部</option>
                  <option :value="12">12 部</option>
                </select>
              </label>
            </div>

            <div class="ai-chips">
              <button
                v-for="qp in QUICK_PROMPTS"
                :key="qp"
                type="button"
                class="ai-chip"
                :disabled="recLoading"
                @click="runRecommend(qp)"
              >
                {{ qp }}
              </button>
            </div>

            <div v-if="recErr" class="ai-err">{{ recErr }}</div>
            <div v-if="recLoading" class="ai-loading">
              正在结合你的个人高分口味与片库候选，请 Gemini 精准挑片中…
            </div>

            <template v-else-if="recResult">
              <div class="ai-summary">
                <strong>选片思路：</strong>{{ recResult.summary }}
                <span class="note" style="margin-left:8px">
                  （初筛 {{ recResult.candidate_count }} 部库内候选 → 精选 {{ recResult.picks.length }} 部）
                </span>
              </div>

              <div v-if="!recResult.picks.length" class="note" style="padding:14px 0">
                当前约束下未挑出高度匹配的作品，可尝试放宽“仅未观看”或换个描述再试。
              </div>

              <div v-else class="ai-picks">
                <div
                  v-for="item in recResult.picks"
                  :key="item.work_id"
                  class="ai-pick-card"
                  :class="{ unchecked: !selectedPickIds.includes(item.work_id) }"
                >
                  <label class="ai-pick-chk" @click.stop>
                    <input
                      type="checkbox"
                      :checked="selectedPickIds.includes(item.work_id)"
                      @change="togglePick(item.work_id)"
                    />
                  </label>
                  <img
                    class="ai-pick-poster"
                    :src="thumbUrl(item.poster_url, 240)"
                    alt=""
                    loading="lazy"
                    @click="openPickWork(item)"
                  />
                  <div class="ai-pick-info" @click="openPickWork(item)">
                    <div class="ai-pick-title">
                      <strong>{{ item.title }}</strong>
                      <span v-if="item.year" class="note">({{ item.year }})</span>
                      <span v-if="item.match_tag" class="pill blue">{{ item.match_tag }}</span>
                      <span v-if="item.rating" class="pill gold">★ {{ item.rating }}</span>
                      <span v-if="item.personal_rating" class="pill purple">我 {{ item.personal_rating }}</span>
                      <span v-if="item.best_quality" class="pill">{{ item.best_quality }}</span>
                      <span v-if="item.is_played" class="pill green">已看</span>
                    </div>
                    <div class="ai-pick-reason">{{ item.reason }}</div>
                    <div class="note" style="margin-top:4px">
                      {{ item.category }}
                      <template v-if="item.runtime_minutes"> · {{ item.runtime_minutes }} 分钟</template>
                      · {{ item.in_library ? '已入库可播' : '未入库意向' }}
                    </div>
                  </div>
                </div>
              </div>

              <!-- 一键保存为自定义片单（直通 Vidora） -->
              <div v-if="recResult.picks.length" class="ai-save-bar">
                <div style="flex:1;min-width:200px">
                  <div class="note" style="margin-bottom:4px">
                    一键存为自定义片单（已选 {{ selectedPickIds.length }} 部，自动同步至 Vidora / Emby）
                  </div>
                  <input v-model="playlistName" class="input" placeholder="输入片单名称…" />
                </div>
                <button
                  type="button"
                  class="btn"
                  :disabled="savingPlaylist || !selectedPickIds.length"
                  @click="onSaveAsPlaylist"
                >
                  {{ savingPlaylist ? '创建中…' : savedPlaylistId ? '再次另存为片单' : '一键生成片单' }}
                </button>
              </div>
            </template>
          </div>

          <!-- Tab 2：自然语言语义找片 -->
          <div v-show="activeTab === 'semantic'">
            <div class="note" style="margin-bottom:8px">
              仅把你的描述转译为片库筛选条件，<strong>不外发任何片库片单内容</strong>，响应极快。
            </div>
            <div class="ai-prompt-row">
              <input
                v-model="semQuery"
                class="input"
                style="flex:1"
                :placeholder="
                  isAv
                    ? '例如：2024 年后、中文字幕、还没看过的无码破解作品，按评分排序…'
                    : '例如：2020 年后、我想看但还没看过的日本高分剧，按评分排序…'
                "
                @keyup.enter="runSemanticSearch()"
              />
              <button type="button" class="btn ai-go-btn" :disabled="semLoading" @click="runSemanticSearch()">
                {{ semLoading ? '解析中…' : '解析筛选条件' }}
              </button>
            </div>

            <div class="ai-chips">
              <button
                v-for="ex in SEMANTIC_EXAMPLES"
                :key="ex"
                type="button"
                class="ai-chip"
                :disabled="semLoading"
                @click="runSemanticSearch(ex)"
              >
                {{ ex }}
              </button>
            </div>

            <div v-if="semErr" class="ai-err">{{ semErr }}</div>
            <div v-if="semLoading" class="ai-loading">正在解析自然语言筛选条件…</div>

            <div v-else-if="semResult" class="ai-sem-box">
              <div style="font-size:13.5px;margin-bottom:8px">
                <strong>解析结果：</strong>{{ semResult.explanation }}
              </div>
              <div v-if="semResult.tags.length" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px">
                <span v-for="tg in semResult.tags" :key="tg" class="pill blue">{{ tg }}</span>
              </div>
              <div class="note" style="margin-bottom:12px">
                结构化条件：<code>{{ JSON.stringify(semResult.filters) }}</code>
              </div>
              <div style="display:flex;gap:8px;justify-content:flex-end">
                <button type="button" class="btn" @click="applySemantic">套用到片库列表</button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.ai-mask {
  position: fixed;
  inset: 0;
  z-index: 1200;
  background: rgba(5, 8, 16, 0.72);
  backdrop-filter: blur(8px);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 18px;
}
.ai-modal {
  width: min(860px, 100%);
  max-height: 88vh;
  display: flex;
  flex-direction: column;
  background: var(--bg-card, #111827);
  border: 1px solid rgba(96, 165, 250, 0.28);
  border-radius: 16px;
  box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
  overflow: hidden;
}
.ai-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 18px 12px;
  border-bottom: 1px solid var(--border);
}
.ai-tabs {
  display: flex;
  gap: 6px;
  padding: 10px 18px 0;
  border-bottom: 1px solid var(--border);
}
.ai-tab {
  background: transparent;
  border: none;
  border-bottom: 2px solid transparent;
  color: var(--text2);
  padding: 8px 12px;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}
.ai-tab.active {
  color: #93c5fd;
  border-bottom-color: #60a5fa;
}
.ai-body {
  padding: 16px 18px 18px;
  overflow-y: auto;
  flex: 1;
}
.ai-prompt-row {
  display: flex;
  gap: 8px;
  align-items: stretch;
}
.ai-textarea {
  flex: 1;
  resize: vertical;
  min-height: 54px;
  line-height: 1.5;
}
.ai-go-btn {
  white-space: nowrap;
  padding: 0 18px;
}
.ai-opts {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  margin-top: 10px;
  font-size: 12.5px;
  color: var(--text2);
}
.ai-chk {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
}
.ai-chips {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 10px;
}
.ai-chip {
  font-size: 12px;
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid rgba(148, 163, 184, 0.25);
  background: rgba(255, 255, 255, 0.03);
  color: var(--text2);
  cursor: pointer;
  transition: all 0.15s ease;
}
.ai-chip:hover {
  border-color: rgba(96, 165, 250, 0.55);
  color: #e2e8f0;
  background: rgba(59, 130, 246, 0.12);
}
.ai-err {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: 10px;
  background: rgba(239, 68, 68, 0.12);
  border: 1px solid rgba(239, 68, 68, 0.35);
  color: #fca5a5;
  font-size: 12.5px;
}
.ai-loading {
  margin-top: 14px;
  padding: 16px;
  border-radius: 10px;
  background: rgba(59, 130, 246, 0.08);
  border: 1px solid rgba(96, 165, 250, 0.25);
  color: #bfdbfe;
  font-size: 13px;
}
.ai-summary {
  margin-top: 14px;
  padding: 10px 13px;
  border-radius: 10px;
  background: rgba(59, 130, 246, 0.08);
  border-left: 3px solid #60a5fa;
  font-size: 13px;
  line-height: 1.5;
}
.ai-picks {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 12px;
}
.ai-pick-card {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px;
  border-radius: 11px;
  background: var(--bg-elev);
  border: 1px solid var(--border);
  transition: border-color 0.15s ease;
}
.ai-pick-card:hover {
  border-color: rgba(96, 165, 250, 0.45);
}
.ai-pick-card.unchecked {
  opacity: 0.55;
}
.ai-pick-chk {
  padding-top: 4px;
  cursor: pointer;
}
.ai-pick-poster {
  width: 52px;
  height: 76px;
  object-fit: cover;
  border-radius: 7px;
  background: rgba(255, 255, 255, 0.06);
  flex-shrink: 0;
  cursor: pointer;
}
.ai-pick-info {
  flex: 1;
  min-width: 0;
  cursor: pointer;
}
.ai-pick-title {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 13.5px;
}
.ai-pick-reason {
  margin-top: 5px;
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--text2);
}
.ai-save-bar {
  margin-top: 14px;
  padding: 12px;
  border-radius: 11px;
  background: rgba(16, 185, 129, 0.08);
  border: 1px solid rgba(16, 185, 129, 0.3);
  display: flex;
  align-items: flex-end;
  gap: 10px;
  flex-wrap: wrap;
}
.ai-sem-box {
  margin-top: 14px;
  padding: 14px;
  border-radius: 12px;
  background: var(--bg-elev);
  border: 1px solid rgba(96, 165, 250, 0.3);
}
.ai-chat-wrap {
  display: flex;
  flex-direction: column;
  gap: 10px;
  height: 100%;
  min-height: 410px;
}
.ai-chat-list {
  flex: 1;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 4px 2px;
  max-height: 46vh;
}
.ai-chat-empty {
  padding: 16px 14px;
  border-radius: 12px;
  background: rgba(59, 130, 246, 0.06);
  border: 1px dashed rgba(96, 165, 250, 0.28);
}
.ai-msg-row {
  display: flex;
}
.ai-msg-row.user {
  justify-content: flex-end;
}
.ai-msg-row.assistant {
  justify-content: flex-start;
}
.ai-bubble {
  max-width: 88%;
  padding: 10px 13px;
  border-radius: 12px;
  font-size: 13px;
  line-height: 1.6;
}
.ai-bubble.user {
  background: rgba(59, 130, 246, 0.2);
  border: 1px solid rgba(96, 165, 250, 0.38);
  color: #eff6ff;
}
.ai-bubble.assistant {
  background: var(--bg-elev);
  border: 1px solid var(--border);
  color: var(--text);
}
.ai-bubble-text {
  white-space: pre-wrap;
  word-break: break-word;
}
.ai-chat-picks {
  display: flex;
  flex-direction: column;
  gap: 7px;
  margin-top: 9px;
}
.ai-chat-pick {
  display: flex;
  gap: 9px;
  padding: 7px 8px;
  border-radius: 9px;
  background: rgba(255, 255, 255, 0.03);
  border: 1px solid var(--border);
  cursor: pointer;
  transition: border-color 0.14s, background 0.14s;
}
.ai-chat-pick:hover {
  border-color: rgba(96, 165, 250, 0.45);
  background: rgba(59, 130, 246, 0.08);
}
.ai-chat-poster {
  width: 38px;
  height: 56px;
  object-fit: cover;
  border-radius: 6px;
  flex-shrink: 0;
  background: rgba(255, 255, 255, 0.06);
}
.ai-chat-input-bar {
  display: flex;
  gap: 8px;
  align-items: stretch;
  padding-top: 8px;
  border-top: 1px solid var(--border);
}
.ai-chat-textarea {
  flex: 1;
  resize: none;
  min-height: 56px;
  line-height: 1.5;
}
.ai-model-select {
  height: 28px;
  font-size: 12px;
  padding: 0 8px;
  max-width: 260px;
}
.ai-cursor {
  display: inline-block;
  margin-left: 2px;
  color: #60a5fa;
  animation: ai-blink 0.9s steps(1) infinite;
}
@keyframes ai-blink {
  50% { opacity: 0; }
}
.ai-fb-card {
  padding: 10px 12px;
  border-radius: 10px;
  background: rgba(16, 185, 129, 0.08);
  border: 1px solid rgba(16, 185, 129, 0.34);
}
.ai-fb-preview {
  margin-top: 8px;
  padding: 8px 10px;
  border-radius: 8px;
  background: rgba(15, 23, 42, 0.65);
  border: 1px dashed rgba(148, 163, 184, 0.35);
  font-size: 12px;
  line-height: 1.55;
}
.ai-act-card {
  padding: 10px 12px;
  border-radius: 10px;
  background: rgba(59, 130, 246, 0.1);
  border: 1px solid rgba(96, 165, 250, 0.42);
}
.ai-act-card.l2 {
  background: rgba(245, 158, 11, 0.1);
  border-color: rgba(245, 158, 11, 0.5);
}
.ai-diff-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 6px 8px;
  border-radius: 8px;
  background: rgba(15, 23, 42, 0.55);
  font-size: 12px;
}
.ai-diff-row {
  word-break: break-all;
}
</style>
