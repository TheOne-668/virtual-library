<script setup lang="ts">
import { ref, watch } from 'vue'

const props = withDefaults(
  defineProps<{
    page: number
    totalPages: number
    total: number
    unit?: string
  }>(),
  {
    unit: '部',
  },
)

const emit = defineEmits<{
  (e: 'change', page: number): void
}>()

const jumpInput = ref('')

watch(
  () => props.page,
  () => {
    jumpInput.value = ''
  },
)

function scrollToTop() {
  const main = document.querySelector('main.main-area')
  if (main) main.scrollTo({ top: 0, behavior: 'smooth' })
  window.scrollTo({ top: 0, behavior: 'smooth' })
}

function go(target: number) {
  const clamped = Math.max(1, Math.min(props.totalPages, Math.floor(target)))
  if (clamped === props.page) return
  emit('change', clamped)
  scrollToTop()
}

function onJump() {
  const n = Number.parseInt(jumpInput.value.trim(), 10)
  if (!Number.isFinite(n)) return
  go(n)
  jumpInput.value = ''
}
</script>

<template>
  <div v-if="totalPages > 1" class="pg-bar">
    <button type="button" class="pg-btn" :disabled="page <= 1" @click="go(1)">首页</button>
    <button type="button" class="pg-btn" :disabled="page <= 1" @click="go(page - 1)">上一页</button>

    <span class="pg-info">第 <strong>{{ page }}</strong> / {{ totalPages }} 页（共 {{ total }} {{ unit }}）</span>

    <button type="button" class="pg-btn" :disabled="page >= totalPages" @click="go(page + 1)">下一页</button>
    <button type="button" class="pg-btn" :disabled="page >= totalPages" @click="go(totalPages)">尾页</button>

    <span class="pg-jump">
      <input
        v-model="jumpInput"
        type="number"
        min="1"
        :max="totalPages"
        class="pg-input"
        placeholder="页码"
        aria-label="跳转页码"
        @keydown.enter.prevent="onJump"
      />
      <button
        type="button"
        class="pg-btn pg-go"
        :disabled="!jumpInput.trim()"
        @click="onJump"
      >
        跳转
      </button>
    </span>
  </div>
</template>

<style scoped>
.pg-bar {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 20px;
}
.pg-btn {
  height: 31px;
  padding: 0 11px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.03);
  color: var(--text);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition: color 0.14s, border-color 0.14s, background 0.14s, opacity 0.14s;
}
.pg-btn:hover:not(:disabled) {
  border-color: var(--border-hi);
  background: rgba(255, 255, 255, 0.08);
  color: #fff;
}
.pg-btn:disabled {
  opacity: 0.34;
  cursor: not-allowed;
  color: var(--muted);
}
.pg-info {
  font-size: 12.5px;
  color: var(--muted);
  padding: 0 4px;
  white-space: nowrap;
}
.pg-info strong {
  color: var(--text);
  font-weight: 600;
}
.pg-jump {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  margin-left: 4px;
}
.pg-input {
  width: 64px;
  height: 31px;
  padding: 0 8px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: rgba(15, 22, 36, 0.72);
  color: var(--text);
  font-size: 12.5px;
  text-align: center;
  outline: none;
  appearance: textfield;
  -moz-appearance: textfield;
}
.pg-input::-webkit-outer-spin-button,
.pg-input::-webkit-inner-spin-button {
  -webkit-appearance: none;
  margin: 0;
}
.pg-input:focus {
  border-color: var(--accent);
}
</style>
