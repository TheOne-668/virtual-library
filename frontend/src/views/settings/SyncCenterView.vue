<script setup lang="ts">
import { computed, reactive } from 'vue'
import { useRouter } from 'vue-router'
import FoldableCard from '../../components/FoldableCard.vue'
import { useAppStore } from '../../stores/app'
import DisplayReviewTab from './DisplayReviewTab.vue'
import IntegrationsTab from './IntegrationsTab.vue'
import SecurityUsersTab from './SecurityUsersTab.vue'
import SourcesTab from './SourcesTab.vue'
import SystemBackupTab from './SystemBackupTab.vue'

const store = useAppStore()
const router = useRouter()
const foldAllState = reactive({ closed: true, tick: 0 })

const totals = computed(() => store.dashboard?.totals)
const EMBY_SRC_KINDS = new Set(['emby', 'emby_provider', 'emby_favorites'])
const embySources = computed(() => (store.dashboard?.sources || []).filter((s) => EMBY_SRC_KINDS.has(String(s.kind || ''))))
const activeSourcesCount = computed(() => embySources.value.filter((s) => s.enabled).length)
const totalSourcesCount = computed(() => embySources.value.length)
const backupCount = computed(() => (store.dashboard?.backup_files || []).length)
const traktConnected = computed(() =>
  Boolean((store.dashboard?.trakt as any)?.authorized || store.dashboard?.trakt?.connected),
)
const traktUser = computed(() => store.dashboard?.trakt?.username || '')
const tmdbOk = computed(() => Boolean(store.dashboard?.tmdb_configured))
const geminiInfo = computed(() => store.dashboard?.gemini || {})
const geminiBadgeText = computed(() => {
  if (geminiInfo.value.ready) return `● 已就绪 · ${geminiInfo.value.model || 'Gemini'}`
  if (geminiInfo.value.configured) return '已停用'
  return '未配置 · 可选'
})
const geminiBadgeClass = computed(() =>
  geminiInfo.value.ready ? 'pill green' : geminiInfo.value.configured ? 'pill amber' : 'pill',
)
const backupAutoOn = computed(() => Boolean(store.dashboard?.backup_settings?.enabled))
const mpSubsTotal = computed(() => {
  const v = store.dashboard?.mp_subscriptions_total
  if (typeof v === 'number') return v
  return store.currentSpace === 'av' ? 0 : Number(totals.value?.subscriptions ?? 0)
})
const avdbStatus = computed(() => store.dashboard?.avdb_status || {})
const avdbBadgeText = computed(() => {
  const st = avdbStatus.value
  if (!st?.configured) return '未配置 · AV 独立域'
  if (!st?.enabled) return '已停用 · AV 独立域'
  const mc = Number(st.movie_count || 0)
  const ac = Number(st.actor_count || 0)
  const stateTxt = st.health_status === 'ok' ? '● 已连接' : st.health_status === 'degraded' ? '⚠ 上游提醒' : '● 已启用'
  return ac > 0 ? `${stateTxt} · ${mc} 影片 / ${ac} 女优` : `${stateTxt} · ${mc} 订阅`
})
const avdbBadgeClass = computed(() => {
  const st = avdbStatus.value
  if (!st?.configured || !st?.enabled) return 'pill'
  if (st.health_status === 'ok') return 'pill pink'
  return 'pill amber'
})

const activeBaseName = computed(() => {
  const srcs = store.dashboard?.sources || []
  const targetDomain = store.currentSpace === 'av' ? 'av' : 'film'
  const found =
    srcs.find((s) => s.default_sync_domain === targetDomain && s.role === 'owned_media' && s.is_default_base && s.enabled) ||
    srcs.find((s) => s.default_sync_domain === targetDomain && s.role === 'owned_media' && s.enabled)
  return found ? found.custom_name || found.name : store.currentSpace === 'av' ? '未设 AV 基本盘' : '未设基本盘'
})

function setAllFold(closed: boolean) {
  foldAllState.closed = closed
  foldAllState.tick += 1
}

function jumpToCard(domId: string) {
  const el = document.getElementById(domId)
  if (!el) return
  // 若折叠着，点击其 .fold-head 自动展开
  const head = el.querySelector<HTMLElement>('.fold-head')
  const isClosed = el.querySelector('.fold-card.closed') || el.classList.contains('closed')
  if (isClosed && head) head.click()
  requestAnimationFrame(() => {
    el.scrollIntoView({ behavior: 'smooth', block: 'start' })
  })
}
</script>

<template>
  <div class="sync-center">
    <!-- 顶部标题 + 全部展开/收起 -->
    <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:14px;flex-wrap:wrap">
      <div>
        <h1 style="margin:0 0 4px;font-size:22px">同步与配置</h1>
        <div class="note">
          按使用频次分层：高频核心数据源与同步联动在前，导出与兜底维护在后；每栏右侧直接展示实时状态胶囊
        </div>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button type="button" class="btn ghost sm" @click="setAllFold(false)">全部展开</button>
        <button type="button" class="btn ghost sm" @click="setAllFold(true)">全部收起</button>
        <RouterLink to="/settings/mapping" class="btn sm">映射设置 →</RouterLink>
      </div>
    </div>

    <!-- #7 顶部琉璃配色 KPI 快捷导航条（点击直接跳对应模块或页面） -->
    <div class="sc-kpis">
      <div class="sc-kpi tone-blue" @click="router.push('/library')">
        <div class="l">本域作品总数</div>
        <div class="n">{{ totals?.works ?? '—' }}</div>
      </div>
      <div class="sc-kpi tone-green" @click="jumpToCard('card-base-sources')">
        <div class="l">已入库可播</div>
        <div class="n">{{ totals?.works_owned ?? '—' }}</div>
      </div>
      <div class="sc-kpi tone-teal" @click="jumpToCard('card-emby-nodes')">
        <div class="l">线路启用</div>
        <div class="n">{{ activeSourcesCount }} / {{ totalSourcesCount }}</div>
      </div>
      <div class="sc-kpi" :class="(totals?.missing_center_total || 0) > 0 ? 'tone-amber' : 'tone-muted'" @click="router.push('/missing')">
        <div class="l">缺源中心</div>
        <div class="n">{{ totals?.missing_center_total ?? 0 }}</div>
      </div>
      <div
        v-if="store.currentSpace !== 'regular'"
        class="sc-kpi"
        :class="(totals?.pending_review || 0) > 0 ? 'tone-rose' : 'tone-green'"
        @click="router.push({ path: '/library', query: { category: '待审核' } })"
      >
        <div class="l">{{ store.currentSpace === 'av' ? 'AV 待审核 →' : '午夜待审核 →' }}</div>
        <div class="n">{{ totals?.pending_review ?? 0 }}</div>
      </div>
      <div class="sc-kpi tone-purple" @click="jumpToCard('card-backup')">
        <div class="l">防灾快照</div>
        <div class="n">{{ backupCount }}</div>
      </div>
    </div>

    <!-- 一、核心高频区：基本盘、外部 Emby 与线路策略 -->
    <div class="sec-divider" style="margin-top:26px">
      <span class="sec-num blue">1</span>
      <strong>基本盘与外部媒体源</strong>
      <span class="note">决定片库基座、外部 Emby 接入与多服播放线路优先级</span>
      <span class="sec-line" />
    </div>

    <div id="card-base-sources" class="card-accent-blue">
      <FoldableCard
        fold-key="base-sources"
        title="基本盘构成与切换"
        :badge="`★ ${activeBaseName}`"
        badge-class="pill blue"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><SourcesTab section="base" /></div>
      </FoldableCard>
    </div>

    <div id="card-emby-nodes" class="card-accent-teal">
      <FoldableCard
        fold-key="emby-nodes"
        title="接入外部 Emby 服务器（支持拖拽调序与单服进度开关）"
        :badge="`线路启用 ${activeSourcesCount}/${totalSourcesCount}`"
        :badge-class="activeSourcesCount > 0 ? 'pill green' : 'pill amber'"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><SourcesTab section="nodes" /></div>
      </FoldableCard>
    </div>

    <div class="card-accent-teal">
      <FoldableCard
        fold-key="provider-policy"
        title="多 Emby 供源池与播放线路优先级"
        badge="智能选线 · 拖拽排序链"
        badge-class="pill"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><SourcesTab section="policy" /></div>
      </FoldableCard>
    </div>

    <!-- 二、核心高频区：外部订阅与同步联动 -->
    <div class="sec-divider">
      <span class="sec-num purple">2</span>
      <strong>订阅中心与同步联动</strong>
      <span class="note">影视走 MP + Trakt，AV 走独立 AVDB（物理隔离）</span>
      <span class="sec-line" />
    </div>

    <div class="pair-grid">
    <div class="card-accent-blue">
      <FoldableCard
        fold-key="mp-sub"
        title="MP 订阅中心（MoviePilot 联动）"
        :badge="`常规/午夜 · ${mpSubsTotal} 订阅`"
        badge-class="pill blue"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><IntegrationsTab section="mp" /></div>
      </FoldableCard>
    </div>

    <div v-if="store.hasAv" class="card-accent-pink">
      <FoldableCard
        fold-key="avdb-sub"
        title="AVDB 订阅联动（HTTP + OAuth2）"
        :badge="avdbBadgeText"
        :badge-class="avdbBadgeClass"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><IntegrationsTab section="avdb" /></div>
      </FoldableCard>
    </div>

    <div class="card-accent-blue">
      <FoldableCard
        fold-key="trakt"
        title="Trakt 全量同步（历史 / 逐集 / 想看 / 评分 / 片单）"
        :badge="traktConnected ? `● 已授权 @${traktUser || 'Trakt'}` : '未连接'"
        :badge-class="traktConnected ? 'pill green' : 'pill'"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><IntegrationsTab section="trakt" /></div>
      </FoldableCard>
    </div>

    <div class="card-accent-muted">
      <FoldableCard
        fold-key="sync-rules-help"
        title="同步与补全规则说明"
        badge="6 项定时与域隔离机制"
        badge-class="pill"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="help-subs">
          <details class="help-sub">
            <summary>1. 外部 Emby 同步（角色与域隔离）</summary>
            <ul>
              <li>每台服右侧支持独立开关「进度同步」：开启后收藏与历史观看<strong>单向进虚拟库</strong>（绝不推出污染其他服），且不受播放线路停用影响。</li>
              <li>基本盘（<code>owned_media</code>）负责全库扫描建账；供源池（<code>provider_stream</code>）恒定 <code>扫:关</code>，仅按需找播放源，且可独立勾选适用范围（常规 / 午夜 / AV）。</li>
              <li>手动修改过角色、归属域或启停的节点自动加锁保护，后续校准绝不再按名字改回。</li>
            </ul>
          </details>
          <details class="help-sub">
            <summary>2. 基本盘与双轨订阅中心（MP 60 分钟 · AVDB 独立轨）</summary>
            <ul>
              <li>基本盘默认每 <strong>24 小时</strong> 全量同步一次，新入库走 Webhook 事件即时增量。</li>
              <li>常规/午夜影视走 <strong>MoviePilot</strong>；AV 独立域走 <strong>AVDB（HTTP + OAuth2）</strong>，两者物理隔离。</li>
            </ul>
          </details>
          <details class="help-sub">
            <summary>3. 播放进度详情拉取（每部 1 小时节流）</summary>
            <ul>
              <li>打开作品详情时按部向开启同步的 Emby 拉取并分发该部进度，每部 1 小时内最多拉一次。</li>
            </ul>
          </details>
          <details class="help-sub">
            <summary>4. Trakt 同步（每天自动一次 · 仅影视域）</summary>
            <ul>
              <li>仅作用于常规与午夜影视域，<strong>AV 独立域零上传、零拉取</strong>。</li>
            </ul>
          </details>
          <details class="help-sub">
            <summary>5. TMDB 自动补全（独立连续补 · 仅影视域）</summary>
            <ul>
              <li>后台分批限流补齐缺失的 TMDB ID / 评分 / 简介 / 海报；<strong>AV 独立域零请求 TMDB</strong>。</li>
            </ul>
          </details>
          <details class="help-sub">
            <summary>6. 盯源巡检（今日播出每 6 小时 · 活跃盯源默认每周）</summary>
            <ul>
              <li>温和巡检活跃范围（单部间隔 1.2s 保护外服，绝不扫全库）。</li>
            </ul>
          </details>
        </div>
      </FoldableCard>
    </div>

    </div>

    <!-- 三、展示出口与元数据 -->
    <div class="sec-divider">
      <span class="sec-num gold">3</span>
      <strong>播放出口、刮削与封面工坊</strong>
      <span class="note">播放器挂载地址、分空间锁、TMDB 引擎与自研/上传封面</span>
      <span class="sec-line" />
    </div>

    <div class="pair-grid">
    <div class="card-accent-gold">
      <FoldableCard
        fold-key="mount-locks"
        title="播放器挂载指南（三独立虚拟服与分空间独立锁）"
        badge="/regular · /midnight · /AV"
        badge-class="pill purple"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><SecurityUsersTab section="mount-locks" /></div>
      </FoldableCard>
    </div>

    <div class="card-accent-gold">
      <FoldableCard
        fold-key="tmdb"
        title="TMDB 自动刮削补全"
        :badge="tmdbOk ? '● 已配置' : '未配置'"
        :badge-class="tmdbOk ? 'pill green' : 'pill amber'"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><IntegrationsTab section="tmdb" /></div>
      </FoldableCard>
    </div>

    <div class="card-accent-blue">
      <FoldableCard
        fold-key="gemini-ai"
        title="Gemini AI 影视助手（选片 / 找片 / 画像 / 编目辅助）"
        :badge="geminiBadgeText"
        :badge-class="geminiBadgeClass"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><IntegrationsTab section="gemini" /></div>
      </FoldableCard>
    </div>

    </div>
    <div class="card-accent-gold">
      <FoldableCard
        fold-key="cover-studio"
        title="封面风格工坊（一级横版 1600×900 / 二级竖版 900×1350）"
        badge="月洞风 / 叠影风"
        badge-class="pill"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><DisplayReviewTab section="cover" /></div>
      </FoldableCard>
    </div>

    <!-- 四、账号权限与系统防灾兜底 -->
    <div class="sec-divider">
      <span class="sec-num green">4</span>
      <strong>账号权限与系统防灾兜底</strong>
      <span class="note">多用户三空间硬授权、网络代理与防灾备份快照</span>
      <span class="sec-line" />
    </div>

    <div class="card-accent-green">
      <FoldableCard
        fold-key="users"
        title="多用户管理与三空间授权矩阵"
        badge="账号与硬隔离"
        badge-class="pill"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><SecurityUsersTab section="users" /></div>
      </FoldableCard>
    </div>

    <div class="card-accent-green">
      <FoldableCard
        fold-key="runtime-cfg"
        title="配置总览与更换（网络代理 / 挂载主机 / 同步周期 / 虚拟媒体源）"
        badge="热生效无需重启"
        badge-class="pill"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><SystemBackupTab section="runtime" /></div>
      </FoldableCard>
    </div>

    <div id="card-backup" class="card-accent-green">
      <FoldableCard
        fold-key="backup"
        title="防灾自动备份与快照管理（左快照 · 右策略与多目的地 WebDAV）"
        :badge="`${backupAutoOn ? '每日自动 · ' : ''}${backupCount} 份快照`"
        :badge-class="backupAutoOn ? 'pill green' : 'pill'"
        :default-closed="true"
        :external-trigger="foldAllState"
      >
        <div class="embed-wrap"><SystemBackupTab section="backup" /></div>
      </FoldableCard>
    </div>
  </div>
</template>

<style scoped>
/* #7 顶部琉璃风 KPI 快捷导航条 */
.sc-kpis {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
  margin-bottom: 18px;
}
.sc-kpi {
  border-radius: 13px;
  padding: 12px 15px;
  border: 1px solid var(--border);
  background: var(--card-solid);
  cursor: pointer;
  transition: transform 0.14s ease, border-color 0.14s ease;
}
.sc-kpi:hover {
  transform: translateY(-2px);
  border-color: var(--border-hi);
}
.sc-kpi .l {
  font-size: 11.5px;
  color: var(--muted);
}
.sc-kpi .n {
  font-size: 24px;
  font-weight: 800;
  margin-top: 3px;
  line-height: 1.2;
}
.sc-kpi.tone-blue { border-color: rgba(96, 165, 250, 0.3); background: radial-gradient(circle at 95% 10%, rgba(96, 165, 250, 0.15), transparent 65%), var(--card-solid); }
.sc-kpi.tone-blue .n { color: #dbeafe; }
.sc-kpi.tone-green { border-color: rgba(52, 211, 153, 0.3); background: radial-gradient(circle at 95% 10%, rgba(52, 211, 153, 0.14), transparent 65%), var(--card-solid); }
.sc-kpi.tone-green .n { color: #6ee7b7; }
.sc-kpi.tone-teal { border-color: rgba(45, 212, 191, 0.3); background: radial-gradient(circle at 95% 10%, rgba(45, 212, 191, 0.14), transparent 65%), var(--card-solid); }
.sc-kpi.tone-teal .n { color: #5eead4; }
.sc-kpi.tone-amber { border-color: rgba(245, 158, 11, 0.38); background: radial-gradient(circle at 95% 10%, rgba(245, 158, 11, 0.16), transparent 65%), var(--card-solid); }
.sc-kpi.tone-amber .n { color: #fbbf24; }
.sc-kpi.tone-rose { border-color: rgba(244, 114, 182, 0.38); background: radial-gradient(circle at 95% 10%, rgba(244, 114, 182, 0.16), transparent 65%), var(--card-solid); }
.sc-kpi.tone-rose .n { color: #f9a8d4; }
.sc-kpi.tone-purple { border-color: rgba(167, 139, 250, 0.3); background: radial-gradient(circle at 95% 10%, rgba(167, 139, 250, 0.14), transparent 65%), var(--card-solid); }
.sc-kpi.tone-purple .n { color: #ddd6fe; }
.sc-kpi.tone-muted .n { color: var(--text2); }

/* 醒目大分区标题栏（放大玻璃描边序号 + 明暗层级，#主次分层） */
.sec-divider {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 38px 2px 14px;
  font-size: 18px;
  font-weight: 800;
  color: #f8fafc;
}
.sec-num {
  width: 32px;
  height: 32px;
  border-radius: 9px;
  font-size: 16px;
  font-weight: 800;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  border: 1px solid transparent;
}
.sec-num.blue { background: rgba(59, 130, 246, 0.18); border-color: rgba(96, 165, 250, 0.42); color: #93c5fd; }
.sec-num.purple { background: rgba(167, 139, 250, 0.2); border-color: rgba(192, 132, 252, 0.42); color: #d8b4fe; }
.sec-num.gold { background: rgba(245, 185, 66, 0.18); border-color: rgba(251, 191, 36, 0.42); color: #fde68a; }
.sec-num.green { background: rgba(52, 211, 153, 0.18); border-color: rgba(52, 211, 153, 0.42); color: #6ee7b7; }
.sec-line {
  flex: 1;
  height: 1px;
  background: var(--border);
  margin-left: 4px;
}

/* 核心高频模块左强调色条（折叠态柔和暗化，展开或悬停提亮） */
.card-accent-blue :deep(.fold-card.closed) { border-left: 3px solid rgba(96, 165, 250, 0.28); }
.card-accent-teal :deep(.fold-card.closed) { border-left: 3px solid rgba(45, 212, 191, 0.28); }
.card-accent-pink :deep(.fold-card.closed) { border-left: 3px solid rgba(244, 114, 182, 0.3); }
.card-accent-gold :deep(.fold-card.closed) { border-left: 3px solid rgba(251, 191, 36, 0.28); }
.card-accent-green :deep(.fold-card.closed) { border-left: 3px solid rgba(52, 211, 153, 0.28); }
.card-accent-muted :deep(.fold-card.closed) { border-left: 3px solid rgba(148, 163, 184, 0.22); }
.card-accent-blue :deep(.fold-card:not(.closed)),
.card-accent-blue :deep(.fold-card:hover) { border-left: 3px solid rgba(96, 165, 250, 0.72); }
.card-accent-teal :deep(.fold-card:not(.closed)),
.card-accent-teal :deep(.fold-card:hover) { border-left: 3px solid rgba(45, 212, 191, 0.72); }
.card-accent-pink :deep(.fold-card:not(.closed)),
.card-accent-pink :deep(.fold-card:hover) { border-left: 3px solid rgba(244, 114, 182, 0.75); }
.card-accent-gold :deep(.fold-card:not(.closed)),
.card-accent-gold :deep(.fold-card:hover) { border-left: 3px solid rgba(251, 191, 36, 0.72); }
.card-accent-green :deep(.fold-card:not(.closed)),
.card-accent-green :deep(.fold-card:hover) { border-left: 3px solid rgba(52, 211, 153, 0.72); }
.card-accent-muted :deep(.fold-card:not(.closed)),
.card-accent-muted :deep(.fold-card:hover) { border-left: 3px solid rgba(148, 163, 184, 0.55); }

.pair-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;align-items:start}
.pair-grid>*{min-width:0}
@media(max-width:900px){.pair-grid{grid-template-columns:1fr}}
.stretch-row {
  align-items: stretch;
}
.help-subs {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 10px;
}
.help-sub {
  padding: 7px 11px;
  border-radius: 8px;
  background: var(--card-solid);
  border: 1px solid var(--border);
}
.help-sub summary {
  cursor: pointer;
  font-weight: 600;
  color: var(--text);
  user-select: none;
}
.help-sub ul {
  margin: 6px 0 2px 18px;
  padding: 0;
  color: var(--muted);
  line-height: 1.65;
}
.embed-wrap :deep(> div > .card) {
  background: transparent;
  border: none;
  border-radius: 0;
  padding: 0;
  margin-bottom: 14px;
}
.embed-wrap :deep(> div > .card:last-child) {
  margin-bottom: 0;
}
.embed-wrap :deep(.bento-2 > .card) {
  background: transparent;
  border: none;
  border-radius: 0;
  padding: 0;
  margin-bottom: 0;
}
</style>
