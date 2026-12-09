/**
 * 参会人名单逻辑 / Meeting roster logic
 *
 * 独立于说话人绑定，仅管理「谁参加了这次会议」。
 * 条目结构 {id: 档案UUID, name}：从档案选择的带 id，改名后由后端按档案当前姓名解析；
 * 手打姓名 id 为空。兼容旧任务的纯字符串数组。
 */
import { ref, watch, type ComputedRef } from 'vue'
import { updateRoster } from '@/api/speakers'
import { useTaskStore } from '@/stores/task'
import type { RosterEntry, Task } from '@/api/types'
import { hasRosterEntry, rosterKey, toRosterEntries, type RosterLike } from '@/utils/roster'

export function useMeetingRoster(
  taskId: string,
  task: ComputedRef<Task | null>,
) {
  const roster = ref<RosterEntry[]>([])
  const inputName = ref('')
  /** 手动添加的条目键（区分自动同步 vs 手动添加） / Manual entry keys (vs auto-synced) */
  const manualKeys = new Set<string>()

  /** 从任务数据初始化参会人名单 / Initialize roster from task data */
  function initRoster() {
    roster.value = toRosterEntries(task.value?.roster as RosterLike[] | undefined)
    // 初始加载时无法区分自动/手动，全部视为手动（保守保留） / Treat all as manual on load (conservative)
    manualKeys.clear()
    for (const entry of roster.value) manualKeys.add(rosterKey(entry))
  }

  /** 添加参会人（档案选择传 {id,name}，手打传姓名） / Add participant */
  async function addMember(input: RosterLike) {
    const entry = toRosterEntries([input])[0]
    if (!entry) {
      inputName.value = ''
      return
    }
    if (hasRosterEntry(roster.value, entry)) {
      inputName.value = ''
      return
    }
    roster.value.push(entry)
    manualKeys.add(rosterKey(entry))
    inputName.value = ''
    await persist()
  }

  /** 移除参会人 / Remove participant */
  async function removeMember(index: number) {
    const removed = roster.value.splice(index, 1)
    if (removed[0]) manualKeys.delete(rosterKey(removed[0]))
    await persist()
  }

  /** 持久化到后端 / Persist to backend */
  async function persist() {
    try {
      const result = await updateRoster(taskId, roster.value)
      roster.value = toRosterEntries(result.roster as unknown as RosterLike[])
      // 同步回任务列表：否则离开页面再回来时 initRoster 仍读旧快照，刚添加的参会人会丢失
      // Sync into the task store; otherwise initRoster re-reads the stale snapshot on remount
      useTaskStore().patchTaskLocal(taskId, { roster: roster.value })
    } catch (e) {
      console.error('Failed to update roster:', e)
    }
  }

  // 任务变化时重新初始化 / Re-initialize when task changes
  watch(task, (t) => {
    if (t) initRoster()
  }, { immediate: true })

  return {
    roster,
    inputName,
    manualKeys,
    initRoster,
    addMember,
    removeMember,
    persist,
  }
}
