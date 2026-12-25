/**
 * 全站兼容剪贴板复制工具（修复 #9）：
 * 优先使用现代 navigator.clipboard；在局域网 http:// 非安全上下文下自动无缝降级到
 * 隐藏 textarea + document.execCommand('copy')，返回真实是否复制成功。
 */
export async function copyText(text: string): Promise<boolean> {
  const val = String(text ?? '')
  if (!val) return false

  if (typeof navigator !== 'undefined' && navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(val)
      return true
    } catch {
      // fallback below
    }
  }

  try {
    const ta = document.createElement('textarea')
    ta.value = val
    ta.setAttribute('readonly', '')
    ta.style.position = 'fixed'
    ta.style.top = '-9999px'
    ta.style.left = '-9999px'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.focus()
    ta.select()
    ta.setSelectionRange(0, val.length)
    const ok = document.execCommand('copy')
    document.body.removeChild(ta)
    return Boolean(ok)
  } catch {
    return false
  }
}
