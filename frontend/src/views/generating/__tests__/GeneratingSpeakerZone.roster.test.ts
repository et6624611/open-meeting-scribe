import { mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { describe, expect, it } from 'vitest'
import GeneratingSpeakerZone from '../GeneratingSpeakerZone.vue'
import type { RosterEntry } from '@/api/types'

// 组件模板直接渲染 t('generating.xxx')，仅列被测分支消费的键
const ZH = {
  generating: {
    speaker_default: '未识别',
    roster: {
      title: '参会人',
      remove: '移除',
      pick_speaker: '添加参会人',
      search_placeholder: '搜索',
      create_hint: '新建「{name}」',
    },
    binding: {
      no_match: '无匹配',
      edit_bindings: '编辑关联',
      unbound_collapsed: '未关联 {count}',
      unbound_collapsed_tip: '展开',
      title: '确认关联',
      title_all_bound: '已全部关联',
    },
    voiceprint: {
      run: '声纹识别',
      dismiss: '忽略',
      inline_suggest: '{name} {pct}%',
      inline_weak: '无匹配（{pct}%）',
      adopt_name: '采纳 {name}',
      tag_matched: '声纹 {pct}%',
      tag_unmatched: '无匹配（{pct}%）',
    },
  },
}

function makeI18n() {
  return createI18n({ legacy: false, locale: 'zh-CN', messages: { 'zh-CN': ZH } })
}

function mountZone(roster: RosterEntry[], boundNames: string[] = []) {
  return mount(GeneratingSpeakerZone, {
    global: {
      plugins: [makeI18n()],
      stubs: { Teleport: true },
    },
    props: {
      mode: 'readonly',
      speakers: [],
      unboundCount: 0,
      canEditBindings: false,
      currentMapping: {},
      dropdown: { visible: false, speakerId: 0, x: 0, y: 0, search: '', focusIdx: 0 },
      filteredSpeakers: [],
      roster,
      boundNames,
      allSpeakers: [],
      voiceprintItems: null,
      voiceprintRunning: false,
    },
  })
}

describe('GeneratingSpeakerZone 参会人栏（纪要顶部）', () => {
  it('渲染 roster 条目的 name（后端已按档案实时解析当前姓名）', () => {
    const wrapper = mountZone([{ id: 'u1', name: '新名李四' }])
    expect(wrapper.find('.gs-roster-chip').text()).toContain('新名李四')
  })

  it('姓名随条目变化实时刷新（模拟改名后新数据到达 → 重新渲染）', async () => {
    const wrapper = mountZone([{ id: 'u1', name: '旧名张三' }])
    expect(wrapper.find('.gs-roster-chip').text()).toContain('旧名张三')

    await wrapper.setProps({ roster: [{ id: 'u1', name: '新名李四' }] })
    expect(wrapper.find('.gs-roster-chip').text()).toContain('新名李四')
    expect(wrapper.find('.gs-roster-chip').text()).not.toContain('旧名张三')
  })

  it('已绑定说话人的条目不在参会人区重复显示（前后互斥）', () => {
    const wrapper = mountZone([{ id: 'u1', name: '张三' }], ['张三'])
    expect(wrapper.findAll('.gs-roster-chip')).toHaveLength(0)
  })
})
