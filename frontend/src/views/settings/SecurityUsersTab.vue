<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { vlApi } from '../../api/client'
import { useBtnFeedback } from '../../composables/useBtnFeedback'
import { useAppStore } from '../../stores/app'
import { spaceLabel, type Space, type SpaceLockItem, type VlUserInfo } from '../../types/vl'
import { copyText } from '../../utils/clipboard'

const props = defineProps<{ section?: 'all' | 'mount-locks' | 'users' }>()
const showSec = (k: 'mount-locks' | 'users') => !props.section || props.section === 'all' || props.section === k
const store = useAppStore()
const router = useRouter()
const fb = useBtnFeedback()

const locks = ref<SpaceLockItem[]>([])
const users = ref<VlUserInfo[]>([])
const loading = ref(false)
const loadedOnce = ref(false)

const editingUserId = ref<string | null>(null)
const editUserDraft = reactive({
  display_name: '',
  password: '',
  role: 'user',
  enabled: true,
  is_kids: false,
  age_tier: '7-12',
  max_certification: 'PG',
})
const insightsUser = ref<VlUserInfo | null>(null)
const insightsData = ref<any>(null)
const loadingInsights = ref(false)

const lockDrafts = reactive<Record<Space, { password: string; login_alias: string }>>({
  regular: { password: '', login_alias: '' },
  midnight: { password: '', login_alias: '' },
  av: { password: '', login_alias: '' },
})

const userSpaceDrafts = reactive<Record<string, Space[]>>({})

const newUser = reactive({
  username: '',
  display_name: '',
  password: '',
  role: 'user' as 'user' | 'admin',
  spaces: ['regular'] as Space[],
  is_kids: false,
  age_tier: '7-12',
  max_certification: 'PG',
})

const lanHost = ref('')
const tailscaleHost = ref('')
const parentPinDraft = ref('')
const parentPinClearPw = ref('')

async function onSaveParentPin(clear = false) {
  try {
    if (!clear && !/^\d{4,6}$/.test(parentPinDraft.value.trim())) {
      store.toast('家长儿童锁 PIN 须为 4~6 位纯数字', 'error')
      return
    }
    await fb.run(
      clear ? 'clear-parent-pin' : 'save-parent-pin',
      () =>
        vlApi.updateParentPin(
          clear
            ? { clear: true, current_password: parentPinClearPw.value }
            : { pin: parentPinDraft.value.trim() },
        ),
      { loadingLabel: clear ? '清除中…' : '保存中…', okLabel: clear ? '✓ 已清除' : '✓ 已保存' },
    )
    parentPinDraft.value = ''
    parentPinClearPw.value = ''
    await store.initAuth(true)
    store.toast(clear ? '已清除家长儿童锁 PIN' : '家长儿童锁 PIN 已生效（退出儿童模式时验证）')
  } catch (err: any) {
    store.toast(err?.message || '操作家长 PIN 失败', 'error')
  }
}

const originUrl = computed(() => (lanHost.value ? `http://${lanHost.value}` : window.location.origin))
const tailscaleOrigin = computed(() => (tailscaleHost.value ? `http://${tailscaleHost.value}` : ''))

const lockBySpace = computed(() => {
  const m: Record<string, SpaceLockItem> = {}
  for (const lk of locks.value) m[lk.space] = lk
  return m
})

// #12 明确标出 /常规 与 /午夜 中文路径同样有效
const mountEntries = computed(() => {
  const list: Array<{ space: Space; title: string; defaultPath: string; cnAlias: string; note: string; pill: string }> = [
    { space: 'regular', title: '常规影院虚拟服', defaultPath: '/regular', cnAlias: '/常规', note: '客厅主设备挂载，纯净无午夜/AV（/regular 与 /常规 均有效）', pill: 'blue' },
    { space: 'midnight', title: '午夜剧场独立虚拟服', defaultPath: '/midnight', cnAlias: '/午夜', note: '独立 ServerId 与独立会话（/midnight 与 /午夜 均有效）', pill: 'purple' },
    { space: 'av', title: 'AV 独立域虚拟服', defaultPath: '/AV', cnAlias: '', note: '物理隔离 ServerId，绝不与常规/午夜串流（/AV 与 /av 均有效）', pill: 'pink' },
  ]
  return list
    .filter((x) => store.allowedSpaces.includes(x.space))
    .map((x) => {
      const lk = lockBySpace.value[x.space]
      const customSlug = lk?.custom_path_slug ? `/${lk.custom_path_slug.replace(/^\/+/, '')}` : ''
      const hideDefault = Boolean(lk?.hide_default_slug)
      const path = customSlug && hideDefault ? customSlug : x.defaultPath
      return { ...x, path, customSlug, hideDefault }
    })
})

async function loadAll(silent = false) {
  if (!silent && !loadedOnce.value) loading.value = true
  try {
    const [lockRes, userRes, rtCfg] = await Promise.all([
      vlApi.getSpaceLocks(),
      vlApi.listUsers(),
      vlApi.getRuntimeConfig().catch(() => null),
    ])
    for (const grp of rtCfg?.groups || []) {
      for (const it of grp?.items || []) {
        if (it?.key === 'mount_lan_host' && it.value) lanHost.value = String(it.value)
        if (it?.key === 'mount_tailscale_host' && it.value) tailscaleHost.value = String(it.value)
      }
    }
    locks.value = lockRes.spaces || []
    for (const item of locks.value) {
      lockDrafts[item.space].login_alias = item.login_alias || ''
      lockDrafts[item.space].password = ''
    }
    users.value = userRes.users || []
    for (const u of users.value) {
      userSpaceDrafts[u.user_id] = [...(u.allowed_spaces || ['regular'])]
    }
    loadedOnce.value = true
  } catch (err: any) {
    store.toast(err?.message || '读取空间锁与用户权限失败', 'error')
  } finally {
    loading.value = false
  }
}

async function copyUrl(url: string, key: string) {
  const ok = await copyText(url)
  if (ok) {
    fb.setState(key, 'ok', '✓ 已复制')
    store.toast(`已复制：${url}`)
  } else {
    fb.setState(key, 'fail', '✕ 失败')
    store.toast(`自动复制失败，请手动复制：${url}`, 'error')
  }
}

async function onSaveLock(space: Space, clearPassword = false) {
  const key = clearPassword ? `clr-${space}` : `lock-${space}`
  try {
    await fb.run(
      key,
      async () => {
        const draft = lockDrafts[space]
        await vlApi.saveSpaceLock(space, {
          password: clearPassword ? undefined : draft.password || undefined,
          login_alias: draft.login_alias.trim() || undefined,
          clear_password: clearPassword,
        })
        draft.password = ''
        store.toast(clearPassword ? `已清除 ${spaceLabel(space)} 独立密码` : `已保存 ${spaceLabel(space)} 独立锁配置`)
        await loadAll()
      },
      { loadingLabel: '保存中…', okLabel: clearPassword ? '✓ 已清除' : '✓ 已保存', failLabel: '✕ 失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '保存独立锁失败', 'error')
  }
}

function toggleUserSpace(userId: string, sp: Space) {
  const arr = userSpaceDrafts[userId] || []
  if (arr.includes(sp)) {
    userSpaceDrafts[userId] = arr.filter((x) => x !== sp)
  } else {
    userSpaceDrafts[userId] = [...arr, sp]
  }
}

async function onSaveUserGrants(u: VlUserInfo) {
  try {
    await fb.run(
      `grant-${u.user_id}`,
      async () => {
        const spaces = userSpaceDrafts[u.user_id] || []
        const res = await vlApi.updateUserGrants(u.user_id, spaces)
        userSpaceDrafts[u.user_id] = res.allowed_spaces
        store.toast(`已更新「${u.display_name || u.username}」可见空间，未授权会话已即时吊销`)
        if (store.user && store.user.user_id === u.user_id) {
          await store.initAuth(true)
        }
      },
      { loadingLabel: '保存中…', okLabel: '✓ 已保存', failLabel: '✕ 失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '更新账号授权失败', 'error')
  }
}

function openUserEdit(u: VlUserInfo) {
  if (editingUserId.value === u.user_id) {
    editingUserId.value = null
    return
  }
  editingUserId.value = u.user_id
  editUserDraft.display_name = u.display_name || u.username
  editUserDraft.password = ''
  editUserDraft.role = u.role
  editUserDraft.enabled = u.enabled !== false
  editUserDraft.is_kids = Boolean(u.is_kids)
  editUserDraft.age_tier = u.kids_policy?.age_tier || '7-12'
  editUserDraft.max_certification = u.kids_policy?.max_certification || 'PG'
}

async function onSaveUserEdit(u: VlUserInfo) {
  try {
    await fb.run(
      `edit-${u.user_id}`,
      async () => {
        const payload: any = {
          display_name: editUserDraft.display_name.trim(),
          enabled: editUserDraft.enabled,
        }
        if (u.role !== 'super_admin') {
          payload.role = editUserDraft.role
          payload.is_kids = editUserDraft.role === 'user' ? editUserDraft.is_kids : false
          if (payload.is_kids) {
            payload.kids_policy = {
              ...(u.kids_policy || {}),
              age_tier: editUserDraft.age_tier,
              max_certification: editUserDraft.max_certification,
            }
          }
        }
        if (editUserDraft.password.trim()) payload.password = editUserDraft.password.trim()
        await vlApi.updateUser(u.user_id, payload)
        store.toast(`已更新账号「${u.username}」`)
        editingUserId.value = null
        await loadAll()
      },
      { loadingLabel: '保存中…', okLabel: '✓ 已保存', failLabel: '✕ 失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '更新账号失败', 'error')
  }
}

async function onDeleteUser(u: VlUserInfo) {
  const typed = window.prompt(`危险操作：请输入该账号的用户名「${u.username}」以确认永久删除该账号：`)
  if (typed !== u.username) return
  try {
    await vlApi.deleteUser(u.user_id, typed)
    store.toast(`已删除账号：${u.username}`)
    await loadAll()
  } catch (err: any) {
    store.toast(err?.message || '删除账号失败', 'error')
  }
}

async function onOpenInsights(u: VlUserInfo) {
  insightsUser.value = u
  insightsData.value = null
  loadingInsights.value = true
  try {
    insightsData.value = await vlApi.getUserInsights(u.user_id)
  } catch (err: any) {
    store.toast(err?.message || '读取用户观影概况失败', 'error')
    insightsUser.value = null
  } finally {
    loadingInsights.value = false
  }
}

async function onSwitchAccount() {
  if (!window.confirm('确认退出当前登录并切换其他账号吗？')) return
  await store.logout()
  router.replace({ name: 'login' })
}

function toggleNewUserSpace(sp: Space) {
  if (newUser.spaces.includes(sp)) {
    if (newUser.spaces.length <= 1) return
    newUser.spaces = newUser.spaces.filter((x) => x !== sp)
  } else {
    newUser.spaces = [...newUser.spaces, sp]
  }
}

async function onCreateUser() {
  if (!newUser.username.trim() || newUser.password.length < 4) {
    store.toast('请输入用户名及至少 4 位密码', 'error')
    return
  }
  try {
    await fb.run(
      'createUser',
      async () => {
        const effKids = newUser.role === 'user' && newUser.is_kids
        const created = await vlApi.createUser({
          username: newUser.username.trim(),
          display_name: newUser.display_name.trim() || newUser.username.trim(),
          password: newUser.password,
          role: newUser.role,
          spaces: effKids ? ['regular'] : newUser.spaces,
          is_kids: effKids,
          kids_policy: effKids
            ? { age_tier: newUser.age_tier, max_certification: newUser.max_certification }
            : undefined,
        })
        if (created.user?.user_id && !effKids) {
          await vlApi.updateUserGrants(created.user.user_id, newUser.spaces)
        }
        store.toast(`已创建账号：${newUser.username.trim()}${effKids ? '（儿童模式已锁死常规空间）' : ''}`)
        newUser.username = ''
        newUser.display_name = ''
        newUser.password = ''
        newUser.spaces = ['regular']
        newUser.is_kids = false
        await loadAll()
      },
      { loadingLabel: '创建中…', okLabel: '✓ 已创建', failLabel: '✕ 失败' },
    )
  } catch (err: any) {
    store.toast(err?.message || '创建账号失败', 'error')
  }
}

onMounted(loadAll)
</script>

<template>
  <div>
    <!-- 一、三独立虚拟服挂载入口（3 列同行 + 明确标注 /常规 与 /午夜 同样有效） -->
    <div v-if="showSec('mount-locks')" class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px">
        <div class="note">支持 Vidora / Infuse / 标准 Emby 客户端；常规与午夜中英文路径（<code>/regular</code>·<code>/常规</code>、<code>/midnight</code>·<code>/午夜</code>）均同样有效</div>
        <button type="button" class="btn ghost sm" @click="onSwitchAccount">切换登录账号</button>
      </div>

      <div class="mount-grid">
        <div v-for="m in mountEntries" :key="m.space" class="mount-card">
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;gap:6px">
            <strong>{{ m.title }}</strong>
            <div style="display:flex;gap:5px">
              <span v-if="m.customSlug" class="pill green">隐蔽路径</span>
              <span class="pill" :class="m.pill">{{ spaceLabel(m.space) }}</span>
            </div>
          </div>

          <div class="mount-url">
            <span class="mu-k">局域网：</span>{{ originUrl }}{{ m.path }}
            <span v-if="m.cnAlias && !m.hideDefault" class="cn-alias">（或 {{ m.cnAlias }}）</span>
          </div>
          <div v-if="tailscaleOrigin" class="mount-url ts">
            <span class="mu-k">Tailscale：</span>{{ tailscaleOrigin }}{{ m.path }}
            <span v-if="m.cnAlias && !m.hideDefault" class="cn-alias">（或 {{ m.cnAlias }}）</span>
          </div>
          <div v-if="m.customSlug && !m.hideDefault" class="mount-url green">
            <span class="mu-k">隐蔽别名：</span>{{ originUrl }}{{ m.customSlug }}
          </div>

          <div class="note" style="margin:6px 0 10px;font-size:12px">{{ m.note }}</div>
          <div class="copy-row" :class="{ single: !tailscaleOrigin }">
            <button
              type="button"
              class="btn ghost sm copy-eq"
              :class="fb.btnClass(`cp-lan-${m.space}`)"
              @click="copyUrl(`${originUrl}${m.path}`, `cp-lan-${m.space}`)"
            >
              {{ fb.btnText(`cp-lan-${m.space}`, '复制局域网') }}
            </button>
            <button
              v-if="tailscaleOrigin"
              type="button"
              class="btn ghost sm copy-eq"
              :class="fb.btnClass(`cp-ts-${m.space}`)"
              @click="copyUrl(`${tailscaleOrigin}${m.path}`, `cp-ts-${m.space}`)"
            >
              {{ fb.btnText(`cp-ts-${m.space}`, '复制 Tailscale') }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 二、分空间独立密码锁 -->
    <div v-if="showSec('mount-locks')" class="card">
      <h2 class="card-title">当前账号分空间独立密码锁（常规 / 午夜 / AV 互不通用）</h2>
      <div v-if="loading && !loadedOnce" class="note">加载中…</div>
      <div v-else style="display:flex;flex-direction:column;gap:8px;margin-top:8px">
        <div v-for="lk in locks" :key="lk.space" class="lock-row">
          <div class="lock-col-name">
            <strong>{{ spaceLabel(lk.space) }}空间</strong>
            <div style="margin-top:4px;display:flex;gap:5px;flex-wrap:wrap">
              <span class="pill" :class="lk.has_space_password ? 'green' : 'amber'">
                {{ lk.has_space_password ? '已设独立密码' : '未设独立密码' }}
              </span>
              <span class="pill">v{{ lk.space_permission_version }}</span>
            </div>
          </div>
          <input v-model="lockDrafts[lk.space].login_alias" class="input" placeholder="专属登录别名（可选）" />
          <input v-model="lockDrafts[lk.space].password" type="password" class="input" placeholder="输入新独立密码（留空不改）" />
          <div class="lock-col-acts">
            <button
              type="button"
              class="btn sm"
              :class="fb.btnClass(`lock-${lk.space}`)"
              :disabled="fb.isLoading(`lock-${lk.space}`)"
              @click="onSaveLock(lk.space, false)"
            >
              {{ fb.btnText(`lock-${lk.space}`, '保存') }}
            </button>
            <button
              type="button"
              class="btn danger sm"
              :class="fb.btnClass(`clr-${lk.space}`)"
              :style="!lk.has_space_password ? 'visibility:hidden;pointer-events:none' : ''"
              :disabled="fb.isLoading(`clr-${lk.space}`)"
              @click="onSaveLock(lk.space, true)"
            >
              {{ fb.btnText(`clr-${lk.space}`, '清除密码') }}
            </button>
          </div>
        </div>
      </div>

      <!-- 家长儿童锁 PIN（用于一键退出儿童模式校验，与 Vela 客户端同步） -->
      <div style="margin-top:14px;padding-top:12px;border-top:1px dashed var(--border)">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px">
          <div style="display:flex;align-items:center;gap:8px">
            <strong style="font-size:13.5px">家长儿童锁 PIN</strong>
            <span class="pill" :class="store.hasParentPin ? 'green' : 'amber'">
              {{ store.hasParentPin ? '已设置 4~6 位 PIN' : '未设置（退出儿童模式将验登录密码）' }}
            </span>
          </div>
          <span class="note">一键进入儿童模式无需密码，退出时校验此 PIN（VL Web 与 Vela 共用）</span>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <input
            v-model="parentPinDraft"
            type="password"
            inputmode="numeric"
            maxlength="6"
            class="input"
            placeholder="输入 4~6 位数字新 PIN"
            style="width:180px"
          />
          <button
            type="button"
            class="btn sm"
            :class="fb.btnClass('save-parent-pin')"
            :disabled="fb.isLoading('save-parent-pin')"
            @click="onSaveParentPin(false)"
          >
            {{ fb.btnText('save-parent-pin', '保存家长 PIN') }}
          </button>
          <template v-if="store.hasParentPin">
            <input
              v-if="(store.user as any)?.has_password"
              v-model="parentPinClearPw"
              type="password"
              class="input"
              placeholder="当前账号密码（清除用）"
              style="width:170px"
            />
            <button
              type="button"
              class="btn danger sm"
              :class="fb.btnClass('clear-parent-pin')"
              :disabled="fb.isLoading('clear-parent-pin')"
              @click="onSaveParentPin(true)"
            >
              {{ fb.btnText('clear-parent-pin', '清除 PIN') }}
            </button>
          </template>
        </div>
      </div>

      <!-- #8 挂载与独立锁说明移至模块最底部并默认折叠 -->
      <details class="module-help-foot">
        <summary>播放器挂载与防误入说明（点开查看）</summary>
        <ol>
          <li>三条线路 <code>/regular</code>（<code>/常规</code>）、<code>/midnight</code>（<code>/午夜</code>）、<code>/AV</code> 拥有完全独立的 <code>ServerId</code> 与令牌作用域（旧 <code>/full</code> 与裸 <code>/emby</code> 已停用并返回 410），无法通过改路径越权。</li>
          <li>推荐家庭部署：客厅电视/共享设备只挂 <code>/regular</code> 或 <code>/常规</code>；个人设备按需挂载 <code>/midnight</code>（<code>/午夜</code>）或 <code>/AV</code>，并可配置分空间独立密码锁与 <code>VL_SPACE_PATHS</code> 隐蔽路径。</li>
          <li>为午夜或 AV 空间设置独立密码与专属登录别名后，即便主密码泄露也无法进入隐私空间；每次改密自动吊销该空间旧会话。</li>
        </ol>
      </details>
    </div>

    <!-- 三、多账号管理（操作优先、规则说明放最底部默认折叠 #8） -->
    <div v-if="showSec('users')" class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px;flex-wrap:wrap">
        <span class="note">勾选各账号允许访问的空间，修改后未授权会话即时吊销</span>
        <button type="button" class="btn ghost sm" @click="onSwitchAccount">切换用户</button>
      </div>

      <div style="display:flex;flex-direction:column;gap:8px;margin-bottom:16px">
        <div v-for="u in users" :key="u.user_id" class="user-wrap">
          <div class="user-row">
            <div class="user-col-id">
              <strong>{{ u.display_name || u.username }}</strong>
              <span class="note" style="margin-left:6px">@{{ u.username }}</span>
              <span class="pill" style="margin-left:6px">{{ u.role === 'super_admin' ? '超级管理员' : u.role === 'admin' ? '管理员' : '普通成员' }}</span>
              <span v-if="u.is_kids" class="pill green" style="margin-left:4px">
                儿童模式 · {{ u.kids_policy?.age_tier || '7-12' }} · ≤{{ u.kids_policy?.max_certification || 'PG' }}
              </span>
              <span v-if="u.enabled === false" class="pill red" style="margin-left:4px">已禁用</span>
            </div>
            <div class="user-col-spaces">
              <label v-for="sp in (['regular', 'midnight', 'av'] as Space[])" :key="sp" class="space-chk">
                <input
                  type="checkbox"
                  :checked="(userSpaceDrafts[u.user_id] || []).includes(sp)"
                  :disabled="(u.role === 'super_admin' && sp === 'regular') || Boolean(u.is_kids)"
                  @change="toggleUserSpace(u.user_id, sp)"
                />
                <span>{{ spaceLabel(sp) }}</span>
              </label>
            </div>
            <div class="user-col-acts">
              <button
                type="button"
                class="btn sm"
                :class="fb.btnClass(`grant-${u.user_id}`)"
                :disabled="fb.isLoading(`grant-${u.user_id}`)"
                @click="onSaveUserGrants(u)"
              >
                {{ fb.btnText(`grant-${u.user_id}`, '保存授权') }}
              </button>
              <button type="button" class="btn ghost sm" @click="onOpenInsights(u)">观影概况</button>
              <button type="button" class="btn ghost sm" @click="openUserEdit(u)">
                {{ editingUserId === u.user_id ? '收起' : '编辑' }}
              </button>
              <button
                type="button"
                class="btn danger sm"
                :style="u.role === 'super_admin' ? 'visibility:hidden;pointer-events:none' : ''"
                @click="onDeleteUser(u)"
              >
                删除
              </button>
            </div>
          </div>

          <div v-if="editingUserId === u.user_id" class="user-edit-drawer">
            <input v-model="editUserDraft.display_name" class="input" placeholder="显示名称" style="width:150px" />
            <input v-model="editUserDraft.password" type="password" class="input" placeholder="重置密码（留空不改）" style="width:170px" />
            <select v-if="u.role !== 'super_admin'" v-model="editUserDraft.role" class="select">
              <option value="user">普通成员</option>
              <option value="admin">管理员</option>
            </select>
            <label v-if="u.role !== 'super_admin'" style="display:flex;align-items:center;gap:5px;font-size:13px;cursor:pointer">
              <input v-model="editUserDraft.enabled" type="checkbox" />
              <span>账号启用</span>
            </label>
            <label v-if="u.role !== 'super_admin' && editUserDraft.role === 'user'" style="display:flex;align-items:center;gap:5px;font-size:13px;cursor:pointer">
              <input v-model="editUserDraft.is_kids" type="checkbox" />
              <span>儿童模式</span>
            </label>
            <select v-if="editUserDraft.is_kids && editUserDraft.role === 'user'" v-model="editUserDraft.age_tier" class="select">
              <option value="0-6">0-6 岁（学龄前）</option>
              <option value="7-12">7-12 岁（小学生）</option>
              <option value="13+">13+ 岁（青少年）</option>
            </select>
            <select v-if="editUserDraft.is_kids && editUserDraft.role === 'user'" v-model="editUserDraft.max_certification" class="select">
              <option value="G">仅 G 级</option>
              <option value="PG">≤ PG 级</option>
              <option value="PG-13">≤ PG-13</option>
            </select>
            <button
              type="button"
              class="btn sm"
              :class="fb.btnClass(`edit-${u.user_id}`)"
              :disabled="fb.isLoading(`edit-${u.user_id}`)"
              @click="onSaveUserEdit(u)"
            >
              {{ fb.btnText(`edit-${u.user_id}`, '保存资料') }}
            </button>
          </div>
        </div>
      </div>

      <!-- 成员观影概况面板 -->
      <div v-if="insightsUser" class="insights-box">
        <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px">
          <strong>成员观影概况：{{ insightsUser.display_name || insightsUser.username }} (@{{ insightsUser.username }})</strong>
          <button type="button" class="btn ghost sm" @click="insightsUser = null">关闭</button>
        </div>
        <div v-if="loadingInsights" class="note">正在读取成员观影数据…</div>
        <div v-else-if="insightsData" style="display:flex;gap:8px;flex-wrap:wrap">
          <span class="pill blue">已看 {{ insightsData.played_count ?? insightsData.totals?.played ?? 0 }}</span>
          <span class="pill green">收藏 {{ insightsData.favorite_count ?? insightsData.totals?.favorites ?? 0 }}</span>
          <span class="pill purple">评分 {{ insightsData.rated_count ?? insightsData.totals?.rated ?? 0 }}</span>
          <span class="pill amber">片单 {{ insightsData.collections_count ?? insightsData.totals?.collections ?? 0 }}</span>
          <span v-if="insightsData.last_active_at" class="note">最近活跃：{{ String(insightsData.last_active_at).slice(0, 16).replace('T', ' ') }}</span>
        </div>
      </div>

      <!-- 新建账号 -->
      <div style="padding-top:14px;border-top:1px solid var(--border)">
        <div style="font-weight:700;margin-bottom:8px">新建家庭/成员账号</div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <input v-model="newUser.username" class="input" placeholder="用户名" style="width:140px" />
          <input v-model="newUser.display_name" class="input" placeholder="显示名（可选）" style="width:140px" />
          <input v-model="newUser.password" type="password" class="input" placeholder="初始密码（至少4位）" style="width:165px" />
          <select v-model="newUser.role" class="select">
            <option value="user">普通成员</option>
            <option value="admin">管理员</option>
          </select>
          <div style="display:flex;gap:12px;padding:0 6px;flex-wrap:wrap;align-items:center">
            <label v-if="newUser.role === 'user'" class="space-chk">
              <input v-model="newUser.is_kids" type="checkbox" />
              <span>儿童模式（强隔离）</span>
            </label>
            <template v-if="newUser.is_kids && newUser.role === 'user'">
              <select v-model="newUser.age_tier" class="select">
                <option value="0-6">0-6 岁（学龄前）</option>
                <option value="7-12">7-12 岁（小学生）</option>
                <option value="13+">13+ 岁（青少年）</option>
              </select>
              <select v-model="newUser.max_certification" class="select">
                <option value="G">仅 G 级</option>
                <option value="PG">≤ PG 级</option>
                <option value="PG-13">≤ PG-13</option>
              </select>
            </template>
            <template v-else>
              <label v-for="sp in (['regular', 'midnight', 'av'] as Space[])" :key="sp" class="space-chk">
                <input type="checkbox" :checked="newUser.spaces.includes(sp)" @change="toggleNewUserSpace(sp)" />
                <span>{{ spaceLabel(sp) }}</span>
              </label>
            </template>
          </div>
          <button
            type="button"
            class="btn sm"
            :class="fb.btnClass('createUser')"
            :disabled="fb.isLoading('createUser')"
            @click="onCreateUser"
          >
            {{ fb.btnText('createUser', '+ 创建账号') }}
          </button>
        </div>
      </div>

      <!-- #8 多用户规则说明移至最底部默认折叠 -->
      <details class="module-help-foot">
        <summary>多用户与三空间硬授权规则说明（点开查看）</summary>
        <ol>
          <li>超级管理员唯一最高权限，可改自己用户名和密码（播放器登录同步），管管理员与系统。</li>
          <li>管理员管普通用户与日常同步配置，不能动超级管理员。</li>
          <li>各用户收藏、评分、片单、待观看、历史、映射与封面上传各自独立，基本盘共享。</li>
          <li>播放器用各自用户名密码登录常规（<code>/regular</code> 或 <code>/常规</code>）、午夜（<code>/midnight</code> 或 <code>/午夜</code>）、AV（<code>/AV</code>）独立地址。</li>
          <li>密码不可查看原文、只能重设；超级管理员查看其他用户观影数据会留痕。</li>
          <li><strong>V3 三空间硬授权</strong>：取消勾选后前端彻底隐身，后端全接口返回 <code>403</code> 并立即吊销未授权会话。</li>
        </ol>
      </details>
    </div>
  </div>
</template>

<style scoped>
.mount-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  align-items: stretch;
}
.mount-card {
  display: flex;
  flex-direction: column;
  background: var(--card-solid);
  border: 1px solid var(--border);
  border-radius: 11px;
  padding: 12px 13px;
}
.mount-url {
  padding: 6px 9px;
  border-radius: 8px;
  background: rgba(0, 0, 0, 0.35);
  color: #93c5fd;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11.5px;
  line-height: 1.5;
  overflow-wrap: anywhere;
  margin-bottom: 5px;
}
.mount-url.ts {
  color: #c4b5fd;
}
.mount-url.green {
  color: #6ee7b7;
}
.mu-k {
  color: var(--muted);
  font-family: inherit;
}
.cn-alias {
  color: #fde68a;
  font-family: inherit;
  font-weight: 600;
}
.lock-row {
  display: grid;
  grid-template-columns: 185px minmax(140px, 1fr) minmax(160px, 1fr) 164px;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--card-solid);
  border: 1px solid var(--border);
}
.lock-col-acts {
  display: grid;
  grid-template-columns: 72px 84px;
  gap: 6px;
}
.user-wrap {
  border-radius: 10px;
  background: var(--card-solid);
  border: 1px solid var(--border);
  overflow: hidden;
}
.user-row {
  display: grid;
  grid-template-columns: minmax(220px, 1fr) 216px 306px;
  align-items: center;
  gap: 12px;
  padding: 10px 14px;
}
.user-col-id {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  min-width: 0;
}
.user-col-spaces {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 6px;
  align-items: center;
}
.space-chk {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  cursor: pointer;
  font-size: 13px;
  white-space: nowrap;
}
.user-col-acts {
  display: grid;
  grid-template-columns: 88px 80px 60px 60px;
  gap: 6px;
}
.user-edit-drawer {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  align-items: center;
  padding: 10px 14px;
  border-top: 1px dashed var(--border2);
  background: rgba(7, 9, 14, 0.5);
}
.insights-box {
  padding: 11px 14px;
  border-radius: 10px;
  background: rgba(59, 130, 246, 0.08);
  border: 1px solid rgba(96, 165, 250, 0.35);
  margin-bottom: 14px;
}
@media (max-width: 1100px) {
  .mount-grid {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 960px) {
  .lock-row,
  .user-row {
    grid-template-columns: 1fr;
  }
}
/* v3.5.7 复制按钮：一行两列等宽拉满，放不下自动两行各拉满整行 */
.copy-row{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:auto}
.copy-row.single{grid-template-columns:1fr}
.copy-eq{width:100%;justify-content:center}
@media (max-width:420px){.copy-row{grid-template-columns:1fr}}
</style>
