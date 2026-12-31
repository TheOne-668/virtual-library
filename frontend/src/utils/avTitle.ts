import type { AvMetaInfo } from '../types/vl'

const DIRTY_ACTRESS_RE = /<|>|https?:|画像を|拡大する|クリック|img\b|src=|href=|javascript:|&quot;|&#/i
const INVALID_ACTRESS_NAMES = new Set(['散片', '未归组', '未知', '默认', '合集', '待归档', '紫薇'])
const SYNTH_CODE_RE = /^(?:(?:EPISODIC|CREATOR|TITLE|HASH|SCENE|UNCODED|LOCAL):|(?:TMDBID|IMDBID|TVDBID)-\d+$)/i

/** 过滤上游刮削混入的 HTML/提示脏字符与占位目录词，只保留干净有效的演员名 */
export function cleanActresses(list?: string[] | null): string[] {
  if (!Array.isArray(list)) return []
  const out: string[] = []
  const seen = new Set<string>()
  for (const raw of list) {
    const s = String(raw || '').replace(/\s+/g, ' ').trim()
    if (!s || s.length > 24 || DIRTY_ACTRESS_RE.test(s) || INVALID_ACTRESS_NAMES.has(s)) continue
    if (!seen.has(s)) {
      seen.add(s)
      out.push(s)
    }
  }
  return out
}

/** 提取适合展示的短标准番号（排除内部合成标识键与超长标题） */
export function extractShortAvCode(avMeta?: AvMetaInfo | null): string {
  const raw = String(avMeta?.canonical_code || '').trim()
  if (!raw || SYNTH_CODE_RE.test(raw) || raw.length > 18 || /\s/.test(raw)) return ''
  return raw
}

/**
 * AV 作品展示主标题（#6）：主要演员放在最前面，其次为番号；
 * 院线三级保持标准电影片名；无有效主演时回退标准番号或原标题（自动去除「散片 ·」前缀）。
 */
export function formatAvDisplayTitle(title: string, avMeta?: AvMetaInfo | null): string {
  const cleanTitle = String(title || '').replace(/^(?:散片|未归组)\s*[·\-]\s*/, '').trim()
  if (avMeta?.primary_av_category === '院线三级' || avMeta?.primary_av_category === 'AV院线三级') {
    return cleanTitle
  }
  const actresses = cleanActresses(avMeta?.actresses)
  const lead = actresses[0] || ''
  const code = extractShortAvCode(avMeta)

  if (lead && code) {
    return `${lead} ${code}`
  }
  if (lead) {
    if (cleanTitle.startsWith(lead)) return cleanTitle
    return `${lead} · ${cleanTitle}`
  }
  return cleanTitle
}
