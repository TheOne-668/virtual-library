<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { vlApi } from '../../api/client'
import { useBtnFeedback } from '../../composables/useBtnFeedback'
import { useAppStore } from '../../stores/app'
import { copyText } from '../../utils/clipboard'
import type { AvdbConfig } from '../../types/vl'

const props = defineProps<{ section?: 'all' | 'mp' | 'avdb' | 'trakt' | 'tmdb' }>()
const showSec = (k: 'mp' | 'avdb' | 'trakt' | 'tmdb') => !props.section || props.section === 'all' || props.section === k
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
    const [rtCfg, trk, tmdbSt] = await Promise.all([
      vlApi.getRuntimeConfig().catch(() => null),
      vlApi.getTraktStatus().catch(() => null),
      vlApi.getTmdbEnrichStatus().catch(() => null),
    ])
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

onBeforeUnmount(() => {
  clearTraktTimers()
  clearTraktSyncTimer()
  clearTmdbTimer()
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
          <input v-model="mpForm.mp_base_url" class="input" placeholder="MoviePilot 地址（如 http://192.168.1.10:3000）" />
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
          <input v-model="avdbForm.base_url" class="input" placeholder="AVDB 服务地址（如 http://192.168.1.20:8020）" />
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
  </div>
</template>

<style scoped>
.trakt-prog-box {
  padding: 7px 11px;
  border-radius: 8px;
  font-size: 12px;
  border: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.03);
  color: var(--text2);
}
.trakt-prog-box.running {
  border-color: rgba(96, 165, 250, 0.45);
  background: rgba(59, 130, 246, 0.1);
  color: #bfdbfe;
}
.trakt-prog-box.ok {
  border-color: rgba(52, 211, 153, 0.35);
  background: rgba(16, 185, 129, 0.08);
  color: #a7f3d0;
}
.trakt-prog-box.err {
  border-color: rgba(248, 113, 113, 0.4);
  background: rgba(239, 68, 68, 0.1);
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
