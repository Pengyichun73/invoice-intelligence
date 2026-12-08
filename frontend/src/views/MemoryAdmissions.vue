<script setup>
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { Image, List, RefreshCw, RotateCcw, Save, Search, ShieldAlert, ShieldCheck, X, XCircle } from 'lucide-vue-next'
import ActionDialog from '../components/ActionDialog.vue'
import RunFieldsDialog from '../components/RunFieldsDialog.vue'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import ResourceState from '../components/ResourceState.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { ApiError, INVOICE_FIELDS, displayLabel, errorFeedback, formatDate, formatFieldValue, formatScore, fullText, localizedText } from '../api/client'
import { governanceApi } from '../api/governance'
import { usePagedResource } from '../composables/usePagedResource'
import { useNotifications } from '../composables/useNotifications'
import { latestDeterministicAssessment as selectDeterministicAssessment } from './admissionAssessment.js'
import { sourceReason, sourceAction, sourceObservationKind, sourceStageLabel } from './sourceDiagnostics.js'
import { valueRevisionDraft, valueRevisionBody } from './valueRevision.js'
import { admissionAliasMessage } from './admissionAlias.js'
import { useTaskPage } from '../composables/useTaskPage.js'
import { decisionRecovery, pendingDecisions, canAcknowledgeRecovery, confirmedDecisionReceipt } from './decisionRecovery.js'

const emit = defineEmits(['navigate'])
const props = defineProps({ sourceExampleId: { type: String, default: '' }, sourceRunId: { type: String, default: '' }, sourceEvidenceId: { type: String, default: '' } })
const sourceDetailRef = ref(null)
const navigationReady = ref(false)
let activeInstance = true
onUnmounted(() => { activeInstance = false })
let sourceNavigationRequest = 0
const notices = useNotifications()

const status = ref('all')
const sourceStatusFilter = ref('all')
const sourceStatusOptions = [
  { value: 'eligible', label: '可生成模式' },
  { value: 'needs_source_revision', label: '需要来源复核' },
  { value: 'blocked', label: '来源阻断' },
  { value: 'precheck_passed', label: '来源预检通过，待准入' },
]
const runIdDraft = ref('')
const runIdFilter = ref('')
watch(() => props.sourceRunId, (id) => {
  if (!id) return
  runIdDraft.value = id
  runIdFilter.value = id
  status.value = 'all'
  sourceStatusFilter.value = 'all'
  fieldPathDraft.value = ''
  fieldPathFilter.value = ''
  if (!props.sourceExampleId) void refresh()
}, { immediate: false })
const fieldPathDraft = ref('')
const fieldPathFilter = ref('')
const detail = ref(null)
const detailError = ref('')
const selectedDetailId = ref('')
const runDialogId = ref('')
const detailLoading = ref(false)
const operationMessage = ref('')
const operationError = ref('')
const sourceRevision = reactive({ open: false, evidenceId: '', labelReference: '', ocrReference: '', reason: '', busy: false, error: '' })
let sourceSaveRequestId = 0
const sourceSummary = computed(() => detail.value?.source_evidence_summary)
const focusedObservation = computed(() => (sourceSummary.value?.observations || [])
  .find(item => item.evidence_id === props.sourceEvidenceId))
const sourceRevalidation = reactive({ busy: false, error: '' })
const valueRevision = reactive({ open: false, value: '', isNull: false, reason: '', evidenceId: '', ocrReference: '', busy: false, error: '' })
let valueSaveRequestId = 0
const valueRevisionBoxes = computed(() => (sourceSummary.value?.observations || [])
  .find((item) => item.evidence_id === valueRevision.evidenceId)?.review_ocr_boxes || [])
function openValueRevision() {
  if (!valueRevision.open) Object.assign(valueRevision, valueRevisionDraft(detail.value), { open: true, error: '' })
}
watch(() => valueRevision.evidenceId, () => { valueRevision.ocrReference = '' })
async function revalidateSource() {
  const id = detail.value?.example_id
  const revision = detail.value?.revision
  const summary = sourceSummary.value
  sourceRevalidation.busy = true
  sourceRevalidation.error = ''
  try {
    const result = await governanceApi.revalidateSourceEvidence(id, {
      expected_revision: revision, document_checksum: summary.document_checksum,
      source_snapshot_checksum: summary.source_snapshot_checksum,
    })
    if (detail.value?.example_id === id) detail.value.source_evidence_summary = result
  } catch (error) {
    if (detail.value?.example_id === id) sourceRevalidation.error = errorFeedback(error).message
  } finally { sourceRevalidation.busy = false }
}
const selectedSourceObservation = computed(() => (sourceSummary.value?.observations || []).find((item) => item.evidence_id === sourceRevision.evidenceId) || sourceSummary.value?.evidence || null)
const sourceRevisionBoxes = computed(() => selectedSourceObservation.value?.review_ocr_boxes || [])
const sourceValueBoxes = computed(() => sourceRevisionBoxes.value.filter((box) =>
  selectedSourceObservation.value?.revision_value_references?.includes(box.reference_id),
))
const sourceRevisionObservations = computed(() => (sourceSummary.value?.observations || []).filter(
  (item) => item.revision_eligible && sourceSummary.value?.revision_options?.evidence_ids?.includes(item.evidence_id),
))
const sourceLabelBoxes = computed(() => sourceRevisionBoxes.value.filter((box) =>
  JSON.stringify(box.bounding_box) === JSON.stringify(selectedSourceObservation.value?.bounding_box),
))
watch(() => sourceRevision.evidenceId, () => {
  sourceRevision.labelReference = ''
  sourceRevision.ocrReference = ''
})
const sourceStatus = computed(() => sourceSummary.value?.reason_codes?.includes('reviewed_source.alias_context_missing')
  ? '批准上下文待修订'
  : sourceStageLabel(sourceSummary.value))
const sourceReasons = {
  'source.pattern_unverified': '当前来源尚不具备模式资格',
  'source.human_confirmation_required': '当前保存证据支持独立复核，仍须人工明确确认值框关联',
  'source.value_box_review_missing': '缺少当前值框确认',
  'source.catalog_or_pattern_contract_blocked': '目录上下文或模式契约不满足',
  'reviewed_source.alias_context_missing': '批准别名的上下文约束未满足，请修订标签治理；重新框选不能解除',
  'reviewed_source.alias_context_invalid': '保存的别名上下文证据无法校验',
  'source.revision_unavailable_or_damaged': '来源修订对象失效或损坏',
  'reviewed_source.explicit_box_review_missing': '缺少独立的标签与值框确认',
  'reviewed_source.label_not_approved': '当前来源标签未取得此字段的有效治理批准',
  'reviewed_source.binding_scope_or_competition': '字段绑定未确定或存在有效竞争',
  'reviewed_source.reviewed_value_mismatch': '当前来源值与已审核值不一致',
  'reviewed_source.value_reference_missing': '无法从保存的 OCR 核对当前值框',
  'reviewed_source.candidate_untraceable': '目标候选缺少可追溯的值框关联',
  'reviewed_source.source_conflict': '当前识别来源存在真实冲突',
  'reviewed_source.source_conflict_unresolved': '旧冲突依据不足，尚不能确认或排除，需要核对保存来源',
  'reviewed_source.source_scope_unverified': '来源范围尚未验证',
  'reviewed_source.label_reference_missing': '无法核对来源标签框',
  'reviewed_source.inline_relation_invalid': '同框标签与值关联未通过验证',
  'reviewed_source.review_snapshot_missing': '缺少此版本案例对应的完整审核来源快照',
  'reviewed_source.shared_value_box': '值框被多个目标字段共享',
  'reviewed_source.null_value': '空值仅保留审核事实，不生成正向模式',
  'source.target_binding_missing': '当前观察存在候选字段，但没有已确认的唯一目标字段绑定',
  'source.field_evidence_missing': '当前 Run 未保存该字段的来源观察',
  'source.multiple_field_observations': '当前存在多个目标观察，无法安全选择唯一来源',
  'source.multiple_value_claims': '当前存在多个独立取值主张，不能任选其一',
  'reviewed_source.final_field_gate_unverified': '保存的自动来源尚未通过当前最终字段门禁',
  'reviewed_source.automatic_binding_snapshot_mismatch': '当前自动关联与原始提取快照不一致',
  'reviewed_source.source_snapshot_changed': '来源快照已变化，请刷新核对',
}
const sourcePreview = reactive({ url: '', error: '', busy: false })
let previewRequest = 0
let previewKey = ''
function clearPreview() {
  previewRequest += 1
  previewKey = ''
  if (sourcePreview.url) URL.revokeObjectURL(sourcePreview.url)
  Object.assign(sourcePreview, { url: '', error: '', busy: false })
}
onUnmounted(clearPreview)
async function openSourcePreview() {
  const runId = sourceSummary.value?.run_id
  if (!runId) return
  const page = sourceSummary.value.evidence?.page_number || 1
  const key = JSON.stringify([selectedDetailId.value, runId, page])
  if (previewKey === key && (sourcePreview.url || sourcePreview.busy)) return
  clearPreview()
  previewKey = key
  const request = previewRequest
  sourcePreview.busy = true
  try {
    const blob = await governanceApi.aliasPage(runId, page)
    if (request === previewRequest) sourcePreview.url = URL.createObjectURL(blob)
  } catch (error) {
    if (request === previewRequest) sourcePreview.error = errorFeedback(error).message
  } finally { if (request === previewRequest) sourcePreview.busy = false }
}
async function saveSourceRevision() {
  const request = ++sourceSaveRequestId
  sourceRevision.busy = true
  sourceRevision.error = ''
  try {
    const result = await governanceApi.reviseSourceEvidence(detail.value.example_id, {
      expected_revision: detail.value.revision,
      document_checksum: sourceSummary.value.document_checksum,
      evidence_id: sourceRevision.evidenceId || sourceSummary.value.evidence_id,
      target_field_path: detail.value.field_path,
      label_ocr_reference: sourceRevision.labelReference || null,
      source_snapshot_checksum: sourceSummary.value.source_snapshot_checksum,
      ocr_reference: sourceRevision.ocrReference,
      reason: sourceRevision.reason,
    })
    if (request !== sourceSaveRequestId) return
    detail.value = { ...detail.value, source_evidence_summary: result }
    sourceRevision.open = false
    notices.success('来源证据修订已保存', sourceStatus.value)
  } catch (error) {
    if (request === sourceSaveRequestId) sourceRevision.error = errorFeedback(error).message
  } finally { if (request === sourceSaveRequestId) sourceRevision.busy = false }
}
async function saveValueRevision() {
  const id = valueRevision.exampleId
  const request = ++valueSaveRequestId
  valueRevision.busy = true
  valueRevision.error = ''
  try {
    const result = await governanceApi.reviseReviewedValue(id, valueRevisionBody(valueRevision))
    if (request !== valueSaveRequestId || detail.value?.example_id !== id) return
    detail.value = { ...detail.value, source_evidence_summary: result }
    valueRevision.open = false
    notices.success('独立值更正已保存', '旧审核事实保留，新案例待重新准入')
  } catch (error) {
    if (request === valueSaveRequestId) valueRevision.error = errorFeedback(error).message
  } finally { if (request === valueSaveRequestId) valueRevision.busy = false }
}
const selectedIds = ref(new Set())
let detailRequestId = 0
const action = reactive({ open: false, type: '', item: null, items: [], batch: false, busy: false })
const batchResults = ref([])
const uncertainItems = computed(() => pendingDecisions('admission').map(item => ({ ...item, admission_id: item.id })))
const recoveryReads = reactive({})
const checkingUncertain = ref(false)
const uncertainIds = computed(() => new Set(uncertainItems.value.map(item => item.admission_id)))
function admissionGroupKey(item) {
  return JSON.stringify([item.document_type, item.schema_version, item.catalog_version,
    item.field_path, item.label_type, item.status, item.source_evidence_status ?? null])
}
function markUncertain(items) {
  // 写入前已登记最小引用；未知时丢弃可能过时的读回快照。
  items.forEach(item => { delete recoveryReads[item.admission_id] })
}
function batchOutcomeUncertain(item) {
  return !item.succeeded && !['BadRequestError', 'UnprocessableEntityError',
    'ResourceNotFoundError', 'ResourceConflictError', 'ForbiddenError', 'UnauthorizedError',
    'RateLimitExceededError', 'IdempotencyConflictError'].includes(item.error_type)
}
const candidateGroups = computed(() => {
  const groups = new Map()
  for (const item of pager.state.items) {
    const key = admissionGroupKey(item)
    if (!groups.has(key)) groups.set(key, { key, sample: item, items: [] })
    groups.get(key).items.push(item)
  }
  return [...groups.values()]
})
const mixedSelection = computed(() => new Set(selectedItems.value.map(admissionGroupKey)).size > 1)
const actionSnapshotCurrent = computed(() => !action.batch || action.items.every(snapshot =>
  pager.state.items.some(item => item.admission_id === snapshot.admission_id
    && item.revision === snapshot.revision && admissionGroupKey(item) === admissionGroupKey(snapshot))))
const pager = usePagedResource(async (cursor, { signal }) => {
  const requestedRunId = runIdFilter.value
  const page = await governanceApi.admissions({
    ...(status.value === 'all' ? {} : { status: status.value }),
    ...(requestedRunId ? { run_id: requestedRunId } : {}),
    ...(fieldPathFilter.value ? { field_path: fieldPathFilter.value } : {}),
    ...(sourceStatusFilter.value === 'all' ? {} : {
      source_evidence_status: sourceStatusFilter.value,
    }),
    limit: 20,
    cursor,
  }, { signal, ...(sourceStatusFilter.value === 'all' ? {} : { timeoutMs: 180_000 }) })
  return page
}, { latestOnly: true })
onUnmounted(() => pager.cancel())
const listError = computed(() => pager.state.error
  ? `准入列表读取失败：${pager.state.error}。当前无法确认记录状态，读取失败不代表记录已被拒绝。`
  : '')
const selectedItems = computed(() => pager.state.items.filter((item) => selectedIds.value.has(item.admission_id)))
const task = useTaskPage('admissions', () => ({
  available: ['select', ...(detail.value ? ['evidence', ...(['pending', 'quarantined'].includes(detail.value.status) ? ['decision'] : ['result'])] : [])],
  refs: { admissionId: selectedDetailId.value || null },
  blocked: detail.value ? '' : selectedDetailId.value ? '正在读取选中候选详情；读取失败时可重试。' : '请先在候选列表中选择一条记录，打开来源与质量证据。',
}), async refs => {
  if (refs.runId) { runIdDraft.value = refs.runId; runIdFilter.value = refs.runId }
  await refresh(refs.admissionId || null)
}, () => navigationReady.value)
const selectableItems = computed(() => pager.state.error || pager.state.loading
  ? []
  : pager.state.items.filter((item) => ['pending', 'quarantined'].includes(item.status)
    && !uncertainIds.value.has(item.admission_id)))
const allPageSelected = computed(() => selectableItems.value.length > 0 && selectableItems.value.every((item) => selectedIds.value.has(item.admission_id)))
const latestDeterministicAssessment = computed(() => selectDeterministicAssessment(detail.value))
const failedSignals = computed(() => latestDeterministicAssessment.value?.signals?.filter(
  (signal) => signal.verdict === 'failed',
) || [])
const approvalBlockers = computed(() => [
  ...(!latestDeterministicAssessment.value ? ['缺少当前确定性质量评估'] : []),
  ...(failedSignals.value.length ? [`确定性质量检查未通过：${failedSignals.value.map(signalLabel).join('、')}`] : []),
  ...(detail.value?.open_conflicts?.length ? ['存在未解决的记忆冲突'] : []),
  ...(detail.value && (!detail.value.is_reviewed || !detail.value.is_valid) ? ['案例审核事实无效'] : []),
])

async function refresh(detailId = undefined) {
  if (detailId === undefined) detailId = props.sourceExampleId ? selectedDetailId.value : null
  selectedIds.value = new Set()
  detailRequestId += 1
  detail.value = null
  detailError.value = ''
  detailLoading.value = false
  if (!detailId) { selectedDetailId.value = ''; clearPreview() }
  await Promise.all([
    pager.load({ reset: true }).catch(() => {}),
    detailId ? loadDetail(detailId) : Promise.resolve(),
  ])
}
function applyRunFilter() {
  operationMessage.value = ''
  operationError.value = ''
  runIdFilter.value = runIdDraft.value.trim()
  fieldPathFilter.value = fieldPathDraft.value.trim()
  refresh()
}
function clearRunFilter() {
  runIdDraft.value = ''
  fieldPathDraft.value = ''
  sourceStatusFilter.value = 'all'
  applyRunFilter()
}
const ADMISSION_FAILURES = Object.freeze({
  'A current deterministic quality assessment is required before approval': '缺少当前确定性质量评估',
  'Deterministic quality failures cannot be overridden by human approval': '确定性质量检查未通过',
  'Open memory conflicts must be resolved before approval': '存在未解决的记忆冲突',
  'Memory admission revision is stale': '修订号已变化',
  'Memory admission already has the requested status': '记录已处于目标状态',
  'Only reviewed and valid examples may be approved': '案例审核事实无效，不能批准',
})
const ADMISSION_CONFLICT_CODES = Object.freeze({
  assessment_missing: ADMISSION_FAILURES['A current deterministic quality assessment is required before approval'],
  quality_failed: ADMISSION_FAILURES['Deterministic quality failures cannot be overridden by human approval'],
  conflict_open: ADMISSION_FAILURES['Open memory conflicts must be resolved before approval'],
  invalid_review_fact: ADMISSION_FAILURES['Only reviewed and valid examples may be approved'],
  stale_revision: ADMISSION_FAILURES['Memory admission revision is stale'],
  already_decided: ADMISSION_FAILURES['Memory admission already has the requested status'],
})
function failureLabel(item) {
  if (item instanceof ApiError) {
    if (item.status === 503 || item.status === 0) {
      return `服务端暂不可用，操作结果尚未确认；请先重新读取状态，勿重复提交。${item.traceId ? ` 技术关联标识：${item.traceId}` : ''}`
    }
    if (item.admissionConflict) {
      return `${ADMISSION_CONFLICT_CODES[item.admissionConflict]}${item.traceId ? `；技术关联标识：${item.traceId}` : ''}`
    }
    return errorFeedback(item).message
  }
  const message = item?.error_message || item?.payload?.message
  return Object.hasOwn(ADMISSION_FAILURES, message)
    ? ADMISSION_FAILURES[message]
    : '未处理，请核对当前状态'
}
async function loadDetail(admissionId = selectedDetailId.value) {
  if (!admissionId) return
  // 详情重读可能带来新修订；预览只在同一份已读取详情内复用。
  clearPreview()
  if (admissionId !== selectedDetailId.value) {
    valueSaveRequestId += 1
    Object.assign(valueRevision, { open: false, value: '', isNull: false, reason: '', evidenceId: '', ocrReference: '', busy: false, error: '' })
    sourceRevalidation.error = ''
    sourceSaveRequestId += 1
    Object.assign(sourceRevision, { open: false, evidenceId: '', labelReference: '', ocrReference: '', reason: '', busy: false, error: '' })
  }
  const requestId = ++detailRequestId
  selectedDetailId.value = admissionId
  detail.value = null
  detailError.value = ''
  detailLoading.value = true
  try {
    const current = await governanceApi.admission(admissionId)
    if (requestId === detailRequestId) { detail.value = current; task.publish() }
  } catch (error) {
    if (requestId === detailRequestId) {
      detailError.value = error instanceof ApiError && (error.status === 503 || error.status === 0)
        ? `详情暂时无法读取，当前状态未确认；不能据此判断记录已被拒绝。${error.traceId ? ` 技术关联标识：${error.traceId}` : ''}`
        : errorFeedback(error).message
    }
  } finally {
    if (requestId === detailRequestId) detailLoading.value = false
  }
}
function select(item) { return task.changeObject(async () => { await loadDetail(item.admission_id); task.go('evidence') }) }
function toggleSelection(item, checked) {
  if (action.open || action.busy || uncertainIds.value.has(item.admission_id)) return
  const next = new Set(selectedIds.value)
  if (checked) next.add(item.admission_id)
  else next.delete(item.admission_id)
  selectedIds.value = next
}
function togglePage(checked) {
  if (action.open || action.busy) return
  selectedIds.value = checked
    ? new Set(selectableItems.value.map((item) => item.admission_id))
    : new Set()
}
function selectGroup(group) {
  if (action.open || action.busy || pager.state.loading || pager.state.error) return
  const eligible = new Set(selectableItems.value.map(item => item.admission_id))
  selectedIds.value = new Set(group.items.filter(item => eligible.has(item.admission_id)).map(item => item.admission_id))
}
function actionAllowed(type) {
  if (action.open || action.busy || checkingUncertain.value || pager.state.error || pager.state.loading || mixedSelection.value) return false
  const allowed = {
    approve: ['pending', 'quarantined'],
    reassess: ['quarantined'],
    quarantine: ['pending'],
    reject: ['pending', 'quarantined'],
  }
  return selectedItems.value.length > 0 && selectedItems.value.every((item) =>
    allowed[type].includes(item.status) && !uncertainIds.value.has(item.admission_id))
}
function actionLabel(type) { return ({ approve: '批准', reassess: '重新评估', quarantine: '隔离', reject: '拒绝' })[type] || type }
function signalLabel(signal) {
  if (signal.code === 'evidence.image_resolution') return signal.verdict === 'warning'
    ? '分辨率低于参考尺寸（仅提示，不阻断）'
    : signal.verdict === 'failed' ? '旧策略分辨率失败项（需重新评估）' : '分辨率达到参考尺寸'
  if (signal.code === 'evidence.image_clarity') return signal.verdict === 'failed' ? '图片清晰度不足' : '图片清晰度达标'
  if (signal.code?.startsWith('ownership.')) return signal.verdict === 'failed' ? '来源归属校验失败' : '来源归属校验通过'
  if (signal.code?.startsWith('support.')) return '案例来源多样性'
  if (signal.code?.startsWith('business_rule.')) return '业务规则校验'
  if (signal.code?.startsWith('format.')) return '字段格式校验'
  return ({
    'schema.version_current': '数据结构版本有效',
    'schema.version_inactive': '数据结构版本已失效',
    'schema.document_type_exists': '单据类型有效',
    'schema.document_type_missing': '单据类型不在当前结构中',
    'schema.field_path_exists': '字段路径有效',
    'schema.field_path_missing': '字段路径不在当前结构中',
    'schema.value_type_valid': '审核值类型符合字段定义',
    'schema.value_type_invalid': '审核值类型不符合字段定义',
    'schema.invalid_negative_value_type': '负例值类型不符合字段定义',
    'source.explicit_review': '存在明确人工审核动作',
    'source.review_fact_valid': '审核事实有效',
    'source.review_fact_invalid': '审核事实已禁用或失效',
    'evidence.visual_present': '存在字段级视觉证据',
    'evidence.visual_missing': '缺少字段级视觉证据',
    'evidence.readability': '字段视觉证据可读性',
    'evidence.image_resolution': '图片分辨率',
    'evidence.image_clarity': '图片清晰度',
    'evidence.page_quality_missing': '缺少图片质量数据',
    'vision.candidates_missing': '缺少视觉候选值',
    'vision.reviewed_value_consistency': '审核值与视觉候选的一致性',
    'ocr.not_available': '无可选 OCR 结果',
    'ocr.reviewed_value_consistency': '审核值与 OCR 候选的一致性',
    'business_rules.not_applicable': '没有适用的业务或格式校验',
    'conflict.input_scope_invalid': '冲突证据范围不一致',
    'conflict.same_evidence_open': '同一证据仍有未解决冲突',
    'conflict.open_review': '案例仍有未解决冲突',
    'conflict.none_open': '没有未解决冲突',
    'distribution.not_available': '暂无历史分布基线',
    'distribution.outlier_risk': '数值偏离历史分布',
    'distribution.within_observed_range': '数值处于历史观察范围',
    'text.prompt_injection_risk': '文本包含提示注入风险',
    'text.length_anomaly': '文本长度异常',
    'text.control_character_anomaly': '控制字符比例异常',
    'text.repetition_anomaly': '重复字符异常',
  })[signal.code] || localizedText(signal.message || signal.code)
}
function openAction(type, item = null, batch = false) {
  if (action.busy || checkingUncertain.value || (batch && !actionAllowed(type))
    || (!batch && (!item || uncertainIds.value.has(item.admission_id)))) return
  const items = (batch ? selectedItems.value : [item]).map(candidate => ({ ...candidate }))
  Object.assign(action, { open: true, type, item: items[0], items, batch })
}
async function readUncertainResults() {
  if (checkingUncertain.value || action.busy) return
  checkingUncertain.value = true
  try {
    const results = await Promise.allSettled(uncertainItems.value.map(async item => {
      const latest = await governanceApi.admission(item.admission_id)
      if (!activeInstance) return latest
      recoveryReads[item.admission_id] = { revision: latest.revision, status: latest.status }
      return latest
    }))
    if (!activeInstance) return
    operationMessage.value = results.some(item => item.status !== 'fulfilled')
      ? '部分记录仍未确认：读取失败不能证明提交失败，请勿重发。'
      : '已读取当前状态；修订号变化不证明原提交成功，请逐项核对后明确解除保护。未变化项仍禁止重发。'
    await refresh()
  } finally { checkingUncertain.value = false }
}
function acknowledgeAdmission(item) {
  try {
    decisionRecovery.acknowledge(item, recoveryReads[item.id])
    delete recoveryReads[item.id]
    operationMessage.value = '已核对当前状态并解除该记录保护，不代表原提交成功。后续决定须基于最新修订重新确认。'
  } catch (error) { operationError.value = error.message }
}
async function decide(reason) {
  if (action.busy || !action.open) return
  if (action.batch && (pager.state.loading || pager.state.error || !actionSnapshotCurrent.value)) {
    action.open = false
    operationError.value = '候选列表或修订号已变化，未提交任何决定；请重新读取并选择同类候选。'
    return
  }
  action.busy = true
  const submittedItems = [...action.items]
  let failedIds = []
  batchResults.value = []
  operationMessage.value = ''
  operationError.value = ''
  let persisted = false
  try {
    if (action.batch) {
      const response = await decisionRecovery.run(submittedItems.map(item => ({ kind: 'admission', id: item.admission_id, revision: item.revision, action: action.type })), () => governanceApi.decideAdmissions(
        action.type,
        reason,
        submittedItems.map((item) => ({ admission_id: item.admission_id, expected_revision: item.revision })),
      ), { batch: true })
      if (!activeInstance) return
      const items = submittedItems.map(item => {
        const matches = response?.items?.filter(row => row.admission_id === item.admission_id) || []
        return matches.length === 1 && typeof matches[0].succeeded === 'boolean'
          && (matches[0].succeeded === false || confirmedDecisionReceipt({ kind: 'admission', id: item.admission_id, revision: item.revision }, matches[0].result)) ? matches[0] : { admission_id: item.admission_id,
          succeeded: false, error_type: 'OutcomeUnknownError' }
      })
      const succeeded = items.filter(item => item.succeeded === true).length
      const result = { items, succeeded_count: succeeded, failed_count: items.length - succeeded }
      persisted = result.succeeded_count > 0
      operationMessage.value = persisted ? `已保存 ${result.succeeded_count} 条治理决定；失败 ${result.failed_count} 条` : ''
      const submitted = result.items.filter((item) => item.result?.alias_candidate_submission?.status === 'submitted').length
      if (submitted) operationMessage.value += `；${submitted} 条字段已提交别名候选或追加来源支持`
      const failures = result.items.filter((item) => !item.succeeded)
      const unknownIds = new Set(failures.filter(batchOutcomeUncertain).map(item => item.admission_id))
      markUncertain(submittedItems.filter(item => unknownIds.has(item.admission_id)))
      failedIds = failures.filter(item => !unknownIds.has(item.admission_id)).map(item => item.admission_id)
      batchResults.value = result.items.map(item => ({ admission_id: item.admission_id,
        label: item.succeeded ? '服务端确认已处理' : unknownIds.has(item.admission_id)
          ? '结果待确认，请先读取原记录' : failureLabel(item) }))
      operationError.value = failures.map((item) => `${item.admission_id.slice(0, 8)}：${failureLabel(item)}`).join('；')
      if (failures.length) {
        notices.warning(persisted ? '批量治理部分完成' : '批量治理未确认完成', `成功 ${result.succeeded_count} 条，未成功 ${result.failed_count} 条。请逐项核对失败或待确认记录，不会自动重试。`)
      } else {
        notices.success('批量治理已完成', `已处理 ${result.succeeded_count} 条记忆准入记录。`, action.type === 'approve' ? {
          actionLabel: '查看案例库',
          onAction: () => emit('navigate', 'examples'),
        } : {})
      }
    } else {
      const result = await decisionRecovery.run([{ kind: 'admission', id: action.item.admission_id, revision: action.item.revision, action: action.type }],
        () => governanceApi.decideAdmission(action.item.admission_id, action.type, reason, action.item.revision))
      if (!activeInstance) return
      persisted = true
      operationMessage.value = result.trace_id
        ? `${action.type === 'reassess' ? '重新评估已入队' : '治理决定已保存'}，技术关联标识：${result.trace_id}`
        : `${action.type === 'reassess' ? '重新评估已入队' : '治理决定已保存'}；该历史重放未采集技术关联标识`
      const aliasMessage = admissionAliasMessage(result.alias_candidate_submission)
      if (aliasMessage) operationMessage.value += `；${aliasMessage}`
      notices.success(`${actionLabel(action.type)}决定已保存`, '后端已记录治理事实，列表将读取最新状态。', action.type === 'approve' ? {
        actionLabel: '查看案例库',
        onAction: () => emit('navigate', 'examples'),
      } : {})
    }
    action.open = false
    if (persisted) task.saved()
    await refresh(action.batch ? null : action.item.admission_id)
    if (failedIds.length && !pager.state.error) {
      const eligible = new Set(selectableItems.value.map(item => item.admission_id))
      selectedIds.value = new Set(failedIds.filter(id => eligible.has(id)))
    }
    if (persisted && (pager.state.error || detailError.value)) {
      notices.warning('操作已保存，但最新状态未读取', '请只刷新列表确认结果，不要重复提交治理决定。', {
        actionLabel: '重新读取',
        onAction: refresh,
      })
    }
    if (persisted && action.type === 'reassess') {
      notices.warning('等待 Worker 评估', 'pending 是临时状态；若质量检查仍失败，记录会再次被隔离。')
    }
  } catch (error) {
    if (!activeInstance) return
    action.open = false
    operationError.value = failureLabel(error)
    if ([0, 500, 502, 503, 504].includes(error.status)) {
      markUncertain(submittedItems)
      batchResults.value = submittedItems.map(item => ({ admission_id: item.admission_id,
        label: '结果待确认，禁止重复提交' }))
      operationError.value = '服务端结果待确认，部分决定可能已保存。请先读取原记录状态，不要重发整批。'
    }
    if (error instanceof ApiError && error.status === 409) {
      await refresh(action.batch ? null : action.item?.admission_id)
      if (pager.state.error || detailError.value) {
        notices.error('数据已变化，最新状态读取失败', '旧修订号已失效，请先刷新成功后再操作。', { duration: 0 })
      } else if (action.type === 'approve' && failedSignals.value.length) {
        operationError.value = `确定性质量检查未通过：${failedSignals.value.map(signalLabel).join('、')}`
        notices.warning('批准已被质量门禁阻止', '请核对当前证据与失败信号。')
      } else {
        notices.warning('治理决定未保存', `${failureLabel(error)}；已读取最新状态。`)
      }
    } else {
      await refresh(action.batch ? null : action.item?.admission_id)
      if ([0, 500, 502, 503, 504].includes(error.status)) {
        notices.warning('操作结果未确认', error.code === 'request_timeout'
          ? '等待响应超时，服务端可能仍在处理；请核对最新状态，不要重复提交。'
          : '服务端暂不可用，请核对最新状态，不要重复提交。', { duration: 0 })
      } else {
        notices.error('治理操作未完成', errorFeedback(error).message)
      }
    }
  } finally { action.busy = false }
}
onMounted(async () => {
  const desired = { ...task.refs.value }
  if (props.sourceRunId) { runIdDraft.value = props.sourceRunId; runIdFilter.value = props.sourceRunId }
  await refresh(desired.admissionId || null)
  navigationReady.value = true
  if (props.sourceExampleId) await openSourceExample(props.sourceExampleId)
})
async function openSourceExample(id) {
  if (!id) return
  const request = ++sourceNavigationRequest
  try {
    const example = await governanceApi.example(id)
    if (request !== sourceNavigationRequest || id !== props.sourceExampleId) return
    const page = await governanceApi.admissions({ run_id: example.run_id, field_path: example.field_path, limit: 100 })
    if (request !== sourceNavigationRequest || id !== props.sourceExampleId) return
    const item = page.items.find((row) => row.example_id === id)
    if (!item) throw new Error('未找到当前案例准入记录')
    await loadDetail(item.admission_id)
    if (request === sourceNavigationRequest && id === props.sourceExampleId) {
      await nextTick()
      focusSourceObservation()
    }
  } catch (error) {
    if (request === sourceNavigationRequest && id === props.sourceExampleId) detailError.value = errorFeedback(error).message
  }
}
function focusSourceObservation() {
  const nodes = sourceDetailRef.value?.querySelectorAll('[data-source-evidence-id]') || []
  const target = [...nodes].find(node => node.dataset.sourceEvidenceId === props.sourceEvidenceId)
  if (target) {
    const disclosure = target.closest('details')
    if (disclosure) disclosure.open = true
    target.scrollIntoView({ block: 'center' })
  } else sourceDetailRef.value?.scrollIntoView({ block: 'start' })
}
watch(() => props.sourceEvidenceId, async () => { await nextTick(); focusSourceObservation() })
watch(() => props.sourceExampleId, id => {
  sourceNavigationRequest += 1
  if (navigationReady.value && id) openSourceExample(id)
})
onUnmounted(() => { sourceNavigationRequest += 1 })
</script>

<template>
  <div>
    <PageHeader eyebrow="可信记忆" title="记忆准入队列" description="核对审核来源与质量，再决定案例是否进入长期检索。人工审核与准入审批分别记录。">
      <button class="secondary-btn" @click="refresh()"><RefreshCw :size="16" />刷新</button>
    </PageHeader>
    <div v-if="operationMessage" class="alert neutral"><span>{{ operationMessage }}</span></div>
    <div v-if="operationError" class="alert error"><span>{{ operationError }}</span></div>
    <div v-if="uncertainItems.length" class="alert neutral" role="status"><span>{{ uncertainItems.length }} 条决定结果待确认，当前页面已阻止这些记录再次提交。</span><button type="button" class="secondary-btn" :disabled="checkingUncertain || action.busy" @click="readUncertainResults">{{ checkingUncertain ? '正在读取原记录…' : '读取待确认记录状态' }}</button></div>
    <div v-if="uncertainItems.length" class="record-list" aria-label="待确认治理决定">
      <article v-for="item in uncertainItems" :key="item.id"><code>{{ item.id }}</code><p>提交前修订 {{ item.revision }}<template v-if="recoveryReads[item.id]">；当前修订 {{ recoveryReads[item.id].revision }} · {{ displayLabel(recoveryReads[item.id].status) }}</template></p><p>当前状态可能来自其他审核人或后台处理，不能据此认定本次提交成功。</p><button v-if="canAcknowledgeRecovery(item, recoveryReads[item.id])" type="button" class="secondary-btn" :disabled="checkingUncertain || action.busy" @click="acknowledgeAdmission(item)">已核对当前状态，解除该项保护</button></article>
    </div>
    <details v-if="batchResults.length" class="technical-details"><summary>查看本次逐项结果（{{ batchResults.length }} 条）</summary><ul><li v-for="item in batchResults" :key="item.admission_id"><code>{{ item.admission_id }}</code> · {{ item.label }}</li></ul><p>失败项只在成功重读后保留本页可操作选择，不自动重试；结果待确认项须先核对持久化状态。</p></details>
    <section class="toolbar"><label>准入状态<select v-model="status" @change="refresh()"><option value="all">全部状态</option><option v-for="item in ['pending','approved','quarantined','rejected','suspended','invalidated']" :key="item" :value="item">{{ displayLabel(item) }}</option></select></label><label>来源证据状态<select v-model="sourceStatusFilter" @change="refresh()"><option value="all">全部来源状态</option><option v-for="item in sourceStatusOptions" :key="item.value" :value="item.value">{{ item.label }}</option></select></label><form class="admission-run-filter" @submit.prevent="applyRunFilter"><label>Run ID<input v-model="runIdDraft" maxlength="64" placeholder="完整 Run ID" /></label><label>字段路径<input v-model="fieldPathDraft" maxlength="512" placeholder="如 buyer_name" /></label><button class="secondary-btn" type="submit"><Search :size="15" />查询</button><button v-if="runIdFilter || fieldPathFilter || sourceStatusFilter !== 'all'" class="icon-btn" type="button" title="清除筛选" aria-label="清除筛选" @click="clearRunFilter"><X :size="17" /></button></form></section>
    <div v-if="runIdFilter || fieldPathFilter" class="alert neutral"><span>当前精确筛选：<code v-if="runIdFilter">{{ runIdFilter }}</code><code v-if="fieldPathFilter"> {{ fieldPathFilter }}</code><template v-if="runIdFilter">；合并案例显示首次来源 Run ID</template></span></div>
    <div class="governance-split">
      <section class="surface list-surface">
        <div class="batch-bar">
          <label class="selection-toggle"><input type="checkbox" :checked="allPageSelected" :disabled="action.open || action.busy || !selectableItems.length" @change="togglePage($event.target.checked)"><span>本页全选</span></label>
          <span>已选 {{ selectedItems.length }} 条</span>
          <div>
            <button class="secondary-btn" :disabled="!actionAllowed('reassess')" @click="openAction('reassess', null, true)"><RotateCcw :size="15" />批量重新评估</button>
            <button class="secondary-btn" :disabled="!actionAllowed('quarantine')" @click="openAction('quarantine', null, true)"><ShieldAlert :size="15" />批量隔离</button>
            <button class="secondary-btn danger-text" :disabled="!actionAllowed('reject')" @click="openAction('reject', null, true)"><XCircle :size="15" />批量拒绝</button>
            <button class="primary-btn" :disabled="!actionAllowed('approve')" @click="openAction('approve', null, true)"><ShieldCheck :size="15" />批量批准</button>
          </div>
        </div>
        <p class="context-note">仅对当前页按字段、审核类型、准入状态、来源状态及版本分组。默认不选中；同组可共用原因，仍逐项核验来源、冲突和修订号。</p>
        <p v-if="mixedSelection" class="alert neutral" role="status">当前跨组选择不能共用批量原因。请使用“选择本组”或减少选择；可逐条作出不同决定。</p>
        <ResourceState :loading="pager.state.loading" :error="listError" :empty="!pager.state.items.length" :empty-text="sourceStatusFilter !== 'all' && pager.state.nextCursor ? '本次未匹配，请继续下一页' : '当前筛选条件下没有准入记录'" @retry="refresh()">
          <div class="record-list selectable">
            <section v-for="group in candidateGroups" :key="group.key" class="admission-group" :aria-label="`${INVOICE_FIELDS[group.sample.field_path] || group.sample.field_path}同类候选`">
              <header class="admission-group-header"><div><strong>{{ INVOICE_FIELDS[group.sample.field_path] || group.sample.field_path }}</strong><span>{{ displayLabel(group.sample.label_type, 'label_type') }} · {{ displayLabel(group.sample.status) }} · {{ group.items.length }} 条</span><small>{{ group.sample.schema_version }} / {{ group.sample.catalog_version }} · {{ sourceStatusOptions.find(option => option.value === group.sample.source_evidence_status)?.label || '来源状态未报告' }}</small></div><button type="button" class="secondary-btn" :disabled="action.open || action.busy || !group.items.some(item => selectableItems.includes(item))" @click="selectGroup(group)">选择本组</button></header>
            <div v-for="(item, index) in group.items" :key="item.admission_id" class="record-row" :class="{ selected: selectedIds.has(item.admission_id) }">
              <label class="record-selector" @click.stop><input type="checkbox" :checked="selectedIds.has(item.admission_id)" :disabled="action.open || action.busy || uncertainIds.has(item.admission_id) || !['pending','quarantined'].includes(item.status)" @change="toggleSelection(item, $event.target.checked)"><span>{{ String(index + 1).padStart(2, '0') }}</span></label>
              <article role="button" tabindex="0" :aria-label="`查看${item.field_path}准入详情`" @click="select(item)" @keydown.enter.prevent="select(item)" @keydown.space.prevent="select(item)">
                <header><code>{{ item.field_path }}</code><StatusBadge :value="item.status" /></header>
                <p v-if="item.source_evidence_status">来源证据：{{ sourceStatusOptions.find(option => option.value === item.source_evidence_status)?.label || item.source_evidence_status }}</p>
                <p class="value-preview">{{ item.label_type === 'confirmed_incorrect' ? '人工审核：已否定候选' : '人工审核值：' + (item.reviewed_value === null ? '已设为空' : formatFieldValue(item.field_path, item.reviewed_value)) }}</p>
                <p v-if="item.label_type === 'corrected'">修正前模型值：{{ formatFieldValue(item.field_path, item.model_value) }}</p>
                <p>文档 {{ item.document_id.slice(0, 8) }} · Run {{ item.run_id.slice(0, 12) }} · 第 {{ item.evidence_reference?.page_number || '?' }} 页</p>
                <footer><span>{{ displayLabel(item.document_type, 'document_type') }} · {{ displayLabel(item.label_type, 'label_type') }}</span><span>修订号 {{ item.revision }} · {{ formatDate(item.updated_at) }}</span></footer>
              </article>
            </div>
            </section>
          </div>
        </ResourceState>
        <PaginationBar v-if="!pager.state.loading && !pager.state.error" :count="pager.state.items.length" :can-previous="pager.state.history.length > 0" :can-next="Boolean(pager.state.nextCursor)" @previous="pager.previous" @next="pager.next" />
      </section>
      <section ref="sourceDetailRef" class="surface detail-surface" style="scroll-margin-top:124px">
        <ResourceState :loading="detailLoading" :error="detailError" :empty="!detail" empty-text="选择一条记录查看质量信号、模型建议和最终决策" @retry="loadDetail()">
          <template v-if="detail">
            <header class="section-head"><div><span>准入详情</span><h2>{{ detail.field_path }}</h2></div><StatusBadge :value="detail.status" /></header>
            <section v-if="props.sourceEvidenceId" class="focused-source" :data-source-evidence-id="focusedObservation?.evidence_id">
              <strong>从冲突页定位的来源观察</strong>
              <template v-if="focusedObservation"><p>{{ focusedObservation.semantic_context?.display_label || focusedObservation.observed_label }} · 第 {{ focusedObservation.page_number || '未记录' }} 页</p><p>原始标签：{{ focusedObservation.original_ocr_label || focusedObservation.observed_label }}；保存值：{{ focusedObservation.current_value_text || '未记录' }}</p><p>标签框：{{ focusedObservation.bounding_box?.join(', ') || '未保存' }}；值框：{{ focusedObservation.current_value_box?.join(', ') || '未保存' }}</p><p>此观察的归属仍需独立核验；定位不会替您选定来源或修订审核值。</p></template>
              <p v-else>当前案例详情未返回该观察。请保留冲突页的证据引用核对来源，不代表原始证据已删除。</p>
            </section>
            <div v-if="detail.alias_candidate_submission && detail.status === 'approved'" class="alert neutral">
              <span>别名候选：{{ admissionAliasMessage(detail.alias_candidate_submission) }}</span>
              <button v-if="detail.alias_candidate_submission.status === 'submitted'" class="secondary-btn" @click="emit('navigate', 'semantics')">查看同义字段审批</button>
            </div>
            <div v-if="detail.status === 'rejected'" class="alert neutral"><span>该记录已由治理决定拒绝，当前没有重新评估或批准入口；此前的读取失败不会改变其状态。</span></div>
            <button class="secondary-btn" @click="runDialogId = runIdFilter || detail.run_id"><List :size="16" />查看本 Run 全部字段</button>
            <h3 class="subheading">解析与审核数据</h3>
            <div class="value-comparison"><div><span>模型解析值</span><strong>{{ formatFieldValue(detail.field_path, detail.model_value) }}</strong></div><div><span>人工审核值</span><strong>{{ formatFieldValue(detail.field_path, detail.reviewed_value) }}</strong></div></div>
            <section v-if="sourceSummary" class="projection-section">
              <h3>来源证据状态：{{ sourceStatus }}</h3>
              <p v-if="detail.status === 'approved' && sourceSummary.status !== 'eligible'">已批准，但不可生成模式</p>
              <p v-if="sourceSummary.admission_gate?.stage === 'pre_admission'">准入状态：{{ detail.status === 'quarantined' ? '已隔离，待人工治理' : '待人工治理' }}；来源预检不等于准入批准，原隔离记录保留。</p>
              <div v-if="sourceSummary.publication_status?.state === 'approved_not_published'" class="alert neutral">
                <p>字段别名已批准，但尚未进入有效目录。当前重校验仍使用活动目录，发布完成后可重新校验，无需重新提取或批准。</p>
                <p v-for="alias in sourceSummary.publication_status.pending_aliases" :key="alias.candidate_id">{{ alias.alias_text }} · revision {{ alias.revision }} · 待发布目录 {{ alias.catalog_version }}</p>
              </div>
              <p v-else-if="sourceSummary.publication_status?.state === 'revalidation_required'">来源保存于旧目录；可使用当前有效目录重新校验来源资格。</p>
              <dl class="meta-list">
                <div><dt>来源目录 / 验证目录</dt><dd>{{ sourceSummary.source_catalog_version || '未记录' }} / {{ sourceSummary.validation_catalog_version || '未记录' }}</dd></div>
                <div><dt>完整语义路径</dt><dd>{{ sourceSummary.evidence?.semantic_context?.display_label || sourceSummary.evidence?.observed_label || '未记录' }}</dd></div>
                <div><dt>原始 OCR 标签</dt><dd>{{ sourceSummary.evidence?.original_ocr_label || sourceSummary.evidence?.observed_label || '未记录' }}</dd></div>
                <div><dt>评分标签</dt><dd>{{ sourceSummary.evidence?.observed_label || '未记录' }}</dd></div>
                <div><dt>页 / 标签框</dt><dd>{{ sourceSummary.evidence?.page_number }} / {{ sourceSummary.evidence?.bounding_box || '未记录' }}</dd></div>
                <div><dt>值 / 值框</dt><dd>{{ sourceSummary.evidence?.current_value_text || '未记录' }} / {{ sourceSummary.evidence?.current_value_box || '未记录' }}</dd></div>
                <div><dt>原机器关联 / 原审核框确认</dt><dd>{{ sourceSummary.evidence?.association_verified ? '已验证' : '未验证' }} / {{ sourceSummary.evidence?.human_association_confirmed ? '已确认' : '未确认' }}</dd></div>
                <div><dt>来源资格</dt><dd>{{ sourceSummary.status !== 'eligible' ? '完整资格尚未通过' : sourceSummary.evidence?.source_qualification === 'automatic_deterministic_binding' ? '自动确定性绑定，无需人工框选' : '已验证审核或独立修订来源' }}</dd></div>
                <div v-if="sourceSummary.evidence?.source_revision"><dt>独立修订值 / 值框</dt><dd>{{ sourceSummary.evidence.source_revision.value_text }} / {{ sourceSummary.evidence.source_revision.value_box }}</dd></div>
              </dl>
              <p v-for="code in sourceSummary.reason_codes" :key="code">{{ sourceReasons[code] || localizedText(code) }} <code>{{ code }}</code></p>
              <p v-if="!sourceSummary.evidence && sourceSummary.observations?.length">已有保存观察，当前未选定唯一来源。</p>
              <p v-else-if="!sourceSummary.observations?.length">未保存此字段的可追溯来源观察。</p>
              <div v-if="sourceSummary.observations?.length" class="source-observations"><h4>已保存来源观察</h4><article v-for="observation in sourceSummary.observations" :key="observation.evidence_id" class="source-observation-card"><header><strong>{{ observation.semantic_context?.display_label || observation.observed_label || '未记录标签' }}</strong><StatusBadge :value="observation.qualification_status === 'eligible' ? 'eligible' : observation.revision_eligible ? 'review_required' : 'blocked'" /></header><p class="source-observation-summary">{{ observation.current_value_text || '未记录值' }} · {{ observation.page_number ? `第 ${observation.page_number} 页` : '页码未记录' }} · {{ observation.current_value_box ? '已有值框' : '未选值框' }}</p><details><summary>查看来源证据</summary><p>{{ sourceObservationKind(observation.observation_kind) }}；{{ observation.structure_verified ? '保存了结构验证声明，仍须复验真实 OCR' : '结构尚未验证' }}</p><p>原始标签：{{ observation.original_ocr_label || observation.observed_label || '未记录' }}</p><p>目标候选：{{ observation.candidate_field_paths?.join('、') || observation.association_candidates?.map(candidate => candidate.field_path).join('、') || '未记录' }}</p><p>标签框：{{ observation.bounding_box || '未记录' }}；值框：{{ observation.current_value_box || '未记录' }}</p><p>证据 ID：{{ observation.evidence_id }}</p></details></article></div>
              <div v-if="sourceSummary.diagnostics">
                <p v-if="sourceSummary.qualification_reference">独立资格记录：{{ sourceSummary.qualification_reference.object_id }}</p>
                <p v-if="!sourceSummary.evidence">来源尚未选定；其他观察的值不一致不代表目标字段值错误。</p>
                <p v-if="sourceSummary.diagnostics.conflict_trace?.status === 'untraceable_conflict'">旧冲突依据不足，尚不能确认或排除。</p>
                <p v-if="sourceSummary.diagnostics.duplicate_evidence_ids?.length">同范围同框重复观察已合并；全部原证据引用仍保留。</p>
                <p v-for="actionCode in sourceSummary.diagnostics.next_actions" :key="actionCode">{{ sourceAction(actionCode) }}</p>
                <button v-if="sourceSummary.diagnostics.next_actions.includes('review_label_governance')" class="secondary-btn" @click="emit('navigate', 'semantics')">核对字段语义目录</button>
                <details><summary>当前逐观察诊断（不改历史预检）</summary>
                  <div v-for="observation in sourceSummary.observations" :key="`checks-${observation.evidence_id}`"><strong>{{ observation.semantic_context?.display_label || observation.observed_label }} · {{ observation.evidence_id }}</strong><p v-for="code in observation.reason_codes" :key="code">{{ sourceReasons[code] || sourceReason(code) }} <code>{{ code }}</code></p></div>
                  <p v-for="observation in sourceSummary.diagnostics.observations" :key="observation.evidence_id">{{ observation.semantic_context?.display_label || observation.observed_label }} · {{ observation.evidence_id }} · 页 {{ observation.page_number }} · {{ observation.binding_status }} · {{ observation.matches_reviewed_value ? '与审核值一致' : '与审核值不一致或未记录' }} · {{ observation.selected ? '唯一选中来源' : '其他相关观察' }} · {{ observation.approved_label ? '标签资格有效' : '标签资格未通过' }}</p>
                  <p v-for="check in sourceSummary.diagnostics.checks" :key="check.reason_code">{{ sourceReason(check.reason_code) }} · {{ check.evidence_id || '来源未唯一确定' }} <code>{{ check.reason_code }}</code></p>
                </details>
              </div>
              <code v-if="sourceSummary.revision_checksum">{{ sourceSummary.revision_checksum }}</code>
              <div v-if="sourceSummary.revision_reference">来源修订对象：{{ sourceSummary.revision_reference.object_id }}</div>
              <button class="secondary-btn" :disabled="sourcePreview.busy" @click="openSourcePreview"><Image :size="16" />查看来源原图</button>
              <p v-if="sourcePreview.error" class="alert error">{{ sourcePreview.error }}</p>
              <img v-if="sourcePreview.url" :src="sourcePreview.url" alt="来源原图" style="max-width: 100%; height: auto" />
              <p v-if="sourcePreview.url">框坐标映射未验证，仅展示原图与保存的框引用。</p>
              <details v-if="sourceSummary.evidence?.association_candidates?.length"><summary>当前关联候选</summary><p v-for="(candidate, index) in sourceSummary.evidence.association_candidates" :key="index">{{ candidate.field_path }} · {{ candidate.value_text }} · {{ candidate.value_box }} · {{ candidate.source_scope }}</p></details>
              <button v-if="['approved', 'pending', 'quarantined'].includes(detail.status) && sourceSummary.status === 'needs_source_revision' && sourceRevisionObservations.length" class="secondary-btn" @click="sourceRevision.open = true">来源证据修订</button>
              <button v-if="['approved', 'pending', 'quarantined'].includes(detail.status)" class="secondary-btn" :disabled="sourceRevalidation.busy || sourceRevision.busy || !sourceSummary.document_checksum || !sourceSummary.source_snapshot_checksum" @click="revalidateSource"><RotateCcw :size="16" />{{ sourceRevalidation.busy ? '正在校验来源' : sourceSummary.admission_gate?.stage === 'pre_admission' ? '来源预检' : '重新校验来源资格' }}</button>
              <p v-if="sourceSummary.revalidation_reference">来源重校验记录：{{ sourceSummary.revalidation_reference.object_id }}</p>
              <p v-if="sourceSummary.value_revision_reference">独立值更正：{{ sourceSummary.value_revision_reference.status === 'pending_materialization' ? '已保存修订对象，案例生成尚待恢复' : '新案例待重新准入' }}（{{ sourceSummary.value_revision_reference.object_id }}）</p>
              <button v-for="id in sourceSummary.value_revision_reference?.example_ids || []" :key="id" class="secondary-btn" @click="loadDetail(id)">查看更正案例 {{ id.slice(0, 12) }}</button>
              <button v-if="detail.status === 'approved'" class="secondary-btn" :disabled="!sourceSummary.document_checksum || !sourceSummary.source_snapshot_checksum || valueRevision.busy" @click="openValueRevision">独立值更正</button>
              <form v-if="valueRevision.open" @submit.prevent="saveValueRevision">
                <label>原审核值<input :value="formatFieldValue(detail.field_path, detail.reviewed_value)" readonly /></label>
                <label><input v-model="valueRevision.isNull" type="checkbox" />确认为空</label>
                <label>更正后的值<input v-model="valueRevision.value" :disabled="valueRevision.isNull" :required="!valueRevision.isNull" maxlength="4000" /></label>
                <label>来源观察（可选）<select v-model="valueRevision.evidenceId"><option value="">仅更正文字值</option><option v-for="observation in sourceSummary.observations" :key="observation.evidence_id" :value="observation.evidence_id">{{ observation.semantic_context?.display_label || observation.observed_label }} · {{ observation.evidence_id }}</option></select></label>
                <label v-if="valueRevision.evidenceId">OCR 值框（可选）<select v-model="valueRevision.ocrReference"><option value="">不提供框关联</option><option v-for="box in valueRevisionBoxes" :key="box.reference_id" :value="box.reference_id">{{ box.text }} · {{ box.bounding_box }}</option></select></label>
                <label>更正原因<textarea v-model="valueRevision.reason" required maxlength="2000" /></label>
                <p>旧审核值保留；新案例待重新准入。可选框引用不代表关联已验证。</p>
                <p v-if="valueRevision.error" class="alert error">{{ valueRevision.error }}</p>
                <button class="primary-btn" :disabled="valueRevision.busy || !valueRevision.reason.trim()">保存独立值更正</button>
                <button type="button" class="secondary-btn" :disabled="valueRevision.busy" @click="valueRevision.open = false">取消</button>
              </form>
              <div v-if="sourceRevalidation.error" class="alert error">{{ sourceRevalidation.error }}</div>
              <form v-if="sourceRevision.open" @submit.prevent="saveSourceRevision">
                <label>来源观察<select v-model="sourceRevision.evidenceId" required><option value="" disabled>选择已保存观察</option><option v-for="observation in sourceRevisionObservations" :key="observation.evidence_id" :value="observation.evidence_id">{{ observation.semantic_context?.display_label || observation.observed_label || '未记录标签' }} · {{ observation.evidence_id }}</option></select></label>
                <label>标签 OCR 框<select v-model="sourceRevision.labelReference" :required="sourceSummary.revision_options?.label_required"><option value="">选择真实标签框</option><option v-for="box in sourceLabelBoxes" :key="`label-${box.reference_id}`" :value="box.reference_id">{{ box.text }} · {{ box.bounding_box.join(', ') }}</option></select></label>
                <label>当前来源 OCR 值框<select v-model="sourceRevision.ocrReference" required><option value="" disabled>选择真实值框</option><option v-for="box in sourceValueBoxes" :key="box.reference_id" :value="box.reference_id">{{ box.text }} · {{ box.bounding_box.join(', ') }}</option></select></label>
                <label>修订原因<textarea v-model="sourceRevision.reason" required maxlength="2000" /></label>
                <p v-if="sourceRevision.error" class="alert error">{{ sourceRevision.error }}</p>
                <button class="primary-btn" :disabled="sourceRevision.busy || !sourceRevision.ocrReference || !sourceRevision.reason.trim()"><Save :size="16" />保存来源证据修订</button>
              </form>
            </section>
            <div v-if="detail.evidence_reference?.candidate_values?.length" class="candidate-values"><span>图片证据候选</span><code v-for="value in detail.evidence_reference.candidate_values" :key="value">{{ fullText(value) }}</code></div>
            <details class="technical-details">
              <summary>查看证据、版本与治理元数据</summary>
              <dl class="meta-list columns"><div><dt>文档编号</dt><dd>{{ detail.document_id }}</dd></div><div><dt>运行编号</dt><dd>{{ detail.run_id }}</dd></div><div><dt>页码</dt><dd>{{ detail.evidence_reference?.page_number || '未记录' }}</dd></div><div><dt>证据来源</dt><dd>{{ displayLabel(detail.evidence_reference?.evidence_source, 'evidence_source') }}</dd></div><div><dt>模型版本</dt><dd>{{ detail.model_version || '未记录' }}</dd></div><div><dt>提示词版本</dt><dd>{{ detail.prompt_version || '未记录' }}</dd></div><div><dt>文档引用</dt><dd>{{ detail.evidence_reference?.document_reference || '未记录' }}</dd></div><div><dt>图片引用</dt><dd>{{ detail.evidence_reference?.image_reference || '未记录' }}</dd></div><div><dt>可读性</dt><dd>{{ displayLabel(detail.evidence_reference?.readability, 'readability') }}</dd></div><div><dt>是否歧义</dt><dd>{{ detail.evidence_reference?.ambiguous ? '是' : '否' }}</dd></div><div><dt>修正原因</dt><dd>{{ fullText(detail.correction_reason) }}</dd></div><div><dt>验证信号</dt><dd>{{ localizedText(detail.evidence_reference?.validation_signals?.join(' · ')) }}</dd></div></dl>
              <h3 class="subheading">治理元数据</h3>
              <dl class="meta-list columns"><div><dt>准入记录</dt><dd>{{ detail.admission_id }}</dd></div><div><dt>原审核人</dt><dd>{{ detail.source_reviewer_id }}</dd></div><div><dt>策略版本</dt><dd>{{ detail.policy_version }}</dd></div><div><dt>数据结构版本</dt><dd>{{ detail.schema_version }}</dd></div><div><dt>修订号</dt><dd>{{ detail.revision }}</dd></div><div><dt>开放冲突</dt><dd>{{ detail.open_conflicts?.length || 0 }}</dd></div></dl>
            </details>
            <h3 class="subheading">质量评估（分数不是概率）</h3>
            <div v-if="approvalBlockers.length" class="alert error"><span>当前不能批准：{{ approvalBlockers.join('；') }}。</span></div>
            <article v-for="assessment in detail.assessments" :key="assessment.assessment_id" class="assessment"><header><strong>{{ displayLabel(assessment.source, 'assessment_source') }}</strong><StatusBadge :value="assessment.recommendation" /></header><div class="score-line">质量分数 {{ formatScore(assessment.quality_score) }} · {{ assessment.advisory_only ? '仅模型建议' : '确定性评估' }}</div><div class="signal-list"><div v-for="signal in assessment.signals" :key="`${assessment.assessment_id}-${signal.code}`"><StatusBadge :value="signal.verdict" /><span>{{ signalLabel(signal) }}</span></div></div><footer>风险依据 {{ assessment.reason_codes.length }} 项 · {{ assessment.model_version || '无模型' }} · {{ assessment.prompt_version || '无提示词版本' }} · {{ formatDate(assessment.assessed_at) }}</footer></article>
            <h3 v-if="detail.open_conflicts?.length" class="subheading">开放冲突</h3>
            <div v-if="detail.open_conflicts?.length" class="record-list"><article v-for="conflict in detail.open_conflicts" :key="conflict.conflict_id"><header><strong>{{ displayLabel(conflict.conflict_type, 'conflict_type') }}</strong><StatusBadge :value="conflict.status" /></header><p>风险依据 {{ conflict.reason_codes.length }} 项；候选字段 {{ conflict.candidate_field_paths.join('、') || '未记录' }}</p><footer>证据引用 {{ conflict.evidence_references.length }} 条（敏感原值隐藏）</footer></article></div>
            <h3 class="subheading">最终决策历史</h3>
            <div class="timeline"><div v-for="decision in detail.decisions" :key="decision.decision_id"><StatusBadge :value="decision.status" /><div><strong>{{ decision.decided_by }}</strong><p>{{ decision.reason }}</p><small>修订号 {{ decision.revision }} · {{ formatDate(decision.decided_at) }}</small></div></div></div>
            <div v-if="['pending','quarantined'].includes(detail.status)" class="button-row"><button v-if="detail.status === 'quarantined'" class="secondary-btn" @click="openAction('reassess', detail)"><RotateCcw :size="15" />重新评估</button><button v-if="detail.status === 'pending'" class="secondary-btn" @click="openAction('quarantine', detail)"><ShieldAlert :size="15" />隔离</button><button class="secondary-btn danger-text" @click="openAction('reject', detail)"><XCircle :size="15" />拒绝</button><button class="primary-btn" :disabled="approvalBlockers.length > 0" :title="approvalBlockers.join('；') || undefined" @click="openAction('approve', detail)"><ShieldCheck :size="15" />批准准入</button></div>
          </template>
        </ResourceState>
      </section>
    </div>
    <ActionDialog :open="action.open" :busy="action.busy" :blocked="action.batch && (pager.state.loading || Boolean(pager.state.error) || !actionSnapshotCurrent)" :danger="action.type !== 'approve'" :revision="action.batch ? null : action.item?.revision ?? null" :item-count="action.items.length" :title="`${action.batch ? '批量' : ''}${actionLabel(action.type)}记忆案例`" :confirm-label="action.type === 'reject' ? '确认拒绝（当前不可恢复）' : '提交治理决定'" @close="action.open = false" @confirm="decide">
      <p>审核事实、批准准入和发布分别生效；本操作不会切换活动索引。共用原因不能覆盖每条记录的质量或来源阻断。</p>
      <p v-if="action.batch && !actionSnapshotCurrent" class="alert warning">列表或修订号已变化，请关闭后重新选择。</p>
      <details v-if="action.items.length"><summary>核对本次固定清单（{{ action.items.length }} 条）</summary><ul><li v-for="item in action.items" :key="item.admission_id"><code>{{ item.admission_id }}</code> · {{ item.field_path }} · 修订号 {{ item.revision }}</li></ul></details>
    </ActionDialog>
    <RunFieldsDialog :open="Boolean(runDialogId)" :run-id="runDialogId" @close="runDialogId = ''" />
  </div>
</template>

<style scoped>
.admission-group { min-width: 0; border-top: 1px solid var(--line); padding-top: 12px; }
.admission-group-header { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.admission-group-header > div { display: grid; gap: 5px; min-width: 0; overflow-wrap: anywhere; }
.admission-group-header span,.admission-group-header small { color: var(--text-muted, var(--muted)); font-size: 12px; }
.focused-source { border-left: 3px solid var(--cyan); padding: 12px 16px; margin: 12px 0; background: var(--surface-soft); font-size: 13px; overflow-wrap: anywhere; scroll-margin-top: 124px; }
.focused-source p { line-height: 1.6; }
.source-observations{display:grid;gap:8px}.source-observation-card{padding:10px 12px;border:1px solid var(--line,#d8dee6);border-radius:6px;min-width:0}.source-observation-card header{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}.source-observation-summary{margin:5px 0;color:var(--text-muted,#667085);overflow-wrap:anywhere}.source-observation-card details{margin-top:6px}.source-observation-card p{overflow-wrap:anywhere}
</style>
