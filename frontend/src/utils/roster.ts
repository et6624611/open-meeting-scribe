/**
 * utils/roster.ts — 参会人名单条目工具（罗盘：档案 UUID 引用）
 *
 * 条目契约：{ id: 说话人档案 UUID（手打名为空串）, name: 存取姓名 }。
 * 从档案选择加入的参会人带 id，由后端读取侧按档案当前姓名解析（改名实时生效）；
 * 纯手打姓名 id 为空。兼容旧任务 JSON 的纯字符串数组。
 */

import type { RosterEntry } from '@/api/types'

/** 兼容旧数据的入参形态 / Accepts legacy plain-string entries */
export type RosterLike = RosterEntry | string

/** 单条归一：字符串 → {id:'', name}；对象取 id/name；空名返回 null */
export function toRosterEntry(raw: RosterLike | null | undefined): RosterEntry | null {
  if (raw == null) return null
  if (typeof raw === 'string') {
    const name = raw.trim()
    return name ? { id: '', name } : null
  }
  const id = String(raw.id || '').trim()
  const name = String(raw.name || '').trim()
  if (!id && !name) return null
  return { id, name }
}

/** 列表归一（去空、按姓名与 id 去重） / Normalize + dedupe by name and id */
export function toRosterEntries(list: RosterLike[] | null | undefined): RosterEntry[] {
  const out: RosterEntry[] = []
  const seenIds = new Set<string>()
  const seenNames = new Set<string>()
  for (const raw of list || []) {
    const entry = toRosterEntry(raw)
    if (!entry) continue
    if (entry.name && seenNames.has(entry.name)) continue
    if (entry.id && seenIds.has(entry.id)) continue
    if (entry.id) seenIds.add(entry.id)
    if (entry.name) seenNames.add(entry.name)
    out.push(entry)
  }
  return out
}

/** 姓名列表（去重、去空） / Display names */
export function rosterNames(list: RosterLike[] | null | undefined): string[] {
  const names: string[] = []
  for (const entry of toRosterEntries(list)) {
    if (entry.name && !names.includes(entry.name)) names.push(entry.name)
  }
  return names
}

/** 手工/自动判定键：有档案 UUID 按 id，手打名按姓名 / Stable key for manual-vs-auto tracking */
export function rosterKey(entry: RosterEntry): string {
  return entry.id ? `id:${entry.id}` : `name:${entry.name}`
}

/** 是否已在名单内（id 命中或同名） / Whether the entry is already in the roster */
export function hasRosterEntry(list: RosterEntry[], entry: RosterEntry): boolean {
  return list.some(r => (entry.id && r.id === entry.id) || (!!entry.name && r.name === entry.name))
}
