import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import DecisionFlowPanel from '../DecisionFlowPanel.vue'
import type { DecisionItem } from '@/api/types'
import type { NodeEvolution } from '@/api/decisions'

// jsdom 不提供 CSS.escape，面板锚点选择器依赖它
if (!globalThis.CSS) {
  (globalThis as unknown as { CSS: { escape: (s: string) => string } }).CSS = {
    escape: (s: string) => s.replace(/["\\]/g, '\\$&'),
  }
}

// ── 打桩：状态字典与演变归属（facade 级 mock，不碰真实 HTTP） ──
const { STATUSES, EVOLUTION, TODOS, TOPICS } = vi.hoisted(() => {
  const statuses = [
    { id: 'to_decide', name: '待决策', name_en: 'To decide', color: 'var(--accent)', closing: false, system: true },
    { id: 'in_progress', name: '进行中', name_en: 'In progress', color: 'var(--accent)', closing: false, system: false },
    { id: 'superseded', name: '已替代', name_en: 'Superseded', color: 'var(--subtle)', closing: true, system: true },
    { id: 'done', name: '完成', name_en: 'Done', color: 'var(--ok)', closing: true, system: true },
  ]
  const decisions: DecisionItem[] = [
    { id: 'a1', text: '主节点决策', title: '主节点决策', done: false, status: 'to_decide' },
    { id: 'a2', text: '另一条开放决策', done: false, status: 'in_progress' },
    { id: 'c1', text: '已替代的旧决策', title: '已替代的旧决策', done: true, status: 'superseded' },
  ]
  const evolution: Record<string, NodeEvolution> = {
    a1: {
      topic_key: 'k1', topic_title: '预算调整议题', role: 'main', meeting_count: 2,
      latest: { task_id: 't1', decision_id: 'a1', title: '主节点决策', meeting_title: '本会议' },
    },
    c1: {
      topic_key: 'k1', topic_title: '预算调整议题', role: 'history', meeting_count: 2,
      latest: { task_id: 't2', decision_id: 'b1', title: '新决策', meeting_title: '新会议' },
    },
  }
  // 内嵌关联面板的数据源：同一议题在两场会议的节点
  const main = {
    ...decisions[0], task_id: 't1', meeting_title: '本会议', meeting_date: '2026-11-01',
    status_color: 'var(--accent)', status_closing: false,
  }
  const historyNode = {
    id: 'b1', text: '新决策', title: '新决策', done: false, status: 'to_decide',
    task_id: 't2', meeting_title: '新会议', meeting_date: '2026-11-20',
    status_color: 'var(--accent)', status_closing: false,
  }
  const topics = [
    {
      topic_key: 'k1', kb_id: null, kb_name: null, title: '预算调整议题',
      main, history: [historyNode], size: 2, meeting_count: 2, confidence: 1,
    },
  ]
  return { STATUSES: statuses, EVOLUTION: evolution, TODOS: decisions, TOPICS: topics }
})

vi.mock('@/api/decisions', () => ({
  fetchTaskEvolution: vi.fn(async () => EVOLUTION),
  fetchFlowTopics: vi.fn(async () => TOPICS),
}))
vi.mock('@/api/notes', () => ({
  updateDecision: vi.fn(async () => {}),
  deleteDecision: vi.fn(async () => {}),
}))
vi.mock('@/api/decisionStatuses', () => ({
  fetchStatuses: vi.fn(async () => STATUSES),
  statusLabel: (item: { name: string; name_en: string }, locale: string) =>
    locale.startsWith('en') ? item.name_en : item.name,
}))

// 仅列面板模板实际消费的文案；断言也引用同一对象，避免中英文件漂移导致脆测
const ZH = {
  decisions: {
    meeting_evo_badge_main: '跨 {count} 场会议持续讨论 · 查看议题全貌',
    meeting_evo_badge_history: '此议题在另一场会议有了新推进',
    meeting_evo_latest_in: '最新推进：《{meeting}》',
    meeting_evo_view_topic: '议题全貌',
    meeting_evo_from_banner: '来自决策中心 · 正在查看「{title}」的演变上下文',
    meeting_evo_banner_goto_center: '回决策中心',
    meeting_evo_banner_dismiss: '关闭横幅',
    related_title: '跨会议关联',
    related_count: '{count} 个议题',
    related_hint: 'hint',
    related_expand_all: '展开全部',
    related_collapse_all: '收起全部',
    related_loading: '正在加载关联内容…',
    related_load_failed: '关联内容加载失败',
    related_item_missing: '该议题的关联内容已发生变化',
    related_meetings: '跨 {count} 场会议',
    related_role_main: '最新推进',
    related_role_history: '历史讨论',
    related_role_superseded: '已被替代',
    related_copy: '复制',
    related_copy_ok: '已复制',
    related_copy_failed: '复制失败',
  },
  generating: {
    decisions_panel_link: '决策中心',
    decisions: {
      add_decision: '添加决策',
      total_count: '共 {count} 条',
      status_other: '其他',
      flow_empty: '暂无决策',
      flow_empty_hint: 'hint',
      empty: '空',
    },
  },
}

function mountPanel(props: Record<string, unknown> = {}) {
  const i18n = createI18n({ legacy: false, locale: 'zh-CN', messages: { 'zh-CN': ZH } })
  // 面板内以 import 方式直接使用 RouterLink（h 渲染来源横幅），必须提供真实 router 实例
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { name: 'home', path: '/', component: { template: '' } },
      { name: 'generating', path: '/g/:taskId', component: { template: '' } },
      { name: 'decisions', path: '/d', component: { template: '' } },
    ],
  })
  currentRouter = router
  const w = mount(DecisionFlowPanel, {
    attachTo: document.body,
    props: { visible: true, taskId: 't1', decisions: TODOS, ...props },
    global: {
      plugins: [i18n, router],
      stubs: {
        // 手动 stub 保留根节点 data-decision-id，使锚点选择器在测试中可命中
        DecisionNode: {
          props: ['decision'],
          template: '<div class="db-node" :data-decision-id="decision.id">{{ decision.title || decision.text }}</div>',
        },
      },
    },
  })
  mounted.push(w)
  return w
}

// 供「不跳页」断言取当前路由实例（内存路由，window.location 不会变化）
let currentRouter: ReturnType<typeof createRouter>

const tick = (ms = 250) => new Promise(r => window.setTimeout(r, ms))

// jsdom 不实现 scrollIntoView；补一个可断言的桩并在用例间复位
let scrollSpy: ReturnType<typeof vi.fn>
const mounted: ReturnType<typeof mount>[] = []
beforeEach(() => {
  scrollSpy = vi.fn()
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', {
    configurable: true,
    value: scrollSpy,
  })
})
afterEach(() => {
  mounted.forEach(w => w.unmount())
  mounted.length = 0
  document.body.innerHTML = ''
  delete (HTMLElement.prototype as Partial<typeof HTMLElement.prototype>).scrollIntoView
  vi.restoreAllMocks()
})

describe('DecisionFlowPanel 演变角标', () => {
  it('main 节点显示跨会议角标；history 节点指向另一场会议的最新推进', async () => {
    // 分组已下线：无需锚点展开，history 节点 c1（闭档）也在平铺列表中
    const w = mountPanel()
    await flushPromises()
    await tick(250)

    const badges = w.findAll('.db-evo-badge')
    expect(badges).toHaveLength(2)

    const text = w.text()
    expect(text).toContain('跨 2 场会议持续讨论')
    expect(text).toContain(ZH.decisions.meeting_evo_badge_history)
    expect(text).toContain('《新会议》')
    expect(text).toContain(ZH.decisions.meeting_evo_view_topic)

    // 无演变归属的开放节点不出角标
    const a2Cell = w.find('[data-decision-id="a2"]').element.parentElement
    expect(a2Cell?.querySelector('.db-evo-badge')).toBeNull()
  })
})

describe('DecisionFlowPanel 跨会议关联内嵌面板', () => {
  it('默认折叠在决策详情底部', async () => {
    const w = mountPanel()
    await flushPromises()
    await tick(250)

    expect(w.find('.db-link-panel').exists()).toBe(true)
    expect(w.find('.db-link-body').isVisible()).toBe(false)
    expect(w.text()).toContain(ZH.decisions.related_title)
  })

  it('点击演变角标：就地展开并加载关联内容，页面路由不变', async () => {
    const w = mountPanel()
    await flushPromises()
    await tick(250)
    const before = currentRouter.currentRoute.value.fullPath

    const badgeLink = w.find('.db-evo-badge.is-main .db-evo-badge-link')
    expect(badgeLink.element.tagName).toBe('BUTTON')
    await badgeLink.trigger('click')
    await flushPromises()
    await tick(250)

    // 不跳页：仍停留在当前会议路由
    expect(currentRouter.currentRoute.value.fullPath).toBe(before)
    // 就地展开：关联面板打开，主记录 + 历史节点都渲染为完整卡片
    expect(w.find('.db-link-body').isVisible()).toBe(true)
    expect(w.findAll('.db-link-node')).toHaveLength(2)
    expect(w.text()).toContain(ZH.decisions.related_role_main)
    expect(w.text()).toContain(ZH.decisions.related_role_history)
    // 关联会议的核心信息（会议名）随节点展示
    expect(w.text()).toContain('新会议')
  })

  it('一键展开全部关联内容', async () => {
    const w = mountPanel()
    await flushPromises()
    await tick(250)

    await w.find('.db-link-expand').trigger('click')
    await flushPromises()
    await tick(250)

    expect(w.find('.db-link-body').isVisible()).toBe(true)
    expect(w.findAll('.db-link-node')).toHaveLength(2)
    expect(w.find('.db-link-expand').text()).toBe(ZH.decisions.related_collapse_all)
  })
})

describe('DecisionFlowPanel 节点锚点（?decision=&from=evolution）', () => {  it('锚到闭档节点：直接滚动、闪烁高亮，并显示来源横幅', async () => {
    const w = mountPanel({ anchorDecisionId: 'c1', fromEvolution: true })
    await flushPromises()
    await tick(250)

    // 无分组折叠：闭档节点与开放节点同列平铺，锚点无需先展开任何组
    const node = w.find('.db-node[data-decision-id="c1"]')
    expect(node.exists()).toBe(true)
    expect(node.classes()).toContain('evo-anchor-flash')
    expect(scrollSpy).toHaveBeenCalledTimes(1)

    const banner = w.find('.db-evo-banner')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('已替代的旧决策')
    expect(banner.text()).toContain(ZH.decisions.meeting_evo_banner_goto_center)
  })

  it('横幅可关闭', async () => {
    const w = mountPanel({ anchorDecisionId: 'a1', fromEvolution: true })
    await flushPromises()
    await tick(200)
    expect(w.find('.db-evo-banner').exists()).toBe(true)

    await w.find('.db-evo-banner-x').trigger('click')
    expect(w.find('.db-evo-banner').exists()).toBe(false)
  })

  it('无锚点/无来源标识：不出横幅，闭档节点与开放节点同列平铺', async () => {
    const w = mountPanel()
    await flushPromises()
    await tick(200)

    expect(w.find('.db-evo-banner').exists()).toBe(false)
    // 分组功能已移除：不再有「已存档 N 条决策」折叠区，闭档节点不再被隐藏
    expect(w.find('.db-completed').exists()).toBe(false)
    expect(w.findAll('.flow-completed-toggle')).toHaveLength(0)
    expect(w.findAll('.db-node').map(n => n.attributes('data-decision-id')))
      .toEqual(['a1', 'a2', 'c1'])
    expect(scrollSpy).not.toHaveBeenCalled()
  })
})
