<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { Space, TopCategoryItem } from '../types/vl'
import { buildCategoryMenuSections } from '../utils/categoryGroups'

const props = withDefaults(
  defineProps<{
    modelValue: string
    space: Space
    topCategories?: TopCategoryItem[] | null
    categoryCounts?: Record<string, number> | null
    totalCount?: number | null
    placeholder?: string
    title?: string
  }>(),
  {
    topCategories: null,
    categoryCounts: null,
    totalCount: null,
    placeholder: '全部类别',
    title: '按侧边栏大类或精细子类筛选',
  },
)

const emit = defineEmits<{
  (e: 'update:modelValue', value: string): void
  (e: 'change', value: string): void
}>()

const open = ref(false)
const triggerRef = ref<HTMLButtonElement | null>(null)
const menuRef = ref<HTMLDivElement | null>(null)
const menuStyle = ref<Record<string, string>>({})

const sections = computed(() =>
  buildCategoryMenuSections(props.space, props.topCategories, props.categoryCounts),
)

const selectedMeta = computed<{ label: string; count: number | null } | null>(() => {
  const val = String(props.modelValue || '').trim()
  if (!val) return null
  for (const sec of sections.value) {
    if (sec.header?.clickable && sec.header.value === val) {
      return { label: sec.header.label, count: sec.header.count ?? null }
    }
    for (const it of sec.items) {
      if (it.value === val) {
        return { label: it.label, count: it.count }
      }
    }
  }
  return { label: val, count: null }
})

const allCountDisplay = computed<number | null>(() => {
  if (typeof props.totalCount === 'number' && Number.isFinite(props.totalCount) && props.totalCount >= 0) {
    return Math.floor(props.totalCount)
  }
  if (props.space === 'midnight' && props.categoryCounts && typeof props.categoryCounts['午夜剧场'] === 'number') {
    return props.categoryCounts['午夜剧场']
  }
  return null
})

const spaceThemeClass = computed(() => {
  if (props.space === 'midnight') return 'sp-mid'
  if (props.space === 'av') return 'sp-av'
  return 'sp-reg'
})

function updateMenuPosition() {
  const btn = triggerRef.value
  if (!btn) return
  const rect = btn.getBoundingClientRect()
  const menuW = 196
  const vw = window.innerWidth || 1280
  const vh = window.innerHeight || 800
  let left = rect.left
  if (left + menuW > vw - 12) {
    left = Math.max(12, rect.right - menuW)
  }
  const spaceBelow = vh - rect.bottom - 14
  const spaceAbove = rect.top - 14
  const maxH = Math.min(460, Math.max(220, spaceBelow >= 260 ? spaceBelow : Math.max(spaceBelow, spaceAbove)))
  const openUp = spaceBelow < 240 && spaceAbove > spaceBelow
  if (openUp) {
    menuStyle.value = {
      position: 'fixed',
      left: `${Math.round(left)}px`,
      bottom: `${Math.round(vh - rect.top + 6)}px`,
      width: `${menuW}px`,
      maxHeight: `${Math.round(maxH)}px`,
      zIndex: '2200',
    }
  } else {
    menuStyle.value = {
      position: 'fixed',
      left: `${Math.round(left)}px`,
      top: `${Math.round(rect.bottom + 6)}px`,
      width: `${menuW}px`,
      maxHeight: `${Math.round(maxH)}px`,
      zIndex: '2200',
    }
  }
}

function toggleOpen() {
  open.value = !open.value
  if (open.value) {
    void nextTick(updateMenuPosition)
  }
}

function selectValue(val: string) {
  open.value = false
  if (val !== props.modelValue) {
    emit('update:modelValue', val)
    emit('change', val)
  }
}

function onDocPointerDown(ev: MouseEvent) {
  if (!open.value) return
  const t = ev.target as Node | null
  if (triggerRef.value?.contains(t) || menuRef.value?.contains(t)) return
  open.value = false
}

function onDocKeyDown(ev: KeyboardEvent) {
  if (!open.value) return
  if (ev.key === 'Escape') {
    ev.stopPropagation()
    open.value = false
  }
}

function onWinLayoutChange() {
  if (open.value) updateMenuPosition()
}

watch(
  () => props.space,
  () => {
    open.value = false
  },
)

onMounted(() => {
  document.addEventListener('mousedown', onDocPointerDown)
  document.addEventListener('keydown', onDocKeyDown, true)
  window.addEventListener('resize', onWinLayoutChange)
  window.addEventListener('scroll', onWinLayoutChange, true)
})

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onDocPointerDown)
  document.removeEventListener('keydown', onDocKeyDown, true)
  window.removeEventListener('resize', onWinLayoutChange)
  window.removeEventListener('scroll', onWinLayoutChange, true)
})
</script>

<template>
  <button
    ref="triggerRef"
    type="button"
    class="cselect-trigger"
    :class="[spaceThemeClass, { open, active: Boolean(modelValue) }]"
    :title="title"
    :aria-expanded="open"
    aria-haspopup="listbox"
    @click="toggleOpen"
  >
    <span class="cselect-val">
      <template v-if="selectedMeta">
        <span class="cselect-label">{{ selectedMeta.label }}</span>
        <span v-if="selectedMeta.count !== null" class="cselect-val-cnt">({{ selectedMeta.count }})</span>
      </template>
      <template v-else>
        <span class="cselect-label">{{ placeholder }}</span>
      </template>
    </span>
    <svg class="cselect-chev" :class="{ open }" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
      <polyline points="6 9 12 15 18 9" />
    </svg>
  </button>

  <Teleport to="body">
    <div
      v-if="open"
      ref="menuRef"
      class="cselect-menu"
      :class="spaceThemeClass"
      :style="menuStyle"
      role="listbox"
    >
      <button
        type="button"
        class="cselect-item all"
        :class="{ active: !modelValue }"
        @click="selectValue('')"
      >
        <span class="cselect-left">
          <span class="cselect-tick">{{ !modelValue ? '✓' : '' }}</span>
          <span class="cselect-name">{{ placeholder }}</span>
        </span>
        <span v-if="allCountDisplay !== null" class="cselect-cnt">({{ allCountDisplay }})</span>
      </button>

      <template v-for="sec in sections" :key="sec.key">
        <div class="cselect-sep" />

        <template v-if="sec.header">
          <button
            v-if="sec.header.clickable && sec.header.value"
            type="button"
            class="cselect-item group-btn"
            :class="{
              active: modelValue === sec.header.value,
              zero: (sec.header.count ?? 0) === 0,
            }"
            @click="selectValue(sec.header.value)"
          >
            <span class="cselect-left">
              <span class="cselect-tick">{{ modelValue === sec.header.value ? '✓' : '' }}</span>
              <span class="cselect-name">{{ sec.header.label }}</span>
            </span>
            <span v-if="sec.header.count !== undefined" class="cselect-cnt">({{ sec.header.count }})</span>
          </button>
          <div v-else class="cselect-sec-label">{{ sec.header.label }}</div>
        </template>

        <button
          v-for="it in sec.items"
          :key="`${sec.key}-${it.value}`"
          type="button"
          class="cselect-item"
          :class="{
            child: it.isChild,
            'group-btn': !it.isChild,
            active: modelValue === it.value,
            zero: it.count === 0,
          }"
          @click="selectValue(it.value)"
        >
          <span class="cselect-left">
            <span class="cselect-tick">{{ modelValue === it.value ? '✓' : '' }}</span>
            <span class="cselect-name">{{ it.label }}</span>
          </span>
          <span class="cselect-cnt">({{ it.count }})</span>
        </button>
      </template>
    </div>
  </Teleport>
</template>

<style scoped>
.cselect-trigger {
  height: var(--ctrl-h);
  background: var(--card-solid);
  border: 1px solid var(--border2);
  border-radius: 9px;
  color: var(--text);
  padding: 0 10px 0 11px;
  font-size: 12.5px;
  font-family: inherit;
  display: inline-flex;
  align-items: center;
  justify-content: space-between;
  gap: 7px;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
  transition: border-color 0.14s, box-shadow 0.14s, background 0.14s;
}
.cselect-trigger:hover {
  border-color: rgba(255, 255, 255, 0.22);
}
.cselect-trigger.open.sp-reg,
.cselect-trigger.active.sp-reg {
  border-color: rgba(96, 165, 250, 0.65);
}
.cselect-trigger.open.sp-reg {
  box-shadow: 0 0 0 2px rgba(96, 165, 250, 0.16);
}
.cselect-trigger.open.sp-mid,
.cselect-trigger.active.sp-mid {
  border-color: rgba(167, 139, 250, 0.68);
}
.cselect-trigger.open.sp-mid {
  box-shadow: 0 0 0 2px rgba(167, 139, 250, 0.16);
}
.cselect-trigger.open.sp-av,
.cselect-trigger.active.sp-av {
  border-color: rgba(244, 114, 182, 0.68);
}
.cselect-trigger.open.sp-av {
  box-shadow: 0 0 0 2px rgba(244, 114, 182, 0.16);
}
.cselect-val {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
}
.cselect-val-cnt {
  color: var(--muted);
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
}
.cselect-chev {
  width: 13px;
  height: 13px;
  color: var(--muted);
  flex-shrink: 0;
  transition: transform 0.15s ease;
}
.cselect-chev.open {
  transform: rotate(180deg);
}
</style>

<style>
.cselect-menu {
  background: #121825;
  border: 1px solid rgba(255, 255, 255, 0.12);
  border-radius: 11px;
  padding: 5px;
  box-shadow: 0 20px 50px rgba(0, 0, 0, 0.72), 0 0 0 1px rgba(255, 255, 255, 0.03) inset;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-width: thin;
  scrollbar-color: rgba(255, 255, 255, 0.16) transparent;
}
.cselect-item {
  width: 100%;
  border: 0;
  background: transparent;
  font-family: inherit;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 5.5px 9px;
  border-radius: 7px;
  font-size: 12.5px;
  line-height: 1.35;
  color: #c9d3e3;
  cursor: pointer;
  text-align: left;
  transition: background 0.1s, color 0.1s;
}
.cselect-item:hover {
  background: rgba(255, 255, 255, 0.068);
  color: #fff;
}
.cselect-item.all {
  color: #f5f7fb;
  font-weight: 500;
}
.cselect-item.group-btn {
  color: #f5f7fb;
  font-weight: 650;
}
.cselect-item.child {
  padding-left: 19px;
  color: #cfd8e8;
  font-weight: 400;
}
.cselect-item.zero {
  color: #66758c;
}
.cselect-item.zero .cselect-cnt {
  color: #465368;
}
.cselect-item.zero:hover {
  color: #94a3b8;
}
.cselect-left {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
}
.cselect-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.cselect-tick {
  width: 12px;
  font-size: 11px;
  display: inline-flex;
  justify-content: center;
  flex-shrink: 0;
}
.cselect-cnt {
  color: #7c8ba1;
  font-size: 11.5px;
  font-weight: 400;
  font-variant-numeric: tabular-nums;
  margin-left: 8px;
  flex-shrink: 0;
}
.cselect-menu.sp-reg .cselect-item.active {
  background: rgba(96, 165, 250, 0.14);
  color: #93c5fd;
  font-weight: 600;
}
.cselect-menu.sp-reg .cselect-tick {
  color: #60a5fa;
}
.cselect-menu.sp-reg .cselect-item.active .cselect-cnt {
  color: rgba(147, 197, 253, 0.72);
}
.cselect-menu.sp-mid .cselect-item.active {
  background: rgba(167, 139, 250, 0.15);
  color: #c4b5fd;
  font-weight: 600;
}
.cselect-menu.sp-mid .cselect-tick {
  color: #a78bfa;
}
.cselect-menu.sp-mid .cselect-item.active .cselect-cnt {
  color: rgba(196, 181, 253, 0.72);
}
.cselect-menu.sp-av .cselect-item.active {
  background: rgba(244, 114, 182, 0.15);
  color: #f9a8d4;
  font-weight: 600;
}
.cselect-menu.sp-av .cselect-tick {
  color: #f472b6;
}
.cselect-menu.sp-av .cselect-item.active .cselect-cnt {
  color: rgba(249, 168, 212, 0.72);
}
.cselect-sec-label {
  font-size: 11px;
  font-weight: 600;
  color: #64748b;
  padding: 5px 10px 3px;
  letter-spacing: 0.02em;
  user-select: none;
}
.cselect-sep {
  height: 1px;
  background: rgba(255, 255, 255, 0.065);
  margin: 4px 6px;
}
</style>
