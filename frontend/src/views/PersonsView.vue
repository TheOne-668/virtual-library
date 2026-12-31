<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { vlApi } from '../api/client'
import { useAppStore } from '../stores/app'
import { spaceLabel, type FavoritePerson, type PersonSearchCandidate } from '../types/vl'

const store = useAppStore()
const router = useRouter()

const loading = ref(false)
const persons = ref<FavoritePerson[]>([])
const searchQ = ref('')
const searchNote = ref('')
const searching = ref(false)
const candidates = ref<PersonSearchCandidate[]>([])
const expandedCards = reactive<Record<string, boolean>>({})
const failedAvatars = reactive<Record<string, boolean>>({})

function displayRole(role?: string) {
  const r = String(role || '').trim()
  if (store.currentSpace === 'av') {
    if (!r || r === '演员') return '女优'
  }
  return r || '演员'
}

function compactTitleChip(raw: string): string {
  const s = String(raw || '').trim()
  if (!s) return ''
  if (store.currentSpace === 'av') {
    const m = s.match(/\b([A-Za-z]{2,7}-\d{2,6}|FC2-?PPV-?\d{5,8})\b/i)
    if (m) return m[1].toUpperCase()
  }
  return s.length > 16 ? `${s.slice(0, 15)}…` : s
}

function toggleExpand(pid: string) {
  expandedCards[pid] = !expandedCards[pid]
}

const personsSpaceCache: Record<string, FavoritePerson[]> = {}
let personsSeq = 0

async function loadPersons() {
  const sp = store.currentSpace
  const seq = ++personsSeq
  const cached = personsSpaceCache[sp]
  if (cached) {
    persons.value = cached
    loading.value = false
  } else {
    loading.value = true
  }
  try {
    const list = await vlApi.listFavoritePersons(sp)
    personsSpaceCache[sp] = list
    if (seq !== personsSeq || store.currentSpace !== sp) return
    persons.value = list
  } catch (err: any) {
    if (seq === personsSeq && !cached) store.toast(err?.message || '读取人物收藏失败', 'error')
  } finally {
    if (seq === personsSeq) loading.value = false
  }
}

async function onSearch() {
  if (!searchQ.value.trim()) return
  searching.value = true
  try {
    const res = await vlApi.searchPersons(searchQ.value.trim(), store.currentSpace)
    candidates.value = res.items || []
    if (candidates.value.length === 0) {
      candidates.value = [{ name: searchQ.value.trim(), role: store.currentSpace === 'av' ? '女优' : '演员', known_for: [] }]
    }
  } catch (err: any) {
    store.toast(err?.message || '搜索人物失败', 'error')
  } finally {
    searching.value = false
  }
}

async function onAdd(c: PersonSearchCandidate) {
  try {
    await vlApi.addFavoritePerson({
      name: c.name,
      role: c.role || (store.currentSpace === 'av' ? '女优' : '演员'),
      note: searchNote.value.trim(),
      tmdb_person_id: c.tmdb_person_id,
      avatar_path: c.avatar_path,
      known_for: c.known_for,
      scope: store.currentSpace,
    })
    store.toast(`已收藏「${c.name}」至${spaceLabel(store.currentSpace)}空间`)
    candidates.value = []
    searchQ.value = ''
    searchNote.value = ''
    await loadPersons()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '收藏失败', 'error')
  }
}

async function onRemove(name: string) {
  if (!window.confirm(`确定取消收藏「${name}」吗？`)) return
  try {
    await vlApi.removeFavoritePerson(name)
    store.toast(`已取消收藏：${name}`)
    await loadPersons()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '取消收藏失败', 'error')
  }
}

function viewWorks(name: string) {
  router.push({ path: '/library', query: { person: name } })
}

watch(
  () => store.currentSpace,
  () => {
    candidates.value = []
    loadPersons()
  },
)

onMounted(loadPersons)
</script>

<template>
  <div>
    <div style="margin-bottom:14px">
      <h1 style="margin:0 0 4px;font-size:21px">{{ spaceLabel(store.currentSpace) }} · {{ store.currentSpace === 'av' ? '女优 / 主播收藏墙' : '人物收藏墙' }}</h1>
      <div class="note">
        {{ store.currentSpace === 'av' ? 'AV 独立域优先检索本地 AV 账本女优与主播（不查 TMDB），严格与影视空间隔离' : '严格三空间隔离（常规 / 午夜 / AV 互不串人），自动同步至 Vidora /emby/Persons' }}
      </div>
    </div>

    <!-- 搜索添加人物 -->
    <div class="card">
      <div style="font-weight:700;margin-bottom:8px">{{ store.currentSpace === 'av' ? '搜索并收藏女优 / 主播' : '搜索并收藏演员 / 导演' }}</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <input
          v-model="searchQ"
          class="input"
          :placeholder="store.currentSpace === 'av' ? '输入女优或主播姓名回车搜索（优先匹配本地 AV 库）…' : '输入演员或导演姓名回车搜索…'"
          style="flex:1;min-width:190px"
          @keyup.enter="onSearch"
        />
        <input v-model="searchNote" class="input" placeholder="备注（可选）" style="width:180px" />
        <button type="button" class="btn sm" :disabled="searching" @click="onSearch">
          {{ searching ? '搜索中…' : store.currentSpace === 'av' ? '搜索女优 / 主播' : '搜索人物' }}
        </button>
      </div>

      <div v-if="candidates.length > 0" style="display:flex;flex-direction:column;gap:8px;margin-top:12px">
        <div v-for="(c, idx) in candidates" :key="`${c.name}-${idx}`" class="cand-row">
          <div style="display:flex;align-items:center;gap:10px;min-width:0;flex:1">
            <img v-if="c.avatar_url" :src="c.avatar_url" class="avatar-sm" />
            <div style="min-width:0">
              <strong>{{ c.name }}</strong>
              <span v-if="c.role" class="pill" style="margin-left:6px">{{ displayRole(c.role) }}</span>
              <div v-if="c.known_for?.length" class="note cand-known">代表作：{{ c.known_for.join(' / ') }}</div>
            </div>
          </div>
          <button type="button" class="btn sm" @click="onAdd(c)">+ 收藏至{{ spaceLabel(store.currentSpace) }}</button>
        </div>
      </div>
    </div>

    <!-- 人物收藏网格 -->
    <div v-if="loading && !persons.length" class="card"><span class="note">加载人物墙中…</span></div>
    <div v-else-if="persons.length === 0" class="card" style="text-align:center;padding:38px">
      <div style="font-weight:700;margin-bottom:4px">{{ store.currentSpace === 'av' ? '当前空间尚未收藏女优 / 创作者' : '当前空间尚未收藏人物' }}</div>
      <div class="note">
        {{
          store.currentSpace === 'av'
            ? '通过上方搜索框可为「AV」空间独立添加女优或创作者。'
            : `通过上方搜索框可为「${spaceLabel(store.currentSpace)}」空间独立添加演员或导演。`
        }}
      </div>
    </div>
    <div v-else class="person-grid">
      <div v-for="p in persons" :key="p.person_id" class="card person-card" style="margin-bottom:0">
        <div style="display:flex;align-items:center;gap:12px;margin-bottom:10px">
          <img
            v-if="p.avatar_url && !failedAvatars[p.person_id]"
            :src="p.avatar_url"
            class="avatar-md"
            loading="lazy"
            @error="failedAvatars[p.person_id] = true"
          />
          <div v-else class="avatar-md placeholder">{{ p.name.slice(0, 1) }}</div>
          <div style="min-width:0">
            <div style="font-size:15px;font-weight:700">{{ p.name }}</div>
            <div class="note">{{ displayRole(p.role) }} · 库内 {{ p.work_count }} 部</div>
          </div>
        </div>
        <div class="sample-box" :class="{ empty: !p.sample_titles?.length }">
          <div v-if="p.sample_titles?.length" class="sample-head clickable" @click="toggleExpand(p.person_id)">
            <span class="note">库内代表作（{{ p.sample_titles.length }}）</span>
            <span class="expand-link">
              {{ expandedCards[p.person_id] ? '收起简介 ▴' : '展开简介 ▾' }}
            </span>
          </div>
          <div v-if="p.sample_titles?.length && !expandedCards[p.person_id]" class="sample-collapsed">
            <template v-if="store.currentSpace === 'av'">
              <span v-for="(t, i) in p.sample_titles.slice(0, 5)" :key="i" class="sample-chip" :title="t">
                {{ compactTitleChip(t) }}
              </span>
              <span v-if="p.sample_titles.length > 5" class="note">+{{ p.sample_titles.length - 5 }}</span>
            </template>
            <div v-else class="note sample-clamp">{{ p.sample_titles.join(' / ') }}</div>
          </div>
          <ul v-else-if="p.sample_titles?.length" class="sample-list">
            <li v-for="(t, i) in p.sample_titles" :key="i">{{ t }}</li>
          </ul>
        </div>
        <div style="display:flex;gap:8px;margin-top:auto">
          <button type="button" class="btn ghost sm" style="flex:1" @click="viewWorks(p.name)">查看全部作品</button>
          <button type="button" class="btn danger sm" @click="onRemove(p.name)">取消收藏</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.person-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 12px;
  align-items: stretch;
}
.person-card {
  display: flex;
  flex-direction: column;
  height: 100%;
  box-sizing: border-box;
}
.cand-known {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.sample-box {
  min-height: 74px;
  box-sizing: border-box;
  margin-bottom: 11px;
  padding: 8px 10px;
  border-radius: 9px;
  background: rgba(255, 255, 255, 0.025);
  border: 1px solid rgba(255, 255, 255, 0.06);
}
.sample-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-bottom: 6px;
}
.expand-link {
  border: 0;
  background: transparent;
  color: #93c5fd;
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
  padding: 0;
}
.expand-link:hover {
  color: #dbeafe;
  text-decoration: underline;
}
.sample-collapsed {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  align-items: center;
}
.sample-chip {
  flex: 1 1 calc(50% - 3px);
  max-width: calc(50% - 3px);
  box-sizing: border-box;
  text-align: center;
  font-size: 11.5px;
  padding: 2px 7px;
  border-radius: 6px;
  background: rgba(255, 255, 255, 0.06);
  color: var(--text2);
  border: 1px solid rgba(255, 255, 255, 0.08);
  max-width: 100%;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.sample-clamp {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  line-height: 1.5;
}
.sample-list {
  margin: 0;
  padding-left: 16px;
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--muted);
  max-height: 220px;
  overflow-y: auto;
}
.avatar-md {
  width: 50px;
  height: 50px;
  border-radius: 50%;
  object-fit: cover;
  border: 1px solid var(--border);
  flex-shrink: 0;
}
.avatar-md.placeholder {
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--bg-elev);
  font-weight: 700;
  color: var(--accent);
}
.avatar-sm {
  width: 36px;
  height: 36px;
  border-radius: 50%;
  object-fit: cover;
}
.cand-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 10px;
  border-radius: 9px;
  background: var(--bg-elev);
  border: 1px solid var(--border);
}
</style>
