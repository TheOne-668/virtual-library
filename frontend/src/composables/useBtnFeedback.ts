import { onBeforeUnmount, reactive } from 'vue'

export type BtnState = 'idle' | 'loading' | 'ok' | 'fail'

interface BtnEntry {
  state: BtnState
  label: string
}

/**
 * 全站统一互动按钮状态反馈（复原旧版 v2.3.101 老板定稿规范）：
 * 执行中禁用转圈 → 成功实心绿底白字 5 秒自动复原 → 失败实心红底白字 5 秒自动复原。
 */
export function useBtnFeedback(resetMs = 5000) {
  const map = reactive<Record<string, BtnEntry>>({})
  const timers = new Map<string, ReturnType<typeof setTimeout>>()

  function clearTimer(key: string) {
    const t = timers.get(key)
    if (t) {
      clearTimeout(t)
      timers.delete(key)
    }
  }

  function setState(key: string, state: BtnState, label = '') {
    clearTimer(key)
    map[key] = { state, label }
    if (state === 'ok' || state === 'fail') {
      timers.set(
        key,
        setTimeout(() => {
          map[key] = { state: 'idle', label: '' }
          timers.delete(key)
        }, resetMs),
      )
    }
  }

  async function run<T>(
    key: string,
    fn: () => Promise<T>,
    opts?: { loadingLabel?: string; okLabel?: string | ((res: T) => string); failLabel?: string },
  ): Promise<T | undefined> {
    if (map[key]?.state === 'loading') return undefined
    setState(key, 'loading', opts?.loadingLabel || '处理中…')
    try {
      const res = await fn()
      const okLbl = typeof opts?.okLabel === 'function' ? opts.okLabel(res) : opts?.okLabel || '✓ 已完成'
      setState(key, 'ok', okLbl)
      return res
    } catch (err) {
      setState(key, 'fail', opts?.failLabel || '✕ 失败')
      throw err
    }
  }

  function btnClass(key: string): Record<string, boolean> {
    const st = map[key]?.state || 'idle'
    return {
      'is-loading': st === 'loading',
      'save-ok': st === 'ok',
      'save-fail': st === 'fail',
    }
  }

  function btnText(key: string, idleLabel: string): string {
    const entry = map[key]
    if (!entry || entry.state === 'idle') return idleLabel
    return entry.label || idleLabel
  }

  function isLoading(key: string): boolean {
    return map[key]?.state === 'loading'
  }

  onBeforeUnmount(() => {
    for (const t of timers.values()) clearTimeout(t)
    timers.clear()
  })

  return { map, run, setState, btnClass, btnText, isLoading }
}
