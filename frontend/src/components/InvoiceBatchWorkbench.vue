<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, onActivated, onDeactivated, reactive, ref, watch } from 'vue'
import { AlertCircle, ArrowLeft, ChevronLeft, ChevronRight, Check, FilePlus2, LoaderCircle, RefreshCw, Search, ShieldCheck, X, ExternalLink, LocateFixed } from 'lucide-vue-next'
import { invoiceApi } from '../api/invoice'
import { errorFeedback, formatFieldValue } from '../api/client'
import StatusBadge from './StatusBadge.vue'
import BatchReviewDialog from './BatchReviewDialog.vue'
import RunProcessingRecord from './RunProcessingRecord.vue'
import ReviewRevisionPanel from './ReviewRevisionPanel.vue'
import InvoiceFieldResults from './InvoiceFieldResults.vue'
import InvoiceEvidencePanel from './InvoiceEvidencePanel.vue'
import { createBatchSynchronizer } from '../views/batchSynchronization'
import { actionableReviewFields } from '../views/extractionReview'
import { verifiedBoxStyle } from '../views/invoiceSession'
import { createPreviewCache, previewCacheKey } from '../views/previewCache'
import { boundaryFeedback } from '../views/boundaryFeedback'
import { useTaskPage } from '../composables/useTaskPage.js'
import { appendBoundaryRegion, boundaryDraftErrors, boundaryDraftKey, createBoundaryDraft, removeBoundaryRegion, serializeBoundaryGroups } from '../views/boundaryEditing'

const emit = defineEmits(['navigate', 'saved', 'task-batch'])
const BATCH_KEY = 'invoice-intelligence-current-batch-id'
const CREATE_KEY = 'invoice-intelligence-pending-batch-key'
const files = ref([])
const batch = ref(null)
const task = useTaskPage('extraction', () => ({
  available: ['upload', ...(batch.value ? ['extract'] : []), ...(batch.value && ['pending_review', 'completed'].includes(batch.value.status) ? ['review'] : []), ...(batch.value?.status === 'completed' ? ['result'] : [])],
  refs: { batchId: batch.value?.batch_id || null, runId: null, documentId: null },
  dirty: ((!batch.value || batch.value.status === 'open') && files.value.length > 0) || Object.values(boundaryDrafts).some(draft => draft.dirty),
  blocked: batch.value ? '' : '选择文件新建批次，或按批次编号读取已有任务。',
}), async refs => { if (refs.batchId && refs.batchId !== batch.value?.batch_id) await restoreBatch(refs.batchId) })
const lookupId = ref('')
const recentBatches = ref([])
const recentBatchesLoading = ref(false)
const recentBatchesError = ref('')
const loading = ref(false)
const error = ref('')
const selectedItemId = ref('')
const mobileDetail = ref(false)
const detailTab = ref('fields')
const childPage = ref(1)
const childPreview = reactive({ url: '', loading: false, error: '', width: 0, height: 0 })
const previewCache = createPreviewCache()
let displayedPreviewKey = null
const childBox = ref(null)
const itemErrors = reactive({})
const boundaryFileId = ref('')
const selectedPage = ref(1)
const drawingGroup = ref(1)
const drawingMode = ref('new')
const boundaryDrafts = reactive({})
const boundaryPreviewReady = ref(false)
const boundaryError = ref('')
const highlightedRegion = ref(null)
const previewUrls = reactive({})
const runStates = reactive({})
const results = reactive({})
const reviewSummaries = reactive({})
const locateEvidence = ref(null)
const canvasRef = ref(null)
const dragStart = ref(null)
let timer = null
let recentTimer = null
let disposed = false
const active = ref(true)
let generation = 0
let childPreviewGeneration = 0

async function loadRecentBatches() {
  recentBatchesLoading.value = true
  recentBatchesError.value = ''
  try { recentBatches.value = await invoiceApi.recentBatches() }
  catch (cause) { recentBatchesError.value = errorFeedback(cause).message }
  finally { recentBatchesLoading.value = false }
}

const fileById = computed(() => Object.fromEntries((batch.value?.files || []).map((file) => [file.file_id, file])))
const boundaryFile = computed(() => batch.value?.files?.find((file) => file.file_id === boundaryFileId.value) || null)
const boundaryKey = computed(() => boundaryDraftKey(batch.value?.batch_id, boundaryFileId.value))
const boundaryDraft = computed(() => boundaryDrafts[boundaryKey.value])
const workingGroups = computed(() => boundaryDraft.value?.groups || [])
const boundaryStale = computed(() => boundaryDraft.value && boundaryFile.value?.revision !== boundaryDraft.value.revision)
const boundaryIssues = computed(() => boundaryDraftErrors(boundaryDraft.value, boundaryFile.value?.page_count))
const items = computed(() => batch.value?.items || [])
const selectedItem = computed(() => items.value.find((item) => item.item_id === selectedItemId.value) || items.value[0] || null)
const selectedRun = computed(() => runStates[selectedItem.value?.run_id])
const selectedTask = computed(() => reviewSummaries[selectedItem.value?.run_id])
const selectedResult = computed(() => results[selectedItem.value?.run_id]?.result)
const currentInvoice = computed(() => selectedResult.value?.invoice || selectedTask.value?.current_invoice)
const selectedBindings = computed(() => selectedResult.value?.field_binding_evidence || selectedTask.value?.request?.field_bindings || [])
const selectedEvidence = computed(() => selectedResult.value?.field_evidence || selectedTask.value?.request?.evidence_sources || [])
const childDimensions = computed(() => selectedItem.value?.derived_pages?.[childPage.value - 1])
const childBoxStyle = computed(() => verifiedBoxStyle(childBox.value, childDimensions.value, childPreview))
const counts = computed(() => ({ completed: items.value.filter((item) => runStates[item.run_id]?.status === 'completed').length,
  review: items.value.filter((item) => runStates[item.run_id]?.status === 'pending_review').length,
  failed: items.value.filter((item) => runStates[item.run_id]?.status === 'failed').length }))
const detectedCount = computed(() => (batch.value?.files || []).reduce((count, file) => count + (file.groups?.length || 0), 0))
const canUpload = computed(() => files.value.length > 0 && files.value.length <= 5 && !loading.value && (!batch.value || batch.value.status === 'open'))
const canEditBoundaries = computed(() => ['segmenting', 'needs_boundary_review', 'awaiting_submission', 'too_many_invoices'].includes(batch.value?.status))
const boundaryWarning = computed(() => boundaryFeedback(batch.value))
const canStartExtraction = computed(() => !loading.value && batch.value?.files?.length > 0
  && batch.value.files.every((file) => file.status === 'proposed')
  && detectedCount.value >= 1 && detectedCount.value <= 5 && canEditBoundaries.value)

function handleDrop(event) {
  selectFiles(event)
}

function selectFiles(event) {
  const selected = Array.from(event.target?.files || event.dataTransfer?.files || [])
  if (!selected.length) return
  if (selected.length > 5) { error.value = '一次最多选择五个文件。'; return }
  if (selected.some((file) => !['image/png', 'image/jpeg', 'image/webp', 'application/pdf'].includes(file.type))) {
    error.value = '仅支持 PNG、JPG、WEBP 和 PDF。'; return
  }
  files.value = selected
  error.value = ''
}

const synchronizer = createBatchSynchronizer({
  api: invoiceApi,
  context: () => !disposed && active.value && batch.value ? { batchId: batch.value.batch_id, generation, selectedRunId: selectedItem.value?.run_id } : null,
  cachedRun: (id) => runStates[id], hasResult: (id) => Boolean(results[id]),
  onBatch: (next) => { batch.value = next },
  onItem: (item, snapshot) => {
    const current = items.value.find((entry) => entry.item_id === item.item_id)
    if (current?.run_id !== item.run_id) return
    runStates[item.run_id] = snapshot.run
    if (snapshot.changed) { delete results[item.run_id]; delete reviewSummaries[item.run_id] }
    if (snapshot.result) results[item.run_id] = snapshot.result
    if (snapshot.task) reviewSummaries[item.run_id] = snapshot.task
    else delete reviewSummaries[item.run_id]
    delete itemErrors[item.item_id]
  },
  onError: (cause, item) => {
    const message = cause.message === '票据与运行文档不一致，请刷新批次。' ? cause.message : errorFeedback(cause).message
    if (item) itemErrors[item.item_id] = message
    else error.value = message
  },
})
function refresh(force = false) { return synchronizer.refresh(force === true) }

async function prepareManualBoundaries() {
  if (loading.value || batch.value?.status !== 'failed' || items.value.length) return
  loading.value = true
  error.value = ''
  const batchId = batch.value.batch_id
  const token = generation
  try {
    const next = await invoiceApi.prepareManualBoundaries(batchId, batch.value.revision)
    if (!disposed && active.value && token === generation && batch.value?.batch_id === batchId) batch.value = next
  } catch (cause) { error.value = errorFeedback(cause).message }
  finally { loading.value = false }
}

function selectItem(item) {
  selectedItemId.value = item.item_id
  mobileDetail.value = true
}
function moveItem(offset) {
  const index = items.value.findIndex((item) => item.item_id === selectedItem.value?.item_id)
  const next = items.value[index + offset]
  if (next) selectItem(next)
}
function clearChildPreview() {
  childPreviewGeneration++
  displayedPreviewKey = null
  Object.assign(childPreview, { url: '', loading: false, error: '', width: 0, height: 0 })
}
async function loadChildPreview() {
  clearChildPreview()
  childBox.value = null
  const item = selectedItem.value
  if (!item?.document_id || !batch.value || !active.value) return
  const token = childPreviewGeneration
  const batchId = batch.value.batch_id
  const page = childPage.value
  const key = previewCacheKey(batchId, 'child', item.item_id, item.document_id, page)
  const cached = previewCache.peek(key)
  if (cached) {
    displayedPreviewKey = key
    Object.assign(childPreview, cached)
    return
  }
  childPreview.loading = true
  try {
    const entry = await previewCache.get(key, () => invoiceApi.batchItemPage(batchId, item.item_id, page))
    if (!entry || disposed || !active.value || token !== childPreviewGeneration || batch.value?.batch_id !== batchId) return
    displayedPreviewKey = key
    Object.assign(childPreview, entry)
  } catch (cause) { if (token === childPreviewGeneration) childPreview.error = errorFeedback(cause).message }
  finally { if (token === childPreviewGeneration) childPreview.loading = false }
}
watch(() => batch.value?.batch_id, () => {
  previewCache.clear()
  for (const key of Object.keys(previewUrls)) delete previewUrls[key]
  clearChildPreview()
})
watch([() => batch.value?.batch_id, () => selectedItem.value?.item_id, () => selectedItem.value?.document_id], () => {
  if (childPage.value !== 1) childPage.value = 1
  else void loadChildPreview()
})
watch(childPage, () => { void loadChildPreview() })
function previewLoaded(event) {
  if (event.target.getAttribute('src') !== childPreview.url) return
  const entry = previewCache.peek(displayedPreviewKey)
  childPreview.width = event.target.naturalWidth
  childPreview.height = event.target.naturalHeight
  if (entry) { entry.width = childPreview.width; entry.height = childPreview.height }
}
async function locateChild(payload) {
  const item = selectedItem.value
  if (payload.runId && payload.runId !== item?.run_id) return
  const evidence = payload.evidence || payload
  const page = evidence.page_number
  if (!Number.isInteger(page) || page < 1 || page > (item?.regions?.length || 0)) return
  if (childPage.value !== page) { childPage.value = page; await nextTick() }
  childBox.value = evidence.bounding_box || null
}
function openAdmissions() {
  const runId = selectedItem.value?.run_id
  if (runId) emit('navigate', { key: 'admissions', runId })
}
async function reviewUpdated(runId) {
  delete results[runId]
  delete reviewSummaries[runId]
  await refresh(true)
}

async function restoreBatch(id, silent = false) {
  const batchId = id.trim()
  if (!batchId || loading.value) return
  loading.value = true
  error.value = ''
  try {
    const restored = await invoiceApi.batch(batchId)
    if (disposed) return
    generation++
    batch.value = restored
    void loadRecentBatches()
    files.value = []
    sessionStorage.setItem(BATCH_KEY, restored.batch_id)
    await refresh()
  } catch (cause) {
    if (cause.status === 404) {
      if (silent) sessionStorage.removeItem(BATCH_KEY)
      else error.value = '批次不存在或当前账号无权访问。'
    } else error.value = errorFeedback(cause).message
  } finally { loading.value = false }
}

async function start() {
  if (!canUpload.value) return
  loading.value = true
  error.value = ''
  try {
    if (!batch.value) {
      const key = sessionStorage.getItem(CREATE_KEY) || crypto.randomUUID()
      sessionStorage.setItem(CREATE_KEY, key)
      const created = await invoiceApi.createBatch(key)
      batch.value = created
      void loadRecentBatches()
      sessionStorage.setItem(BATCH_KEY, created.batch_id)
    }
    for (let index = 0; index < files.value.length; index++) {
      const file = files.value[index]
      const known = batch.value.files?.[index]
      if (known) {
        if (known.filename !== file.name) throw new Error(`第 ${index + 1} 个文件与已上传文件不一致，请重新选择原文件。`)
        continue
      }
    batch.value = await invoiceApi.addBatchFile(batch.value.batch_id, file, `${batch.value.batch_id}-upload-${index + 1}`)
    }
    batch.value = await invoiceApi.submitBatch(batch.value.batch_id, batch.value.revision, `${batch.value.batch_id}-submit`)
    task.saved()
    files.value = []
    await refresh()
  } catch (cause) { error.value = errorFeedback(cause).message || cause.message }
  finally { loading.value = false }
}

function resetBatch() {
  if (batch.value && !['dispatched', 'extracting', 'pending_review', 'completed', 'too_many_invoices', 'failed', 'awaiting_submission'].includes(batch.value.status)) {
    error.value = '当前批次仍在处理；请等待或先记录批次编号。'
    return
  }
  batch.value = null
  files.value = []
  generation++
  selectedItemId.value = ''
  mobileDetail.value = false
  clearChildPreview()
  sessionStorage.removeItem(BATCH_KEY)
  sessionStorage.removeItem(CREATE_KEY)
  previewCache.clear()
  for (const key of Object.keys(previewUrls)) delete previewUrls[key]
}

async function ensurePreview(fileId, page) {
  const key = `${fileId}:${page}`
  if (previewUrls[key]) return previewUrls[key]
  try {
    const batchId = batch.value.batch_id
    const token = generation
    const file = fileById.value[fileId]
    if (!file) return ''
    const cacheKey = previewCacheKey(batchId, 'source', fileId, file.document_id, page)
    const entry = await previewCache.get(cacheKey, () => invoiceApi.batchPage(batchId, fileId, page))
    if (!entry || disposed || !active.value || token !== generation || batch.value?.batch_id !== batchId) return ''
    previewUrls[key] = entry.url
    return previewUrls[key]
  } catch (cause) { error.value = errorFeedback(cause).message; return '' }
}

function openBoundary(file) {
  dragStart.value = null
  boundaryError.value = ''
  highlightedRegion.value = null
  boundaryPreviewReady.value = false
  boundaryFileId.value = file.file_id
  selectedPage.value = 1
  drawingGroup.value = 1
  drawingMode.value = 'new'
  const key = boundaryDraftKey(batch.value.batch_id, file.file_id)
  if (!boundaryDrafts[key] || (!boundaryDrafts[key].dirty && boundaryDrafts[key].revision !== file.revision)) {
    boundaryDrafts[key] = createBoundaryDraft(file)
  }
  locateEvidence.value = null
  void ensurePreview(file.file_id, 1)
}

function closeBoundary() {
  if (loading.value) return
  dragStart.value = null
  boundaryFileId.value = ''
}

function changeBoundaryPage(page) {
  dragStart.value = null
  boundaryPreviewReady.value = false
  selectedPage.value = page
  void ensurePreview(boundaryFileId.value, page)
}

function discardBoundaryDraft() {
  if (!boundaryFile.value || loading.value) return
  boundaryDrafts[boundaryKey.value] = createBoundaryDraft(boundaryFile.value)
  drawingMode.value = 'new'
  drawingGroup.value = 1
  dragStart.value = null
  boundaryError.value = ''
}

function deleteBoundaryRegion(groupIndex, regionIndex) {
  if (loading.value || boundaryStale.value || !canEditBoundaries.value) return
  removeBoundaryRegion(boundaryDraft.value, groupIndex, regionIndex)
  drawingMode.value = 'new'
  dragStart.value = null
}

function boundaryCoordinates(region) {
  return [region.left, region.top, region.right, region.bottom].map(value => `${(value * 100).toFixed(1)}%`).join('，')
}

function locateBoundaryRegion(region) {
  if (selectedPage.value !== region.page_number) changeBoundaryPage(region.page_number)
  highlightedRegion.value = region.sequence
}

function openLocation(payload) {
  const item = selectedItem.value
  const file = fileById.value[item?.file_id]
  if (!file) return
  openBoundary(file)
  selectedPage.value = payload.region?.page_number || 1
  locateEvidence.value = payload
  void ensurePreview(file.file_id, selectedPage.value)
}

function openAliasAnnotations(runId) {
  if (!runId || !items.value.some((item) => item.run_id === runId)) return
  sessionStorage.setItem('invoice-intelligence-alias-run-id', runId)
  emit('navigate', 'alias-annotations')
}

function pageRegions() {
  return workingGroups.value.flatMap((group, groupIndex) => (group.regions || [])
    .filter((region) => region.page_number === selectedPage.value)
    .map((region) => ({ ...region, groupIndex })))
}

function point(event) {
  const rect = canvasRef.value?.getBoundingClientRect()
  if (!rect) return null
  return { x: Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)),
           y: Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height)) }
}

function beginRegion(event) {
  if (event.button !== 0 || loading.value || boundaryStale.value || !boundaryPreviewReady.value || locateEvidence.value) return
  const start = point(event)
  if (!start) return
  canvasRef.value.setPointerCapture(event.pointerId)
  dragStart.value = { ...start, key: boundaryKey.value, page: selectedPage.value, pointerId: event.pointerId,
    groupIndex: drawingMode.value === 'new' ? null : Number(drawingGroup.value) - 1 }
}
function endRegion(event) {
  const end = point(event)
  const start = dragStart.value
  dragStart.value = null
  if (canvasRef.value?.hasPointerCapture(event.pointerId)) canvasRef.value.releasePointerCapture(event.pointerId)
  if (!start || !end || start.pointerId !== event.pointerId || start.key !== boundaryKey.value
    || start.page !== selectedPage.value || loading.value || boundaryStale.value || !boundaryPreviewReady.value) return
  const left = Math.min(start.x, end.x)
  const top = Math.min(start.y, end.y)
  const right = Math.max(start.x, end.x)
  const bottom = Math.max(start.y, end.y)
  if (right - left < 0.02 || bottom - top < 0.02) return
  const added = appendBoundaryRegion(boundaryDraft.value, { page_number: selectedPage.value, left, top, right, bottom }, start.groupIndex)
  boundaryError.value = added ? '' : '单文件最多五张票据；请删除多余票据或明确追加到已有票据。'
}

async function confirmBoundary() {
  if (!boundaryFile.value || loading.value || boundaryStale.value || boundaryIssues.value.length) return
  loading.value = true
  error.value = ''
  const batchId = batch.value.batch_id
  const fileId = boundaryFileId.value
  const key = boundaryKey.value
  const token = generation
  try {
    const groups = serializeBoundaryGroups(boundaryDraft.value)
    const next = await invoiceApi.confirmBatchFile(batchId, fileId, boundaryDraft.value.revision, groups)
    if (disposed || !active.value || token !== generation || batch.value?.batch_id !== batchId) return
    delete boundaryDrafts[key]
    batch.value = next
    boundaryFileId.value = ''
  } catch (cause) {
    if (!disposed && token === generation && batch.value?.batch_id === batchId) {
      boundaryError.value = errorFeedback(cause).message
      error.value = boundaryError.value
      if (cause.status === 409) await refresh()
    }
  }
  finally { loading.value = false }
}

async function startExtraction() {
  if (!canStartExtraction.value) return
  loading.value = true
  error.value = ''
  try {
    batch.value = await invoiceApi.startBatchExtraction(batch.value.batch_id, batch.value.revision)
    await refresh()
  } catch (cause) {
    error.value = errorFeedback(cause).message
    if (cause.status === 409) await refresh()
  } finally { loading.value = false }
}

async function retryItem(item) {
  if (!item.run_id || loading.value) return
  loading.value = true
  error.value = ''
  try {
    batch.value = await invoiceApi.retryBatchItem(batch.value.batch_id, item.item_id, item.run_id)
    delete runStates[item.run_id]
    delete results[item.run_id]
    delete reviewSummaries[item.run_id]
    await refresh()
  } catch (cause) { error.value = errorFeedback(cause).message }
  finally { loading.value = false }
}

function summary(item) {
  const invoice = results[item.run_id]?.result?.invoice || reviewSummaries[item.run_id]?.current_invoice
  if (!invoice) return null
  return {
    number: invoice.invoice_number || invoice.invoice_unique_code,
    date: invoice.invoice_date,
    seller: invoice.seller_name,
    amount: invoice.invoice_total_amount,
  }
}

function stopPolling() { clearInterval(timer); clearInterval(recentTimer); timer = null; recentTimer = null }
function startPolling() {
  stopPolling()
  timer = setInterval(() => { if (batch.value && active.value && !disposed) void refresh() }, 3000)
  recentTimer = setInterval(() => { if (active.value && !disposed && !recentBatchesLoading.value) void loadRecentBatches() }, 10000)
}
onMounted(async () => {
  void loadRecentBatches()
  if (task.refs.value.batchId) { startPolling(); return }
  const saved = sessionStorage.getItem(BATCH_KEY)
  if (saved) await restoreBatch(saved, true)
  if (!disposed) startPolling()
})
onActivated(() => { active.value = true; generation++; startPolling(); void refresh(true); void loadChildPreview() })
onDeactivated(() => { active.value = false; generation++; stopPolling(); clearChildPreview() })
onBeforeUnmount(() => {
  disposed = true
  stopPolling()
  clearChildPreview()
  previewCache.clear()
})
</script>

<template>
  <section class="batch-workbench" aria-label="多发票提取">
    <header class="batch-head"><div><span>批次提取</span><h2>多张发票</h2></div><div class="button-row"><button v-if="batch" type="button" class="icon-btn" title="刷新批次" @click="refresh"><RefreshCw :size="17" /></button><button v-if="batch" type="button" class="secondary-btn" @click="resetBatch"><FilePlus2 :size="16" />新建批次</button></div></header>
    <p v-if="error" class="alert error" role="alert"><AlertCircle :size="16" />{{ error }}</p>
    <form v-if="!batch" class="batch-lookup" @submit.prevent="restoreBatch(lookupId)"><label for="batch-lookup-id">查询已有批次</label><input id="batch-lookup-id" v-model.trim="lookupId" type="text" maxlength="100" autocomplete="off" placeholder="输入 batch_id" /><button class="secondary-btn" type="submit" :disabled="!lookupId.trim() || loading"><Search :size="16" />查询批次</button></form>
    <div class="recent-ids"><div class="recent-ids-head"><strong>我的最近批次</strong><button class="icon-btn" type="button" title="刷新最近批次" :disabled="recentBatchesLoading" @click="loadRecentBatches"><RefreshCw :size="15" /></button></div><p v-if="recentBatchesError" role="alert">{{ recentBatchesError }}</p><p v-else-if="recentBatchesLoading && !recentBatches.length">正在加载...</p><p v-else-if="!recentBatches.length">暂无可查询的批次</p><ul v-else><li v-for="item in recentBatches" :key="item.batch_id"><button type="button" :disabled="loading" @click="restoreBatch(item.batch_id)"><code>{{ item.batch_id }}</code><small>{{ new Date(item.created_at).toLocaleString('zh-CN') }}</small><span v-if="item.status === 'open'" class="status-badge status-open">待上传</span><StatusBadge v-else :value="item.status" /></button></li></ul></div>
    <div v-if="!batch || batch.status === 'open'" class="batch-upload" @dragover.prevent @drop.prevent="handleDrop"><input id="batch-files" type="file" multiple accept="image/png,image/jpeg,image/webp,application/pdf" @change="selectFiles" /><label for="batch-files">选择或拖入最多五个文件</label><span>{{ files.length ? files.map((file) => file.name).join('、') : 'PNG、JPG、WEBP 或 PDF' }}</span><button class="primary-btn" type="button" :disabled="!canUpload" @click="start"><LoaderCircle v-if="loading" class="spin" :size="16" /><FilePlus2 v-else :size="16" />{{ loading ? '正在登记' : '上传并识别边界' }}</button></div>
    <div v-if="batch" class="batch-overview"><code>{{ batch.batch_id }}</code><span v-if="batch.status === 'open'" class="status-badge status-open">待上传</span><StatusBadge v-else :value="batch.status" /><span>源文件 {{ batch.files.length }}/5 · 已识别票据 {{ detectedCount }}/5</span></div>
    <p v-if="batch?.status === 'too_many_invoices'" class="alert error" role="alert">当前边界包含超过五张票据，请修改边界后再提交提取。</p>
    <div v-if="items.length" class="batch-counts" aria-label="批次处理汇总"><span><strong>{{ counts.completed }}</strong>提取完成</span><span><strong>{{ counts.review }}</strong>待人工审核</span><span><strong>{{ counts.failed }}</strong>处理失败</span><span>记忆准入：按每张 Run 独立查看</span></div>
    <p v-if="batch?.status === 'failed'" class="alert error" role="alert">{{ items.length ? '部分票据提取失败；请查看对应 Run 并逐票重试。' : '票据边界识别失败，文件仍保留。可转人工边界确认，无需重新上传。' }}</p>
    <button v-if="batch?.status === 'failed' && !items.length" class="secondary-btn" :disabled="loading" @click="prepareManualBoundaries"><ShieldCheck :size="16" />转人工边界确认</button>
    <p v-if="boundaryWarning" class="alert error" role="alert">{{ boundaryWarning }}</p>
    <div v-if="batch?.files?.length" class="batch-source-list"><div v-for="file in batch.files" :key="file.file_id" class="batch-source"><strong>文件 {{ file.ordinal }} · {{ file.filename || '未命名文件' }}</strong><StatusBadge :value="file.status" /><span>{{ file.page_count ? `${file.page_count} 页` : '等待页数' }} · {{ file.groups?.length || 0 }} 张票据</span><button v-if="file.page_count && ['needs_review', 'proposed'].includes(file.status)" class="secondary-btn" type="button" @click="openBoundary(file)"><ShieldCheck :size="15" />{{ canEditBoundaries ? (file.status === 'proposed' ? '查看 / 修改边界' : '确认票据边界') : '查看边界' }}</button><span v-if="file.error_code">{{ file.error_code }}</span></div></div>
    <div v-if="batch?.files?.length && canEditBoundaries" class="batch-submit"><span>{{ canStartExtraction ? '全部边界已确认' : '请逐文件确认边界后提交' }}</span><button class="primary-btn" type="button" :disabled="!canStartExtraction" @click="startExtraction"><Check :size="16" />提交提取</button></div>
    <div v-if="items.length" class="batch-workspace" :class="{ 'mobile-show-detail': mobileDetail }">
      <aside class="batch-ticket-list" aria-label="批次发票列表">
        <header><strong>票据 {{ items.length }}</strong><span>待审 {{ counts.review }}</span></header>
        <button v-for="item in items" :key="item.item_id" type="button" class="batch-ticket" :class="{ selected: selectedItem?.item_id === item.item_id }" :aria-pressed="selectedItem?.item_id === item.item_id" @click="selectItem(item)">
          <span class="ticket-heading"><strong>第 {{ item.ordinal }} 张</strong><StatusBadge :value="runStates[item.run_id]?.status || 'received'" /></span>
          <span class="ticket-number">{{ summary(item)?.number || '等待识别发票号码' }}</span>
          <span>源文件 {{ fileById[item.file_id]?.ordinal || '-' }} · 第 {{ item.regions.map(region => region.page_number).join('、') }} 页</span>
          <span v-if="reviewSummaries[item.run_id]">待审核字段 {{ actionableReviewFields(reviewSummaries[item.run_id].request).length }}</span>
          <span v-if="itemErrors[item.item_id]" class="ticket-error">读取异常</span>
        </button>
      </aside>
      <section v-if="selectedItem" class="batch-ticket-detail" aria-label="当前发票详情">
        <header class="ticket-detail-head">
          <button class="icon-btn mobile-back" title="返回发票列表" @click="mobileDetail = false"><ArrowLeft :size="18" /></button>
          <div><h3>第 {{ selectedItem.ordinal }} 张发票</h3><code>{{ selectedItem.run_id || '等待建立运行' }}</code></div>
          <StatusBadge :value="selectedRun?.status || 'received'" />
          <div class="button-row"><button class="icon-btn" title="上一张发票" :disabled="selectedItem.item_id === items[0]?.item_id" @click="moveItem(-1)"><ChevronLeft :size="18" /></button><button class="icon-btn" title="下一张发票" :disabled="selectedItem.item_id === items.at(-1)?.item_id" @click="moveItem(1)"><ChevronRight :size="18" /></button><button class="icon-btn" title="刷新当前票据" @click="refresh(true)"><RefreshCw :size="17" /></button></div>
        </header>
        <p v-if="itemErrors[selectedItem.item_id]" class="alert error" role="alert">{{ itemErrors[selectedItem.item_id] }}</p>
        <p v-if="selectedRun?.status === 'failed'" class="alert error" role="alert">{{ selectedRun.failure_message || '当前票据处理失败。' }}</p>
        <RunProcessingRecord v-if="selectedRun" :key="selectedItem.run_id" :run="selectedRun" :reviews="selectedTask?.current_evidence_reviews || selectedResult?.current_evidence_reviews" />
        <div class="ticket-action-bar"><button v-if="selectedRun?.status === 'failed'" class="secondary-btn" :disabled="loading" @click="retryItem(selectedItem)"><RefreshCw :size="16" />重试此票</button><button v-if="selectedItem.run_id" class="secondary-btn" @click="openAdmissions"><ExternalLink :size="16" />查看记忆准入</button><button class="secondary-btn" @click="openBoundary(fileById[selectedItem.file_id])">查看原件边界</button></div>
        <div class="ticket-body">
          <section class="ticket-preview" aria-label="当前子票原图">
            <header><strong>当前票据</strong><span>第 {{ childPage }} / {{ selectedItem.regions.length }} 页</span></header>
            <div v-if="selectedItem.regions.length > 1" class="batch-page-tabs"><button v-for="page in selectedItem.regions.length" :key="page" :class="{ active: childPage === page }" @click="childPage = page">第 {{ page }} 页</button></div>
            <p v-if="childPreview.loading" role="status"><LoaderCircle class="spin" :size="16" />正在读取原图...</p>
            <p v-if="childPreview.error" class="alert error" role="alert">{{ childPreview.error }}<button class="icon-btn" title="重新读取原图" @click="loadChildPreview"><RefreshCw :size="16" /></button></p>
            <div v-if="childPreview.url" class="child-page-canvas"><img :src="childPreview.url" alt="当前发票子票原图" @load="previewLoaded" /><div v-if="childBoxStyle" class="child-evidence-box" :style="childBoxStyle"></div></div>
            <p v-if="childBox && !childBoxStyle" class="context-note">当前预览坐标映射未验证，无法精确定位。</p>
          </section>
          <div class="ticket-data">
            <div class="ticket-tabs" role="tablist" aria-label="发票详情视图"><button id="batch-fields-tab" role="tab" :aria-selected="detailTab === 'fields'" aria-controls="batch-fields-panel" @click="detailTab = 'fields'">字段</button><button id="batch-evidence-tab" role="tab" :aria-selected="detailTab === 'evidence'" aria-controls="batch-evidence-panel" @click="detailTab = 'evidence'">证据</button></div>
            <section v-show="detailTab === 'fields'" id="batch-fields-panel" role="tabpanel" aria-labelledby="batch-fields-tab">
              <InvoiceFieldResults v-if="currentInvoice" :invoice="currentInvoice" :evidence="selectedEvidence" :ocr-comparisons="selectedResult?.ocr_comparisons || []" :ocr-observations="selectedResult?.ocr_observations || []" :review-evidence="selectedTask?.request?.evidence_sources || []" />
              <p v-else role="status">等待当前票据的字段结果。</p>
            </section>
            <section v-show="detailTab === 'evidence'" id="batch-evidence-panel" role="tabpanel" aria-labelledby="batch-evidence-tab"><InvoiceEvidencePanel :bindings="selectedBindings" :evidence="selectedEvidence" @locate="locateChild" /></section>
            <ReviewRevisionPanel v-if="selectedRun?.status === 'completed'" :key="selectedItem.run_id" :run-id="selectedItem.run_id" />
            <BatchReviewDialog v-for="item in items.filter(entry => entry.run_id)" :key="item.run_id" embedded :open="active && item.item_id === selectedItem.item_id && selectedRun?.status === 'pending_review'" :run-id="item.run_id" :task-snapshot="reviewSummaries[item.run_id]" :regions="item.regions" :derived-pages="item.derived_pages || []" :preview="item.item_id === selectedItem.item_id ? childPreview : undefined" :preview-page="childPage" @updated="reviewUpdated" @locate="locateChild" @annotate="openAliasAnnotations" />
          </div>
        </div>
      </section>
    </div>
    <div v-if="boundaryFile" class="dialog-backdrop" @click.self="closeBoundary">
      <section class="dialog batch-boundary-dialog" role="dialog" aria-modal="true" aria-label="发票边界核对">
        <header>
          <div><strong>{{ locateEvidence ? '字段来源位置' : '发票边界核对' }}</strong><span>文件 {{ boundaryFile.ordinal }} · {{ boundaryFile.filename || '未命名文件' }} · 第 {{ selectedPage }} 页</span></div>
          <button class="icon-btn" title="关闭并保留草稿" :disabled="loading" @click="closeBoundary"><X :size="17" /></button>
        </header>
        <div class="batch-page-tabs"><button v-for="page in boundaryFile.page_count || 1" :key="page" type="button" :disabled="loading" :class="{ active: selectedPage === page }" @click="changeBoundaryPage(page)">第 {{ page }} 页</button></div>
        <p v-if="locateEvidence" class="context-note">字段 {{ locateEvidence.evidence.field_path }} · {{ locateEvidence.originalBox ? '字段位置已映射至原件' : '缺少精确坐标映射，仅显示来源区域' }}</p>
        <p v-if="boundaryStale" class="alert error" role="alert">文件边界版本已变化，草稿已保留，不能直接保存。<button type="button" class="secondary-btn" :disabled="loading" @click="discardBoundaryDraft">丢弃草稿并读取最新边界</button></p>
        <p v-if="boundaryError" class="alert error" role="alert">{{ boundaryError }}</p>
        <div class="boundary-edit-layout">
          <div>
            <div ref="canvasRef" class="batch-page-canvas" @pointerdown="canEditBoundaries && beginRegion($event)" @pointerup="canEditBoundaries && endRegion($event)" @pointercancel="dragStart = null" @lostpointercapture="dragStart = null">
              <img v-if="previewUrls[`${boundaryFile.file_id}:${selectedPage}`]" :key="`${boundaryFile.file_id}:${selectedPage}`" :src="previewUrls[`${boundaryFile.file_id}:${selectedPage}`]" alt="当前源文件页面" draggable="false" @load="boundaryPreviewReady = true" @error="boundaryPreviewReady = false" />
              <div v-if="boundaryPreviewReady && locateEvidence?.originalBox" class="batch-evidence-box" :style="{ left: `${locateEvidence.originalBox.left * 100}%`, top: `${locateEvidence.originalBox.top * 100}%`, width: `${(locateEvidence.originalBox.right - locateEvidence.originalBox.left) * 100}%`, height: `${(locateEvidence.originalBox.bottom - locateEvidence.originalBox.top) * 100}%` }"></div>
              <template v-if="boundaryPreviewReady"><div v-for="region in pageRegions()" :key="region.sequence" class="batch-region" :class="{ 'boundary-highlight': highlightedRegion === region.sequence }" :style="{ left: `${region.left * 100}%`, top: `${region.top * 100}%`, width: `${(region.right - region.left) * 100}%`, height: `${(region.bottom - region.top) * 100}%` }"><span>文件{{ boundaryFile.ordinal }} · 票据{{ region.groupIndex + 1 }} · 框{{ region.sequence }}</span></div></template>
            </div>
          </div>
          <aside class="boundary-records" aria-label="当前文件框选记录">
            <header><strong>文件 {{ boundaryFile.ordinal }} 的框选记录</strong><span>{{ boundaryDraft?.dirty ? '未保存草稿' : boundaryFile.status === 'proposed' ? '已保存' : '待确认' }}</span></header>
            <template v-if="!locateEvidence && canEditBoundaries">
              <div class="boundary-draw-mode" aria-label="框选方式">
                <button type="button" :aria-pressed="drawingMode === 'new'" :disabled="loading || boundaryStale" @click="drawingMode = 'new'">新建票据</button>
                <button type="button" :aria-pressed="drawingMode === 'append'" :disabled="!workingGroups.length || loading || boundaryStale" @click="drawingMode = 'append'">追加同一票据</button>
              </div>
              <label v-if="drawingMode === 'append'" class="boundary-append-target">追加至<select v-model.number="drawingGroup" :disabled="loading || boundaryStale"><option v-for="(_, index) in workingGroups" :key="index" :value="index + 1">文件 {{ boundaryFile.ordinal }} · 票据 {{ index + 1 }}</option></select></label>
            </template>
            <p v-if="!workingGroups.length" class="context-note">当前文件暂无框选记录。</p>
            <div v-for="(group, groupIndex) in workingGroups" :key="groupIndex" class="boundary-ticket-record">
              <strong>文件 {{ boundaryFile.ordinal }} · 票据 {{ groupIndex + 1 }}</strong>
              <div v-for="(region, regionIndex) in group.regions" :key="region.sequence" class="boundary-region-record">
                <div><span>框 {{ region.sequence }} · 第 {{ region.page_number }} 页</span><code>左 / 上 / 右 / 下：{{ boundaryCoordinates(region) }}</code></div>
                <button type="button" class="icon-btn" :title="`定位框 ${region.sequence}`" @click="locateBoundaryRegion(region)"><LocateFixed :size="16" /></button>
                <button v-if="!locateEvidence && canEditBoundaries" type="button" class="icon-btn" :title="`删除框 ${region.sequence}`" :disabled="loading || boundaryStale" @click="deleteBoundaryRegion(groupIndex, regionIndex)"><X :size="16" /></button>
              </div>
            </div>
            <template v-if="!locateEvidence && canEditBoundaries">
              <p v-for="issue in boundaryIssues" :key="issue" class="context-note">{{ issue }}</p>
              <div class="boundary-save-actions">
                <button type="button" class="secondary-btn" :disabled="loading" @click="discardBoundaryDraft">重置当前文件</button>
                <button class="primary-btn" type="button" :disabled="loading || boundaryStale || boundaryIssues.length > 0" @click="confirmBoundary"><Check :size="16" />{{ boundaryFile.status === 'proposed' ? '保存当前文件边界' : '确认当前文件边界' }}</button>
              </div>
            </template>
          </aside>
        </div>
      </section>
    </div>
  </section>
</template>

<style scoped>
.batch-upload input[type='file'] {
  min-width: 0;
  max-width: min(100%, 320px);
  padding: 0;
  overflow: hidden;
  border: 1px solid var(--line-strong);
  border-radius: 8px;
  color: var(--muted);
  background: var(--input-bg);
  font-size: 14px;
  line-height: 1.5;
  cursor: pointer;
}
.batch-upload input[type='file']::file-selector-button {
  min-height: 44px;
  margin-inline-end: 12px;
  padding: 10px 14px;
  border: 0;
  border-inline-end: 1px solid var(--line-strong);
  border-radius: 7px 0 0 7px;
  color: var(--text);
  background: var(--surface-raised);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease;
}
.batch-upload input[type='file']:hover::file-selector-button {
  color: var(--accent);
  background: var(--selected-bg);
}
.batch-page-tabs{display:flex;gap:6px;flex-wrap:wrap;margin:12px 0}
.batch-page-tabs button{background:transparent;color:inherit;border:0;border-bottom:2px solid transparent;padding:8px 12px;cursor:pointer}
.batch-page-tabs button.active{border-bottom-color:var(--accent,#20867b);font-weight:600}
.boundary-edit-layout{display:grid;grid-template-columns:minmax(0,1fr) 310px;gap:18px;align-items:start}
.boundary-records{min-width:0;border-left:1px solid var(--line,#d8dee6);padding-left:16px}
.boundary-records header{flex-wrap:wrap;justify-content:flex-start;font-size:13px;margin-bottom:12px}
.boundary-records header span{color:var(--text-muted,#667085)}
.boundary-draw-mode{display:flex;border-bottom:1px solid var(--line,#d8dee6);margin-bottom:12px}
.boundary-draw-mode button{flex:1;min-width:0;background:transparent;color:inherit;border:0;border-bottom:2px solid transparent;padding:10px 4px;cursor:pointer}
.boundary-draw-mode button[aria-pressed=true]{border-bottom-color:var(--accent,#20867b);font-weight:600}
.boundary-append-target{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:14px}
.boundary-append-target select{min-width:0;max-width:100%;flex:1}
.boundary-ticket-record{padding:12px 0;border-bottom:1px solid var(--line,#d8dee6)}
.boundary-ticket-record>strong{font-size:14px}
.boundary-region-record{display:flex;gap:6px;align-items:center;padding:8px 0;font-size:13px}
.boundary-region-record>div{flex:1;min-width:0}
.boundary-region-record code{display:block;white-space:normal;overflow-wrap:anywhere;color:var(--text-muted,#667085);font-size:12px;line-height:1.7}
.boundary-save-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:16px}
.batch-page-canvas{touch-action:none;user-select:none;line-height:0}
.batch-page-canvas img{display:block}
.batch-region{pointer-events:none}
.batch-region span{font-size:12px;line-height:1.5;max-width:100%;white-space:normal;overflow-wrap:anywhere}
.batch-region.boundary-highlight{border-color:var(--accent,#20867b);background:rgba(32,134,123,.18)}
.batch-boundary-dialog header>div{min-width:0;overflow-wrap:anywhere}
@media(max-width:760px){.boundary-edit-layout{grid-template-columns:minmax(0,1fr)}.boundary-records{border-left:0;border-top:1px solid var(--line,#d8dee6);padding:14px 0 0}.boundary-save-actions>button{flex:1;min-width:0}}
.batch-workbench .dialog-backdrop{z-index:101}
.batch-workbench:has(.batch-boundary-dialog) > .alert.error{position:fixed;z-index:102;top:16px;left:50%;transform:translateX(-50%);max-width:min(90vw,720px)}
.batch-submit{display:flex;align-items:center;justify-content:flex-end;gap:12px;padding:14px 0;border-bottom:1px solid var(--line,#d8dee6)}
.batch-lookup{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:12px 0;border-top:1px solid var(--line,#d8dee6)}.batch-lookup label{font-size:14px;font-weight:600}.batch-lookup input{min-width:min(100%,260px);max-width:100%;flex:1}
.batch-card-thumb{width:100%;height:96px;object-fit:contain;background:#f3f6f6;margin-top:8px;border:1px solid #d8dee6}
.batch-evidence-box{position:absolute;border:3px solid #00a6a0;background:rgba(0,166,160,.16);z-index:2;pointer-events:none}
.batch-workbench{padding:18px 0 30px}.batch-head,.batch-overview,.batch-source,.batch-invoice-card header,.batch-invoice-card footer,.batch-boundary-dialog header{display:flex;align-items:center;justify-content:space-between;gap:12px}.batch-head h2{font-size:19px;margin:3px 0}.batch-head span{font-size:14px;color:var(--text-muted,#667085)}.batch-upload{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:18px 0;border-top:1px solid var(--line,#d8dee6)}.batch-upload input{max-width:260px}.batch-upload span{min-width:160px;flex:1;overflow-wrap:anywhere}.batch-overview{justify-content:flex-start;border-top:1px solid var(--line,#d8dee6);padding:12px 0;flex-wrap:wrap}.batch-overview code,.batch-invoice-card code{overflow-wrap:anywhere}.batch-source-list{border-top:1px solid var(--line,#d8dee6)}.batch-source{padding:10px 0;border-bottom:1px solid var(--line,#d8dee6);flex-wrap:wrap}.batch-source strong{min-width:180px;overflow-wrap:anywhere}.batch-item-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:12px;padding:18px 0}.batch-invoice-card{border:1px solid var(--line,#d8dee6);border-radius:6px;padding:14px;min-width:0}.batch-invoice-card p{font-size:13px;color:var(--text-muted,#667085)}.batch-invoice-card dl{display:grid;gap:6px;margin:12px 0}.batch-invoice-card dl div{display:grid;grid-template-columns:80px minmax(0,1fr);gap:8px}.batch-invoice-card dt{color:var(--text-muted,#667085)}.batch-invoice-card dd{margin:0;overflow-wrap:anywhere}.batch-invoice-card footer{justify-content:flex-start;margin-top:12px;flex-wrap:wrap}.batch-boundary-dialog{width:min(940px,96vw);max-height:92vh;overflow:auto}.batch-page-tabs{display:flex;gap:6px;overflow:auto;padding:10px 0}.batch-page-tabs button{white-space:nowrap}.batch-page-tabs button.active{font-weight:700;border-bottom:2px solid currentColor}.batch-page-canvas{position:relative;display:inline-block;max-width:100%;user-select:none;touch-action:none}.batch-page-canvas img{display:block;max-width:100%;max-height:60vh}.batch-region{position:absolute;border:2px solid #e5484d;background:rgba(229,72,77,.08);pointer-events:none}.batch-region span{background:#e5484d;color:#fff;font-size:14px;padding:2px 4px}.batch-boundary-controls,.batch-group-row{display:flex;align-items:center;gap:12px;padding:8px 0;flex-wrap:wrap}.batch-boundary-controls input{width:60px}
</style>

<style scoped>
@media (min-width: 1181px) {
  .ticket-body > .ticket-preview { top: 124px; max-height: calc(100dvh - 140px); overflow: auto; overscroll-behavior: contain; background: var(--surface); }
  .ticket-preview > header { position: sticky; top: 0; z-index: 1; background: var(--surface); }
}
</style>

<style scoped>
.batch-workspace{display:grid;grid-template-columns:240px minmax(0,1fr);border-top:1px solid var(--line,#d8dee6);margin-top:18px;min-height:560px}.batch-ticket-list{border-right:1px solid var(--line,#d8dee6);padding:14px 14px 14px 0;min-width:0}.batch-ticket-list>header{display:flex;justify-content:space-between;margin-bottom:12px;font-size:13px}.batch-ticket{display:flex;flex-direction:column;gap:8px;width:100%;padding:14px 10px;text-align:left;border:0;border-bottom:1px solid var(--line,#d8dee6);border-left:3px solid transparent;background:transparent;color:inherit;cursor:pointer;border-radius:0;min-height:128px}.batch-ticket.selected{border-left-color:var(--accent,#20867b);background:rgba(32,134,123,.08)}.batch-ticket>span{font-size:12px;overflow-wrap:anywhere;max-width:100%}.ticket-heading{display:flex;justify-content:space-between;gap:6px;flex-wrap:wrap}.ticket-number{font-weight:600;color:var(--text,#263238)}.ticket-error{color:#c73d44}.batch-ticket-detail{padding:18px 0 18px 20px;min-width:0}.ticket-detail-head{display:flex;gap:12px;align-items:center;flex-wrap:wrap}.ticket-detail-head>div:first-of-type{flex:1;min-width:0}.ticket-detail-head h3{font-size:18px;margin:0 0 5px}.ticket-detail-head code{display:block;overflow-wrap:anywhere;font-size:12px;color:var(--text-muted,#667085)}.ticket-action-bar{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0}.ticket-body{display:grid;grid-template-columns:minmax(220px,.85fr) minmax(0,1.15fr);gap:20px;align-items:start}.ticket-preview{min-width:0;position:sticky;top:12px}.ticket-preview>header{display:flex;justify-content:space-between;font-size:13px;padding:10px 0}.child-page-canvas{position:relative;display:block;min-height:100px}.child-page-canvas img{display:block;width:100%;height:auto}.child-evidence-box{position:absolute;border:2px solid #089eac;background:rgba(8,158,172,.12);pointer-events:none;box-sizing:border-box}.ticket-data{min-width:0}.ticket-tabs{display:flex;border-bottom:1px solid var(--line,#d8dee6);margin-bottom:12px}.ticket-tabs button{padding:10px 20px;background:transparent;border:0;border-bottom:2px solid transparent;cursor:pointer;color:inherit}.ticket-tabs button[aria-selected=true]{border-bottom-color:var(--accent,#20867b);font-weight:600}.mobile-back{display:none}.batch-overview{font-size:13px}.batch-counts{display:flex;gap:16px;flex-wrap:wrap;font-size:13px;margin:12px 0}.batch-counts strong{font-size:18px;margin-right:4px}@media(max-width:1180px){.ticket-body{grid-template-columns:minmax(0,1fr)}.ticket-preview{position:static}.child-page-canvas{max-width:420px;margin:auto}}@media(max-width:720px){.batch-workspace{grid-template-columns:minmax(0,1fr);min-height:0}.batch-ticket-list{border-right:0;padding-right:0}.batch-ticket-detail{display:none;padding:14px 0}.mobile-show-detail .batch-ticket-list{display:none}.mobile-show-detail .batch-ticket-detail{display:block}.mobile-back{display:inline-flex}.batch-ticket{min-height:110px}.ticket-detail-head .button-row{width:100%;justify-content:flex-end}}
</style>
