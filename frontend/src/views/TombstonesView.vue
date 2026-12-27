<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { vlApi } from '../api/client'
import PaginationBar from '../components/PaginationBar.vue'
import { useAppStore } from '../stores/app'
import { spaceLabel, type TombstoneItem } from '../types/vl'
import { thumbUrl } from '../utils/poster'

const store = useAppStore()
const loading = ref(false)
const tombstones = ref<TombstoneItem[]>([])
const q = ref('')
const restoringId = ref('')
const page = ref(1)
const pageSize = 30
const failedImgs = reactive<Record<string, boolean>>({})
const lightbox = ref<TombstoneItem | null>(null)

function displayReason(raw?: string): string {
  const s = String(raw || '').trim()
  if (!s) return '手动移入回收站'
  if (s.includes('自动清理 Emby 合集/目录空壳')) {
    return '已隐藏 Emby 空目录/合集壳（0 字节无视频文件，未删源盘）'
  }
  return s
}

const shown = computed(() => {
  const kw = q.value.trim().toLowerCase()
  if (!kw) return tombstones.value
  return tombstones.value.filter(
    (t) =>
      String(t.title || '').toLowerCase().includes(kw) ||
      String(t.reason || '').toLowerCase().includes(kw) ||
      String(t.work_id || '').toLowerCase().includes(kw),
  )
})

const totalPages = computed(() => Math.max(1, Math.ceil(shown.value.length / pageSize)))
const pagedItems = computed(() => {
  const start = (page.value - 1) * pageSize
  return shown.value.slice(start, start + pageSize)
})

watch(q, () => {
  page.value = 1
})

async function loadAll() {
  loading.value = true
  try {
    const res = await vlApi.listTombstones(store.currentSpace)
    tombstones.value = Array.isArray(res) ? res : []
    page.value = 1
  } catch (err: any) {
    store.toast(err?.message || '读取墓碑回收站失败', 'error')
  } finally {
    loading.value = false
  }
}

async function onRestore(tb: TombstoneItem) {
  restoringId.value = tb.tombstone_id
  try {
    await vlApi.restoreTombstone(tb.tombstone_id)
    store.toast(`已无损恢复：${tb.title || tb.work_id}`)
    await Promise.all([loadAll(), store.loadDashboard()])
  } catch (err: any) {
    store.toast(err?.message || '恢复失败', 'error')
  } finally {
    restoringId.value = ''
  }
}

watch(
  () => store.currentSpace,
  () => {
    loadAll()
  },
)

onMounted(loadAll)
</script>

<template>
  <div>
    <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:16px;flex-wrap:wrap">
      <div>
        <h1 style="margin:0 0 4px;font-size:22px">{{ spaceLabel(store.currentSpace) }} · 墓碑回收站</h1>
        <div class="note">手动删除或清理的作品进入三层墓碑，后续同步绝不加回；严格按空间隔离，随时可一键无损恢复（共 {{ tombstones.length }} 项）</div>
      </div>
      <div style="display:flex;gap:8px;align-items:center">
        <input v-model="q" class="input" placeholder="筛选片名 / 番号或删除原因…" style="width:220px" />
        <button type="button" class="btn ghost sm" :disabled="loading" @click="loadAll">刷新</button>
      </div>
    </div>

    <div class="card">
      <div v-if="loading && !tombstones.length" class="note">正在加载墓碑列表…</div>
      <div v-else-if="shown.length === 0" class="note">
        {{ tombstones.length === 0 ? `当前「${spaceLabel(store.currentSpace)}」空间回收站为空。` : '没有匹配的墓碑条目。' }}
      </div>
      <template v-else>
        <div class="tb-grid">
          <div v-for="tb in pagedItems" :key="tb.tombstone_id" class="tb-row">
            <div class="tb-thumb" :class="{ clickable: (tb as any).poster_url }" title="点击放大" @click="(tb as any).poster_url && (lightbox = tb)">
              <img
                v-if="(tb as any).poster_url && !failedImgs[tb.tombstone_id]"
                :src="thumbUrl((tb as any).poster_url, 240)"
                :alt="tb.title || ''"
                loading="lazy"
                decoding="async"
                @error="failedImgs[tb.tombstone_id] = true"
              />
              <div v-else class="tb-ph">{{ (tb.title || '?').slice(0, 1) }}</div>
            </div>
            <div style="min-width:0;flex:1">
              <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap">
                <strong class="tb-title">{{ tb.title || tb.work_id }}</strong>
                <span v-if="tb.year" class="note">({{ tb.year }})</span>
                <span class="pill">{{ displayReason(tb.reason) }}</span>
              </div>
              <div class="note" style="margin-top:4px;font-size:12px">
                移入时间：{{ (tb.created_at || '').replace('T', ' ').slice(0, 16) }}
              </div>
            </div>
            <button
              type="button"
              class="btn ghost sm"
              :disabled="restoringId === tb.tombstone_id"
              @click="onRestore(tb)"
            >
              {{ restoringId === tb.tombstone_id ? '恢复中…' : '一键无损恢复' }}
            </button>
          </div>
        </div>
        <PaginationBar
          :page="page"
          :total-pages="totalPages"
          :total="shown.length"
          unit="项"
          @change="(p) => { page = p }"
        />
      </template>
    </div>
    <div v-if="lightbox" class="tb-lightbox" @click="lightbox = null">
      <img :src="(lightbox as any).poster_url" :alt="lightbox.title || ''" @click.stop />
      <div class="tb-lightbox-cap">{{ lightbox.title }}<span v-if="lightbox.year"> ({{ lightbox.year }})</span> · 点击空白关闭</div>
    </div>
  </div>
</template>

<style scoped>
.tb-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(440px, 1fr));
  gap: 12px;
}
.tb-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 12px 14px;
  border-radius: 12px;
  background: var(--card-solid);
  border: 1px solid var(--border);
}
.tb-thumb {
  width: 64px;
  height: 96px;
  border-radius: 8px;
  overflow: hidden;
  flex-shrink: 0;
  background: #111722;
  border: 1px solid rgba(255, 255, 255, 0.08);
}
.tb-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.tb-ph {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 18px;
  font-weight: 700;
  color: #64748b;
  background: linear-gradient(145deg, rgba(59, 130, 246, 0.14), rgba(167, 139, 250, 0.12));
}
.tb-title {
  color: var(--text);
  word-break: break-word;
}
.tb-thumb.clickable{cursor:zoom-in}
.tb-lightbox{position:fixed;inset:0;z-index:999;background:rgba(0,0,0,.88);display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;padding:24px}
.tb-lightbox img{max-width:min(92vw,720px);max-height:84vh;object-fit:contain;border-radius:12px;box-shadow:0 20px 60px rgba(0,0,0,.6)}
.tb-lightbox-cap{color:#e2e8f0;font-size:14px}
@media (max-width: 640px) {
  .tb-grid {
    grid-template-columns: 1fr;
  }
}
</style>
