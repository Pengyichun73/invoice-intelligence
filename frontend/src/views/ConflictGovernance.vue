<script setup>
import { computed, nextTick, onMounted, reactive, ref } from 'vue'
import { AlertTriangle, Ban, CheckCircle2, ExternalLink, LoaderCircle, RefreshCw, Search, ShieldCheck, X } from 'lucide-vue-next'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import ResourceState from '../components/ResourceState.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { displayLabel, formatDate, formatScore, INVOICE_FIELDS } from '../api/client'
import { governanceApi } from '../api/governance'
import { usePagedResource } from '../composables/usePagedResource'
import { useNotifications } from '../composables/useNotifications'
import { conflictActionAllowed, conflictDecisionBody, conflictDecisionError, conflictNextAction } from './conflictEvidence.js'

const emit = defineEmits(['navigate'])
const fieldName = path => INVOICE_FIELDS[path] || path
const sourceState = status => ({ eligible: '来源合格', precheck_passed: '来源预检通过',
  source_not_selected: '此观察尚未选为案例来源', needs_source_revision: '需要确认来源关联',
  blocked: '来源校验阻断', source_unavailable_or_changed: '来源已变化或暂不可用' }[status] || '来源资格待核对')
const notices = useNotifications()

const status = ref('open')
const fieldDraft = ref('')
const fieldFilter = ref('')
const operationMessage = ref('')
const operationError = ref('')
const publicationWarning = ref('')
let publicationRequest = 0
async function inspectPublication() {
  const request = ++publicationRequest
  try {
    const versions = await governanceApi.catalogVersions()
    const active = Array.isArray(versions) ? versions.find(item => item.is_active && item.is_valid) : null
    let warning = ''
    if (active && !active.active_index_version) warning = '活动目录尚未绑定有效字段索引。先完成目录和索引的受控发布；重复来源校验不会补齐索引。'
    else if (active?.active_index_version) {
      const index = await governanceApi.fieldSemanticIndex(active.active_index_version)
      if (!index.is_active || !index.is_valid || index.catalog_version !== active.catalog_version) warning = '字段索引已失效或与活动目录不匹配。先核对别名撤销／锁定及发布状态；暂不重复来源校验。'
    }
    if (request === publicationRequest) publicationWarning.value = warning
  } catch {
    if (request === publicationRequest) publicationWarning.value = '当前发布状态暂未读取成功，不能据此确认索引有效；请在索引治理核对最新状态。'
  }
}
const dialog = reactive({
  open: false,
  action: 'resolve',
  item: null,
  selectedPath: '',
  reason: '',
  note: '',
  busy: false,
  error: '',
})
const dialogRef = ref(null)
const reasonRef = ref(null)
let previousFocus = null
const pager = usePagedResource((cursor) => governanceApi.conflicts({
  status: status.value === 'all' ? ['open', 'resolved', 'dismissed'] : status.value,
  field_path: fieldFilter.value,
  limit: 20,
  cursor,
}))
const isResolve = computed(() => dialog.action === 'resolve')
const requiresField = computed(() => isResolve.value && Boolean(dialog.item?.candidate_field_paths?.length))
const canSubmit = computed(() => (
  dialog.reason.trim().length > 0
  && conflictActionAllowed(dialog.item, dialog.action)
  && (!requiresField.value || dialog.selectedPath.length > 0)
  && !dialog.busy
))

async function refresh() {
  void inspectPublication()
  await pager.load({ reset: true }).catch(() => {})
}
function applySearch() { fieldFilter.value = fieldDraft.value.trim(); refresh() }
function clearSearch() { fieldDraft.value = ''; applySearch() }

async function openAction(action, item) {
  operationMessage.value = ''
  operationError.value = ''
  Object.assign(dialog, {
    open: true,
    action,
    item,
    selectedPath: '',
    reason: '',
    note: '',
    busy: false,
    error: '',
  })
  previousFocus = document.activeElement
  await nextTick()
  reasonRef.value?.focus()
}

function closeDialog() {
  if (!dialog.busy) {
    dialog.open = false
    previousFocus?.focus?.()
    previousFocus = null
  }
}

function handleDialogKeydown(event) {
  if (event.key === 'Escape') {
    event.preventDefault()
    closeDialog()
    return
  }
  if (event.key !== 'Tab') return
  const controls = Array.from(dialogRef.value?.querySelectorAll('button:not([disabled]), textarea:not([disabled]), select:not([disabled])') || [])
  if (!controls.length) return
  const first = controls[0]
  const last = controls.at(-1)
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus() }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus() }
}

async function submitDecision() {
  if (!canSubmit.value || !dialog.item) return
  dialog.busy = true
  dialog.error = ''
  try {
    const result = await governanceApi.decideConflict(
      dialog.item.conflict_id,
      dialog.action,
      conflictDecisionBody(dialog.item, dialog.action, dialog.selectedPath, dialog.reason, dialog.note),
    )
    dialog.open = false
    previousFocus?.focus?.()
    previousFocus = null
    const decisionLabel = displayLabel(result.decision.target_status, 'conflict_status')
    operationMessage.value = result.trace_id
      ? `后端已记录“${decisionLabel}”决定，技术关联标识：${result.trace_id}`
      : `后端已记录“${decisionLabel}”决定；该历史重放未采集技术关联标识`
    notices.success(`冲突已${decisionLabel}`, '治理结论已写入；仅因该冲突隔离的案例会重新入队，别名和其他案例仍需复核。', {
      actionLabel: '查看记忆准入',
      onAction: () => emit('navigate', 'admissions'),
    })
    await refresh()
    if (pager.state.error) {
      notices.warning('决定已保存，但最新状态未读取', '请只刷新冲突列表确认结果，不要重复提交解决决定。', {
        actionLabel: '重新读取',
        onAction: refresh,
      })
    }
  } catch (error) {
    if (error.status === 409) {
      dialog.open = false
      dialog.item = null
      previousFocus?.focus?.()
      previousFocus = null
      await refresh()
      if (pager.state.error) {
        notices.error('冲突已变化，最新状态读取失败', '旧状态已失效，请先刷新成功后再处理。', { duration: 0 })
      } else {
        operationError.value = error.message
        notices.warning('冲突已由其他治理人员处理', '已读取最新状态，请重新核对。')
      }
    } else {
      dialog.error = conflictDecisionError(error)
      notices.error('冲突治理未完成', dialog.error)
    }
  } finally {
    dialog.busy = false
  }
}

onMounted(refresh)
</script>

<template>
  <div>
    <PageHeader eyebrow="字段治理" title="字段映射冲突" description="比较竞争字段与来源证据，再明确解决或忽略冲突。处理后查看相关案例的重新评估状态。">
      <button class="secondary-btn" :disabled="pager.state.loading" @click="refresh"><RefreshCw :size="16" />刷新</button>
    </PageHeader>
    <div class="alert warning"><AlertTriangle :size="18" /><span>“解决冲突”必须从后端候选字段中选择；“忽略冲突”仅表示误报或不再适用。所有状态以刷新后的后端结果为准。</span></div>
    <div v-if="operationMessage" class="alert neutral"><CheckCircle2 :size="18" /><span>{{ operationMessage }}</span></div>
    <div v-if="operationError" class="alert error"><AlertTriangle :size="18" /><span>{{ operationError }}</span></div>
    <div v-if="publicationWarning" class="alert warning publication-warning"><AlertTriangle :size="18" /><span>{{ publicationWarning }}</span><button class="secondary-btn" @click="emit('navigate', 'indexes')">查看索引治理</button></div>
    <section class="toolbar"><label>冲突状态<select v-model="status" @change="refresh"><option value="all">全部状态</option><option value="open">待处理</option><option value="resolved">已解决</option><option value="dismissed">已忽略</option></select></label><form class="admission-run-filter" @submit.prevent="applySearch"><label>字段路径<input v-model="fieldDraft" maxlength="512" placeholder="如 buyer_name" /></label><button class="secondary-btn" type="submit"><Search :size="15" />查询</button><button v-if="fieldFilter" class="icon-btn" type="button" title="清除筛选" @click="clearSearch"><X :size="17" /></button></form></section>
    <section class="surface">
      <ResourceState :loading="pager.state.loading" :error="pager.state.error" :empty="!pager.state.items.length" empty-text="当前没有冲突记录" @retry="refresh">
        <div class="conflict-list">
          <article v-for="item in pager.state.items" :key="item.conflict_id">
            <header><div><span class="type-label">字段别名归属</span><h2>{{ item.field_path }}</h2></div><StatusBadge :value="item.status" /></header>
            <div class="candidate-paths"><span v-for="path in item.candidate_field_paths" :key="path" :title="path">{{ fieldName(path) }}</span></div>
            <p v-if="conflictNextAction(item)" class="conflict-action-hint" role="status">{{ conflictNextAction(item) }}</p>
            <div v-if="item.evidence_summary?.sources?.length" class="conflict-evidence">
              <div v-for="source in item.evidence_summary.sources" :key="`${source.candidate_id}:${source.evidence_id}`" class="source-evidence-row">
                <strong>{{ source.semantic_path || source.observed_label || '未保存标签' }} · 候选映射：{{ fieldName(source.canonical_field_path) }}</strong>
                <p v-if="source.candidate_status">候选治理：{{ displayLabel(source.candidate_status, 'alias_status') }}<span v-if="['rejected','suspended','invalidated'].includes(source.candidate_status)"> · 仅保留历史证据，不是当前有效标签</span></p>
                <dl class="source-key-facts"><div><dt>原图标签</dt><dd>{{ source.original_ocr_label || '缺少唯一保存锚点' }}</dd></div><div><dt>值摘要</dt><dd>{{ source.value_summary || '未保存' }}</dd></div><div><dt>页面</dt><dd>第 {{ source.page_number || '未记录' }} 页</dd></div></dl>
                <div class="source-action"><span>{{ sourceState(source.qualification_status) }}</span><button v-if="source.example_id" class="secondary-btn" @click="emit('navigate', { key: 'admissions', exampleId: source.example_id, runId: source.run_id, evidenceId: source.evidence_id })"><ExternalLink :size="15" />查看来源证据</button></div>
                <details class="source-diagnostics"><summary>框位置、绑定评分与角色证据</summary>
                <p>Run：{{ source.run_id }} · 文档：{{ source.document_id }} · 观察：{{ source.evidence_id }}</p>
                <p>值类型：{{ source.observed_value_type || '未保存' }}；来源范围：{{ source.source_scope || '未确定' }}</p>
                <p>标签框：{{ source.label_box?.join(', ') || '未保存' }}；值框：{{ source.value_box?.join(', ') || '未保存' }}</p>
                <p>绑定：{{ source.binding_status }}；最高分：{{ source.top1_score ?? '未记录' }}；分差：{{ source.score_margin ?? '未记录' }}</p>
                <p>角色支持：{{ source.role_support.join('、') || '无' }}；角色冲突：{{ source.role_conflicts.join('、') || '无' }}；结构：{{ source.structure_verified ? '已保存关联，完整资格仍独立校验' : '未验证' }}</p>
                <p>来源资格：{{ source.qualification_status || '未确认' }}；依据：{{ source.reason_codes.join('、') || '未记录' }}</p>
                <div v-if="source.candidate_scores.length" class="candidate-score-list" aria-label="候选关联排序"><div v-for="candidate in source.candidate_scores" :key="candidate[0]"><span :title="candidate[0]">{{ fieldName(candidate[0]) }}</span><strong>{{ candidate[1] == null ? '未记录' : formatScore(candidate[1]) }}</strong></div></div>
                </details>
                <p v-if="!source.example_id">未找到唯一关联案例；来源引用：{{ source.evidence_id }}。请通过该 Run 核对来源。</p>
              </div>
            </div>
            <details class="technical-details"><summary>检测原因</summary><p>{{ item.conflict_type }} · {{ item.reason_codes.join('、') }}</p></details>
            <details class="technical-details"><summary>查看检测依据与版本</summary><dl class="meta-list"><div><dt>单据类型</dt><dd>{{ displayLabel(item.document_type, 'document_type') }}</dd></div><div><dt>数据结构版本</dt><dd>{{ item.schema_version }}</dd></div><div><dt>关联案例</dt><dd>{{ item.example_ids.length }}</dd></div><div><dt>别名候选</dt><dd>{{ item.field_alias_candidate_ids.length }}</dd></div><div><dt>证据引用</dt><dd>{{ item.evidence_references.length }} 条（敏感原值不展示）</dd></div><div><dt>检测时间</dt><dd>{{ formatDate(item.detected_at) }}</dd></div><div><dt>冲突编号</dt><dd>{{ item.conflict_id }}</dd></div></dl></details>
            <div v-if="item.status === 'open'" class="button-row">
              <button class="secondary-btn danger-text" :disabled="!conflictActionAllowed(item, 'dismiss')" @click="openAction('dismiss', item)"><Ban :size="15" />忽略冲突</button>
              <button class="primary-btn" :disabled="!conflictActionAllowed(item, 'resolve')" @click="openAction('resolve', item)"><ShieldCheck :size="15" />解决冲突</button>
            </div>
          </article>
        </div>
        <PaginationBar :count="pager.state.items.length" :can-previous="pager.state.history.length > 0" :can-next="Boolean(pager.state.nextCursor)" @previous="pager.previous" @next="pager.next" />
      </ResourceState>
    </section>

    <div v-if="dialog.open" class="dialog-backdrop" @click.self="closeDialog">
      <section ref="dialogRef" class="dialog" role="dialog" aria-modal="true" :aria-label="isResolve ? '解决冲突' : '忽略冲突'" @keydown="handleDialogKeydown">
        <header><div><AlertTriangle :size="19" /><strong>{{ isResolve ? '解决冲突' : '忽略冲突' }}</strong></div><button class="icon-btn" title="关闭" :disabled="dialog.busy" @click="closeDialog"><X :size="17" /></button></header>
        <p>此操作会写入不可变治理决策；审核人由后端可信上下文确定。</p>
        <label v-if="requiresField">确认的标准字段路径<select v-model="dialog.selectedPath" :disabled="dialog.busy"><option value="" disabled>请选择证据已验证的字段</option><option v-for="path in dialog.item.evidence_summary?.selectable_field_paths || []" :key="path" :value="path">{{ path }}</option></select></label>
        <label>操作原因<textarea ref="reasonRef" v-model="dialog.reason" maxlength="2000" rows="4" :disabled="dialog.busy" placeholder="必填：说明治理判断依据" /></label>
        <label>脱敏备注（可选）<textarea v-model="dialog.note" maxlength="2000" rows="3" :disabled="dialog.busy" placeholder="不得粘贴原始发票值、图片或 Base64" /></label>
        <div v-if="dialog.error" class="dialog-error" role="alert" aria-live="assertive">{{ dialog.error }}</div>
        <footer><button class="secondary-btn" :disabled="dialog.busy" @click="closeDialog">取消</button><button class="primary-btn" :class="{ danger: !isResolve }" :disabled="!canSubmit" @click="submitDecision"><LoaderCircle v-if="dialog.busy" class="spin" :size="16" />{{ isResolve ? '提交解决决定' : '确认忽略' }}</button></footer>
      </section>
    </div>
  </div>
</template>

<style scoped>
.source-evidence-row { padding: 12px 0; border-top: 1px solid var(--border-color, #d9dfe5); overflow-wrap: anywhere; }
.source-evidence-row p { line-height: 1.6; }
.conflict-action-hint { border-left: 3px solid var(--cyan); padding: 10px 12px; background: var(--surface-soft); line-height: 1.7; }
.source-evidence-row table { width: 100%; text-align: left; margin-bottom: 12px; }
.conflict-list { grid-template-columns: minmax(0, 1fr); }
.conflict-evidence { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 20px; }
.source-evidence-row { min-width: 0; }
.source-action { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; font-size: 13px; }
.source-diagnostics { margin-top: 12px; }
.source-diagnostics summary { cursor: pointer; color: var(--cyan); }
.source-diagnostics table { min-width: 0; table-layout: fixed; }
.source-diagnostics td { overflow-wrap: anywhere; }
.source-key-facts { margin: 12px 0; font-size: 13px; }
.source-key-facts > div { display: grid; grid-template-columns: 76px minmax(0,1fr); gap: 8px; padding: 4px 0; }
.source-key-facts dt { color: var(--muted); }
.source-key-facts dd { margin: 0; overflow-wrap: anywhere; }
.candidate-score-list { margin: 10px 0; min-width: 0; }
.candidate-score-list > div { display: grid; grid-template-columns: minmax(0,1fr) 72px; gap: 12px; border-bottom: 1px solid var(--line); padding: 8px 0; font-size: 13px; }
.candidate-score-list span { min-width: 0; overflow-wrap: anywhere; }
.candidate-score-list strong { text-align: right; font-variant-numeric: tabular-nums; }
.publication-warning .secondary-btn { flex-shrink: 0; }
@media (max-width: 640px) { .publication-warning { flex-wrap: wrap; } .publication-warning span { flex-basis: calc(100% - 36px); } .publication-warning .secondary-btn { width: 100%; } }
@media (max-width: 1000px) { .conflict-evidence { grid-template-columns: minmax(0, 1fr); } }
.dialog label + label { margin-top: 12px; }
.dialog-error { margin-top: 12px; color: #ef9198; font-size: 14px; line-height: 1.5; }
.button-row { justify-content: flex-end; margin-top: 14px; }
@media (max-width: 640px) {
  .button-row { align-items: stretch; flex-direction: column; }
  .button-row button { width: 100%; }
}
</style>
