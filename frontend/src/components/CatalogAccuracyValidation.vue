<script setup>
import { computed, nextTick, onActivated, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import { BookOpenCheck, ChevronLeft, ChevronRight, Play, RefreshCw, X } from 'lucide-vue-next'
import { INVOICE_FIELDS, errorFeedback, formatDate, formatFieldValue } from '../api/client.js'
import { governanceApi } from '../api/governance.js'
import { accuracyCheckLabel, accuracyCheckResult, accuracyFailureMessage, accuracyStatusLabels, createCatalogAccuracyValidation } from '../views/catalogAccuracyValidation.js'

const props = defineProps({ indexVersion: { type: String, required: true }, indexActive: Boolean,
  kind: { type: String, default: 'catalog' } })
const emit = defineEmits(['acceptance'])
const isMemory = props.kind === 'memory'
const title = isMemory ? '正式案例记忆准确性验收' : '正式目录准确性验收'
const dialogTitle = isMemory ? '确认启动正式案例验收' : '确认启动正式目录验收'
const validationApi = isMemory ? {
  previewCatalogAccuracy: governanceApi.previewMemoryAccuracy,
  startCatalogAccuracy: governanceApi.startMemoryAccuracy,
  retryCatalogAccuracy: governanceApi.retryMemoryAccuracy,
  catalogAccuracyValidation: governanceApi.memoryAccuracyValidation,
  issueCatalogAccuracy: governanceApi.issueMemoryAccuracy,
} : governanceApi
const validation = createCatalogAccuracyValidation({ api: validationApi,
  indexKey: isMemory ? 'index_version' : 'semantic_index_version',
  onAcceptance: reference => emit('acceptance', reference) })
const { state, canPreview, canStart, canResume, resumeOnly, canIssue, canRetry, canNewAttempt } = validation
const retryBlockMessage = computed(() => ({
  existing_execution_evidence: state.session?.new_attempt_allowed
    ? (state.session?.recovery?.reuse_baseline
      ? '已核验保存的识别结果；模式建议和后续结果未保存。可复用baseline准备独立验收，确认费用后执行剩余匹配；旧Run及预算保留。'
      : '上次3次模型发送均暂时失败，不能恢复原Run。可准备独立新验收，确认费用后启动；旧记录保留。')
    : '已有模型发送、审核或结果证据，需先核对运行证据，不能直接重新执行。',
  retry_limit_exhausted: '同一验收快照的人工重试次数已达3次，请核对依赖和失败证据。',
  index_active: '该索引已激活，不能重试验收。',
}[state.session?.retry_block_reason] || ''))
const sources = ref([])
const offset = ref(0)
const nextOffset = ref(null)
const listBusy = ref(false)
const listError = ref('')
const detail = ref(null)
const source = ref(null)
const detailError = ref('')
const imageUrl = ref('')
const page = ref(1)
const detailBusy = ref(false)
const originalOpen = ref(false)
const dialogRef = ref(null)
const reasonRef = ref(null)
let previousFocus = null
let listGeneration = 0
let detailGeneration = 0
let suspended = false
const fields = computed(() => Object.entries(INVOICE_FIELDS).map(([field_path, display_name]) => ({
  field_path, display_name: state.session?.fields?.find(field => field.field_path === field_path)?.display_name || display_name,
})))
const locked = computed(() => state.busy || state.uncertain || resumeOnly.value || props.indexActive ||
  ['running', 'review_required'].includes(state.session?.status))
const statusLabel = computed(() => props.indexActive ? accuracyStatusLabels.active
  : accuracyStatusLabels[state.session?.status || 'idle'] || '未知验收状态')
const failureMessage = computed(() => accuracyFailureMessage(state.session?.failure_code))

watch(() => state.confirmOpen, async open => {
  if (open) {
    previousFocus = document.activeElement
    await nextTick()
    reasonRef.value?.focus()
  } else {
    await nextTick()
    if (previousFocus?.isConnected) previousFocus.focus()
    previousFocus = null
  }
})

function handleDialogKey(event) {
  if (event.key === 'Escape' && !state.busy) state.confirmOpen = false
  if (event.key !== 'Tab') return
  const controls = [...(dialogRef.value?.querySelectorAll('button:not([disabled]), textarea:not([disabled])') || [])]
  const first = controls[0]
  const last = controls.at(-1)
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus() }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus() }
}

function releaseImage() {
  if (imageUrl.value) URL.revokeObjectURL(imageUrl.value)
  imageUrl.value = ''
}

async function loadSources(next = 0) {
  if (suspended) return
  const current = ++listGeneration
  listBusy.value = true
  listError.value = ''
  try {
    const result = await governanceApi.goldSources({ gold_status: 'frozen', offset: next, limit: 30 })
    if (current !== listGeneration || suspended) return
    sources.value = result.items
    offset.value = next
    nextOffset.value = result.next_offset
  } catch (cause) {
    if (current === listGeneration && !suspended) listError.value = errorFeedback(cause).message
  } finally {
    if (current === listGeneration && !suspended) listBusy.value = false
  }
}

async function loadImage(current, documentId) {
  const requestedPage = page.value
  releaseImage()
  try {
    const blob = await governanceApi.goldPage(documentId, requestedPage)
    if (current !== detailGeneration || suspended || page.value !== requestedPage) return
    imageUrl.value = URL.createObjectURL(blob)
  } catch (cause) {
    if (current === detailGeneration && !suspended && page.value === requestedPage) detailError.value = errorFeedback(cause).message
  }
}

async function loadDetail() {
  const current = ++detailGeneration
  const documentId = state.documentId
  releaseImage()
  detail.value = null
  source.value = null
  detailError.value = ''
  page.value = 1
  detailBusy.value = false
  if (!documentId || suspended || !originalOpen.value) return
  detailBusy.value = true
  try {
    const [fact, original] = await Promise.all([
      governanceApi.frozenGoldDetail(documentId), governanceApi.goldSource(documentId),
    ])
    if (current !== detailGeneration || suspended) return
    detail.value = fact
    source.value = original
    await loadImage(current, documentId)
  } catch (cause) {
    if (current === detailGeneration && !suspended) detailError.value = errorFeedback(cause).message
  } finally {
    if (current === detailGeneration && !suspended) detailBusy.value = false
  }
}

function movePage(delta) {
  page.value += delta
  void loadImage(++detailGeneration, state.documentId)
}

function toggleOriginal(event) {
  originalOpen.value = event.target.open
  if (originalOpen.value && !detail.value && !detailBusy.value) void loadDetail()
}

function toggleField(path, checked) {
  validation.select(state.documentId, checked ? [...state.targets, path] : state.targets.filter(item => item !== path))
}

function stop() {
  suspended = true
  listGeneration++
  detailGeneration++
  listBusy.value = false
  detailBusy.value = false
  releaseImage()
  validation.stop()
}

watch(() => props.indexVersion, version => {
  detailGeneration++
  releaseImage()
  detail.value = null
  source.value = null
  if (!suspended) {
    void validation.open(version, props.indexActive)
    if (!props.indexActive) void loadSources()
  }
}, { immediate: true })
watch(() => props.indexActive, active => { state.active = active })
watch(() => state.documentId, () => { void loadDetail() })
onActivated(() => {
  if (!suspended) return
  suspended = false
  void validation.open(props.indexVersion, props.indexActive)
  if (!props.indexActive) void loadSources(offset.value)
  void loadDetail()
})
onDeactivated(stop)
onBeforeUnmount(stop)
</script>

<template>
  <section class="catalog-accuracy" :aria-label="title">
    <header class="section-head">
      <h3>{{ title }}</h3>
      <button class="icon-btn" title="读取服务端验收状态" aria-label="读取服务端验收状态"
        :disabled="state.busy" @click="validation.refresh()"><RefreshCw :size="16" /></button>
    </header>
    <p role="status" aria-live="polite">{{ statusLabel }}<span v-if="state.busy"> · 正在读取或提交</span></p>
    <p v-if="state.error" role="alert">{{ state.error }}</p>
    <p v-if="failureMessage" role="alert">{{ failureMessage }}</p>
    <p v-if="retryBlockMessage" role="alert">{{ retryBlockMessage }}</p>
    <p v-if="state.uncertain">状态待核对，请先读取服务端验收状态。</p>
    <div class="gold-selection">
      <label>冻结 Gold
        <select :value="state.documentId" :disabled="locked || listBusy" @change="validation.select($event.target.value, state.targets)">
          <option value="">请选择冻结 Gold</option>
          <option v-if="state.documentId && !sources.some(item => item.document_id === state.documentId)" :value="state.documentId">已恢复的冻结 Gold</option>
          <option v-for="(item, index) in sources" :key="item.document_id" :value="item.document_id">
            {{ item.template_group || '未分组' }} · {{ formatDate(item.created_at) }} · 第 {{ offset + index + 1 }} 份
          </option>
        </select>
      </label>
      <div class="button-row">
        <button class="icon-btn" title="上一页 Gold" aria-label="上一页 Gold" :disabled="listBusy || offset === 0" @click="loadSources(Math.max(0, offset - 30))"><ChevronLeft :size="16" /></button>
        <button class="icon-btn" title="下一页 Gold" aria-label="下一页 Gold" :disabled="listBusy || nextOffset == null" @click="loadSources(nextOffset)"><ChevronRight :size="16" /></button>
        <button class="icon-btn" title="刷新 Gold 列表" aria-label="刷新 Gold 列表" :disabled="listBusy" @click="loadSources(offset)"><RefreshCw :size="16" /></button>
      </div>
    </div>
    <p v-if="listError" role="alert">{{ listError }}</p>
    <p v-else-if="!props.indexActive && !listBusy && !sources.length">暂无冻结 Gold</p>
    <details v-if="state.documentId" class="technical-details" @toggle="toggleOriginal">
      <summary>查看冻结 Gold 与原件</summary>
      <p v-if="detailBusy" role="status">正在读取原件</p>
      <p v-if="detailError" role="alert">{{ detailError }}</p>
      <div v-if="source" class="button-row">
        <button class="icon-btn" title="上一页原件" aria-label="上一页原件" :disabled="page <= 1 || detailBusy" @click="movePage(-1)"><ChevronLeft :size="16" /></button>
        <span>第 {{ page }} / {{ source.page_count }} 页</span>
        <button class="icon-btn" title="下一页原件" aria-label="下一页原件" :disabled="page >= source.page_count || detailBusy" @click="movePage(1)"><ChevronRight :size="16" /></button>
      </div>
      <img v-if="imageUrl" :src="imageUrl" alt="所选冻结 Gold 原件" class="gold-image" />
      <dl v-if="detail" class="gold-values">
        <div v-for="field in fields" :key="field.field_path"><dt>{{ field.display_name }}</dt><dd>{{ formatFieldValue(field.field_path, detail.fields?.[field.field_path]?.value) }}</dd></div>
      </dl>
    </details>
    <fieldset :disabled="locked" class="accuracy-fields">
      <legend>验收目标字段（{{ state.targets.length }} / 18）</legend>
      <label class="all-fields"><input type="checkbox" :checked="state.targets.length === 18" :indeterminate="state.targets.length > 0 && state.targets.length < 18"
        @change="validation.select(state.documentId, $event.target.checked ? Object.keys(INVOICE_FIELDS) : [])" />全选</label>
      <label v-for="field in fields" :key="field.field_path"><input type="checkbox" :checked="state.targets.includes(field.field_path)"
        @change="toggleField(field.field_path, $event.target.checked)" />{{ field.display_name }}</label>
    </fieldset>
    <ul v-if="state.session?.checks?.length" class="accuracy-checks">
      <li v-for="check in state.session.checks" :key="check.code">{{ accuracyCheckLabel(check.code) }}：{{ accuracyCheckResult(check) }}</li>
    </ul>
    <p v-if="state.session?.status === 'review_required'">业务提取仍需人工审核。人工审核可完成提取，但目标字段若依赖人工确认，本次自动准确性验收仍不能通过；请先核对运行证据和待审原因。</p>
    <div class="button-row">
      <button class="secondary-btn" :disabled="!canPreview" @click="validation.preview()"><BookOpenCheck :size="16" />预检</button>
      <button v-if="resumeOnly" class="primary-btn" :disabled="!canResume" @click="validation.requestResume()"><Play :size="16" />恢复同一个 Run</button>
      <button v-else class="primary-btn" :disabled="!canStart" @click="validation.requestStart()"><Play :size="16" />确认启动验收</button>
      <button class="secondary-btn" :disabled="!canIssue" @click="validation.issue()"><BookOpenCheck :size="16" />签发验收记录</button>
      <button v-if="state.session?.status === 'failed'" class="primary-btn" :disabled="!canRetry"
        @click="validation.requestRetry()"><RefreshCw :size="16" />重试同一个验收 Run</button>
      <button v-if="canNewAttempt" type="button" class="primary-btn" @click="validation.newAttemptPreview()"><BookOpenCheck :size="16" />准备独立验收预检</button>
    </div>
    <p v-if="state.notice" class="context-note" role="status" aria-live="polite">{{ state.notice }}</p>
    <p v-if="state.session?.recovery?.reuse_baseline" class="context-note">已保存：原始识别及 OCR baseline；未保存：模式建议、记忆阶段结果。新尝试复用识别证据，不重新调用 Vision/OCR；剩余模式匹配可能收费，仍需通过最终校验。</p>
    <p v-if="state.session?.recovery_block_reason" class="context-note">保存的阶段证据未通过核验，不能自动复用或启动，请先核对来源完整性。</p>
    <details v-if="state.session" class="technical-details">
      <summary>查看验收绑定与引用</summary>
      <dl class="gold-values">
        <div v-if="isMemory"><dt>案例索引</dt><dd>{{ state.session.binding?.index_version }}</dd></div>
        <div v-if="isMemory"><dt>案例 manifest</dt><dd>{{ state.session.binding?.manifest_checksum }}</dd></div>
        <div><dt>目录版本</dt><dd>{{ state.session.binding?.catalog_version || '未记录' }}</dd></div>
        <div><dt>索引版本</dt><dd>{{ state.session.binding?.semantic_index_version || '未记录' }}</dd></div>
        <div><dt>Run</dt><dd>{{ state.session.run_id || '未启动' }}</dd></div>
        <div v-if="state.session.previous_run_id"><dt>上次失败 Run</dt><dd>{{ state.session.previous_run_id }}</dd></div>
        <div v-if="state.session.attempt_number > 1"><dt>独立尝试</dt><dd>{{ state.session.attempt_number }} / 3</dd></div>
        <div v-if="state.session.send_count != null"><dt>累计模型发送</dt><dd>{{ state.session.send_count }}</dd></div>
        <div v-if="state.session.retry_failure_code"><dt>队列失败类型</dt><dd>{{ state.session.retry_failure_code }}</dd></div>
        <div><dt>Gold 文档</dt><dd>{{ state.session.gold?.document_id || '未记录' }}</dd></div>
        <div><dt>文档 checksum</dt><dd>{{ state.session.gold?.document_checksum || '未记录' }}</dd></div>
        <div><dt>Gold checksum</dt><dd>{{ state.session.gold?.gold_checksum || '未记录' }}</dd></div>
        <div><dt>Schema</dt><dd>{{ state.session.gold?.schema_version || '未记录' }}</dd></div>
        <div><dt>预检对象</dt><dd>{{ state.session.preview_reference?.object_id || '未记录' }}</dd></div>
        <div><dt>预检 checksum</dt><dd>{{ state.session.preview_reference?.checksum || '未记录' }}</dd></div>
        <div><dt>验收对象</dt><dd>{{ state.session.acceptance_reference?.object_id || '未签发' }}</dd></div>
        <div><dt>验收 checksum</dt><dd>{{ state.session.acceptance_reference?.checksum || '未签发' }}</dd></div>
        <div v-if="state.session.failure_code"><dt>失败码</dt><dd>{{ state.session.failure_code }}</dd></div>
        <div v-if="state.session.trace_id"><dt>Trace</dt><dd>{{ state.session.trace_id }}</dd></div>
      </dl>
    </details>
    <Teleport to="body">
      <div v-if="state.confirmOpen" class="dialog-backdrop" @click.self="!state.busy && (state.confirmOpen = false)">
        <section ref="dialogRef" class="dialog" role="dialog" aria-modal="true" :aria-label="state.confirmMode !== 'start' ? '确认恢复同一个验收 Run' : dialogTitle" aria-describedby="catalog-accuracy-cost" @keydown="handleDialogKey">
          <header><strong>{{ state.confirmMode !== 'start' ? '确认恢复同一个验收 Run' : dialogTitle }}</strong><button class="icon-btn" title="关闭" aria-label="关闭启动确认" :disabled="state.busy" @click="state.confirmOpen = false"><X :size="17" /></button></header>
          <p v-if="state.confirmMode === 'retry'" id="catalog-accuracy-cost">本次重试 {{ state.session?.run_id }}，保留原失败快照、原件、目标字段和版本。后续模型或 OCR 调用可能产生费用，重试不会激活索引。</p>
          <p v-else-if="state.confirmMode === 'resume'" id="catalog-accuracy-cost">本次恢复已登记 Run 的入队，沿用原 Gold、目标字段和预检引用。后续模型或 OCR 调用可能产生费用。</p>
          <p v-else-if="state.session?.recovery?.reuse_baseline" id="catalog-accuracy-cost">本次创建独立新 Run，复用 {{ state.session.recovery.previous_run_id }} 已保存的识别及 OCR baseline，不重新调用 Vision/OCR。剩余模式匹配可能产生费用；失败不会自动再启动。旧 Run、阶段证据和发送预算保留，不自动签发或激活。</p>
          <p v-else-if="state.session?.previous_run_id" id="catalog-accuracy-cost">本次为独立新验收，保留上次失败 Run {{ state.session.previous_run_id }} 及发送记录。将创建新 Run，模型调用可能产生费用，网络故障仍可能导致失败；不会自动激活索引。</p>
          <p v-else id="catalog-accuracy-cost">本次将启动一次正式验收 Run，可能产生模型或 OCR 调用费用。验收目标为 {{ state.targets.length }} 个字段。</p>
          <p>验收完成后仍需单独签发与确认激活。</p>
          <dl class="gold-values">
            <div><dt>目标索引</dt><dd>{{ props.indexVersion }}</dd></div>
            <div><dt>冻结 Gold 原件</dt><dd>{{ state.documentId }}</dd></div>
            <div><dt>原件 checksum</dt><dd>{{ state.session?.gold?.document_checksum || '未记录' }}</dd></div>
            <div><dt>目标字段</dt><dd>{{ fields.filter(field => state.targets.includes(field.field_path)).map(field => field.display_name).join('、') }}</dd></div>
          </dl>
          <label>启动原因<textarea ref="reasonRef" v-model="state.reason" rows="3" maxlength="2000" :disabled="state.busy" /></label>
          <p v-if="state.error" role="alert">{{ state.error }}</p>
          <footer><button class="secondary-btn" :disabled="state.busy" @click="state.confirmOpen = false">取消</button>
            <button class="primary-btn" :disabled="!(state.confirmMode === 'retry' ? canRetry : state.confirmMode === 'resume' ? canResume : canStart) || !state.reason.trim()"
              @click="state.confirmMode === 'retry' ? validation.retry() : state.confirmMode === 'resume' ? validation.resume() : validation.start()"><Play :size="16" />{{ state.busy ? '正在提交' : state.confirmMode !== 'start' ? '确认费用并恢复同一个 Run' : '确认费用并启动一次 Run' }}</button></footer>
        </section>
      </div>
    </Teleport>
  </section>
</template>

<style scoped>
.catalog-accuracy { margin-block: 20px; padding-block: 16px; border-block: 1px solid var(--border, #dce2e7); }
.catalog-accuracy h3 { margin: 0; font-size: 16px; }
.catalog-accuracy .button-row { flex-wrap: wrap; }
.gold-selection { display: flex; align-items: end; gap: 12px; flex-wrap: wrap; }
.gold-selection > label { flex: 1; min-width: 0; display: grid; gap: 6px; }
.gold-selection select { width: 100%; min-width: 0; }
.accuracy-fields { margin-block: 16px; padding: 12px 0; border: 0; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
.accuracy-fields label { display: flex; align-items: center; gap: 8px; overflow-wrap: anywhere; }
.accuracy-fields input { width: 16px; height: 16px; flex: 0 0 16px; }
.all-fields { grid-column: 1 / -1; }
.gold-image { display: block; max-width: 100%; max-height: 560px; object-fit: contain; margin-block: 12px; }
.gold-values { display: grid; gap: 8px; }
.gold-values > div { display: grid; grid-template-columns: 140px minmax(0, 1fr); gap: 8px; }
.gold-values dd { margin: 0; overflow-wrap: anywhere; }
.accuracy-checks { padding-left: 20px; overflow-wrap: anywhere; }
@media (max-width: 640px) { .accuracy-fields { grid-template-columns: repeat(2, minmax(0, 1fr)); } .gold-values > div { grid-template-columns: minmax(0, 1fr); } }
</style>
