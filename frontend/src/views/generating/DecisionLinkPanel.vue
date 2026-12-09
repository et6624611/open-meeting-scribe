<template>
  <!-- 跨会议关联内容：内嵌在会议决策页底部，默认折叠；不跳页即可查看/编辑关联会议的同类决策 -->
  <section v-if="topics.length" class="db-link-panel" :class="{ 'is-open': open }">
    <div class="db-link-head">
      <button
        type="button"
        class="db-link-toggle"
        :aria-expanded="open"
        :aria-controls="'dbLinkBody'"
        @click="toggleOpen"
      >
        <svg class="db-link-chev" :class="{ open }" viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><polyline points="9 18 15 12 9 6"/></svg>
        <span class="db-link-title">{{ t('decisions.related_title') }}</span>
        <span class="db-link-count">{{ t('decisions.related_count', { count: topics.length }) }}</span>
      </button>
      <button type="button" class="db-link-expand" @click="expandAll">
        {{ allExpanded ? t('decisions.related_collapse_all') : t('decisions.related_expand_all') }}
      </button>
    </div>

    <div v-show="open" id="dbLinkBody" class="db-link-body">
      <p class="db-link-hint">{{ t('decisions.related_hint') }}</p>

      <!-- 加载态：首次展开/重试时明确提示 -->
      <div v-if="loading" class="db-link-state" aria-busy="true">
        <span class="db-link-spinner" aria-hidden="true"></span>
        <span>{{ t('decisions.related_loading') }}</span>
      </div>

      <!-- 异常态：错误原因 + 重试，不阻塞当前会议查看流程 -->
      <div v-else-if="error" class="db-link-state is-error" role="alert">
        <span>{{ t('decisions.related_load_failed') }} · {{ error }}</span>
        <button type="button" class="db-link-retry" @click="reload">{{ t('common.error.retry') }}</button>
      </div>

      <template v-else>
        <div
          v-for="item in topics"
          :key="item.topic_key"
          class="db-link-topic"
          :data-link-topic-key="item.topic_key"
        >
          <div class="db-link-topic-head">
            <button
              type="button"
              class="db-link-topic-toggle"
              :aria-expanded="expanded.has(item.topic_key)"
              @click="toggleTopic(item.topic_key)"
            >
              <svg class="db-link-chev" :class="{ open: expanded.has(item.topic_key) }" viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><polyline points="9 18 15 12 9 6"/></svg>
              <span class="db-link-topic-title" :title="clusterOf(item)?.title || item.title">{{ clusterOf(item)?.title || item.title }}</span>
              <span class="db-link-topic-badge">{{ t('decisions.related_meetings', { count: clusterOf(item)?.meeting_count || item.meeting_count }) }}</span>
            </button>
            <button
              type="button"
              class="db-link-copy"
              :disabled="!clusterOf(item)"
              :title="t('decisions.related_copy')"
              :aria-label="t('decisions.related_copy')"
              @click="copyTopic(item)"
            >
              <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
            </button>
          </div>

          <div v-show="expanded.has(item.topic_key)" class="db-link-topic-body">
            <template v-if="clusterOf(item)">
              <div
                v-for="node in nodesOf(clusterOf(item)!)"
                :key="node.id"
                class="db-link-node"
                :data-link-decision-id="node.id"
              >
                <div class="db-link-node-meta">
                  <span class="db-link-role" :class="roleClass(node, clusterOf(item)!)">{{ roleLabel(node, clusterOf(item)!) }}</span>
                  <span class="db-link-node-meeting">
                    {{ node.meeting_title }}<template v-if="node.meeting_date"> · {{ node.meeting_date }}</template>
                  </span>
                </div>
                <!-- 关联决策与当前会议决策同款卡片：状态/标题/正文/等待方/删除全部可编辑 -->
                <DecisionNode
                  :decision="node"
                  @select-status="(s) => savePatch(node, { status: s })"
                  @select-owner="(o) => savePatch(node, { owner_type: o })"
                  @commit-content="(c) => savePatch(node, { why: c })"
                  @patch="(p) => savePatch(node, p)"
                  @delete="removeNode(node)"
                />
              </div>
            </template>
            <div v-else class="db-link-state">{{ t('decisions.related_item_missing') }}</div>
          </div>
        </div>
      </template>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { extractErrorMessage } from '@/api/client'
import { fetchFlowTopics, type FlowNode, type TopicGroup } from '@/api/decisions'
import { deleteDecision, updateDecision, type DecisionPatch } from '@/api/notes'
import { showToast } from '@/composables/useToast'
import { stripDecisionEmphasis } from '@/utils/decisionText'
import DecisionNode from './DecisionNode.vue'

/** 本会议涉及的跨会议议题引用（由演变归属数据派生，只带定位所需最小信息） */
export interface RelatedTopicRef {
  topic_key: string
  title: string
  meeting_count: number
  latest_decision_id: string
}

const { t } = useI18n()

const props = defineProps<{ topics: RelatedTopicRef[] }>()

// ── 折叠态：区域整体默认折叠，议题逐个折叠 ──
const open = ref(false)
const expanded = ref<Set<string>>(new Set())
const allExpanded = computed(() =>
  props.topics.length > 0 && props.topics.every(x => expanded.value.has(x.topic_key)),
)

// ── 关联数据：按需加载一次，加载中/失败均有明确状态 ──
const clusters = ref<TopicGroup[]>([])
const loading = ref(false)
const error = ref('')
const loaded = ref(false)
let inflight: Promise<void> | null = null

async function ensureLoaded(force = false): Promise<void> {
  if (loaded.value && !force) return
  if (inflight) return inflight
  loading.value = true
  error.value = ''
  inflight = (async () => {
    try {
      clusters.value = await fetchFlowTopics()
      loaded.value = true
    } catch (e) {
      error.value = extractErrorMessage(e)
    } finally {
      loading.value = false
      inflight = null
    }
  })()
  return inflight
}

function reload() {
  loaded.value = false
  void ensureLoaded(true)
}

/**
 * 按 topic_key 找簇；簇每次重算时 topic_key=主记录 id，若主记录发生了变化，
 * 用演变角标里携带的最新推进 id 兜底定位，避免「关联内容已变化」空窗。
 */
function clusterOf(item: RelatedTopicRef): TopicGroup | undefined {
  const byKey = clusters.value.find(c => c.topic_key === item.topic_key)
  if (byKey) return byKey
  return clusters.value.find(c =>
    c.main?.id === item.latest_decision_id || c.history?.some(h => h.id === item.latest_decision_id),
  )
}

/** 主记录在前、历史在后；每条都渲染完整可编辑卡片 */
function nodesOf(cluster: TopicGroup): FlowNode[] {
  return [cluster.main, ...(cluster.history || [])].filter(Boolean)
}

function isMain(node: FlowNode, cluster: TopicGroup): boolean {
  return node.id === cluster.main?.id && node.task_id === cluster.main?.task_id
}

function roleLabel(node: FlowNode, cluster: TopicGroup): string {
  if (node.superseded_by) return t('decisions.related_role_superseded')
  return isMain(node, cluster) ? t('decisions.related_role_main') : t('decisions.related_role_history')
}

function roleClass(node: FlowNode, cluster: TopicGroup) {
  if (node.superseded_by) return 'is-superseded'
  return isMain(node, cluster) ? 'is-main' : 'is-history'
}

// ── 展开/收起 ──
function toggleOpen() {
  open.value = !open.value
  if (open.value) void ensureLoaded()
}

async function expandAll() {
  if (allExpanded.value) {
    expanded.value = new Set()
    return
  }
  open.value = true
  await ensureLoaded()
  expanded.value = new Set(props.topics.map(x => x.topic_key))
}

async function toggleTopic(key: string) {
  const next = new Set(expanded.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  expanded.value = next
  if (next.has(key)) await ensureLoaded()
}

/**
 * 供父面板在点击演变角标时调用：展开区域并定位到对应议题，
 * 可聚焦到指定决策节点（history 角标指向的「最新推进」）。
 */
async function openTopic(topicKey: string, focusDecisionId?: string) {
  open.value = true
  expanded.value = new Set(expanded.value).add(topicKey)
  await ensureLoaded()
  await nextTick()
  const root = document.querySelector(`.db-link-topic[data-link-topic-key="${CSS.escape(topicKey)}"]`) as HTMLElement | null
  if (!root) return
  root.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
  if (!focusDecisionId) return
  const node = root.querySelector(`.db-link-node[data-link-decision-id="${CSS.escape(focusDecisionId)}"]`) as HTMLElement | null
  if (!node) return
  node.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
  node.classList.remove('is-flash')
  void node.offsetWidth
  node.classList.add('is-flash')
  window.setTimeout(() => node.classList.remove('is-flash'), 2000)
}

defineExpose({ openTopic })

// ── 关联决策的写操作：落回各自来源会议的任务级端点，整卡编辑能力不降级 ──
function patchNodeLocal(node: FlowNode, patch: Partial<FlowNode>) {
  for (const c of clusters.value) {
    if (c.main && c.main.id === node.id && c.main.task_id === node.task_id) {
      c.main = { ...c.main, ...patch } as FlowNode
    }
    if (c.history?.length) {
      const i = c.history.findIndex(h => h.id === node.id && h.task_id === node.task_id)
      if (i >= 0) c.history = [...c.history.slice(0, i), { ...c.history[i], ...patch } as FlowNode, ...c.history.slice(i + 1)]
    }
  }
}

async function savePatch(node: FlowNode, patch: DecisionPatch) {
  try {
    await updateDecision(node.task_id, node.id, patch)
    patchNodeLocal(node, patch)
  } catch (e) {
    showToast(t('decisions.toast_op_failed', { reason: extractErrorMessage(e) }), 'error')
  }
}

async function removeNode(node: FlowNode) {
  try {
    await deleteDecision(node.task_id, node.id)
    showToast(t('decisions.toast_delete_ok'), 'success')
    // 删除会改变簇的主记录/历史构成，重算一次关联内容
    await ensureLoaded(true)
  } catch (e) {
    showToast(t('decisions.toast_op_failed', { reason: extractErrorMessage(e) }), 'error')
  }
}

// ── 复制：把议题下全部关联决策按「关系 + 会议 + 标题 + 正文」导出为文本 ──
async function copyTopic(item: RelatedTopicRef) {
  const cluster = clusterOf(item)
  if (!cluster) return
  const lines: string[] = [`【${cluster.title}】`]
  for (const node of nodesOf(cluster)) {
    const title = stripDecisionEmphasis(node.title || node.text || '')
    const hasTitle = Boolean(node.title && node.text && node.text !== node.why)
    const body = stripDecisionEmphasis(node.why || (hasTitle ? node.text || '' : ''))
    const meeting = node.meeting_title || ''
    const head = `[${roleLabel(node, cluster)}] 《${meeting}》 ${title}`
    lines.push(body && body !== title ? `${head}：${body}` : head)
  }
  try {
    await navigator.clipboard.writeText(lines.join('\n'))
    showToast(t('decisions.related_copy_ok'), 'success')
  } catch {
    showToast(t('decisions.related_copy_failed'), 'error')
  }
}
</script>

<style scoped>
/* 区域容器：底部内嵌，折叠态只留一条信息行 */
.db-link-panel {
  margin-top: var(--s-4);
  border: 1px solid var(--border);
  border-radius: var(--radius-md, 8px);
  background: var(--surface);
}
.db-link-head { display: flex; align-items: center; gap: 8px; padding: 7px 12px; }
.db-link-toggle {
  flex: 1; min-width: 0; display: inline-flex; align-items: center; gap: 6px;
  padding: 0; border: none; background: transparent; color: var(--fg);
  font-size: var(--fs-12, 12px); cursor: pointer; text-align: left;
}
.db-link-chev { flex-shrink: 0; color: var(--muted); transition: transform 0.15s; }
.db-link-chev.open { transform: rotate(90deg); }
.db-link-title { font-weight: 500; white-space: nowrap; }
.db-link-count { color: var(--muted); font-size: var(--fs-11, 11px); white-space: nowrap; }
.db-link-expand {
  flex-shrink: 0; padding: 3px 10px; border: 1px solid var(--border); border-radius: 999px;
  background: transparent; color: var(--muted); font-size: var(--fs-11, 11px);
  cursor: pointer; white-space: nowrap; transition: all 0.12s;
}
.db-link-expand:hover { border-color: var(--accent); color: var(--accent); background: var(--accent-soft); }

/* 内容区：内部滚动，长演变链不撑高当前会议页面 */
.db-link-body {
  padding: 10px 12px 12px;
  border-top: 1px solid var(--border);
  max-height: 62vh;
  overflow-y: auto;
  overscroll-behavior: contain;
}
.db-link-hint { margin: 0 0 8px; font-size: var(--fs-11, 11px); color: var(--muted); line-height: 1.5; }

/* 加载 / 错误态 */
.db-link-state {
  display: flex; align-items: center; gap: 8px;
  padding: 10px 2px; font-size: var(--fs-12, 12px); color: var(--muted);
}
.db-link-state.is-error { color: var(--error); flex-wrap: wrap; }
.db-link-retry {
  padding: 2px 10px; border: 1px solid var(--error); border-radius: var(--radius-sm);
  background: transparent; color: var(--error); font-size: var(--fs-11, 11px); cursor: pointer;
}
.db-link-retry:hover { background: var(--error); color: var(--surface); }
.db-link-spinner {
  width: 12px; height: 12px; flex-shrink: 0; border-radius: 50%;
  border: 2px solid var(--border-strong); border-top-color: var(--accent);
  animation: db-link-spin 0.7s linear infinite;
}
@keyframes db-link-spin { to { transform: rotate(360deg); } }

/* 议题条目 */
.db-link-topic + .db-link-topic { margin-top: 8px; padding-top: 8px; border-top: 1px dashed var(--border); }
.db-link-topic-head { display: flex; align-items: center; gap: 6px; }
.db-link-topic-toggle {
  flex: 1; min-width: 0; display: inline-flex; align-items: center; gap: 6px;
  padding: 2px 0; border: none; background: transparent; color: var(--fg);
  font-size: var(--fs-12, 12px); cursor: pointer; text-align: left;
}
.db-link-topic-title {
  min-width: 0; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.db-link-topic-toggle:hover .db-link-topic-title { color: var(--accent); }
.db-link-topic-badge {
  flex-shrink: 0; padding: 1px 8px; border-radius: 999px;
  font-size: var(--fs-11, 11px); color: var(--accent); background: var(--accent-soft); white-space: nowrap;
}
.db-link-copy {
  flex-shrink: 0; display: inline-flex; padding: 3px; border: none; border-radius: var(--radius-sm);
  background: transparent; color: var(--muted); cursor: pointer; opacity: 0.65;
}
.db-link-copy:hover:not(:disabled) { color: var(--accent); opacity: 1; background: var(--surface-2); }
.db-link-copy:disabled { opacity: 0.3; cursor: default; }

/* 关联决策：关系标签 + 会议出处 + 完整可编辑卡片 */
.db-link-topic-body { margin-top: 6px; }
.db-link-node + .db-link-node { margin-top: var(--s-3); }
.db-link-node-meta { display: flex; align-items: center; gap: 6px; margin: 0 0 4px 2px; min-width: 0; }
.db-link-role {
  flex-shrink: 0; padding: 1px 7px; border-radius: 999px;
  font-size: var(--fs-11, 11px); line-height: 1.5; font-weight: 500;
}
.db-link-role.is-main { color: var(--accent); background: var(--accent-soft); }
.db-link-role.is-history { color: var(--muted); background: var(--surface-2); }
.db-link-role.is-superseded { color: var(--subtle, var(--muted)); background: var(--surface-2); text-decoration: line-through; }
.db-link-node-meeting {
  min-width: 0; color: var(--muted); font-size: var(--fs-11, 11px);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}

/* 角标跳入后的节点定位闪烁 */
.db-link-node.is-flash :deep(.db-node) { animation: db-link-flash 0.8s ease-in-out 2; }
@keyframes db-link-flash {
  0%, 100% { box-shadow: 0 0 0 0 transparent; }
  50% { box-shadow: 0 0 0 3px var(--accent-soft); border-color: var(--accent); }
}
</style>
