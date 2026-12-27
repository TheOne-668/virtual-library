<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { useAppStore } from '../../stores/app'

const route = useRoute()
const store = useAppStore()

const activeSourcesCount = computed(() => (store.dashboard?.sources || []).filter((s) => s.enabled).length)
const totalSourcesCount = computed(() => (store.dashboard?.sources || []).length)
const pendingCount = computed(() => store.dashboard?.totals?.pending_review || 0)
const missingCount = computed(() => store.dashboard?.totals?.missing_center_total || 0)

const tabs = [
  { to: '/settings/sources', name: 'settings-sources', label: '① 媒体源与线路', hint: '基本盘 · 供源池 · 排序链' },
  { to: '/settings/integrations', name: 'settings-integrations', label: '② 同步与外部集成', hint: 'MP · AVDB · Trakt · TMDB' },
  { to: '/settings/security', name: 'settings-security', label: '③ 三空间与账号', hint: '挂载 · 密码锁 · 成员管理' },
  { to: '/settings/display', name: 'settings-display', label: '④ 复核与封面工坊', hint: '灰区复核 · 洗版 · 封面上传' },
  { to: '/settings/mapping', name: 'settings-mapping', label: '⑤ 映射设置', hint: '主库排序 · 合集子表 · 升主' },
  { to: '/settings/system', name: 'settings-system', label: '⑥ 系统与防灾备份', hint: 'WebDAV · 快照恢复 · 墓碑' },
]
</script>

<template>
  <div>
    <!-- 顶部状态概览条 -->
    <div class="set-hero">
      <div>
        <h1 style="margin:0 0 4px;font-size:21px">V3 设置与系统维护中心</h1>
        <div class="note">
          双体系分域治理：<span style="color:#93c5fd">蓝色卡片 = 影视（常规/午夜）</span> ·
          <span style="color:#f472b6">粉色卡片 = AV 独立域</span>
        </div>
      </div>
      <div class="set-stats">
        <div class="stat-chip">
          <span class="note">版本</span>
          <strong>v{{ store.appVersion || store.dashboard?.version || '—' }}</strong>
        </div>
        <div class="stat-chip">
          <span class="note">活跃源</span>
          <strong style="color:var(--green)">{{ activeSourcesCount }} / {{ totalSourcesCount }}</strong>
        </div>
        <div class="stat-chip">
          <span class="note">缺源中心</span>
          <strong :style="{ color: missingCount > 0 ? 'var(--amber)' : 'var(--text2)' }">{{ missingCount }}</strong>
        </div>
        <div class="stat-chip">
          <span class="note">待复核</span>
          <strong :style="{ color: pendingCount > 0 ? 'var(--amber)' : 'var(--green)' }">{{ pendingCount }}</strong>
        </div>
      </div>
    </div>

    <!-- 分区导航卡片条 -->
    <div class="set-tabs">
      <RouterLink
        v-for="t in tabs"
        :key="t.name"
        :to="t.to"
        class="set-tab"
        :class="{ active: route.name === t.name }"
      >
        <div class="set-tab-title">{{ t.label }}</div>
        <div class="set-tab-hint">{{ t.hint }}</div>
      </RouterLink>
    </div>

    <router-view />
  </div>
</template>

<style scoped>
.set-hero {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}
.set-stats {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.stat-chip {
  display: flex;
  flex-direction: column;
  padding: 6px 12px;
  border-radius: 10px;
  background: var(--card);
  border: 1px solid var(--border);
  min-width: 78px;
}
.stat-chip strong {
  font-size: 14px;
  margin-top: 1px;
}
.set-tabs {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 8px;
  margin-bottom: 16px;
}
.set-tab {
  padding: 10px 12px;
  border-radius: 11px;
  background: var(--card);
  border: 1px solid var(--border);
  color: var(--text2);
  transition: all 0.15s;
}
.set-tab:hover {
  border-color: var(--border-hi);
  color: #fff;
}
.set-tab.active {
  background: linear-gradient(135deg, rgba(59, 130, 246, 0.2) 0%, rgba(99, 102, 241, 0.16) 100%);
  border-color: rgba(96, 165, 250, 0.55);
  color: #fff;
}
.set-tab-title {
  font-size: 13px;
  font-weight: 700;
}
.set-tab-hint {
  font-size: 11px;
  color: var(--muted);
  margin-top: 2px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
@media (max-width: 1200px) {
  .set-tabs {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 960px) {
  .set-tabs {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
