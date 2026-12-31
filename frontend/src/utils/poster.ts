// v3.5.7 图片提速：卡片/看板走后端缩略图（w=240/360/480/720），
// 原图约 90-160KB，缩略图约 10-25KB；详情/灯箱仍用原图。
// v3.5.59 C26：AV 容器定画幅（按内容形态客观区分横/竖版，异形图走后端高斯模糊居中合成）。

export interface AvDisplayCfgLike {
  hide_censored_after_cracked?: boolean
  poster_layout_mode?: 'smart' | 'landscape' | 'portrait' | string
  landscape_ratio?: '16:9' | '3:2' | string
  category_overrides?: Record<string, string>
}

// 定死横版分类（老板确认，不受全局 poster_layout_mode 与 category_overrides 影响，永远横版）
export const FORCE_LANDSCAPE_AV_CATEGORIES = new Set([
  '探花约拍',
  '探花素人',
  '国产传媒',
  '国产',
  '原生无码',
  'FC2',
  '欧美厂牌',
  '欧美素人',
  '欧美成人',
  '欧美',
  '韩国 BJ',
  '欧美主播',
])

// 客观内容形态默认横版子类（含全部定死横版 + R18综艺/其他精选；
// 网红博主 / 中文主播 / 私拍自拍 / 国产剧情 / 成人短剧默认竖版 2:3）
export const DEFAULT_LANDSCAPE_AV_CATEGORIES = new Set([
  ...FORCE_LANDSCAPE_AV_CATEGORIES,
  'R18综艺',
  '其他精选',
])

export function resolveAvContainerLayout(
  cfg: AvDisplayCfgLike | null | undefined,
  category = '',
): { aspect: 'landscape' | 'portrait'; ratio: '16:9' | '3:2' } {
  const mode = String(cfg?.poster_layout_mode || 'smart').toLowerCase()
  const ratio: '16:9' | '3:2' = cfg?.landscape_ratio === '3:2' ? '3:2' : '16:9'
  const cat = String(category || '').trim()
  if (cat && FORCE_LANDSCAPE_AV_CATEGORIES.has(cat)) return { aspect: 'landscape', ratio }
  if (mode === 'portrait') return { aspect: 'portrait', ratio }
  if (mode === 'landscape') return { aspect: 'landscape', ratio }
  const ov = cfg?.category_overrides?.[cat]
  if (ov === 'portrait' || ov === 'landscape') return { aspect: ov, ratio }
  if (cat && DEFAULT_LANDSCAPE_AV_CATEGORIES.has(cat)) return { aspect: 'landscape', ratio }
  return { aspect: 'portrait', ratio }
}

export function thumbUrl(url: string | null | undefined, width = 360): string {
  let u = String(url || '')
  if (!u || !u.includes('/Images/')) return u
  if (!/[?&]w=\d+/.test(u)) {
    u = `${u}${u.includes('?') ? '&' : '?'}w=${width}`
  }
  if (!/[?&]v=/.test(u) && u.includes('/Images/Primary')) {
    u = `${u}${u.includes('?') ? '&' : '?'}v=p2`
  }
  return u
}

export function posterUrlWithAspect(
  url: string | null | undefined,
  opts: { width?: number; isAv?: boolean; aspect?: 'landscape' | 'portrait'; ratio?: '16:9' | '3:2' } = {},
): string {
  let u = String(url || '')
  if (!u) return ''
  if (opts.isAv && u.includes('/Images/Primary') && opts.aspect) {
    const sep = u.includes('?') ? '&' : '?'
    if (!/[?&]aspect=/.test(u)) {
      u = `${u}${sep}aspect=${opts.aspect}${opts.aspect === 'landscape' && opts.ratio ? `&ratio=${encodeURIComponent(opts.ratio)}` : ''}&avv=2`
    }
  }
  return thumbUrl(u, opts.width ?? (opts.aspect === 'landscape' ? 480 : 360))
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
