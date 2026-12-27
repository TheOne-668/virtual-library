<script setup lang="ts">
import { ref } from 'vue'
import { GUIDE_SECTIONS } from '../content/guideSections'

// 默认展开第 1 节（架构冻结宪法与五层总体蓝图），其余折叠按需点开
const opened = ref<number[]>([0])

function toggle(idx: number) {
  if (opened.value.includes(idx)) {
    opened.value = opened.value.filter((i) => i !== idx)
  } else {
    opened.value = [...opened.value, idx]
  }
}

function cleanTitle(raw: string): string {
  return String(raw || '').replace(/^[一二三四五六七八九十]+、\s*/, '')
}
</script>

<template>
  <div>
    <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:14px;flex-wrap:wrap">
      <div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:4px">
          <h1 style="margin:0;font-size:21px">Virtual Library V3.5 · 冻结架构基线（C1–C24）与 12 大流程图解</h1>
          <span class="pill blue">Architecture Frozen · C1–C24</span>
        </div>
        <div class="note">常规 / 午夜 / AV 三空间硬隔离 · 永久 work_id 资产账本 · 收藏分级与墓碑可控清理 · PG 短事务红线 · 整行点击标题栏即可折叠/展开</div>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button type="button" class="btn ghost sm" @click="opened = GUIDE_SECTIONS.map((_, i) => i)">全部展开 ({{ GUIDE_SECTIONS.length }})</button>
        <button type="button" class="btn ghost sm" @click="opened = []">全部收起</button>
      </div>
    </div>

    <!-- 12 大原生暗色 SVG 架构卡片（统一全局整行可折叠风格） -->
    <div style="display:flex;flex-direction:column;gap:10px">
      <div
        v-for="(sec, idx) in GUIDE_SECTIONS"
        :id="sec.id"
        :key="sec.id"
        class="card guide-card"
        :class="{ 'is-open': opened.includes(idx) }"
        style="margin-bottom:0"
      >
        <div
          class="guide-head"
          role="button"
          tabindex="0"
          :aria-expanded="opened.includes(idx)"
          @click="toggle(idx)"
          @keydown.enter.prevent="toggle(idx)"
        >
          <div class="guide-head-left">
            <svg
              class="guide-chev"
              :class="{ open: opened.includes(idx) }"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2.3"
              stroke-linecap="round"
              stroke-linejoin="round"
            >
              <polyline points="6 9 12 15 18 9" />
            </svg>
            <span class="guide-num">{{ String(idx + 1).padStart(2, '0') }}</span>
            <strong class="guide-title">{{ cleanTitle(sec.title) }}</strong>
          </div>
          <span class="note guide-hint">{{ opened.includes(idx) ? '点击收起' : '点击展开' }}</span>
        </div>
        <div v-if="opened.includes(idx)" class="guide-body" v-html="sec.html" />
      </div>
    </div>
  </div>
</template>

<style scoped>
.guide-card {
  padding: 0;
  overflow: hidden;
  transition: border-color 0.16s, background 0.16s;
}
.guide-card:not(.is-open) {
  background: rgba(17, 23, 36, 0.56);
  border-color: rgba(255, 255, 255, 0.06);
}
.guide-card:not(.is-open):hover {
  border-color: rgba(255, 255, 255, 0.14);
}
.guide-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 13px 16px;
  cursor: pointer;
  user-select: none;
}
.guide-head-left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.guide-chev {
  width: 15px;
  height: 15px;
  color: var(--muted);
  flex-shrink: 0;
  transform: rotate(-90deg);
  transition: transform 0.16s ease, color 0.16s ease;
}
.guide-chev.open {
  transform: rotate(0deg);
  color: var(--accent);
}
.guide-num {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 26px;
  height: 22px;
  padding: 0 6px;
  border-radius: 7px;
  font-size: 11.5px;
  font-weight: 700;
  color: #93c5fd;
  background: rgba(59, 130, 246, 0.14);
  border: 1px solid rgba(96, 165, 250, 0.28);
  flex-shrink: 0;
}
.guide-title {
  font-size: 14.5px;
  color: var(--text);
  line-height: 1.35;
}
.guide-card:not(.is-open) .guide-title {
  color: #cbd5e1;
}
.guide-hint {
  font-size: 11.5px;
  flex-shrink: 0;
  opacity: 0.72;
}
.guide-body {
  padding: 14px 16px 16px;
  border-top: 1px solid var(--border);
  color: var(--text2);
  font-size: 13px;
  line-height: 1.65;
}
.guide-body :deep(.svg-wrap) {
  margin-top: 12px;
  overflow-x: auto;
  border-radius: 12px;
  background: #0b101d;
  border: 1px solid var(--border);
  padding: 14px;
}
.guide-body :deep(svg) {
  width: 100%;
  max-width: 940px;
  min-width: 720px;
  height: auto;
  margin: 0 auto;
  display: block;
  font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Helvetica Neue", sans-serif;
}
.guide-body :deep(svg text) {
  letter-spacing: 0.1px;
}
.guide-body :deep(.vision-grid),
.guide-body :deep(.freeze-grid),
.guide-body :deep(.guide-grid),
.guide-body :deep(.sc-list),
.guide-body :deep(.grid-2),
.guide-body :deep(.grid-3),
.guide-body :deep(.grid-4),
.guide-body :deep(.g-grid) {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 10px;
  margin-bottom: 10px;
}
.guide-body :deep(.freeze-grid) {
  grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
}
.guide-body :deep(.v-card),
.guide-body :deep(.g-card),
.guide-body :deep(.g-box),
.guide-body :deep(.sc-item),
.guide-body :deep(.rule-box),
.guide-body :deep(.freeze-card) {
  background: var(--bg-elev);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 11px 13px;
}
.guide-body :deep(.freeze-card.redline) {
  border-color: rgba(248, 113, 113, 0.34);
  background: rgba(248, 113, 113, 0.05);
}
.guide-body :deep(.freeze-card.extend) {
  border-color: rgba(52, 211, 153, 0.32);
  background: rgba(52, 211, 153, 0.05);
}
.guide-body :deep(.sc-q) {
  font-weight: 700;
  font-size: 13px;
  color: var(--text);
  margin-bottom: 4px;
}
.guide-body :deep(.sc-a) {
  font-size: 12.5px;
  color: var(--muted);
  line-height: 1.55;
}
.guide-body :deep(.v-num) {
  font-size: 11px;
  font-weight: 700;
  color: #93c5fd;
  letter-spacing: 0.5px;
  margin-bottom: 4px;
}
.guide-body :deep(h3),
.guide-body :deep(h4) {
  margin: 0 0 6px;
  font-size: 14px;
  color: var(--text);
}
.guide-body :deep(p) {
  margin: 4px 0;
}
.guide-body :deep(ul) {
  margin: 6px 0 0;
  padding-left: 18px;
}
.guide-body :deep(li) {
  margin: 4px 0;
}
.guide-body :deep(table) {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
  margin-top: 8px;
}
.guide-body :deep(th),
.guide-body :deep(td) {
  padding: 7px 9px;
  border: 1px solid var(--border);
  text-align: left;
}
.guide-body :deep(th) {
  background: var(--bg-elev);
  color: var(--text);
}
.guide-body :deep(.note-box),
.guide-body :deep(.warn-box) {
  margin-top: 10px;
  padding: 10px 12px;
  border-radius: 9px;
  background: rgba(59, 130, 246, 0.08);
  border: 1px solid rgba(96, 165, 250, 0.3);
}
</style>
