<script setup lang="ts">
import { ref, watch } from 'vue'

const props = withDefaults(
  defineProps<{
    foldKey: string
    title: string
    subtitle?: string
    badge?: string
    badgeClass?: string
    defaultClosed?: boolean
    accentColor?: string
    externalTrigger?: { closed: boolean; tick: number } | null
  }>(),
  {
    subtitle: '',
    badge: '',
    badgeClass: 'pill',
    defaultClosed: true,
    accentColor: '',
    externalTrigger: null,
  },
)

const STORAGE_KEY = 'vl-fold-v3'

function readFoldState(): Record<string, boolean> {
  try {
    return JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}') || {}
  } catch {
    return {}
  }
}

function saveFoldState(key: string, closed: boolean) {
  try {
    const cur = readFoldState()
    cur[key] = closed
    localStorage.setItem(STORAGE_KEY, JSON.stringify(cur))
  } catch {
    // 忽略隐私模式存储限制
  }
}

const initMap = readFoldState()
const isClosed = ref<boolean>(
  Object.prototype.hasOwnProperty.call(initMap, props.foldKey) ? Boolean(initMap[props.foldKey]) : props.defaultClosed,
)

watch(
  () => props.externalTrigger?.tick,
  () => {
    if (!props.externalTrigger) return
    isClosed.value = props.externalTrigger.closed
    saveFoldState(props.foldKey, isClosed.value)
  },
)

function toggle() {
  isClosed.value = !isClosed.value
  saveFoldState(props.foldKey, isClosed.value)
}

function onBlankClick(e: MouseEvent) {
  const el = e.target as HTMLElement | null
  if (!el) return
  if (el.closest('button,input,select,textarea,a,label,summary,details,code')) return
  const sel = window.getSelection?.()?.toString().trim()
  if (sel) return
  if (el.classList.contains('fold-card') || el.classList.contains('fold-head') || el.classList.contains('fold-head-left')) {
    toggle()
  }
}
</script>

<template>
  <div
    class="card fold-card"
    :class="{ closed: isClosed }"
    :style="accentColor ? `border-left: 3px solid ${accentColor}` : ''"
    @click="onBlankClick"
  >
    <div class="fold-head" role="button" title="点标题栏或空白处展开/收起" :aria-expanded="!isClosed" @click.stop="toggle">
      <div class="fold-head-left">
        <svg class="fold-chev" :class="{ open: !isClosed }" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
          <polyline points="9 6 15 12 9 18" />
        </svg>
        <div style="min-width:0">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <h2 class="fold-title">{{ title }}</h2>
            <span v-if="badge" :class="badgeClass">{{ badge }}</span>
            <slot name="badges" />
          </div>
          <div v-if="subtitle && !isClosed" class="note" style="margin-top:2px">{{ subtitle }}</div>
        </div>
      </div>
      <div class="fold-head-right" @click.stop>
        <slot name="actions" />
      </div>
    </div>

    <div v-if="!isClosed" class="fold-body">
      <slot />
    </div>
  </div>
</template>

<style scoped>
.fold-card {
  padding: 13px 16px;
  transition: background 0.16s ease, border-color 0.16s ease;
}
.fold-card.closed {
  padding: 12px 16px;
  min-height: 48px;
  display: flex;
  flex-direction: column;
  justify-content: center;
  background: rgba(15, 21, 33, 0.72);
  border-color: rgba(255, 255, 255, 0.06);
}
.fold-card:hover {
  border-color: var(--border2);
}
.fold-card.closed:hover {
  background: rgba(22, 30, 46, 0.88);
}
.fold-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  cursor: pointer;
  user-select: none;
  flex-wrap: wrap;
  outline: none;
}
.fold-head-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex: 1;
}
.fold-head-right {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
}
.fold-title {
  margin: 0;
  font-size: 14px;
  font-weight: 700;
  color: #f8fafc;
  transition: color 0.15s ease;
}
.fold-card.closed .fold-title {
  color: #9fb0c8;
  font-weight: 600;
}
.fold-card.closed:hover .fold-title {
  color: #f1f5f9;
}
.fold-chev {
  width: 14px;
  height: 14px;
  color: #64748b;
  flex-shrink: 0;
  transition: transform 0.18s ease, color 0.15s;
}
.fold-card.closed:hover .fold-chev {
  color: #cbd5e1;
}
.fold-chev.open {
  transform: rotate(90deg);
  color: #e2e8f0;
}
.fold-body {
  margin-top: 13px;
  padding-top: 12px;
  border-top: 1px solid var(--border);
}
</style>
