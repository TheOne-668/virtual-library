<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import { vlApi } from '../../api/client'
import { useBtnFeedback } from '../../composables/useBtnFeedback'
import { useAppStore } from '../../stores/app'
import type { TombstoneItem } from '../../types/vl'

const props = defineProps<{ section?: 'all' | 'backup' | 'tombstones' | 'runtime' }>()
const showSec = (k: 'backup' | 'tombstones' | 'runtime') => !props.section || props.section === 'all' || props.section === k
const store = useAppStore()
const fb = useBtnFeedback()

const excludeAv = ref(false)
const running = ref(false)
const savingSchedule = ref(false)
const uploadingBackup = ref(false)
const backups = ref<any[]>([])
const tombstones = ref<TombstoneItem[]>([])
const loadingTombstones = ref(false)

// AV 同号双版去重策略（从旧复核台迁入运行配置，仅在 AV 域显示）
const hideCensoredAfterCracked = ref(false)
const savingAvDisplay = ref(false)

interface BackupDest {
  id: string
  type: 'local' | 'webdav'
  name: string
  target: string
  username?: string
  password?: string
  has_password?: boolean
  enabled: boolean
  max_keep?: number
}

const scheduleForm = reactive({
  enabled: true,
  interval_hours: 24,
  max_keep: 14,
})
const destinations = ref<BackupDest[]>([])

interface WebdavEntry {
  name: string
  url: string
  is_dir: boolean
  size_bytes?: number | null
}

const wdBrowser = reactive({
  open: false,
  destIdx: -1,
  currentUrl: '',
  parentUrl: null as string | null,
  entries: [] as WebdavEntry[],
  loading: false,
  error: '',
  newDirName: '',
})

function decodeUrlSafe(u?: string | null): string {
  if (!u) return ''
  try {
    return decodeURIComponent(u)
  } catch {
    return u
  }
}

/** 仅对 URL 中的非 ASCII 中文片段做安全编码，发给后端 WebDAV 保持协议 100% 兼容（#8） */
function encodeWebdavUrl(u: string): string {
  const s = String(u || '').trim()
  if (!s) return ''
  try {
    return encodeURI(decodeUrlSafe(s))
  } catch {
    return s
  }
}

function formatBytes(bytes?: number | null): string {
  if (bytes == null || !Number.isFinite(Number(bytes))) return ''
  const n = Number(bytes)
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(2)} MB`
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function formatBackupTime(raw?: string): string {
  if (!raw) return ''
  const d = new Date(raw)
  if (Number.isNaN(d.getTime())) return String(raw).slice(0, 16).replace('T', ' ')
  const pad = (x: number) => String(x).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function backupKindMeta(f: any): { label: string; cls: string } {
  if (f?.is_legacy) return { label: '历史冷备', cls: 'amber' }
  if (f?.kind === 'full' || String(f?.name || '').startsWith('vl-full-')) return { label: '真全量', cls: 'blue' }
  if (f?.kind === 'portable' || String(f?.name || '').startsWith('vl-assets-')) return { label: '便携快照', cls: 'green' }
  return { label: '备份快照', cls: '' }
}

const rtRev = ref<number | undefined>(undefined)
const rtOverrideKeys = ref<string[]>([])
const virtualMediaSource = ref(false)
const togglingVms = ref(false)
const savingNet = ref(false)
const posterHdStatus = ref<any>(null)
const posterHdStarting = ref(false)
let posterHdPollTimer: number | null = null

async function pollPosterHdStatus() {
  try {
    const st = await vlApi.getPosterHdUpgradeStatus()
    posterHdStatus.value = st
    if (st?.running) {
      if (posterHdPollTimer) window.clearTimeout(posterHdPollTimer)
      posterHdPollTimer = window.setTimeout(pollPosterHdStatus, 2500)
    } else {
      posterHdPollTimer = null
    }
  } catch {
    posterHdPollTimer = null
  }
}

async function onStartPosterHdUpgrade() {
  if (posterHdStarting.value || posterHdStatus.value?.running) return
  posterHdStarting.value = true
  try {
    const res = await vlApi.startPosterHdUpgrade('all', 650)
    posterHdStatus.value = res
    store.toast(res?.already_running ? '高清海报升级任务已在后台运行中' : '已启动后台静默高清海报重拉（仅更新低分旧图，不覆盖人工锁）')
    void pollPosterHdStatus()
  } catch (err: any) {
    store.toast(err?.message || '启动高清海报升级失败', 'error')
  } finally {
    posterHdStarting.value = false
  }
}
const netForm = reactive({
  http_proxy: '',
  https_proxy: '',
  no_proxy: '',
  mount_lan_host: '',
  mount_tailscale_host: '',
  emby_server_name: '',
  sync_interval_hours: 24,
})

async function loadAll() {
  loadingTombstones.value = true
  try {
    const [bk, bkFiles, tbs, rtCfg, avDisp] = await Promise.all([
      vlApi.getBackupSettings().catch(() => null),
      vlApi.listBackups().catch(() => null),
      showSec('tombstones') ? vlApi.listTombstones(store.currentSpace).catch(() => []) : Promise.resolve([]),
      vlApi.getRuntimeConfig().catch(() => null),
      showSec('runtime') && store.currentSpace === 'av' && store.hasAv
        ? vlApi.getAvDisplaySettings().catch(() => null)
        : Promise.resolve(null),
    ])
    if (avDisp) {
      hideCensoredAfterCracked.value = Boolean(avDisp.hide_censored_after_cracked)
    }
    if (bk) {
      scheduleForm.enabled = bk.enabled !== false
      scheduleForm.interval_hours = Number(bk.interval_hours || 24)
      scheduleForm.max_keep = Number(bk.max_keep || 14)
      destinations.value = (bk.destinations || []).map((d: any) => ({
        id: d.id || `dest_${Math.random().toString(36).slice(2, 8)}`,
        type: d.type === 'webdav' ? 'webdav' : 'local',
        name: d.name || (d.type === 'webdav' ? 'WebDAV 远端' : '本地备份'),
        // 直接解码中文完整路径进输入框，彻底消除 %E5%85%B6... 截断（#8）
        target: d.type === 'webdav' ? decodeUrlSafe(d.target || '') : d.target || '',
        username: d.username || '',
        password: '',
        has_password: Boolean(d.has_password || d.password_set),
        enabled: d.enabled !== false,
        max_keep: Number(d.max_keep || scheduleForm.max_keep || 14),
      }))
    }
    if (bkFiles) {
      backups.value = Array.isArray(bkFiles) ? bkFiles : bkFiles.files || []
    } else {
      backups.value = store.dashboard?.backup_files || []
    }
    let vmsFromRt: boolean | null = null
    if (rtCfg) {
      rtRev.value = typeof rtCfg.rev === 'number' ? rtCfg.rev : undefined
      const ovKeys: string[] = []
      for (const grp of rtCfg.groups || []) {
        for (const it of grp.items || []) {
          if (it?.overridden) ovKeys.push(it.key)
          if (it?.key === 'http_proxy') netForm.http_proxy = String(it.value || '')
          if (it?.key === 'https_proxy') netForm.https_proxy = String(it.value || '')
          if (it?.key === 'no_proxy') netForm.no_proxy = String(it.value || '')
          if (it?.key === 'mount_lan_host') netForm.mount_lan_host = String(it.value || '')
          if (it?.key === 'mount_tailscale_host') netForm.mount_tailscale_host = String(it.value || '')
          if (it?.key === 'emby_server_name') netForm.emby_server_name = String(it.value || '')
          if (it?.key === 'sync_interval_hours' && it.value) netForm.sync_interval_hours = Number(it.value)
          if (it?.key === 'virtual_media_source') {
            vmsFromRt = it.value === true || String(it.value).toLowerCase() === 'true' || it.value === '已开启'
          }
        }
      }
      rtOverrideKeys.value = ovKeys
    }
    // 修正虚拟媒体源真实字段读取：优先 dashboard.emby_mount.virtual_media_source，回退 runtime-config
    const dashVms = (store.dashboard as any)?.emby_mount?.virtual_media_source
    virtualMediaSource.value = typeof dashVms === 'boolean' ? dashVms : Boolean(vmsFromRt)
    tombstones.value = Array.isArray(tbs) ? tbs : []
  } finally {
    loadingTombstones.value = false
  }
}

function addDestination(type: 'local' | 'webdav') {
  destinations.value.push({
    id: `dest_${Date.now().toString(36)}`,
    type,
    name: type === 'webdav' ? 'WebDAV 网盘备份' : '本地目录备份',
    target: type === 'webdav' ? 'https://' : '/data/backups',
    username: '',
    password: '',
    enabled: true,
    max_keep: scheduleForm.max_keep,
  })
}

async function openWebdavBrowse(idx: number) {
  const d = destinations.value[idx]
  if (!d) return
  wdBrowser.open = true
  wdBrowser.destIdx = idx
  wdBrowser.currentUrl = d.target
  wdBrowser.parentUrl = null
  wdBrowser.entries = []
  wdBrowser.error = ''
  await fetchWebdavDirs(d.id, d.target, d.username || '', d.password || '')
}

async function fetchWebdavDirs(destId: string, target: string, username: string, password: string) {
  wdBrowser.loading = true
  wdBrowser.error = ''
  try {
    const res = await vlApi.webdavListDir({ dest_id: destId, target: encodeWebdavUrl(target), username, password })
    wdBrowser.currentUrl = decodeUrlSafe(res.url || res.current_url || target)
    wdBrowser.parentUrl = res.parent_url ? decodeUrlSafe(res.parent_url) : null
    const rawEntries = Array.isArray(res.entries)
      ? res.entries
      : Array.isArray(res.dirs)
        ? res.dirs
        : Array.isArray(res.items)
          ? res.items
          : []
    wdBrowser.entries = rawEntries.map((x: any) =>
      typeof x === 'string'
        ? { name: x, url: `${wdBrowser.currentUrl.replace(/\/+$/, '')}/${x}/`, is_dir: true, size_bytes: null }
        : {
            name: String(x.name || ''),
            url: String(x.url || ''),
            is_dir: x.is_dir !== false,
            size_bytes: x.size_bytes ?? null,
          },
    )
  } catch (err: any) {
    const msg = err?.message || '浏览 WebDAV 目录失败'
    wdBrowser.error = msg
    store.toast(msg, 'error')
  } finally {
    wdBrowser.loading = false
  }
}

async function onWebdavMkdir() {
  const d = destinations.value[wdBrowser.destIdx]
  if (!d || !wdBrowser.newDirName.trim()) return
  try {
    await fb.run(
      'wd-mkdir',
      () =>
        vlApi.webdavMkdir({
          dest_id: d.id,
          target: encodeWebdavUrl(wdBrowser.currentUrl),
          username: d.username || '',
          password: d.password || '',
          name: wdBrowser.newDirName.trim(),
        }),
      { loadingLabel: '创建中…', okLabel: '✓ 已新建' },
    )
    store.toast(`已在 WebDAV 创建目录：${wdBrowser.newDirName.trim()}`)
    wdBrowser.newDirName = ''
    await fetchWebdavDirs(d.id, wdBrowser.currentUrl, d.username || '', d.password || '')
  } catch (err: any) {
    store.toast(err?.message || '创建远程目录失败', 'error')
  }
}

function applyWebdavDir() {
  const d = destinations.value[wdBrowser.destIdx]
  if (d && wdBrowser.currentUrl) {
    d.target = decodeUrlSafe(wdBrowser.currentUrl)
  }
  wdBrowser.open = false
}

async function onSaveSchedule() {
  savingSchedule.value = true
  try {
    await fb.run(
      'save-bk',
      () =>
        vlApi.saveBackupSettings({
          enabled: scheduleForm.enabled,
          interval_hours: scheduleForm.interval_hours,
          max_keep: scheduleForm.max_keep,
          destinations: destinations.value.map((d) => ({
            id: d.id,
            type: d.type,
            name: d.name,
            target: d.type === 'webdav' ? encodeWebdavUrl(d.target) : d.target,
            username: d.username || '',
            password: d.password || undefined,
            enabled: d.enabled,
            max_keep: d.max_keep || scheduleForm.max_keep,
          })),
        }),
      { loadingLabel: '保存中…', okLabel: '✓ 已保存策略' },
    )
    store.toast('已保存定时防灾备份策略与全部目的地')
    await loadAll()
  } catch (err: any) {
    store.toast(err?.message || '保存备份策略失败', 'error')
  } finally {
    savingSchedule.value = false
  }
}

async function onRunBackup() {
  running.value = true
  try {
    const res = await fb.run('run-bk', () => vlApi.runBackup(excludeAv.value), {
      loadingLabel: '打包中…',
      okLabel: '✓ 备份已生成',
    })
    if (res) {
      store.toast(`备份已生成：${res.file}${res.exclude_av ? '（已排除 AV 隐私分区）' : ''}`)
    }
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '执行备份失败', 'error')
  } finally {
    running.value = false
  }
}

async function onVerifyBackup(name: string) {
  try {
    const res = await fb.run(`ver:${name}`, () => vlApi.verifyBackup(name), {
      loadingLabel: '校验中',
      okLabel: '✓ 通过',
    })
    if (res) {
      store.toast(`快照校验通过：${name}（共 ${res.works ?? res.records ?? '—'} 条记录）`)
    }
  } catch (err: any) {
    store.toast(err?.message || '快照校验失败', 'error')
  }
}

async function onRestoreBackup(name: string) {
  if (!window.confirm(`高风险操作：确认从快照「${name}」冷恢复全库吗？\n恢复后将自动递增空间权限版本 +100 并清空旧空间密码以阻断旧设备复活。`)) return
  try {
    await fb.run(`res:${name}`, () => vlApi.restoreBackup(name), {
      loadingLabel: '恢复中',
      okLabel: '✓ 已恢复',
    })
    store.toast(`已从快照恢复：${name}`)
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '恢复失败', 'error')
  }
}

async function onUploadRestore(ev: Event) {
  const input = ev.target as HTMLInputElement
  const file = input?.files?.[0]
  if (!file) return
  if (!window.confirm(`确认上传「${file.name}」并立即恢复全库数据吗？`)) {
    input.value = ''
    return
  }
  uploadingBackup.value = true
  try {
    await vlApi.importBackupFile(file, true)
    store.toast(`已上传并恢复快照：${file.name}`)
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '上传恢复失败', 'error')
  } finally {
    uploadingBackup.value = false
    input.value = ''
  }
}

async function onToggleVirtualMediaSource() {
  if (togglingVms.value) return
  togglingVms.value = true
  const target = virtualMediaSource.value
  try {
    const res = await vlApi.toggleVirtualMediaSource(target)
    virtualMediaSource.value = Boolean(res?.virtual_media_source ?? target)
    await store.loadDashboard()
    store.toast(virtualMediaSource.value ? '已开启虚拟媒体源占位播放' : '已关闭虚拟媒体源')
  } catch (err: any) {
    virtualMediaSource.value = !target
    store.toast(err?.message || '切换虚拟媒体源失败', 'error')
  } finally {
    togglingVms.value = false
  }
}

async function onSaveNetConfig() {
  savingNet.value = true
  try {
    await fb.run(
      'save-rt',
      () =>
        vlApi.saveRuntimeConfig(
          {
            http_proxy: netForm.http_proxy.trim(),
            https_proxy: netForm.https_proxy.trim(),
            no_proxy: netForm.no_proxy.trim(),
            mount_lan_host: netForm.mount_lan_host.trim(),
            mount_tailscale_host: netForm.mount_tailscale_host.trim(),
            emby_server_name: netForm.emby_server_name.trim(),
            sync_interval_hours: netForm.sync_interval_hours,
          },
          [],
          rtRev.value,
        ),
      { loadingLabel: '保存中…', okLabel: '✓ 已保存配置' },
    )
    store.toast('已保存网络代理与虚拟服运行配置')
    await loadAll()
  } catch (err: any) {
    store.toast(err?.message || '保存配置失败', 'error')
  } finally {
    savingNet.value = false
  }
}

async function onToggleHideCensored() {
  savingAvDisplay.value = true
  try {
    const res = await vlApi.saveAvDisplaySettings(hideCensoredAfterCracked.value)
    hideCensoredAfterCracked.value = Boolean(res.hide_censored_after_cracked)
    store.toast(hideCensoredAfterCracked.value ? '已开启：同号有破解版时自动从「有码」隐藏' : '已关闭：同号双版同时展示')
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '保存 AV 展示规则失败', 'error')
  } finally {
    savingAvDisplay.value = false
  }
}

async function onResetAllOverrides() {
  if (!rtOverrideKeys.value.length) {
    store.toast('当前没有页面覆盖项，所有运行配置均来自环境变量')
    return
  }
  if (!window.confirm(`确认重置全部 ${rtOverrideKeys.value.length} 项页面运行时覆盖配置，恢复为环境变量默认值吗？`)) return
  savingNet.value = true
  try {
    await fb.run('rst-rt', () => vlApi.saveRuntimeConfig({}, rtOverrideKeys.value, rtRev.value), {
      loadingLabel: '重置中…',
      okLabel: '✓ 已重置',
    })
    store.toast('已重置全部运行时覆盖项')
    await loadAll()
  } catch (err: any) {
    store.toast(err?.message || '重置失败', 'error')
  } finally {
    savingNet.value = false
  }
}

async function onRestoreTombstone(tb: TombstoneItem) {
  try {
    await fb.run(`tb:${tb.tombstone_id}`, () => vlApi.restoreTombstone(tb.tombstone_id), {
      loadingLabel: '恢复中',
      okLabel: '✓ 已恢复',
    })
    store.toast(`已从回收站恢复：${tb.title || tb.work_id}`)
    await loadAll()
    await store.loadDashboard()
  } catch (err: any) {
    store.toast(err?.message || '恢复失败', 'error')
  }
}

watch(
  () => store.currentSpace,
  () => {
    loadAll()
  },
)

function confirmRemoveDestination(idx: number) { if (window.confirm('确定移除这个同步目的地吗？保存后生效。')) destinations.value.splice(idx, 1) }
onMounted(() => {
  loadAll()
  pollPosterHdStatus()
})
</script>

<template>
  <div>
    <!-- 一、左右等高并列双栏：左「快照列表（含类型/大小/时间）」，右「自动备份策略与 WebDAV 浏览」（#8 #9 #14 #15 #16） -->
    <div v-if="showSec('backup')" class="card">
      <div style="margin-bottom:12px">
        <h2 class="card-title" style="margin:0">防灾自动备份与快照管理（真全量 + 便携备份文件）</h2>
      </div>

      <div class="bk-cols">
        <!-- 左栏：快照列表 -->
        <div class="bk-panel">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px">
            <strong>近期备份快照</strong>
            <span class="pill">共 {{ backups.length }} 份</span>
          </div>
          <div v-if="!backups.length" class="note">暂无快照记录，可在右侧点击「立即手动备份」。</div>
          <div v-else style="display:flex;flex-direction:column;gap:6px;flex:1">
            <div v-for="f in backups.slice(0, 15)" :key="f.name" class="snap-row">
              <div style="min-width:0">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                  <span class="pill" :class="backupKindMeta(f).cls" style="font-size:10.5px;padding:1px 6px">
                    {{ backupKindMeta(f).label }}
                  </span>
                  <span v-if="f.encrypted" class="pill purple" style="font-size:10.5px;padding:1px 6px">已加密</span>
                  <code class="snap-name" :title="f.name">{{ f.name }}</code>
                </div>
                <div class="snap-meta">
                  <span>{{ formatBytes(f.size_bytes ?? f.size) || '—' }}</span>
                  <span v-if="f.modified_at || f.mtime">· {{ formatBackupTime(f.modified_at || f.mtime) }}</span>
                </div>
              </div>
              <div class="snap-acts">
                <a :href="`/api/v1/backups/${encodeURIComponent(f.name)}/download`" class="btn ghost sm" download>下载</a>
                <button
                  type="button"
                  class="btn ghost sm"
                  :class="fb.btnClass(`ver:${f.name}`)"
                  :disabled="fb.isLoading(`ver:${f.name}`)"
                  data-tip="只读校验快照完整性与记录数，绝不写入数据库"
                  @click="onVerifyBackup(f.name)"
                >
                  {{ fb.btnText(`ver:${f.name}`, '校验') }}
                </button>
                <button
                  type="button"
                  class="btn danger sm"
                  :class="fb.btnClass(`res:${f.name}`)"
                  :disabled="f.is_legacy || fb.isLoading(`res:${f.name}`)"
                  :data-tip="f.is_legacy ? '历史冷备永久只读保留，请使用真全量或便携快照恢复' : '高风险：从该快照冷恢复数据并自动递增空间权限防旧设备复活'"
                  @click="onRestoreBackup(f.name)"
                >
                  {{ fb.btnText(`res:${f.name}`, '恢复') }}
                </button>
              </div>
            </div>
          </div>
        </div>

        <!-- 右栏：定时策略 + 手动/导入 + 备份目的地（本地 / WebDAV） -->
        <div class="bk-panel">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px;flex-wrap:wrap">
            <strong>自动备份策略与备份目的地</strong>
            <button
              type="button"
              class="btn sm"
              :class="fb.btnClass('save-bk')"
              :disabled="savingSchedule || fb.isLoading('save-bk')"
              @click="onSaveSchedule"
            >
              {{ fb.btnText('save-bk', '保存备份策略') }}
            </button>
          </div>

          <div class="bk-ctrl-row">
            <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">
              <input v-model="scheduleForm.enabled" type="checkbox" />
              <span>开启定时自动备份</span>
            </label>
            <div style="display:flex;align-items:center;gap:6px">
              <span class="note">间隔(h)：</span>
              <input v-model.number="scheduleForm.interval_hours" type="number" min="1" max="720" class="input" style="width:72px" />
              <span class="note">保留：</span>
              <input v-model.number="scheduleForm.max_keep" type="number" min="1" max="100" class="input" style="width:66px" />
            </div>
          </div>

          <div class="bk-ctrl-row" style="margin-top:8px">
            <label style="display:flex;align-items:center;gap:6px;font-size:12.5px;cursor:pointer">
              <input v-model="excludeAv" type="checkbox" />
              <span><strong>隐私分区（exclude_av）</strong>排除 AV 数据</span>
            </label>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              <button
                type="button"
                class="btn sm"
                :class="fb.btnClass('run-bk')"
                :disabled="running || fb.isLoading('run-bk')"
                @click="onRunBackup"
              >
                {{ fb.btnText('run-bk', '立即手动备份') }}
              </button>
              <label class="btn ghost sm" style="cursor:pointer">
                {{ uploadingBackup ? '恢复中…' : '导入 .jsonl 恢复' }}
                <input type="file" accept=".jsonl,.gz,.json" style="display:none" :disabled="uploadingBackup" @change="onUploadRestore" />
              </label>
            </div>
          </div>

          <!-- 目的地列表（独立完整路径行 + 自动解码中文目录 + 完整 WebDAV 目录树，修复 #14） -->
          <div style="display:flex;align-items:center;justify-content:space-between;margin:12px 0 8px">
            <strong style="font-size:13px">同步目的地（{{ destinations.length }}）</strong>
            <div style="display:flex;gap:6px">
              <button type="button" class="btn ghost sm" @click="addDestination('local')">+ 本地路径</button>
              <button type="button" class="btn ghost sm" @click="addDestination('webdav')">+ WebDAV 远端</button>
            </div>
          </div>

          <div v-if="!destinations.length" class="note">尚未配置额外同步目的地（默认保存至容器本地备份目录）。</div>
          <div v-else style="display:flex;flex-direction:column;gap:8px">
            <div v-for="(d, idx) in destinations" :key="d.id" class="dest-card">
              <div style="display:flex;gap:6px;align-items:center;margin-bottom:6px">
                <input v-model="d.enabled" type="checkbox" title="启用此目的地" />
                <span class="pill" :class="d.type === 'webdav' ? 'purple' : 'blue'">{{ d.type === 'webdav' ? 'WebDAV' : '本地' }}</span>
                <input v-model="d.name" class="input" placeholder="备注名称" style="flex:1;min-width:120px" />
                <button type="button" class="btn danger sm" @click="confirmRemoveDestination(idx)">删</button>
              </div>
              <div style="padding-left:22px;margin-bottom:6px">
                <input
                  v-model="d.target"
                  class="input"
                  style="width:100%"
                  :title="d.target"
                  :placeholder="d.type === 'webdav' ? 'http://192.168.x.x:19798/dav/备份目录/' : '/data/backups'"
                />
              </div>
              <div v-if="d.type === 'webdav'" style="display:grid;grid-template-columns:1fr 1fr auto;gap:6px;padding-left:22px">
                <input v-model="d.username" class="input" placeholder="WebDAV 账号" />
                <input
                  v-model="d.password"
                  type="password"
                  class="input"
                  :placeholder="d.has_password ? '已存密码（留空不改）' : 'WebDAV 密码'"
                />
                <button type="button" class="btn ghost sm" @click="openWebdavBrowse(idx)">选择目录</button>
              </div>
            </div>
          </div>

          <!-- WebDAV 完整目录浏览器（支持返回上级 / 目录进入 / 文件大小预览 / 新建文件夹） -->
          <div v-if="wdBrowser.open" class="wd-box">
            <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px">
              <div style="min-width:0;flex:1">
                <div style="font-size:12px;font-weight:700;color:#93c5fd;margin-bottom:2px">WebDAV 当前目录</div>
                <code class="wd-path">{{ decodeUrlSafe(wdBrowser.currentUrl) }}</code>
              </div>
              <div style="display:flex;gap:6px;flex-shrink:0">
                <button
                  v-if="wdBrowser.parentUrl"
                  type="button"
                  class="btn ghost sm"
                  :disabled="wdBrowser.loading"
                  @click="
                    destinations[wdBrowser.destIdx] &&
                      fetchWebdavDirs(
                        destinations[wdBrowser.destIdx].id,
                        wdBrowser.parentUrl!,
                        destinations[wdBrowser.destIdx].username || '',
                        destinations[wdBrowser.destIdx].password || '',
                      )
                  "
                >
                  ↑ 上一级
                </button>
                <button type="button" class="btn sm" @click="applyWebdavDir">选定此目录</button>
                <button type="button" class="btn ghost sm" @click="wdBrowser.open = false">取消</button>
              </div>
            </div>

            <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">
              <input v-model="wdBrowser.newDirName" class="input" placeholder="在当前目录下新建文件夹…" style="flex:1" @keyup.enter="onWebdavMkdir" />
              <button
                type="button"
                class="btn ghost sm"
                :class="fb.btnClass('wd-mkdir')"
                :disabled="fb.isLoading('wd-mkdir')"
                @click="onWebdavMkdir"
              >
                {{ fb.btnText('wd-mkdir', '+ 新建文件夹') }}
              </button>
            </div>

            <div v-if="wdBrowser.loading" class="note">正在读取 WebDAV 远程目录…</div>
            <div v-else-if="wdBrowser.error" class="note" style="color:#fca5a5">{{ wdBrowser.error }}</div>
            <div v-else-if="!wdBrowser.entries.length" class="note">当前目录为空，可直接点击「选定此目录」或新建子文件夹。</div>
            <div v-else class="wd-list">
              <div
                v-for="en in wdBrowser.entries"
                :key="en.url"
                class="wd-entry"
                :class="{ 'is-dir': en.is_dir }"
                @click="
                  en.is_dir &&
                    destinations[wdBrowser.destIdx] &&
                    fetchWebdavDirs(
                      destinations[wdBrowser.destIdx].id,
                      en.url,
                      destinations[wdBrowser.destIdx].username || '',
                      destinations[wdBrowser.destIdx].password || '',
                    )
                "
              >
                <span class="wd-en-name">{{ en.is_dir ? '📁' : '📄' }} {{ decodeUrlSafe(en.name) }}</span>
                <span class="note" style="font-size:11px">
                  {{ en.is_dir ? '进入目录 →' : formatBytes(en.size_bytes) }}
                </span>
              </div>
            </div>
          </div>
        </div>
      </div>

      <details class="module-help-foot">
        <summary>防灾备份与冷恢复安全说明（点开）</summary>
        <ol>
          <li>采用零密钥全状态 <code>.jsonl</code> 快照（不含上游 Emby/TMDB/Trakt 明文密钥），1 分钟即可在新容器冷复活全部个人记录与片单。</li>
          <li><strong>真全量</strong>包含完整主库与个人账本，<strong>便携资产</strong>轻量只含个人观看/收藏/评分/片单/自定义配置；支持同时同步至多个本地与 WebDAV 网盘。</li>
          <li><strong>V3 隐私分区（<code>exclude_av</code>）</strong>：勾选后导出包将彻底剔除 AV 独立域作品、元数据与 AVDB 订阅记录，适合纯净迁移或分享。</li>
          <li><strong>冷恢复安全门</strong>：任意恢复操作自动递增全员空间权限版本 <code>+100</code> 并清空旧空间密码，阻断旧设备 Token 复活。</li>
        </ol>
      </details>
    </div>

    <!-- 二、墓碑回收站（独立模式保留） -->
    <div v-if="showSec('tombstones')" class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px">
        <div>
          <h2 class="card-title" style="margin:0 0 3px">墓碑回收站（共 {{ tombstones.length }} 项）</h2>
          <div class="note">手动删除的作品进入墓碑后，下轮 Emby 同步不会重新加回；可在此随时一键恢复。</div>
        </div>
        <button type="button" class="btn ghost sm" :disabled="loadingTombstones" @click="loadAll">刷新</button>
      </div>
      <div v-if="tombstones.length === 0" class="note">回收站为空。</div>
      <div v-else style="display:flex;flex-direction:column;gap:6px">
        <div v-for="tb in tombstones.slice(0, 50)" :key="tb.tombstone_id" class="snap-row">
          <div style="min-width:0">
            <strong>{{ tb.title || tb.work_id }}</strong>
            <span v-if="tb.year" class="note" style="margin-left:5px">({{ tb.year }})</span>
            <div class="note">{{ tb.reason || '手动移入回收站' }} · {{ tb.created_at.slice(0, 16).replace('T', ' ') }}</div>
          </div>
          <button type="button" class="btn ghost sm" @click="onRestoreTombstone(tb)">一键恢复</button>
        </div>
      </div>
    </div>

    <!-- 三、网络代理、虚拟媒体源开关（已修复字段读取与缓存失效）与运行配置 -->
    <div v-if="showSec('runtime')" class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;gap:10px;flex-wrap:wrap">
        <div>
          <h2 class="card-title" style="margin:0 0 3px">网络代理与虚拟服运行配置</h2>
          <div class="note">自动读取 compose 环境变量与历史页面覆盖，修改后立即生效无需重启容器。</div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <button
            v-if="rtOverrideKeys.length > 0"
            type="button"
            class="btn danger sm"
            :class="fb.btnClass('rst-rt')"
            :disabled="savingNet || fb.isLoading('rst-rt')"
            @click="onResetAllOverrides"
          >
            {{ fb.btnText('rst-rt', `重置全部覆盖项 (${rtOverrideKeys.length})`) }}
          </button>
          <button
            type="button"
            class="btn sm"
            :class="fb.btnClass('save-rt')"
            :disabled="savingNet || fb.isLoading('save-rt')"
            @click="onSaveNetConfig"
          >
            {{ fb.btnText('save-rt', '保存运行配置') }}
          </button>
        </div>
      </div>

      <div class="bento-2" style="gap:10px;margin-bottom:12px">
        <label class="field">
          <span class="note">虚拟 Emby 服务器名称</span>
          <input v-model="netForm.emby_server_name" class="input" placeholder="Virtual Library" />
        </label>
        <label class="field">
          <span class="note">基本盘全量同步周期（小时）</span>
          <input v-model.number="netForm.sync_interval_hours" type="number" min="1" max="168" class="input" />
        </label>
        <label class="field">
          <span class="note">局域网挂载主机（主机:端口）</span>
          <input v-model="netForm.mount_lan_host" class="input" placeholder="192.168.1.100:18097" />
        </label>
        <label class="field">
          <span class="note">Tailscale 挂载主机（主机:端口，可选）</span>
          <input v-model="netForm.mount_tailscale_host" class="input" placeholder="100.81.109.17:18097" />
        </label>
        <label class="field">
          <span class="note">HTTP 出站代理（Trakt / TMDB / 海报）</span>
          <input v-model="netForm.http_proxy" class="input" placeholder="http://192.168.1.100:7890" />
        </label>
        <label class="field">
          <span class="note">HTTPS 出站代理</span>
          <input v-model="netForm.https_proxy" class="input" placeholder="http://192.168.1.100:7890" />
        </label>
      </div>

      <!-- AV 专属同号双版洗版隐藏策略（仅在 AV 空间显示，独立于侧栏待审核队列） -->
      <div v-if="store.currentSpace === 'av' && store.hasAv" class="vms-bar" style="margin-bottom:10px;border-color:rgba(244,114,182,.35)">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;font-size:13px">
          <input
            v-model="hideCensoredAfterCracked"
            type="checkbox"
            :disabled="savingAvDisplay"
            @change="onToggleHideCensored"
          />
          <span>AV 同号洗版隐藏原版有码（同番号同时存在「有码」与「无码破解」时自动从「有码」隐藏）</span>
          <span class="pill" :class="hideCensoredAfterCracked ? 'pink' : ''">
            {{ savingAvDisplay ? '保存中…' : hideCensoredAfterCracked ? '已开启' : '双版并存' }}
          </span>
        </label>
      </div>

      <!-- 方案 A 均衡高清海报缓存（低分存量静默重拉，绝不覆盖人工锁） -->
      <div class="vms-bar" style="margin-bottom:10px">
        <div style="display:flex;flex-direction:column;gap:3px;min-width:0;flex:1">
          <div style="font-size:13px;font-weight:600">高清海报缓存升级（方案 A · 主海报 900px / TMDB w780 · 背景图 1920px）</div>
          <div class="note" style="font-size:11.5px">
            <template v-if="posterHdStatus?.running">
              正在后台静默重拉低分旧图：已扫描 {{ posterHdStatus.scanned || 0 }} · 命中低分 {{ posterHdStatus.lowres_found || 0 }} · 已高清升级 {{ posterHdStatus.upgraded || 0 }} · 跳过人工锁 {{ posterHdStatus.skipped_manual || 0 }}
            </template>
            <template v-else-if="posterHdStatus?.finished_at">
              上次任务已完成：扫描 {{ posterHdStatus.scanned || 0 }} · 升级 {{ posterHdStatus.upgraded || 0 }} 张高清海报（跳过人工锁 {{ posterHdStatus.skipped_manual || 0 }}）
            </template>
            <template v-else>
              仅检测并替换本地宽度 &lt; 650px 的历史低分海报，后台低速不阻塞浏览，人工上传锁定的海报绝不覆盖。
            </template>
          </div>
        </div>
        <button
          type="button"
          class="btn ghost sm"
          :disabled="posterHdStarting || Boolean(posterHdStatus?.running)"
          @click="onStartPosterHdUpgrade"
        >
          {{ posterHdStatus?.running ? '后台高清升级中…' : '一键静默升级低分海报' }}
        </button>
      </div>

      <div class="vms-bar">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;font-size:13px">
          <input
            v-model="virtualMediaSource"
            type="checkbox"
            :disabled="togglingVms"
            @change="onToggleVirtualMediaSource"
          />
          <span>启用虚拟媒体源（仅限缺源作品在客户端展示占位源时使用）</span>
          <span class="pill" :class="virtualMediaSource ? 'green' : ''">
            {{ togglingVms ? '保存中…' : virtualMediaSource ? '已开启' : '已关闭' }}
          </span>
        </label>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <span class="pill blue">v{{ store.dashboard?.version || '3.5.53' }}</span>
          <span class="pill green">Vue 3 + TypeScript + Vite</span>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.inline-help {
  font-size: 12.5px;
  color: var(--muted);
}
.inline-help summary {
  cursor: pointer;
  user-select: none;
}
.inline-help ol {
  margin: 6px 0 0 18px;
  padding: 0;
  line-height: 1.65;
}
.field {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
/* 左右严格等高双栏（#16） */
.bk-cols {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.08fr);
  gap: 14px;
  align-items: stretch;
}
.bk-panel {
  padding: 13px 14px;
  border-radius: 11px;
  background: var(--card-solid);
  border: 1px solid var(--border);
  display: flex;
  flex-direction: column;
}
.bk-ctrl-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  padding: 8px 10px;
  border-radius: 9px;
  background: rgba(255, 255, 255, 0.025);
  border: 1px solid var(--border);
}
.snap-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 186px;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border-radius: 9px;
  background: rgba(255, 255, 255, 0.025);
  border: 1px solid var(--border);
}
.snap-name {
  font-size: 12px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 100%;
}
.snap-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  color: var(--muted);
  margin-top: 3px;
}
.snap-acts {
  display: grid;
  grid-template-columns: repeat(3, 58px);
  gap: 6px;
}
.dest-card {
  padding: 9px 10px;
  border-radius: 9px;
  background: rgba(7, 9, 14, 0.5);
  border: 1px solid var(--border);
}
.dest-decoded {
  margin-top: 4px;
  font-size: 11.5px;
  color: #93c5fd;
  word-break: break-all;
  line-height: 1.45;
}
.wd-box {
  margin-top: 10px;
  padding: 10px 12px;
  border-radius: 9px;
  background: rgba(59, 130, 246, 0.08);
  border: 1px solid rgba(96, 165, 250, 0.35);
}
.wd-path {
  display: block;
  font-size: 11.5px;
  color: #e2e8f0;
  word-break: break-all;
}
.wd-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 220px;
  overflow-y: auto;
}
.wd-entry {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 9px;
  border-radius: 7px;
  background: rgba(7, 9, 14, 0.52);
  border: 1px solid var(--border);
  font-size: 12.5px;
}
.wd-entry.is-dir {
  cursor: pointer;
}
.wd-entry.is-dir:hover {
  border-color: var(--accent);
  background: rgba(59, 130, 246, 0.16);
}
.wd-en-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.vms-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--card-solid);
  border: 1px solid var(--border);
  flex-wrap: wrap;
}
@media (max-width: 1020px) {
  .bk-cols {
    grid-template-columns: 1fr;
  }
}
</style>
