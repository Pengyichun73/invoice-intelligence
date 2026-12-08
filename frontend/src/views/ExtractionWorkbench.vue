<script setup>
import { computed, nextTick, onActivated, onBeforeUnmount, onDeactivated, onMounted, reactive, ref, watch } from 'vue'
import { AlertCircle, BrainCircuit, Crosshair, Expand, FileImage, FileText, List, LoaderCircle, RefreshCw, Search, ShieldCheck, X } from 'lucide-vue-next'
import RunFieldsDialog from '../components/RunFieldsDialog.vue'
import ReviewRevisionPanel from '../components/ReviewRevisionPanel.vue'
import InvoiceBatchWorkbench from '../components/InvoiceBatchWorkbench.vue'
import InvoiceFieldResults from '../components/InvoiceFieldResults.vue'
import OCRAuxiliaryNote from '../components/OCRAuxiliaryNote.vue'
import InvoiceEvidencePanel from '../components/InvoiceEvidencePanel.vue'
import ExtractionDocumentBar from '../components/ExtractionDocumentBar.vue'
import { containedBoxStyle, reviewLeaseUsable } from './invoiceSession'
import PageHeader from '../components/PageHeader.vue'
import ReviewErrorSummary from '../components/ReviewErrorSummary.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { invoiceApi } from '../api/invoice'
import { INVOICE_FIELDS, displayLabel, errorFeedback, formatFieldValue, fullText, localizedText } from '../api/client'
import { actionableReviewFields, associationEvidenceStatus, bindingDisplayLabel, buildReviewSubmission, buildReviewSubmissionEnvelope, fieldBindingFeedback, focusReviewTarget, reviewInputMetadata, reviewDocumentNotices } from './extractionReview'
import BindingOCRContext from '../components/BindingOCRContext.vue'
import ReviewValueCandidates from '../components/ReviewValueCandidates.vue'
import { applyReviewValueCandidate, selectedReviewAssociation } from './extractionReview'
import ReviewConfirmationDialog from '../components/ReviewConfirmationDialog.vue'
import { createReviewConfirmation, reviewConfirmationIsCurrent } from './reviewConfirmation'
import { useNotifications } from '../composables/useNotifications'
import { remoteFailureHint } from './remoteFailure.js'
import { fieldLocation, fieldPresentation, reviewBindingsForField, textReviewPresentation } from './dataPresentation.js'
import { useTaskPage } from '../composables/useTaskPage.js'
import { useModalFocus } from '../composables/useModalFocus.js'
import { decisionRecovery, decisionRecoveryVersion, pendingReview, canAcknowledgeRecovery } from './decisionRecovery.js'

const emit = defineEmits(['navigate', 'task-batch'])
const notices = useNotifications()

const state = reactive({
  file: null, document: null, pendingExtract: null, run: null, result: null, reviewTask: null, leaseToken: null,
  reviewClaiming: false, reviewSubmitting: false, readOnlyReviewReason: '',
  reviewOutcomeUncertain: false,
  loading: false, error: '', reviewError: '', reviewFeedback: '',
  activity: '等待上传发票图片或 PDF', backendOnline: false,
})
const reviewRecoveryRead = ref(null)
const recoverableReview = computed(() => pendingReview(state.run?.run_id))
const canAcknowledgeReview = computed(() => recoverableReview.value
  && canAcknowledgeRecovery(recoverableReview.value, reviewRecoveryRead.value))
watch([() => state.run?.run_id, decisionRecoveryVersion], () => {
  state.reviewOutcomeUncertain = Boolean(recoverableReview.value)
  reviewRecoveryRead.value = null
}, { immediate: true })
const inputRef = ref(null)
const extractionMode = ref('single')
const runQuery = ref('')
const recentRuns = ref([])
const recentRunsLoading = ref(false)
const recentRunsError = ref('')
const nextReviewRun = computed(() => recentRuns.value.find(run =>
  run.run_id !== state.run?.run_id && run.status === 'pending_review'))
const runDialogOpen = ref(false)
const errorSummary = ref(null)
const workbenchPanel = ref('fields')
const allFieldsOpen = ref(false)
function focusInvalidReview(target) {
  workbenchPanel.value = 'fields'
  nextTick(() => focusReviewTarget(target, key => reviewTargets.get(key)))
}
function jumpToSection(id) {
  workbenchPanel.value = id === 'invoice-original' ? 'original'
    : id === 'invoice-evidence' || (id === 'invoice-results' && isReview.value) ? 'evidence' : 'fields'
  if (id === 'invoice-results') allFieldsOpen.value = true
  nextTick(() => {
    const section = document.getElementById(id)
    if (!section) return
    section.focus({ preventScroll: true })
    section.scrollIntoView({ behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth', block: 'start' })
  })
}
const originalExpanded = ref(false)
const originalDialog = ref(null)
useModalFocus({ element: originalDialog, isOpen: () => originalExpanded.value, initialFocus: () => originalDialog.value?.querySelector('button'), onClose: () => { originalExpanded.value = false } })
const locatedBox = ref(null)
const locatedField = ref('')
const previewImage = ref(null)
let previewResizeObserver = null
function updatePreviewSize() {
  const image = previewImage.value
  if (!image?.complete || !image.naturalWidth) return
  previewDimensions.width = image.naturalWidth
  previewDimensions.height = image.naturalHeight
  previewRenderedDimensions.width = image.clientWidth
  previewRenderedDimensions.height = image.clientHeight
}
watch(previewImage, image => {
  previewResizeObserver?.disconnect()
  if (!image) return
  previewResizeObserver = new ResizeObserver(updatePreviewSize)
  previewResizeObserver.observe(image)
  updatePreviewSize()
}, { flush: 'post' })
const previewDimensions = reactive({ width: 0, height: 0 })
const previewRenderedDimensions = reactive({ width: 0, height: 0 })
const boxStyle = computed(() => {
  const box = locatedBox.value?.bounding_box
  if (!box || locatedBox.value.page_number !== 1) return null
  const pages = extraction.value?.page_quality || state.reviewTask?.page_quality || []
  const page = pages.find((item) => item.page_number === locatedBox.value.page_number)
  if (!page || page.width !== previewDimensions.width || page.height !== previewDimensions.height) return null
  return containedBoxStyle(box, previewDimensions, previewRenderedDimensions)
})
function locateEvidence(item) {
  workbenchPanel.value = 'original'
  locatedField.value = ''
  locatedBox.value = item
  jumpToSection('invoice-original')
}
const originalPreview = reactive({ documentId: '', url: '', mimeType: '', loading: false, error: '' })
const reviewValues = reactive({})
const reviewReasons = reactive({})
const reviewActions = reactive({})
const reviewNulls = reactive({})
const reviewFieldErrors = reactive({})
const bindingSelections = reactive({})
const bindingReasons = reactive({})
const bindingAssociations = reactive({})
function selectedBindingValue(binding) {
  return selectedReviewAssociation(binding, bindingSelections[binding.evidence_id], bindingAssociations[binding.evidence_id])
}
function useSelectedBindingValue(binding) {
  const selected = selectedBindingValue(binding)
  const field = selected && reviewFields.value.find(field => field.field_path === selected.fieldPath)
  if (!canSubmitReview.value || !selected || !field) return
  reviewActions[selected.fieldPath] = field.current_value !== null && field.current_value !== undefined
    && String(field.current_value) === selected.value ? 'confirm_correct' : 'correct'
  applyReviewValueCandidate(selected.fieldPath, selected.value, reviewValues, reviewNulls)
  clearReviewError(reviewTarget('field', selected.fieldPath))
  locatedBox.value = { page_number: selected.page, bounding_box: selected.box }
  nextTick(() => focusReviewTarget(reviewTarget('field', selected.fieldPath), key => reviewTargets.get(key)))
  notices.success('已填入人工修正草稿', '已保留所选标签和值框；请核对修正值并填写审核与映射原因后提交。')
}
const reviewBindingFilter = ref('')
const reviewBindingsDetails = ref(null)
const visibleReviewBindings = computed(() => reviewBindingFilter.value
  ? reviewBindingsForField(reviewBindings.value, reviewBindingFilter.value) : reviewBindings.value)
function presentReviewField(field) {
  return fieldPresentation(field, { bindings: reviewBindings.value, evidence: reviewEvidence.value, fields: reviewFields.value })
}
function presentTextReview(field) {
  return textReviewPresentation(state.reviewTask?.current_evidence_reviews, field.field_path)
}
function locateField(path) {
  locatedField.value = path
  locatedBox.value = fieldLocation(reviewBindings.value, path)
}
function focusResultField(path) {
  workbenchPanel.value = 'original'
  locatedField.value = path
  locatedBox.value = resultLocations.value[path] || null
  jumpToSection('invoice-original')
}
async function openReviewBindings(path) {
  workbenchPanel.value = 'fields'
  reviewBindingFilter.value = path
  if (reviewBindingsDetails.value) reviewBindingsDetails.value.open = true
  await nextTick()
  const first = visibleReviewBindings.value[0]
  if (first) focusReviewTarget(reviewTarget('binding', first.evidence_id), key => reviewTargets.get(key))
}
function returnToReviewField() {
  const path = reviewBindingFilter.value
  if (path) focusReviewTarget(reviewTarget('field', path), key => reviewTargets.get(key))
}
const confirmationSnapshot = ref(null)
let preserveUncertainDraft = false
const reviewNow = ref(Date.now())
let leaseClockTimer = null
watch(() => state.run?.run_id, () => {
  confirmationSnapshot.value = null; reviewBindingFilter.value = ''
  workbenchPanel.value = 'fields'; allFieldsOpen.value = false
})
const reviewTargets = new Map()
let stopped = false
let pageActive = true
let runGeneration = 0
let previewGeneration = 0
let previewAbort = null
const recentRunKey = 'invoice-intelligence-recent-run-id'
const pendingExtractKey = 'invoice-intelligence-pending-extract'
function savePendingExtract(value) {
  state.pendingExtract = value
  try {
    if (value) sessionStorage.setItem(pendingExtractKey, JSON.stringify(value))
    else sessionStorage.removeItem(pendingExtractKey)
  } catch {}
}
function rememberRun(runId) {
  runQuery.value = runId
  if (state.pendingExtract?.documentId === state.run?.document_id) savePendingExtract(null)
  try { sessionStorage.setItem(recentRunKey, runId) } catch {}
}
function clearOriginalPreview() {
  locatedBox.value = null
  locatedField.value = ''
  previewDimensions.width = 0
  previewDimensions.height = 0
  previewRenderedDimensions.width = 0
  previewRenderedDimensions.height = 0
  previewGeneration++
  previewAbort?.abort()
  previewAbort = null
  if (originalPreview.url) URL.revokeObjectURL(originalPreview.url)
  Object.assign(originalPreview, { documentId: '', url: '', mimeType: '', loading: false, error: '' })
  originalExpanded.value = false
}
function previewSelectedFile(file) {
  clearOriginalPreview()
  originalPreview.mimeType = file.type
  originalPreview.url = URL.createObjectURL(file)
}
async function loadOriginalPreview(documentId) {
  if (!documentId || (originalPreview.documentId === documentId && (originalPreview.url || originalPreview.loading))) return
  clearOriginalPreview()
  const generation = previewGeneration
  const controller = new AbortController()
  previewAbort = controller
  originalPreview.documentId = documentId
  originalPreview.loading = true
  try {
    const blob = await invoiceApi.documentPreview(documentId, controller.signal)
    if (stopped || generation !== previewGeneration) return
    if (!['image/png', 'image/jpeg', 'image/webp', 'application/pdf'].includes(blob.type)) {
      originalPreview.error = '原件格式暂不支持页面预览。'
      return
    }
    originalPreview.mimeType = blob.type
    originalPreview.url = URL.createObjectURL(blob)
  } catch (error) {
    if (!stopped && generation === previewGeneration) originalPreview.error = errorFeedback(error).message
  } finally {
    if (generation === previewGeneration) {
      originalPreview.loading = false
      previewAbort = null
    }
  }
}
async function loadRecentRuns() {
  recentRunsLoading.value = true
  recentRunsError.value = ''
  try { recentRuns.value = await invoiceApi.recentRuns() }
  catch (error) { recentRunsError.value = errorFeedback(error).message }
  finally { recentRunsLoading.value = false }
}
function selectRecentRun(runId) {
  task.changeObject(() => { runQuery.value = runId; void loadRun() })
}
function queryRun() {
  if (state.reviewOutcomeUncertain && runQuery.value.trim() === state.run?.run_id) {
    void queryUncertainReview()
    return
  }
  task.changeObject(() => { void loadRun() })
}
function openAliasAnnotations() {
  if (!state.run) return
  sessionStorage.setItem('invoice-intelligence-alias-run-id', state.run.run_id)
  emit('navigate', 'alias-annotations')
}

const reviewFields = computed(() => actionableReviewFields(state.reviewTask?.request).slice().sort((left, right) => {
  const priority = field => fieldPresentation(field).status === 'conflicting' ? 0
    : field.current_value !== null ? 1 : 2
  return priority(left) - priority(right)
}))
const selectedEmptyFields = ref([])
const emptyReviewFields = computed(() => reviewFields.value.filter(field =>
  field.current_value === null && field.triggered_rules?.includes('field_presence')
  && field.triggered_rules.every(rule => rule === 'field_presence')
  && field.primary_blocker !== 'value_unreadable_unconfirmed'
  && presentReviewField(field).status !== 'conflicting' && !reviewActions[field.field_path]))
const amountPaths = ['invoice_total_amount', 'invoice_total_tax_amount', 'invoice_total_tax_price']
const reviewAmounts = computed(() => amountPaths.map(path => ({
  path, value: state.reviewTask?.current_invoice?.[path],
  pending: reviewFields.value.some(field => field.field_path === path),
})))
function prepareEmptyConfirmations() {
  if (!canSubmitReview.value || state.loading) return
  const selected = new Set(selectedEmptyFields.value)
  for (const field of emptyReviewFields.value) {
    if (!selected.has(field.field_path)) continue
    reviewActions[field.field_path] = 'confirm_correct'
    clearReviewError(reviewTarget('field', field.field_path))
  }
  selectedEmptyFields.value = []
  confirmationSnapshot.value = null
  notices.warning('已填入空值确认草稿', '尚未提交；请逐项核对，最后仍需确认审核快照。')
}
const reviewNotices = computed(() => reviewDocumentNotices(state.reviewTask?.request))
const reviewBindings = computed(() => state.reviewTask?.request?.field_bindings || [])
const reviewEvidence = computed(() => state.reviewTask?.request?.evidence_sources || [])
const extraction = computed(() => state.result?.result || null)
const displayedInvoice = computed(() => extraction.value?.invoice || state.reviewTask?.current_invoice || null)
const processingRun = computed(() => state.loading || ['received', 'processing'].includes(state.run?.status))
const evidence = computed(() => extraction.value?.field_evidence || [])
const fieldBindingEvidence = computed(() => extraction.value?.field_binding_evidence || [])
const resultLocations = computed(() => Object.fromEntries(Object.keys(INVOICE_FIELDS)
  .map(path => [path, fieldLocation(isReview.value ? reviewBindings.value : fieldBindingEvidence.value, path)])
  .filter(([, location]) => location)))
const reviewDecisionCount = computed(() => reviewFields.value.filter(field => reviewActions[field.field_path]).length)
const ocrComparisons = computed(() => extraction.value?.ocr_comparisons || [])
const fieldPresence = computed(() => flattenInvoice(displayedInvoice.value))
const isReview = computed(() => state.run?.status === 'pending_review' && state.reviewTask)
const reviewLeaseActive = computed(() => reviewLeaseUsable(state.reviewTask, state.leaseToken, reviewNow.value))
const canSubmitReview = computed(() => isReview.value && reviewLeaseActive.value && !state.reviewSubmitting && !state.reviewOutcomeUncertain && !recoverableReview.value && (reviewFields.value.length || reviewBindings.value.length))
const canReclaimReview = computed(() => state.reviewTask?.status === 'claimed'
  && state.reviewTask.lease_expires_at && new Date(state.reviewTask.lease_expires_at).getTime() <= Date.now())
const memoryAssist = computed(() => {
  const bindings = fieldBindingEvidence.value
  const normalizedLabels = bindings.filter((item) => item.observed_label && item.normalized_label && item.observed_label !== item.normalized_label)
  const valueSignals = evidence.value.filter((item) => item.candidate_values?.length > 1 || item.validation_signals?.length)
  const corroborated = ocrComparisons.value.filter((item) => ['corroborated', 'consistent'].includes(item.outcome))
  const attention = [
    ...bindings.filter((item) => item.binding_decision?.requires_review),
    ...ocrComparisons.value.filter((item) => item.review_required),
    ...evidence.value.filter((item) => item.ambiguous),
  ]
  return {
    bindings,
    normalizedLabels,
    valueSignals,
    corroborated,
    attention,
    hasEvidence: Boolean(bindings.length || normalizedLabels.length || valueSignals.length || corroborated.length || attention.length),
  }
})
const stages = computed(() => {
  const done = ['pending_review', 'completed'].includes(state.run?.status)
  const hasOcr = Boolean(extraction.value?.ocr_observations?.length || extraction.value?.raw_ocr_observations?.length || state.reviewTask?.request?.evidence_sources?.some((item) => item.source_type?.includes('ocr')))
  const hasBinding = Boolean(extraction.value?.field_binding_evidence?.length || reviewBindings.value.length)
  return [
    { label: '视觉识别', state: !state.run ? 'idle' : state.run.status === 'processing' ? 'active' : done ? 'done' : state.run.status },
    { label: '文字识别', state: hasOcr ? 'done' : done ? 'not_reported' : state.run ? 'waiting' : 'idle' },
    { label: '字段绑定', state: hasBinding ? (reviewBindings.value.length ? 'review_required' : 'done') : done ? 'not_reported' : state.run ? 'waiting' : 'idle' },
    { label: '当前证据', state: memoryAssist.value.hasEvidence ? (memoryAssist.value.attention.length ? 'review_required' : 'done') : done ? 'not_reported' : state.run ? 'waiting' : 'idle' },
  ]
})

function flattenInvoice(value, prefix = '') {
  if (!value || typeof value !== 'object') return []
  if (Array.isArray(value)) {
    if (!value.length) return prefix ? [{ path: prefix, present: false }] : []
    return value.flatMap((item, index) => {
      const path = prefix ? `${prefix}.${index}` : String(index)
      return item && typeof item === 'object'
        ? flattenInvoice(item, path)
        : [{ path, present: item !== null && item !== '', value: item }]
    })
  }
  return Object.entries(value).flatMap(([key, item]) => {
    const path = prefix ? `${prefix}.${key}` : key
    if (item && typeof item === 'object') return flattenInvoice(item, path)
    return [{ path, present: item !== null && item !== '', value: item }]
  })
}
function clearMap(map) { Object.keys(map).forEach((key) => delete map[key]) }
function fieldKey(field) { return field.field_path || 'document' }
function reviewTarget(type, key) { return `${type}:${key}` }
function controlId(type, key, suffix) { return `review-${type}-${String(key).replace(/[^a-zA-Z0-9_-]/g, '-')}-${suffix}` }
function setReviewTarget(key, element) { if (element) reviewTargets.set(key, element); else reviewTargets.delete(key) }
function clearReviewError(key) {
  delete reviewFieldErrors[key]
  if (!Object.keys(reviewFieldErrors).length) state.reviewError = ''
}
function onReviewActionChange(key) {
  if (reviewActions[key] !== 'correct') reviewNulls[key] = false
  clearReviewError(reviewTarget('field', key))
}
function showReviewError(message, target = null, fieldErrors = {}) {
  clearMap(reviewFieldErrors)
  Object.entries(fieldErrors).forEach(([fieldPath, text]) => {
    reviewFieldErrors[reviewTarget('field', fieldPath)] = text
  })
  if (target && !Object.keys(reviewFieldErrors).length) reviewFieldErrors[target] = message
  state.reviewError = message
  const firstTarget = target || Object.keys(reviewFieldErrors)[0]
  if (firstTarget) workbenchPanel.value = 'fields'
  if (firstTarget) nextTick(() => {
    if (Object.keys(reviewFieldErrors).length > 1) errorSummary.value?.focus()
    else focusInvalidReview(firstTarget)
  })
}
function onFile(event) {
  if (state.pendingExtract || state.loading || state.reviewClaiming) return
  const file = event.target?.files?.[0] || event.dataTransfer?.files?.[0]
  if (!file) return
  if (!['image/png', 'image/jpeg', 'image/webp', 'application/pdf'].includes(file.type)) {
    state.error = '仅支持 PNG、JPG、WEBP 和 PDF'
    notices.warning('文件格式不支持', '请选择 PNG、JPG、WEBP 图片或 PDF 文件。')
    return
  }
  const applyFile = () => {
    runGeneration++
    clearReviewState()
    previewSelectedFile(file)
    Object.assign(state, {
      file, document: null, run: null, result: null,
      error: '', activity: '文件已就绪',
    })
  }
  if (state.run || state.file) task.changeObject(applyFile)
  else applyFile()
}
function clearFile() {
  state.file = null
  clearOriginalPreview()
  if (inputRef.value) inputRef.value.value = ''
}
function abandonPendingExtract() {
  savePendingExtract(null)
  state.document = null
  clearOriginalPreview()
  state.activity = '已放弃恢复信息；重新上传可能创建新任务'
}
function shouldRefreshExtractionBinding(error) {
  const message = error?.payload?.message
  return error?.status === 409 && [
    'Accuracy publication source not qualified',
    'Accuracy publication active versions changed',
  ].includes(message)
}
function delay(ms) { return new Promise((resolve) => setTimeout(resolve, ms)) }
async function pollRun(runId, generation, shouldClaim = false) {
  while (!stopped && generation === runGeneration) {
    if (!pageActive || extractionMode.value !== 'single' || document.hidden) {
      await delay(1200)
      continue
    }
    let run
    try { run = await invoiceApi.run(runId) }
    catch (error) {
      if (generation !== runGeneration || stopped) return
      if (![0, 503].includes(error.status)) throw error
      state.activity = '暂时无法读取运行状态，正在重试；运行编号已保留'
      await delay(3000)
      continue
    }
    if (generation !== runGeneration || stopped) return
    state.run = run
    if (state.run.status === 'pending_review') {
      await loadReviewTask(shouldClaim)
      if (generation !== runGeneration || stopped) return
      state.activity = '当前证据需要人工确认'
      return
    }
    if (state.run.status === 'completed') {
      await loadCompletedResult(runId, generation)
      return
    }
    if (state.run.status === 'failed') {
      state.activity = state.run.failure_message || '处理流程失败'
      return
    }
    if (!['received', 'processing'].includes(state.run.status)) {
      state.activity = '后端返回了暂不支持的运行状态，请按 run_id 重新读取'
      return
    }
    state.activity = state.run.status === 'received' ? '已接收，等待处理...' : '正在处理发票...'
    await delay(1200)
  }
}
async function loadCompletedResult(runId, generation) {
  try {
    const result = await invoiceApi.result(runId)
    if (generation !== runGeneration || stopped) return
    state.result = result
    state.activity = state.run.memory_status === 'failed_retryable' ? '提取完成；记忆任务等待后台恢复' : '提取完成'
  } catch (error) {
    if (generation !== runGeneration || stopped) return
    state.error = errorFeedback(error).message
    state.activity = '提取已完成，结果暂不可读取；请按运行编号重试'
  }
}
async function start() {
  if ((!state.file && !state.pendingExtract) || state.loading) return
  state.loading = true; state.error = ''; state.activity = '上传并校验文件...'
  let generation = null
  let bindingRefreshRetried = false
  try {
    if (!state.pendingExtract) {
      state.document = await invoiceApi.upload(state.file)
      task.saved()
      savePendingExtract({ documentId: state.document.document_id, idempotencyKey: crypto.randomUUID() })
      void loadOriginalPreview(state.document.document_id)
    }
    state.activity = '已登记文件，启动确定性处理流程...'
    state.run = await invoiceApi.extract(state.pendingExtract.documentId, state.pendingExtract.idempotencyKey)
    task.go('extract')
    void loadOriginalPreview(state.run.document_id)
    rememberRun(state.run.run_id)
    recentRuns.value = [state.run, ...recentRuns.value.filter((item) => item.run_id !== state.run.run_id)]
    void loadRecentRuns()
    generation = ++runGeneration
    state.result = null
    clearReviewState()
    await pollRun(state.run.run_id, generation, true)
    if (generation !== runGeneration || stopped) return
    if (state.run?.status === 'completed' && state.result) {
      task.go('result')
      notices.success('发票处理已完成', state.run.memory_status === 'failed_retryable'
        ? '发票结果已保存；记忆任务将由后台恢复，不影响当前业务结果。'
        : '发票结果已保存，可以查看完整字段与证据。')
    } else if (state.run?.status === 'pending_review') {
      task.go('review')
      notices.warning('需要人工确认', '当前图片证据不足或存在字段冲突，请完成页面中的审核项。', { duration: 8000 })
    } else if (state.run?.status === 'failed') {
      notices.error('发票处理失败', '业务流程未完成，请根据页面提示检查文件或稍后重试。')
    } else if (state.run?.status === 'completed') {
      notices.warning('提取已完成', '结果暂不可读取，请按运行编号重新查询。')
    }
  } catch (error) {
    if (!bindingRefreshRetried && state.pendingExtract && shouldRefreshExtractionBinding(error)) {
      bindingRefreshRetried = true
      savePendingExtract({
        documentId: state.pendingExtract.documentId,
        idempotencyKey: crypto.randomUUID(),
      })
      state.error = ''
      state.activity = '正式记忆版本已变化，正在使用最新配置重新登记提取...'
      try {
        state.run = await invoiceApi.extract(
          state.pendingExtract.documentId,
          state.pendingExtract.idempotencyKey,
        )
        void loadOriginalPreview(state.run.document_id)
        rememberRun(state.run.run_id)
        recentRuns.value = [state.run, ...recentRuns.value.filter((item) => item.run_id !== state.run.run_id)]
        void loadRecentRuns()
        generation = ++runGeneration
        state.result = null
        clearReviewState()
        await pollRun(state.run.run_id, generation, true)
        if (generation !== runGeneration || stopped) return
        state.activity = state.run?.status === 'pending_review'
          ? '当前证据需要人工确认'
          : state.run?.status === 'completed' ? '提取已完成' : state.run?.failure_message || '提取流程已结束'
        return
      } catch (retryError) {
        error = retryError
      }
    }
    if (generation !== null && generation !== runGeneration) return
    state.error = errorFeedback(error).message
    state.activity = state.pendingExtract ? '提取请求状态未知，可使用原请求安全重试' : '请求失败，可重试'
    notices.error('发票处理未完成', state.error)
  }
  finally { if (generation === null || generation === runGeneration) state.loading = false }
}
async function loadRun() {
  if (!runQuery.value.trim() || state.reviewSubmitting || state.reviewClaiming || (state.loading && !state.run?.run_id)) return
  state.loading = true; state.error = ''
  const generation = ++runGeneration
  const runId = runQuery.value.trim()
  clearOriginalPreview()
  state.run = null
  state.result = null
  clearReviewState()
  try {
    const run = await invoiceApi.run(runId)
    if (generation !== runGeneration || stopped) return
    state.run = run
    void loadOriginalPreview(run.document_id)
    rememberRun(state.run.run_id)
    if (state.run.status === 'completed') await loadCompletedResult(runId, generation)
    if (generation !== runGeneration || stopped) return
    if (state.run.status === 'pending_review') await loadReviewTask(false)
    if (generation !== runGeneration || stopped) return
    if (state.run.status === 'failed') state.activity = state.run.failure_message || '处理流程失败'
    else if (state.run.status !== 'completed') state.activity = '已读取后端运行状态'
    if (['received', 'processing'].includes(state.run.status)) {
      void pollRun(runId, generation).catch((error) => { if (generation === runGeneration) state.error = errorFeedback(error).message })
    }
  } catch (error) { if (generation === runGeneration) state.error = errorFeedback(error).message }
  finally { if (generation === runGeneration) state.loading = false }
}
function clearReviewState() {
  state.reviewTask = null
  state.leaseToken = null
  state.readOnlyReviewReason = ''
  state.reviewOutcomeUncertain = false
  state.reviewClaiming = false
  preserveUncertainDraft = false
  selectedEmptyFields.value = []
  ;[reviewValues, reviewReasons, reviewActions, reviewNulls, reviewFieldErrors, bindingSelections, bindingReasons, bindingAssociations].forEach(clearMap)
}
async function loadReviewTask(shouldClaim) {
  const identifier = state.run?.run_id
  const generation = runGeneration
  if (!identifier) return
  const task = await invoiceApi.review(identifier)
  if (generation !== runGeneration || state.run?.run_id !== identifier || stopped) return
  const ownedLease = state.leaseToken && state.reviewTask?.review_id === task.review_id
    && state.reviewTask.revision === task.revision && task.status === 'claimed'
    && new Date(task.lease_expires_at).getTime() > Date.now()
  state.reviewTask = task
  if (!ownedLease) state.leaseToken = null
  state.readOnlyReviewReason = ''
  if (!ownedLease) hydrateReview()
  if (!shouldClaim) {
    if (task.status === 'claimed' && !ownedLease) state.readOnlyReviewReason = task.can_resume
      ? '当前账号已领取此任务；点击“继续审核”重新取得租约。旧页面将失去提交权限。'
      : canReclaimReview.value ? '审核租约已到期，可重新领取。' : '该任务由其他审核人领取，当前页面只读。'
    else if (['submitted', 'cancelled'].includes(task.status)) state.readOnlyReviewReason = `审核任务已${task.status === 'submitted' ? '提交' : '取消'}，不能重复提交审核决定。`
    return
  }
  if (!['pending_review', 'expired'].includes(task.status) && !canReclaimReview.value) {
    if (task.status === 'claimed' && !ownedLease) state.readOnlyReviewReason = task.can_resume
      ? '点击“继续审核”重新取得租约。' : '该任务由其他审核人领取，当前页面只读。'
    else if (['submitted', 'cancelled'].includes(task.status)) state.readOnlyReviewReason = '审核任务已完成，不能重复提交审核决定。'
    return
  }
  await claimReviewTask()
}
async function claimReviewTask() {
  if (state.reviewOutcomeUncertain || recoverableReview.value || !state.reviewTask || (!['pending_review', 'expired'].includes(state.reviewTask.status) && !canReclaimReview.value) || state.reviewClaiming) return
  state.reviewClaiming = true
  state.readOnlyReviewReason = ''
  const generation = runGeneration
  try {
    const response = await invoiceApi.claimReview(state.reviewTask.review_id, state.reviewTask.revision, 3600)
    if (generation !== runGeneration || state.run?.run_id !== response.task.run_id || stopped) return
    state.reviewTask = response.task
    state.leaseToken = response.lease_token || null
    if (!state.leaseToken) {
      state.readOnlyReviewReason = '后端未返回审核租约，当前页面只读，不能提交。'
      return
    }
    if (!preserveUncertainDraft) hydrateReview()
    else state.reviewFeedback = '已保留此前结果待确认时的草稿；请对照最新任务逐项核对，提交前仍需确认最新快照。'
    state.activity = '审核任务已领取，可提交审核决定'
  } catch (error) {
    if (generation !== runGeneration || stopped) return
    if (error.status === 409) {
      clearReviewState()
      await reloadReviewAfterConflict()
      return
    }
    state.readOnlyReviewReason = error.message
    throw error
  } finally {
    if (generation === runGeneration) state.reviewClaiming = false
  }
}
async function resumeReviewTask() {
  if (state.reviewOutcomeUncertain || recoverableReview.value || !state.reviewTask?.can_resume || state.reviewClaiming) return
  const runId = state.run?.run_id
  const generation = runGeneration
  state.reviewClaiming = true
  try {
    const response = await invoiceApi.resumeReview(state.reviewTask.review_id, state.reviewTask.revision)
    if (generation !== runGeneration || stopped || state.run?.run_id !== runId) return
    state.reviewTask = response.task
    state.leaseToken = response.lease_token
    state.readOnlyReviewReason = ''
    if (preserveUncertainDraft) state.reviewFeedback = '已保留此前草稿；请对照最新任务逐项核对，提交前仍需确认最新快照。'
    state.activity = '审核任务已续领，可继续填写'
  } catch (error) {
    if (generation !== runGeneration || stopped) return
    if (error.status === 409) await reloadReviewAfterConflict()
    else state.readOnlyReviewReason = errorFeedback(error).message
  } finally { if (generation === runGeneration) state.reviewClaiming = false }
}
async function reloadReviewAfterConflict() {
  if (!state.run?.run_id) return
  const runId = state.run.run_id
  const generation = runGeneration
  const run = await invoiceApi.run(runId)
  if (generation !== runGeneration || stopped) return
  state.run = run
  if (state.run.status === 'pending_review') await loadReviewTask(false)
  else if (state.run.status === 'completed') await loadCompletedResult(runId, generation)
  else if (['received', 'processing'].includes(state.run.status)) void pollRun(runId, generation)
  if (generation !== runGeneration || stopped) return
  state.activity = '已读取最新审核状态'
}
function hydrateReview() {
  preserveUncertainDraft = false
  selectedEmptyFields.value = []
  ;[reviewValues, reviewReasons, reviewActions, reviewNulls, reviewFieldErrors, bindingSelections, bindingReasons, bindingAssociations].forEach(clearMap)
  state.reviewError = ''
  state.reviewFeedback = ''
  reviewFields.value.forEach((field) => {
    const key = fieldKey(field)
    reviewValues[key] = ''
    reviewReasons[key] = ''
    reviewActions[key] = ''
    reviewNulls[key] = false
  })
  reviewBindings.value.forEach((item) => { bindingSelections[item.evidence_id] = ''; bindingReasons[item.evidence_id] = '' })
}
async function queryUncertainReview() {
  if (!state.reviewOutcomeUncertain || state.loading || !state.run) return
  const runId = state.run.run_id
  const generation = runGeneration
  state.loading = true
  state.reviewError = ''
  try {
    const run = await invoiceApi.run(runId)
    if (stopped || generation !== runGeneration) return
    state.run = run
    reviewRecoveryRead.value = { run: { run_id: run.run_id, status: run.status } }
    if (run.status === 'completed') {
      await loadCompletedResult(runId, generation)
      if (stopped || generation !== runGeneration) return
      state.leaseToken = null
      state.reviewFeedback = '当前业务已完成；这不证明原提交由本次请求完成，请核对结果后解除保护。'
    } else if (run.status === 'pending_review') {
      const latest = await invoiceApi.review(runId)
      if (stopped || generation !== runGeneration) return
      state.reviewTask = latest
      reviewRecoveryRead.value = { run: { run_id: run.run_id, status: run.status },
        task: { review_id: latest.review_id, revision: latest.revision, status: latest.status } }
      preserveUncertainDraft = true
      state.leaseToken = null
      if (latest.status === 'submitted') {
        state.reviewFeedback = '服务端审核任务已提交，业务处理尚未完成；请稍后查询原任务，不要重发审核。'
      } else {
        state.readOnlyReviewReason = latest.status === 'cancelled'
          ? '服务端审核任务已取消，当前不能提交；草稿保留供核对。'
          : '已读取当前审核状态；不会据此认定原提交成功。草稿保留，状态未变化时仍禁止重发。'
      }
    } else if (run.status === 'failed') {
      state.leaseToken = null
      state.reviewFeedback = '当前运行已失败；请核对失败状态，这不证明原审核请求已保存。'
    } else {
      state.reviewFeedback = '服务端结果仍待确认；可稍后再次查询，当前不会自动重发审核。'
    }
  } catch (error) {
    if (!stopped && generation === runGeneration) state.reviewError = errorFeedback(error).message
  } finally { if (generation === runGeneration) state.loading = false }
}
function acknowledgeReviewRecovery() {
  try {
    if (!recoverableReview.value) return
    decisionRecovery.acknowledge(recoverableReview.value, reviewRecoveryRead.value)
    state.reviewOutcomeUncertain = false
    state.leaseToken = null
    confirmationSnapshot.value = null
    state.reviewError = ''
    state.reviewFeedback = '已核对当前状态并解除保护，不代表原提交成功。草稿须对照最新任务重新核对，领取租约后再次确认。'
  } catch (error) { state.reviewError = error.message }
}
async function submitReview(confirmed = false) {
  if (!canSubmitReview.value) {
    if (confirmed === true) {
      confirmationSnapshot.value = null
      state.reviewError = '审核状态或租约已变化，请重新领取并确认'
    }
    return
  }
  state.reviewError = ''; state.reviewFeedback = ''
  clearMap(reviewFieldErrors)
  let payload
  try {
    payload = buildReviewSubmission({
      currentInvoice: state.reviewTask.current_invoice,
      reviewFields: reviewFields.value,
      reviewBindings: reviewBindings.value,
      reviewActions,
      reviewValues,
      reviewReasons,
      bindingSelections,
      bindingReasons,
      bindingAssociations,
      reviewNulls,
    })
  } catch (error) {
    showReviewError(error.message, error.target)
    state.activity = '审核内容尚未满足提交要求'
    notices.warning('审核内容不完整', error.message)
    return
  }
  const confirmationInput = { runId: state.run.run_id, documentId: state.run.document_id,
    task: state.reviewTask, leaseToken: state.leaseToken, correction: payload,
    pageQuality: extraction.value?.page_quality || [] }
  if (confirmed !== true) {
    confirmationSnapshot.value = createReviewConfirmation(confirmationInput)
    return
  }
  if (!reviewConfirmationIsCurrent(confirmationSnapshot.value, confirmationInput)) {
    confirmationSnapshot.value = null
    showReviewError('审核内容或租约已变化，请重新确认提交')
    return
  }
  payload = confirmationSnapshot.value.correction
  const generation = runGeneration
  let accepted = false
  state.loading = true; state.reviewSubmitting = true; state.error = ''; state.activity = '正在提交审核决定...'
  try {
    const envelope = buildReviewSubmissionEnvelope({
        expectedRevision: state.reviewTask.revision,
        leaseToken: state.leaseToken,
        correction: payload,
      })
    const response = await decisionRecovery.run([{ kind: 'review', id: state.reviewTask.review_id, runId: state.run.run_id, revision: state.reviewTask.revision }],
      () => invoiceApi.submitClaimedReview(state.reviewTask.review_id, envelope))
    if (generation !== runGeneration || stopped) return
    accepted = true
    confirmationSnapshot.value = null
    state.run = response.run
    task.saved()
    rememberRun(state.run.run_id)
    state.reviewTask = response.task
    state.leaseToken = null
    clearMap(reviewFieldErrors)
    await pollRun(state.run.run_id, generation, false)
    if (generation !== runGeneration || stopped) return
    if (state.run?.status === 'pending_review') {
      const reason = reviewNotices.value.at(-1)?.reasons?.at(-1)
      state.reviewFeedback = reason
        ? `审核已提交，但后端仍要求处理：${localizedText(reason)}`
        : '审核已提交，但仍有未解决项。请检查当前审核字段后再次提交。'
      state.activity = '审核已接收，仍需处理未解决项'
      notices.warning('审核已保存，仍有待确认项', state.reviewFeedback, { duration: 9000 })
    } else if (state.run?.status === 'completed' && state.result) {
      notices.success('审核结果已保存', '发票业务结果已完成；记忆候选将由独立准入流程处理。', {
        actionLabel: '查看记忆准入',
        onAction: () => emit('navigate', 'admissions'),
      })
    } else if (state.run?.status === 'completed') {
      notices.warning('审核已保存', '业务结果暂不可读取，请按同一运行编号重新查询。')
    }
  } catch (error) {
    if (generation !== runGeneration || stopped) return
    if (accepted || [0, 500, 502, 503, 504].includes(error.status)) {
      confirmationSnapshot.value = null
      state.reviewOutcomeUncertain = true
      state.leaseToken = null
      state.reviewError = accepted
        ? '审核已接收，后续状态暂不可读取。草稿保留，请查询原任务结果，不要重复提交。'
        : '审核结果待确认：服务端可能已经保存。草稿保留，请查询原任务状态，不要重复提交。'
      state.activity = '审核结果待确认'
      notices.warning('审核结果待确认', state.reviewError, { duration: 0 })
      return
    }
    if (error.status === 409) {
      clearReviewState()
      try { await reloadReviewAfterConflict() } catch (refreshError) {
        if (generation === runGeneration && !stopped) state.error = refreshError.message
      }
      if (generation !== runGeneration || stopped) return
      state.reviewError = '审核状态已变化，已停止使用旧租约。请核对最新任务后重新领取。'
      notices.warning('请核对最新审核状态', state.reviewError)
      return
    }
    showReviewError(error.message, null, error.fieldErrors)
    state.activity = '审核提交失败，可修正后重试'
    notices.error('审核提交未完成', error.recovery ? `${error.message}。${error.recovery}` : '审核尚未保存，请修正后重试。')
  }
  finally {
    if (generation === runGeneration) {
      state.reviewSubmitting = false
      state.loading = false
    }
  }
}
function startLeaseClock() {
  reviewNow.value = Date.now()
  if (!leaseClockTimer) leaseClockTimer = setInterval(() => { reviewNow.value = Date.now() }, 1000)
}
onActivated(() => { pageActive = true; startLeaseClock() })
onDeactivated(() => {
  pageActive = false
  clearInterval(leaseClockTimer)
  leaseClockTimer = null
  if (!state.reviewSubmitting) confirmationSnapshot.value = null
})
onMounted(async () => {
  startLeaseClock()
  void loadRecentRuns()
  void invoiceApi.health().then(
    () => { if (!stopped) state.backendOnline = true },
    () => { if (!stopped) state.backendOnline = false },
  )
  if (task.refs.value.batchId) { extractionMode.value = 'batch'; return }
  if (task.refs.value.runId) return
  let pending = null
  try { pending = JSON.parse(sessionStorage.getItem(pendingExtractKey) || 'null') } catch {}
  try {
    if (pending && typeof pending.documentId === 'string' && typeof pending.idempotencyKey === 'string') {
      state.pendingExtract = pending
      state.activity = '已恢复待确认的提取请求，可用原请求继续'
      void loadOriginalPreview(pending.documentId)
      return
    }
    const recentRun = sessionStorage.getItem(recentRunKey)
    if (recentRun && !state.run) { runQuery.value = recentRun; await loadRun() }
  } catch {}
})
onBeforeUnmount(() => { stopped = true; runGeneration++; clearInterval(leaseClockTimer); previewResizeObserver?.disconnect(); clearOriginalPreview() })
const task = useTaskPage('extraction', () => ({
  available: ['upload', ...(state.run || state.pendingExtract || state.loading ? ['extract'] : []), ...(extraction.value || isReview.value ? ['review'] : []), ...(state.run?.status === 'completed' && state.result ? ['result'] : [])],
  refs: { runId: state.run?.run_id || null, documentId: state.run?.document_id || state.document?.document_id || null, batchId: null },
  blocked: !state.run ? '请先选择文件并开始提取，或展开最近任务查询已有运行。' : state.run.status === 'failed' ? '当前运行失败，请核对错误说明；向导不会自动重新提交。' : '',
}), async refs => {
  if (refs.batchId) { extractionMode.value = 'batch'; return }
  if (refs.runId && refs.runId !== state.run?.run_id) { runQuery.value = refs.runId; await loadRun() }
}, () => extractionMode.value === 'single')
</script>

<template>
  <div class="extraction-page">
    <div class="extraction-intro" data-enter>
      <PageHeader eyebrow="发票工作台" title="发票提取，逐项核对。" description="上传原件，提取标准字段；沿着图片证据，确认每一处需要审核的内容。" />
    </div>
    <div class="extraction-tools">
      <div class="extraction-mode" role="group" aria-label="提取模式">
        <button type="button" :aria-pressed="extractionMode === 'single'" @click="extractionMode !== 'single' && task.changeObject(() => { extractionMode = 'single' })"><FileText :size="16" />单张发票</button>
        <button type="button" :aria-pressed="extractionMode === 'batch'" @click="extractionMode !== 'batch' && task.changeObject(() => { extractionMode = 'batch' })"><List :size="16" />多张发票</button>
      </div>
      <span class="service-state" :class="{ online: state.backendOnline }"><i />{{ state.backendOnline ? '应用进程可访问' : '进程状态未读取' }}</span>
    </div>
    <InvoiceBatchWorkbench v-if="extractionMode === 'batch'" @navigate="(view) => emit('navigate', view)" @saved="task.saved" @task-batch="(batchId) => emit('task-batch', batchId)" />
    <template v-if="extractionMode === 'single'">

    <div v-if="state.error" class="alert error global-alert" role="alert"><AlertCircle :size="18" /><span>{{ state.error }}</span><button class="icon-btn" title="关闭" @click="state.error = ''"><X :size="16" /></button></div>
    <div v-if="state.reviewOutcomeUncertain || recoverableReview" class="alert neutral" role="status"><span>{{ state.reviewError || state.reviewFeedback || '审核结果尚未确认，当前禁止再次提交；草稿保留。' }}</span><button type="button" class="secondary-btn" :disabled="state.loading" @click="queryUncertainReview">查询原任务审核结果</button><button v-if="canAcknowledgeReview" type="button" class="secondary-btn" :disabled="state.loading" @click="acknowledgeReviewRecovery">已核对当前审核状态，解除保护</button></div>

    <nav v-if="state.run" class="workbench-sections" aria-label="当前发票操作区域">
      <span><StatusBadge :value="state.run.status" /></span>
      <button type="button" class="secondary-btn" @click="jumpToSection('invoice-results')">查看字段结果</button>
      <button v-if="evidence.length || reviewEvidence.length" type="button" class="secondary-btn" @click="jumpToSection('invoice-evidence')">核对字段证据</button>
      <button v-if="isReview" type="button" class="primary-btn" @click="jumpToSection('invoice-review')">处理 {{ reviewFields.length }} 个待审字段</button>
      <button v-if="state.run.status === 'completed' && nextReviewRun" type="button" class="primary-btn" :disabled="state.loading" @click="selectRecentRun(nextReviewRun.run_id)">处理下一张待审发票</button>
      <button v-if="state.run.status === 'completed'" type="button" class="secondary-btn" @click="openAliasAnnotations">为当前原件标注字段</button>
    </nav>
    <div v-if="originalPreview.url || state.run" class="workbench-panel-switch" role="group" aria-label="工作台阅读视图">
      <button type="button" class="secondary-btn" :aria-pressed="workbenchPanel === 'original'" @click="workbenchPanel = 'original'">原件</button>
      <button type="button" class="secondary-btn" :aria-pressed="workbenchPanel === 'fields'" @click="workbenchPanel = 'fields'">{{ isReview ? '待审字段' : '字段结果' }}</button>
      <button v-if="displayedInvoice" type="button" class="secondary-btn" :aria-pressed="workbenchPanel === 'evidence'" @click="workbenchPanel = 'evidence'">{{ isReview ? '完整字段与证据' : '证据' }}</button>
    </div>
    <div class="workbench-grid" :data-panel="workbenchPanel" :class="{ 'has-document': originalPreview.documentId || originalPreview.url }">
      <section v-show="task.show('upload', 'extract')" class="surface upload-surface">
        <input ref="inputRef" hidden type="file" accept="image/png,image/jpeg,image/webp,application/pdf" @change="onFile" />
        <ExtractionDocumentBar
          :file="state.file"
          :has-document="Boolean(originalPreview.documentId || originalPreview.url)"
          :mime-type="originalPreview.mimeType"
          :busy="state.loading"
          :pending="Boolean(state.pendingExtract)"
          @choose="inputRef?.click()"
          @drop="onFile"
          @remove="clearFile"
          @start="start"
        />
        <p v-if="state.pendingExtract" class="context-note">文件已登记。继续时会复用原提取请求，不会创建第二个任务。<button class="secondary-btn" type="button" @click="abandonPendingExtract"><X :size="14" />放弃恢复</button></p>
        <details class="document-history">
          <summary>查询与最近任务</summary>
        <div class="lookup"><label>按 run_id 查询<input v-model="runQuery" placeholder="run_..." @keyup.enter="queryRun" /></label><button class="icon-btn" title="查询运行" :disabled="state.reviewSubmitting || state.reviewClaiming || (state.loading && !state.run?.run_id)" @click="queryRun"><Search :size="17" /></button></div>
        <div class="recent-ids"><div class="recent-ids-head"><strong>我的最近 Run</strong><button class="icon-btn" type="button" title="刷新最近 Run" :disabled="recentRunsLoading" @click="loadRecentRuns"><RefreshCw :size="15" /></button></div><p v-if="recentRunsError" role="alert">{{ recentRunsError }}</p><p v-else-if="recentRunsLoading && !recentRuns.length">正在加载...</p><p v-else-if="!recentRuns.length">暂无可查询的 Run</p><ul v-else><li v-for="item in recentRuns" :key="item.run_id"><button type="button" :disabled="state.reviewSubmitting || (state.loading && !state.run?.run_id)" @click="selectRecentRun(item.run_id)"><code>{{ item.run_id }}</code><small>{{ new Date(item.created_at).toLocaleString('zh-CN') }}</small><StatusBadge :value="item.status" /></button></li></ul></div>
        <details v-if="state.run" class="technical-details">
          <summary>查看运行与恢复详情</summary>
          <dl class="meta-list">
            <div><dt>运行编号</dt><dd>{{ state.run.run_id }}</dd></div>
            <div><dt>校验结果</dt><dd><StatusBadge v-if="state.run.validation_route" :value="state.run.validation_route" /><span v-else>未报告</span></dd></div>
            <div><dt>记忆状态</dt><dd><StatusBadge v-if="state.run.memory_status" :value="state.run.memory_status" /><span v-else>未创建</span></dd></div>
            <div v-if="state.run.memory_error_code"><dt>恢复错误码</dt><dd>{{ state.run.memory_error_code }}</dd></div>
            <div><dt>技术状态</dt><dd>{{ state.run.status || '未报告' }}</dd></div>
          </dl>
        </details>
        <button v-if="state.run" class="secondary-btn" type="button" @click="openAliasAnnotations">标注当前原件字段名</button>
        </details>
      </section>
      <section class="stage-strip" aria-label="当前运行状态">
        <div v-for="item in stages" :key="item.label" class="stage-cell"><span>{{ item.label }}</span><StatusBadge :value="item.state" /></div>
        <div class="stage-note" role="status"><LoaderCircle v-if="processingRun" class="spin" :size="18" /><FileText v-else :size="18" /><span>{{ state.activity }}</span></div>
        <p v-if="remoteFailureHint(state.run)" class="alert error" role="alert">{{ remoteFailureHint(state.run) }}</p>
      </section>
        <section id="invoice-original" class="surface original-preview" aria-label="当前发票原件" tabindex="-1">
          <header class="original-preview-head"><div><span>当前原件</span><strong>{{ originalPreview.mimeType === 'application/pdf' ? 'PDF 文档' : '发票图片' }}{{ originalPreview.documentId ? '' : ' · 待上传' }}</strong></div><button v-if="originalPreview.url" class="icon-btn" type="button" title="放大查看原件" aria-label="放大查看原件" @click="originalExpanded = true"><Expand :size="17" /></button></header>
          <p v-if="originalPreview.loading" role="status">正在读取原件...</p>
          <p v-else-if="originalPreview.error" class="alert error" role="alert">{{ originalPreview.error }} <button type="button" class="secondary-btn" @click="loadOriginalPreview(originalPreview.documentId)"><RefreshCw :size="15" />重试</button></p>
          <div v-else-if="!originalPreview.url" class="extraction-empty preview-empty"><FileImage :size="36" aria-hidden="true" /><strong>选择文件后在此查看原件</strong><p>保留原件比例，对照字段和值框逐项核对。</p></div>
          <div v-else-if="originalPreview.url && originalPreview.mimeType.startsWith('image/')" style="position:relative;line-height:0">
            <img ref="previewImage" class="original-preview-image" :src="originalPreview.url" alt="当前提取发票的原件" @load="updatePreviewSize" />
            <div v-if="boxStyle" :style="{ ...boxStyle, position:'absolute', border:'2px solid #d43f3a', background:'rgba(212,63,58,.12)', pointerEvents:'none' }"></div>
          </div>
          <iframe v-else-if="originalPreview.url" class="original-preview-pdf" :src="originalPreview.url" title="当前提取发票 PDF 原件" referrerpolicy="no-referrer"></iframe>
          <div v-if="locatedField || locatedBox" class="preview-location" role="status"><Crosshair :size="16" /><span>{{ locatedField ? `当前字段：${INVOICE_FIELDS[locatedField] || locatedField}` : '当前证据位置' }}{{ boxStyle ? ' · 已定位值框' : ' · 请对照原件核对' }}</span><button type="button" class="text-btn" @click="locatedBox = null; locatedField = ''">清除定位</button></div>
          <p v-if="locatedBox && !boxStyle" class="context-note">第 {{ locatedBox.page_number }} 页 · OCR 框 {{ locatedBox.bounding_box?.join(', ') }}；当前预览未验证坐标映射。</p>
        </section>

      <section v-if="!displayedInvoice || isReview" :id="displayedInvoice ? undefined : 'invoice-results'" tabindex="-1" class="surface result-surface" :class="{ 'review-surface': isReview }">
        <header class="section-head"><div><h2>{{ isReview ? '人工审核' : '字段结果与证据' }}</h2><p>{{ isReview ? '对照左侧原件，明确记录本次判断' : '原件与结果，逐项对应' }}</p></div><span v-if="isReview && !reviewLeaseActive" class="status-badge">只读审核</span></header>
        <div v-if="!extraction && !isReview" class="extraction-empty" role="status">
          <div class="empty-document" aria-hidden="true"><LoaderCircle v-if="processingRun" class="spin" :size="32" /><AlertCircle v-else-if="state.run?.status === 'failed'" :size="32" /><FileText v-else :size="32" /><span /><span /><span /></div>
          <strong>{{ processingRun ? '正在读取发票内容' : state.run?.status === 'failed' ? '本次提取未完成' : state.run ? '当前结果暂未就绪' : '提取结果将在这里展开' }}</strong>
          <p>{{ state.loading ? state.activity : state.run ? state.activity : '先选择一份原件，再开始提取。' }}</p>
          <button v-if="state.run?.status === 'failed'" type="button" class="secondary-btn" :disabled="state.loading" @click="loadRun"><RefreshCw :size="16" />重新读取状态</button>
          <div class="empty-field-types" aria-label="提取内容"><span>发票信息</span><span>交易双方</span><span>金额与税额</span></div>
        </div>
        <div v-if="!extraction && !isReview" class="extraction-principle"><ShieldCheck :size="16" aria-hidden="true" /><span>证据不足或字段冲突时，交由人工确认。</span></div>

        <div v-if="isReview" id="invoice-review" tabindex="-1" class="review-zone">
          <ReviewErrorSummary v-if="Object.keys(reviewFieldErrors).length > 1" ref="errorSummary" :errors="reviewFieldErrors" @focus-field="focusInvalidReview" />
          <div class="review-title"><ShieldCheck :size="19" /><div><strong>需要人工审核</strong><span>只有主动选择“明确确认正确”，系统才会记录为已确认正确。</span></div></div>
          <p class="context-note" role="status">{{ reviewFields.length }} 个待审字段 · 已选择 {{ reviewDecisionCount }} 项。冲突优先展示；空值未确认不等于正常缺失，完整18字段可随时展开。</p>
          <details v-if="emptyReviewFields.length" class="review-empty-group">
            <summary>集中核对空值（{{ emptyReviewFields.length }} 项，默认不选中）</summary>
            <p>请逐项对照原件。只有确实未提供或不适用时才勾选；不可读、无法判断或有冲突时不要选择。</p>
            <label v-for="field in emptyReviewFields" :key="field.field_path"><input v-model="selectedEmptyFields" type="checkbox" :value="field.field_path" :disabled="!canSubmitReview || state.loading" />{{ INVOICE_FIELDS[field.field_path] || field.field_path }} · 空值待确认</label>
            <button type="button" class="secondary-btn" :disabled="!canSubmitReview || state.loading || !selectedEmptyFields.length" @click="prepareEmptyConfirmations">将选中项填入空值确认草稿</button>
            <p>此操作不提交、不批准准入，也不会自动处理未选字段；仍需逐项审核并确认提交快照。</p>
          </details>
          <section v-if="reviewFields.some(field => amountPaths.includes(field.field_path))" class="review-amount-group" aria-label="金额联合核对">
            <strong>金额＋税额＝价税合计</strong><p>以下为服务端当前值，不自动推算或代填；修正草稿在对应待审字段中核对。</p>
            <dl><div v-for="amount in reviewAmounts" :key="amount.path"><dt>{{ INVOICE_FIELDS[amount.path] }}</dt><dd>{{ formatFieldValue(amount.path, amount.value) }} <small>{{ amount.pending ? '待审核' : '非本次待审项' }}</small></dd></div></dl>
          </section>
          <p class="trusted-actor-note"><ShieldCheck :size="16" />审核人由后端可信身份上下文确定，页面不能修改。</p>
          <details v-if="reviewEvidence.length" class="technical-details"><summary>查看当前文档的 Vision/OCR 证据</summary>
            <div class="record-list"><article v-for="item in reviewEvidence" :key="`${item.field_path}-${item.source_type}-${item.source_id}`"><header><code>{{ item.field_path }}</code><span>{{ associationEvidenceStatus(item) ? '文字框关联候选' : displayLabel(item.source_type, 'evidence_source') }} · 第 {{ item.page_number || '-' }} 页</span></header><p>候选：{{ item.candidate_values?.length ? item.candidate_values.map(fullText).join('、') : '未报告' }}</p><footer>{{ associationEvidenceStatus(item) || `比对：${localizedText(item.comparison_outcome)}` }} · {{ localizedText(item.reason_codes?.join('、')) }}</footer></article></div>
          </details>
          <article v-for="(notice, index) in reviewNotices" :key="`document-${index}`" class="review-item"><header><strong>{{ notice.triggered_rules?.includes('human_correction_payload') ? '此前提交未通过' : '整份文档' }}</strong></header><p>{{ localizedText(notice.reasons?.join('；') || '请重新提交字段级审核。') }}</p><small v-if="notice.occurrences > 1">相同提示记录 {{ notice.occurrences }} 次，已合并展示。</small></article>
          <p v-if="!reviewFields.length && !reviewBindings.length" class="context-note">当前没有可提交的字段审核项。</p>
          <p v-else-if="!reviewFields.length" class="context-note">当前没有业务字段待审。标签辅助可不处理；若仍有此前提交错误，需要管理员恢复处理，无需重复填写已保存的值审核。</p>
          <article
            v-for="field in reviewFields"
            :key="fieldKey(field)"
            :ref="(element) => setReviewTarget(reviewTarget('field', fieldKey(field)), element)"
            class="review-item"
            :class="{ 'review-item-error': reviewFieldErrors[reviewTarget('field', fieldKey(field))], 'review-item-active': locatedField === fieldKey(field) }"
            @focusin="locateField(fieldKey(field))"
          >
            <header><strong>{{ INVOICE_FIELDS[fieldKey(field)] || fieldKey(field) }}</strong><span class="review-field-heading"><StatusBadge :value="presentReviewField(field).status" /><span class="full-value">{{ formatFieldValue(fieldKey(field), field.current_value) }}</span></span></header>
            <OCRAuxiliaryNote :field-path="fieldKey(field)" :primary-value="field.current_value" :evidence="reviewEvidence" />
            <p class="review-primary-blocker"><strong>{{ presentReviewField(field).blocker }}</strong><span>下一步：{{ presentReviewField(field).next }}</span></p>
            <p v-if="presentTextReview(field)" class="review-primary-blocker"><strong>{{ presentTextReview(field).label }}</strong><span>{{ presentTextReview(field).detail }}</span></p>
            <div class="review-source-actions"><button v-if="reviewBindingsForField(reviewBindings, fieldKey(field)).length" class="secondary-btn" type="button" @click="openReviewBindings(fieldKey(field))"><Crosshair :size="15" />选择标签与值框</button><button v-if="fieldLocation(reviewBindings, fieldKey(field))" class="secondary-btn" type="button" @click="locateField(fieldKey(field)); jumpToSection('invoice-original')"><Crosshair :size="15" />定位原件</button></div>
            <details class="technical-details"><summary>查看评分与完整阻断原因</summary><code>{{ fieldKey(field) }}</code><p>{{ localizedText(field.reasons?.join('；') || '后端要求人工判断') }}</p><p>评分：{{ presentReviewField(field).score }} · 分差：{{ presentReviewField(field).margin }}（评分不是概率）</p></details>
            <div class="review-controls">
              <label :for="controlId('field', fieldKey(field), 'action')">审核决定</label>
              <select
                :id="controlId('field', fieldKey(field), 'action')"
                v-model="reviewActions[fieldKey(field)]"
                :disabled="!canSubmitReview"
                data-review-control
                @change="onReviewActionChange(fieldKey(field))"
              ><option value="" disabled>请选择审核决定</option><option value="confirm_correct">明确确认正确</option><option value="correct">人工修正</option><option value="confirm_incorrect">明确否定</option></select>
              <template v-if="reviewActions[fieldKey(field)] === 'correct'">
                <div class="review-candidate-control"><ReviewValueCandidates :field="field" :evidence="reviewEvidence" :bindings="reviewBindings" :disabled="!canSubmitReview" @choose="applyReviewValueCandidate(fieldKey(field), $event, reviewValues, reviewNulls); clearReviewError(reviewTarget('field', fieldKey(field)))" /></div>
                <label :for="controlId('field', fieldKey(field), 'value')">修正值</label>
                <input
                  :id="controlId('field', fieldKey(field), 'value')"
                  v-model="reviewValues[fieldKey(field)]"
                  data-review-control
                  :type="reviewInputMetadata(fieldKey(field)).type"
                  :step="reviewInputMetadata(fieldKey(field)).type === 'datetime-local' ? 1 : undefined"
                  :placeholder="reviewInputMetadata(fieldKey(field)).hint"
                  :disabled="!canSubmitReview || reviewNulls[fieldKey(field)]"
                  :aria-invalid="Boolean(reviewFieldErrors[reviewTarget('field', fieldKey(field))])"
                  :aria-describedby="reviewFieldErrors[reviewTarget('field', fieldKey(field))] ? controlId('field', fieldKey(field), 'error') : undefined"
                  @input="clearReviewError(reviewTarget('field', fieldKey(field)))"
                />
                <label class="review-null-option"><input v-model="reviewNulls[fieldKey(field)]" type="checkbox" :disabled="!canSubmitReview" @change="clearReviewError(reviewTarget('field', fieldKey(field)))" />设为空</label>
              </template>
              <label :for="controlId('field', fieldKey(field), 'reason')">审核原因</label>
              <input
                :id="controlId('field', fieldKey(field), 'reason')"
                v-model="reviewReasons[fieldKey(field)]"
                :disabled="!canSubmitReview"
                placeholder="修正或否定时必填"
                @input="clearReviewError(reviewTarget('field', fieldKey(field)))"
              />
            </div>
            <p
              v-if="reviewFieldErrors[reviewTarget('field', fieldKey(field))]"
              :id="controlId('field', fieldKey(field), 'error')"
              class="review-field-error"
            >{{ reviewFieldErrors[reviewTarget('field', fieldKey(field))] }}</p>
          </article>
          <details v-if="reviewBindings.length" ref="reviewBindingsDetails" class="review-binding-observations">
          <summary>标签归属辅助证据（可选，{{ reviewBindings.length }}条）</summary>
          <div v-if="reviewBindingFilter" class="review-binding-filter"><strong>{{ INVOICE_FIELDS[reviewBindingFilter] }} · 标签与值框</strong><button type="button" class="secondary-btn" @click="returnToReviewField">返回字段审批</button><button type="button" class="secondary-btn" @click="reviewBindingFilter = ''">查看全部标签</button></div>
          <article
            v-for="binding in visibleReviewBindings"
            :key="binding.evidence_id"
            :ref="(element) => setReviewTarget(reviewTarget('binding', binding.evidence_id), element)"
            class="review-item binding"
            :class="{ 'review-item-error': reviewFieldErrors[reviewTarget('binding', binding.evidence_id)] }"
          >
            <header><strong>{{ bindingDisplayLabel(binding) }}</strong><StatusBadge :value="binding.binding_decision?.status || 'review_required'" /></header>
            <p>原始标签：{{ fullText(binding.observed_label) }}</p>
            <p>标签归属确认（可选）：选择其对应的18字段之一，或标记为非目标字段。</p>
            <p v-if="!binding.semantic_context?.display_label" class="context-note">当前证据未提供已验证的完整语义路径，不按附近文字补拼表头。</p>
            <p class="context-note">{{ fieldBindingFeedback(binding, INVOICE_FIELDS) }}</p>
            <div class="review-controls"><select v-model="bindingSelections[binding.evidence_id]" data-review-control :disabled="!canSubmitReview" @change="delete bindingAssociations[binding.evidence_id]; clearReviewError(reviewTarget('binding', binding.evidence_id))"><option value="">选择标准字段路径</option><option value="__not_invoice_field__">非目标字段（不映射）</option><option v-for="[path, name] in Object.entries(INVOICE_FIELDS)" :key="path" :value="path">{{ name }} · {{ path }}{{ binding.candidate_field_paths?.includes(path) ? '（候选）' : '' }}</option></select><input v-model="bindingReasons[binding.evidence_id]" :disabled="!canSubmitReview" placeholder="字段映射确认原因" @input="clearReviewError(reviewTarget('binding', binding.evidence_id))" /></div>
            <fieldset v-if="binding.association_candidates?.length">
              <legend>当前 OCR 关联候选（可选）</legend>
              <label v-for="(candidate, index) in binding.association_candidates" :key="index" class="evidence-line">
                <input v-model="bindingAssociations[binding.evidence_id]" type="radio" :name="`association-${binding.evidence_id}`" :value="index" :disabled="!canSubmitReview || bindingSelections[binding.evidence_id] !== candidate.field_path" @change="locateEvidence({ page_number: binding.page_number, bounding_box: candidate.value_box })" />
                <span>{{ INVOICE_FIELDS[candidate.field_path] || candidate.field_path }} · {{ candidate.value_text }}</span>
                <button class="icon-btn" type="button" title="定位候选值框" @click.prevent="locateEvidence({ page_number: binding.page_number, bounding_box: candidate.value_box })"><Crosshair :size="15" /></button>
              </label>
            </fieldset>
            <BindingOCRContext v-model="bindingAssociations[binding.evidence_id]" :binding="binding" :disabled="!canSubmitReview || !bindingSelections[binding.evidence_id] || bindingSelections[binding.evidence_id] === '__not_invoice_field__'" @locate="locateEvidence" />
            <div v-if="selectedBindingValue(binding)" class="review-binding-draft">
              <p>已选值：<strong>{{ selectedBindingValue(binding).value }}</strong>。选择框仅记录来源；点击下方按钮可将值填入本次人工修正，提交后才保存。</p>
              <button v-if="reviewFields.some(field => field.field_path === bindingSelections[binding.evidence_id])" type="button" class="secondary-btn" :disabled="!canSubmitReview" @click="useSelectedBindingValue(binding)">填入人工修正草稿</button>
            </div>
            <p v-if="!binding.association_candidates?.length" class="context-note">未记录可选择的当前 OCR 值框；可核对并修正字段值，但不会据此生成已验证框关联。</p>
            <p v-if="reviewFieldErrors[reviewTarget('binding', binding.evidence_id)]" class="review-field-error">{{ reviewFieldErrors[reviewTarget('binding', binding.evidence_id)] }}</p>
          </article>
          </details>
          <div v-if="state.reviewError" class="alert error review-submit-feedback" role="alert" aria-live="assertive"><AlertCircle :size="18" /><span>{{ state.reviewError }}</span></div>
          <div v-if="state.reviewFeedback" class="alert neutral review-submit-feedback" role="status" aria-live="polite"><ShieldCheck :size="18" /><span>{{ state.reviewFeedback }}</span></div>
          <div v-if="state.readOnlyReviewReason" class="alert neutral review-submit-feedback" role="status">
            <AlertCircle :size="18" /><span>{{ state.readOnlyReviewReason }}</span>
          </div>
          <p v-if="state.reviewTask?.status === 'claimed'" class="context-note">领取人：{{ state.reviewTask.assigned_reviewer_id || '未报告' }} · 到期：{{ state.reviewTask.lease_expires_at ? new Date(state.reviewTask.lease_expires_at).toLocaleString('zh-CN') : '未报告' }}</p>
          <footer class="review-submit-toolbar">
          <p class="review-decision-count" role="status">已选择 {{ reviewDecisionCount }} / {{ reviewFields.length }} 项审核决定<span>提交前还会核对修正值、原因与当前租约。</span></p>
          <div class="button-row">
            <button
              v-if="['pending_review', 'expired'].includes(state.reviewTask?.status) || canReclaimReview"
              type="button"
              class="secondary-btn"
              :disabled="state.loading || state.reviewClaiming || state.reviewOutcomeUncertain"
              @click="claimReviewTask"
            ><LoaderCircle v-if="state.reviewClaiming" class="spin" :size="16" /><ShieldCheck v-else :size="16" />{{ state.reviewClaiming ? '正在领取...' : '领取审核任务' }}</button>
            <button v-if="state.reviewTask?.can_resume && !state.leaseToken" type="button" class="secondary-btn" :disabled="state.reviewClaiming || state.loading || state.reviewOutcomeUncertain" @click="resumeReviewTask"><ShieldCheck :size="16" />继续审核</button>
            <button type="button" class="primary-btn grow" :disabled="state.loading || !canSubmitReview" @click="submitReview"><LoaderCircle v-if="state.reviewSubmitting" class="spin" :size="16" /><ShieldCheck v-else :size="16" />{{ state.reviewSubmitting ? '正在提交...' : '提交审核' }}</button>
          </div>
          </footer>
        </div>
      </section>
      <section v-if="displayedInvoice" id="invoice-results" tabindex="-1" class="surface complete-results" :class="{ 'after-review': isReview }">
        <header class="section-head"><div><h2>完整字段结果与证据</h2><p>保留全部18字段，空值与审核状态分别展示</p></div><button v-if="state.run?.status === 'completed'" class="secondary-btn" @click="runDialogOpen = true"><List :size="16" />查看全部字段</button></header>
        <details :open="allFieldsOpen" class="all-fields-overview" @toggle="allFieldsOpen = $event.target.open">
        <summary>展开完整 {{ fieldPresence.length }} 字段（含空值及无需本次审核的字段）</summary>
        <div class="metric-row"><div><span>字段总数</span><strong>{{ fieldPresence.length }}</strong></div><div><span>已识别</span><strong>{{ fieldPresence.filter((item) => item.present).length }}</strong></div><div><span>异常</span><strong>{{ extraction ? extraction.anomalies?.length || 0 : '未报告' }}</strong></div><div><span>字段证据</span><strong>{{ extraction ? evidence.length : reviewEvidence.length }}</strong></div></div>
        <h3 class="subheading">完整字段结果</h3>
        <InvoiceFieldResults :invoice="displayedInvoice" :evidence="evidence" :locations="resultLocations" :active-field="locatedField" :ocr-comparisons="ocrComparisons" :ocr-observations="extraction?.ocr_observations || []" :review-evidence="isReview ? reviewEvidence : []" @locate="focusResultField" />
        </details>
        <section v-if="extraction" class="memory-assist-panel" aria-labelledby="memory-assist-title">
          <header class="memory-assist-head">
            <div><BrainCircuit :size="18" /><div><span>当前图片证据</span><h3 id="memory-assist-title">字段表达与多源判断</h3></div></div>
            <StatusBadge :value="memoryAssist.attention.length ? 'review_required' : memoryAssist.hasEvidence ? 'done' : 'not_reported'" />
          </header>
          <p class="memory-assist-summary">{{ memoryAssist.hasEvidence ? `当前结果包含字段表达或多源证据${memoryAssist.attention.length ? '；仍有内容需要人工确认' : '。'}。这些信号不代表记忆已带来识别收益。` : '当前响应未返回可展示的字段或 OCR 证据。' }}</p>
          <div v-if="memoryAssist.hasEvidence" class="memory-assist-grid">
            <article v-if="memoryAssist.normalizedLabels.length" class="memory-assist-card"><strong>标签规范化</strong><div v-for="item in memoryAssist.normalizedLabels.slice(0, 4)" :key="item.evidence_id" class="memory-assist-line"><span>{{ fullText(item.observed_label) }}</span><b>→</b><code>{{ fullText(item.normalized_label) }}</code></div></article>
            <article v-if="memoryAssist.valueSignals.length" class="memory-assist-card"><strong>候选与校验</strong><div v-for="item in memoryAssist.valueSignals.slice(0, 4)" :key="item.field_path" class="memory-assist-line stacked"><code>{{ item.field_path }}</code><span>{{ localizedText(item.validation_signals?.join(' · ') || `发现 ${item.candidate_values.length} 个候选值`) }}</span></div></article>
            <article v-if="memoryAssist.corroborated.length" class="memory-assist-card"><strong>多源印证</strong><div v-for="item in memoryAssist.corroborated.slice(0, 4)" :key="item.canonical_field_path" class="memory-assist-line stacked"><code>{{ item.canonical_field_path }}</code><span>{{ localizedText(item.reason_codes?.join(' · ') || '视觉与文字识别结果一致') }}</span></div></article>
          </div>
          <div v-if="memoryAssist.attention.length" class="memory-assist-warning"><AlertCircle :size="15" /><span>记忆只提供候选和提醒，当前证据冲突或字段不确定时仍需人工确认。</span></div>
        </section>
        <section id="invoice-evidence" tabindex="-1" class="field-evidence-section" aria-label="字段证据">
        <h3 class="subheading">字段证据</h3>
        <div class="record-list"><article v-for="(item, index) in (isReview ? reviewEvidence : evidence)" :key="`${item.field_path}-${index}`"><header><code>{{ item.field_path }}</code><span>{{ displayLabel(item.source_type || item.source, 'evidence_source') }} · 第 {{ item.page_number || '-' }} 页</span></header><p>{{ localizedText((item.validation_signals || item.reason_codes || []).join(' · ') || '无额外验证信号') }}</p><p>候选：{{ item.candidate_values?.length ? item.candidate_values.map(fullText).join('、') : '未报告' }}</p><footer>可读性 {{ displayLabel(item.readability, 'readability') }}</footer></article></div>
        <p v-if="!(isReview ? reviewEvidence.length : evidence.length)" class="context-note">当前响应没有可展示的字段证据；未报告不表示已经核实。</p>
        </section>
        <details v-if="fieldBindingEvidence.length || ocrComparisons.length" class="technical-details">
          <summary>查看字段绑定与多源技术证据</summary>
          <InvoiceEvidencePanel :bindings="fieldBindingEvidence" @locate="locateEvidence" />
          <div class="record-list"><article v-for="item in ocrComparisons" :key="`ocr-${item.canonical_field_path}`"><header><code>{{ item.canonical_field_path }}</code><StatusBadge :value="item.outcome || 'not_reported'" /></header><p>{{ localizedText(item.reason_codes?.join(' · ') || '未报告原因') }}</p></article></div>
        </details>
      </section>
    </div>
    <ReviewRevisionPanel v-if="state.run?.status === 'completed'" :key="state.run.run_id" :run-id="state.run.run_id" />
    <RunFieldsDialog :open="runDialogOpen" :run-id="state.run?.run_id || ''" :prefetched-result="state.result" @close="runDialogOpen = false" />
    <ReviewConfirmationDialog :snapshot="confirmationSnapshot" :busy="state.reviewSubmitting" @cancel="confirmationSnapshot = null" @confirm="submitReview(true)" />
    <div v-if="originalExpanded && originalPreview.url" class="dialog-backdrop" @click.self="originalExpanded = false"><section ref="originalDialog" class="dialog original-preview-dialog" role="dialog" aria-modal="true" aria-label="查看发票原件" tabindex="-1"><header><strong>发票原件</strong><button class="icon-btn" type="button" title="关闭原件预览" aria-label="关闭原件预览" @click="originalExpanded = false"><X :size="17" /></button></header><img v-if="originalPreview.mimeType.startsWith('image/')" :src="originalPreview.url" alt="当前提取发票的完整原件" /><iframe v-else :src="originalPreview.url" title="当前提取发票 PDF 原件" referrerpolicy="no-referrer"></iframe></section></div>
    </template>
  </div>
</template>

<style src="../extraction-pilot.css"></style>

<style scoped>
.original-preview{margin-top:20px;padding-top:16px;border-top:1px solid var(--line,#d8dee6)}.original-preview-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:10px}.original-preview-head div{display:grid;gap:2px}.original-preview-head span{font-size:12px;color:var(--text-muted,#667085)}.original-preview-image{display:block;width:100%;max-height:360px;object-fit:contain;background:#f3f6f6}.original-preview-pdf{display:block;width:100%;height:360px;border:1px solid var(--line,#d8dee6)}.original-preview-dialog{width:min(1100px,96vw);max-height:94vh;display:flex;flex-direction:column}.original-preview-dialog header{display:flex;align-items:center;justify-content:space-between;gap:12px}.original-preview-dialog img{display:block;max-width:100%;max-height:calc(94vh - 80px);object-fit:contain;margin:auto}.original-preview-dialog iframe{width:100%;height:calc(94vh - 80px);border:0}
.review-field-heading{display:flex;align-items:center;justify-content:flex-end;gap:8px;min-width:0;flex-wrap:wrap}.review-primary-blocker{display:grid;gap:4px;margin:8px 0;color:var(--text-muted,#667085);line-height:1.5}.review-primary-blocker strong{color:var(--text,#25343b)}.review-primary-blocker span{font-size:12px}.review-item header{gap:10px;flex-wrap:wrap}.review-item header code{min-width:0;overflow-wrap:anywhere}.review-item .technical-details{margin-top:8px}
</style>

<style scoped>
@media (min-width: 901px) {
  .original-preview { align-self: start; position: sticky; margin-top: 0; max-height: calc(100dvh - 96px); overflow: auto; overscroll-behavior: contain; background: var(--surface); }
  .original-preview-image { max-height: calc(100dvh - 156px); }
  .original-preview-pdf { height: calc(100dvh - 156px); }
  .original-preview-head { position: sticky; top: 0; z-index: 1; background: var(--surface); }
}
.review-candidate-control,.review-controls > .review-null-option { grid-column: 1 / -1; }
.binding .review-controls { grid-template-columns: minmax(0, 1fr); }
.review-controls > input:not([type="checkbox"]),.review-controls > select { min-width: 0; width: 100%; box-sizing: border-box; }
.review-controls > label:not(.review-null-option) { align-self: start; padding-top: 10px; }
.review-binding-draft { margin-top: 12px; padding: 12px; border: 1px solid var(--line); border-radius: 6px; overflow-wrap: anywhere; }
.workbench-grid.has-document .upload-surface .recent-ids ul { max-height: 140px; overflow: auto; }
.review-source-actions,.review-binding-filter { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin: 10px 0; }
.review-item { scroll-margin-top: 100px; }
.workbench-panel-switch { display: none; }
.review-empty-group,.review-amount-group { margin: 12px 0; padding: 14px; border: 1px solid var(--line); border-radius: 8px; background: var(--surface-soft); }
.review-empty-group > label { display: flex; align-items: flex-start; gap: 8px; margin: 10px 0; font-size: 14px; }
.review-empty-group p,.review-amount-group p { color: var(--text-muted, var(--muted)); font-size: 13px; line-height: 1.6; }
.review-amount-group dl { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 10px; margin: 12px 0 0; }
.review-amount-group dt { font-size: 13px; color: var(--text-muted, var(--muted)); }
.review-amount-group dd { display: grid; gap: 4px; margin: 6px 0 0; overflow-wrap: anywhere; }
.review-amount-group small { color: var(--text-muted, var(--muted)); font-size: 12px; }
.all-fields-overview > summary,.review-empty-group > summary { cursor: pointer; line-height: 1.6; font-size: 14px; }
.all-fields-overview > summary:focus-visible,.review-empty-group > summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; }
@container workspace (max-width: 960px) {
  .workbench-panel-switch { display: flex; gap: 8px; flex-wrap: wrap; margin: 12px 0; }
  .workbench-panel-switch [aria-pressed="true"] { border-color: var(--accent); background: var(--surface-soft); font-weight: 600; }
  .workbench-grid[data-panel="original"] > :is(.result-surface,.complete-results),
  .workbench-grid[data-panel="fields"] > .original-preview,
  .workbench-grid[data-panel="fields"] > .complete-results.after-review,
  .workbench-grid[data-panel="evidence"] > :is(.original-preview,.review-surface) { display: none; }
  .workbench-grid[data-panel="fields"] > .complete-results:not(.after-review) > :is(.memory-assist-panel,.field-evidence-section,.technical-details),
  .workbench-grid[data-panel="evidence"] > .complete-results:not(.after-review) > .all-fields-overview { display: none; }
}
@media (max-width: 900px) {
  .workbench-grid { grid-template-columns: minmax(0,1fr); }
  .original-preview { position: static; margin-top: 0; max-height: none; overflow: auto; padding: 16px; background: var(--surface); }
  .original-preview-image { max-height: 60dvh; }
  .original-preview-pdf { height: 60dvh; }
  .original-preview-head { margin-bottom: 5px; }
  .review-item { scroll-margin-top: 140px; }
  .workbench-panel-switch { display: flex; gap: 8px; flex-wrap: wrap; margin: 12px 0; }
  .workbench-panel-switch [aria-pressed="true"] { border-color: var(--accent); background: var(--surface-soft); font-weight: 600; }
  .workbench-grid[data-panel="original"] > :is(.result-surface,.complete-results),
  .workbench-grid[data-panel="fields"] > .original-preview,
  .workbench-grid[data-panel="fields"] > .complete-results.after-review,
  .workbench-grid[data-panel="evidence"] > :is(.original-preview,.review-surface) { display: none; }
  .workbench-grid[data-panel="fields"] > .complete-results:not(.after-review) > :is(.memory-assist-panel,.field-evidence-section,.technical-details),
  .workbench-grid[data-panel="evidence"] > .complete-results:not(.after-review) > .all-fields-overview { display: none; }
  .review-amount-group dl { grid-template-columns: minmax(0,1fr); }
}
</style>
