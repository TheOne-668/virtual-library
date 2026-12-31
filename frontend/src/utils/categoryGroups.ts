import type { Space, TopCategoryItem } from '../types/vl'

export interface CategoryMenuItem {
  value: string
  label: string
  count: number
  isChild: boolean
}

export interface CategoryMenuHeader {
  value?: string
  label: string
  count?: number
  clickable: boolean
}

export interface CategoryMenuSection {
  key: string
  header?: CategoryMenuHeader
  items: CategoryMenuItem[]
}

export interface CategoryOptItem {
  value: string
  label: string
  count: number
}

export interface CategoryOptGroup {
  key: string
  label: string
  options: CategoryOptItem[]
}

export const DEFAULT_AV_TOP_GROUPS: Array<{ name: string; children: string[] }> = [
  { name: '日系 AV', children: ['日本有码', '中文字幕', '无码流出', '无码破解', '原生无码', '日系素人', 'FC2'] },
  { name: '国产成人', children: ['国产传媒', '成人短剧', '探花约拍', '网红博主', '国产剧情', '私拍自拍'] },
  { name: '主播直播', children: ['中文主播', '韩国 BJ', '欧美主播'] },
  { name: '欧美成人', children: ['欧美厂牌', '欧美素人'] },
  { name: '里番动漫', children: ['2D 里番', '3D 动漫'] },
  { name: '特色专区', children: ['VR专区', 'R18综艺', '院线三级', '其他精选'] },
]

const REGULAR_GROUPS: Array<{ name: string; children: string[] }> = [
  { name: '电影', children: ['华语电影', '欧美电影', '日韩电影', '动画电影', '其他电影'] },
  { name: '电视剧', children: ['国产剧', '欧美剧', '日韩剧', '其他剧集'] },
  { name: '动漫', children: ['国漫', '日漫', '欧美动漫'] },
]

const REGULAR_SINGLE_CATS = ['综艺', '纪录片', '演唱会']

const MIDNIGHT_REGIONS = ['大陆', '港台', '欧美', '日本', '韩国', '东南亚', '其他']

function safeNum(n: number): number {
  return Math.max(0, Math.floor(Number.isFinite(n) ? n : 0))
}

function makeCountReader(
  topCategories?: TopCategoryItem[] | null,
  categoryCounts?: Record<string, number> | null,
) {
  const hasDyn = Boolean(categoryCounts && typeof categoryCounts === 'object')
  const dyn = categoryCounts || {}
  const sidebarMap = new Map<string, number>()
  for (const tc of topCategories || []) {
    if (tc?.name) sidebarMap.set(tc.name, Number(tc.count || 0))
    for (const ch of tc?.children || []) {
      const k = ch?.name || ch?.key
      if (k) sidebarMap.set(k, Number(ch.count || 0))
    }
  }
  return {
    hasDyn,
    dyn,
    getCount(key: string, fallback = 0): number {
      if (hasDyn) return safeNum(Number(dyn[key] ?? 0))
      if (sidebarMap.has(key)) return safeNum(Number(sidebarMap.get(key) ?? 0))
      return safeNum(fallback)
    },
  }
}

/**
 * 构造自定义分组下拉菜单（CategorySelect.vue）的结构化分区：
 * - 大类行直接可点选，彻底消除重复的「（全部）」子行；
 * - 常规单层项（综艺/纪录片/儿童片/演唱会）平铺在分隔线后，不套多余分组壳；
 * - 数量为纯数字，由组件统一以右侧暗色 `(X)` 展示（不含「部」字）。
 */
export function buildCategoryMenuSections(
  space: Space,
  topCategories?: TopCategoryItem[] | null,
  categoryCounts?: Record<string, number> | null,
): CategoryMenuSection[] {
  const { hasDyn, dyn, getCount } = makeCountReader(topCategories, categoryCounts)

  if (space === 'av') {
    const srcGroups =
      topCategories && topCategories.length
        ? topCategories.map((g) => ({
            name: g.name,
            children: (g.children || []).map((c) => c.name || c.key).filter(Boolean),
          }))
        : DEFAULT_AV_TOP_GROUPS
    return srcGroups.map((grp) => ({
      key: grp.name,
      header: {
        value: grp.name,
        label: grp.name,
        count: getCount(grp.name),
        clickable: true,
      },
      items: grp.children.map((leaf) => ({
        value: leaf,
        label: leaf,
        count: getCount(leaf),
        isChild: true,
      })),
    }))
  }

  if (space === 'midnight') {
    const movieCnt = getCount('movie')
    const tvCnt = getCount('tv')
    return [
      {
        key: 'midnight_type',
        header: { label: '按形态', clickable: false },
        items: [
          { value: 'movie', label: '电影', count: movieCnt, isChild: true },
          { value: 'tv', label: '电视剧', count: tvCnt, isChild: true },
        ],
      },
      {
        key: 'midnight_region',
        header: { label: '按地区', clickable: false },
        items: MIDNIGHT_REGIONS.map((rg) => ({
          value: rg,
          label: rg,
          count: getCount(rg),
          isChild: true,
        })),
      },
    ]
  }

  // 常规空间
  const sections: CategoryMenuSection[] = REGULAR_GROUPS.map((grp) => ({
    key: grp.name,
    header: {
      value: grp.name,
      label: grp.name,
      count: getCount(grp.name),
      clickable: true,
    },
    items: grp.children.map((leaf) => ({
      value: leaf,
      label: leaf,
      count: getCount(leaf),
      isChild: true,
    })),
  }))

  sections.push({
    key: 'regular_singles',
    items: REGULAR_SINGLE_CATS.map((cat) => ({
      value: cat,
      label: cat,
      count: getCount(cat),
      isChild: false,
    })),
  })
  void hasDyn
  void dyn
  return sections
}

/** 兼容旧调用的 optgroup 扁平结构（去「部」字）。 */
export function buildCategoryOptGroups(
  space: Space,
  topCategories?: TopCategoryItem[] | null,
  categoryCounts?: Record<string, number> | null,
): CategoryOptGroup[] {
  return buildCategoryMenuSections(space, topCategories, categoryCounts).map((sec) => {
    const opts: CategoryOptItem[] = []
    if (sec.header?.clickable && sec.header.value) {
      opts.push({
        value: sec.header.value,
        label: `${sec.header.label} (${sec.header.count ?? 0})`,
        count: sec.header.count ?? 0,
      })
    }
    for (const it of sec.items) {
      opts.push({
        value: it.value,
        label: `${it.isChild ? '　' : ''}${it.label} (${it.count})`,
        count: it.count,
      })
    }
    return {
      key: sec.key,
      label: sec.header ? `${sec.header.label}${sec.header.count != null ? ` (${sec.header.count})` : ''}` : '其他类别',
      options: opts,
    }
  })
}
