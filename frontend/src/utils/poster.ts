// v3.5.7 图片提速：卡片/看板走后端缩略图（w=240/360/480/720），
// 原图约 90-160KB，缩略图约 10-25KB；详情/灯箱仍用原图。
export function thumbUrl(url: string | null | undefined, width = 360): string {
  const u = String(url || '')
  if (!u || !u.includes('/Images/')) return u
  if (/[?&]w=\d+/.test(u)) return u
  return `${u}${u.includes('?') ? '&' : '?'}w=${width}`
}

// 文件名可能是 URL 编码存量（%E5%B8%88…），显示前解码；解码失败原样返回
export function decodeFileName(name: string | null | undefined): string {
  const s = String(name || '')
  if (!s.includes('%')) return s
  try {
    return decodeURIComponent(s)
  } catch {
    return s
  }
}
