<script setup lang="ts">
import { computed, onMounted, onUnmounted } from 'vue'
import { useRoute } from 'vue-router'
import SidebarNav from './components/SidebarNav.vue'
import WorkDetailModal from './components/WorkDetailModal.vue'
import { useAppStore } from './stores/app'

const store = useAppStore()
const route = useRoute()

const isPublicPage = computed(() => Boolean(route.meta.public))

function onKeyDown(ev: KeyboardEvent) {
  if (ev.key !== 'Escape') return
  if (store.activeWorkId) {
    store.closeWork()
    return
  }
  // 复原旧版 Esc 秒回常规空间快捷隐私保护
  if (store.currentSpace !== 'regular' && store.allowedSpaces.includes('regular')) {
    store.switchSpace('regular')
    store.toast('已按 Esc 秒回常规空间')
  }
}

onMounted(async () => {
  window.addEventListener('keydown', onKeyDown)
  await store.initAuth()
  if (store.isAuthenticated && !isPublicPage.value) {
    await store.loadDashboard()
  }
})

onUnmounted(() => {
  window.removeEventListener('keydown', onKeyDown)
})
</script>

<template>
  <div v-if="isPublicPage">
    <router-view />
  </div>
  <div v-else class="layout-shell">
    <SidebarNav />
    <main class="main-area">
      <router-view />
    </main>
  </div>

  <WorkDetailModal />

  <div class="toast-box" aria-live="polite">
    <div
      v-for="t in store.toasts"
      :key="t.id"
      class="toast-item"
      :style="t.kind === 'error' ? 'border-color: rgba(248,113,113,.65); color: #fecaca' : ''"
    >
      {{ t.text }}
    </div>
  </div>
</template>
