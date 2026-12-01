<script setup>
import { computed, onActivated, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { Check, ChevronLeft, ChevronRight, RefreshCw, Search, Sparkles } from 'lucide-vue-next'
import PageHeader from '../components/PageHeader.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { INVOICE_FIELDS, errorFeedback } from '../api/client.js'
import { governanceApi } from '../api/governance.js'
import { useTaskPage } from '../composables/useTaskPage.js'

const sources = ref([])
const offset = ref(0)
const nextOffset = ref(null)
const source = ref(null)
const runQuery = ref('')
const page = ref(1)
const pageUrl = ref('')
const ocrBoxes = ref([])
const ocrNotice = ref('')
const labels = ref([])
const job = ref(null)
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const message = ref('')
const canvas = ref(null)
const draft = reactive({ box: null, observed_label: '', canonical_field_path: '', reason: '' })
const task = useTaskPage('alias-annotations', () => ({ available: ['select', ...(source.value ? ['labels', 'aliases'] : [])], refs: { runId: source.value?.run_id || null }, blocked: source.value ? '' : '请先选择或查询已完成提取的原件，再读取字段标签与候选映射。' }), async refs => { if (refs.runId && refs.runId !== source.value?.run_id) await openRun(refs.runId) })
const drawing = ref(null)
let generation = 0
let pageGeneration = 0
let pollTimer = null

const fields = Object.entries(INVOICE_FIELDS)
const canSave = computed(() => Boolean(source.value && draft.box && draft.observed_label.trim()
  && draft.canonical_field_path && draft.reason.trim()))

function clearPage() {
  pageGeneration++
  if (pageUrl.value) URL.revokeObjectURL(pageUrl.value)
  pageUrl.value = ''
  ocrBoxes.value = []
  ocrNotice.value = ''
}
async function loadSources(newOffset = 0) {
  loading.value = true
  error.value = ''
  try {
    const result = await governanceApi.aliasSources(newOffset)
    sources.value = result.items
    offset.value = newOffset
    nextOffset.value = result.next_offset
  } catch (cause) { error.value = errorFeedback(cause).message }
  finally { loading.value = false }
}
async function openRun(runId) {
  const current = ++generation
  clearTimeout(pollTimer)
  clearPage()
  source.value = null
  labels.value = []
  job.value = null
  draft.box = null
  error.value = ''
  try {
    const detail = await governanceApi.aliasSource(runId.trim())
    if (current !== generation) return
    source.value = detail
    runQuery.value = detail.run_id
    page.value = 1
    const loadedLabels = await governanceApi.aliasLabels(detail.run_id)
    if (current !== generation) return
    labels.value = loadedLabels
    await loadPage(current)
  } catch (cause) { if (current === generation) error.value = errorFeedback(cause).message }
}
async function loadPage(current = generation) {
  if (!source.value) return
  clearPage()
  const requestedPage = page.value
  const requestGeneration = pageGeneration
  draft.box = null
  try {
    const blob = await governanceApi.aliasPage(source.value.run_id, requestedPage)
    if (current !== generation || requestGeneration !== pageGeneration) return
    pageUrl.value = URL.createObjectURL(blob)
    try {
      const boxes = await governanceApi.aliasOcr(source.value.run_id, requestedPage)
      if (current === generation && requestGeneration === pageGeneration) ocrBoxes.value = boxes
    }
    catch (cause) {
      if (current === generation && requestGeneration === pageGeneration) {
        ocrBoxes.value = []
        ocrNotice.value = cause.status === 503 ? 'OCR 暂不可用，可直接在原件上框选并录入标签。' : errorFeedback(cause).message
      }
    }
  } catch (cause) { if (current === generation) error.value = errorFeedback(cause).message }
}
function selectPage(next) {
  if (!source.value || next < 1 || next > source.value.page_count) return
  page.value = next
  void loadPage()
}
function position(event) {
  const bounds = canvas.value.getBoundingClientRect()
  return [Math.max(0, Math.min(1, (event.clientX - bounds.left) / bounds.width)),
    Math.max(0, Math.min(1, (event.clientY - bounds.top) / bounds.height))]
}
function startBox(event) {
  if (!pageUrl.value) return
  drawing.value = position(event)
  canvas.value.setPointerCapture(event.pointerId)
}
function finishBox(event) {
  if (!drawing.value) return
  const [x, y] = position(event)
  const [startX, startY] = drawing.value
  drawing.value = null
  if (Math.abs(x - startX) < 0.01 || Math.abs(y - startY) < 0.01) return
  draft.box = [Math.min(x, startX), Math.min(y, startY), Math.max(x, startX), Math.max(y, startY)]
}
function chooseBox(item) {
  if (!item.bounding_box) return
  const box = item.bounding_box
  if (box.length !== 4 || box.some((value) => !Number.isFinite(value) || value < 0 || value > 1)) return
  draft.box = box
  draft.observed_label = item.text || item.observed_label || ''
  if (item.candidate_field_paths?.length === 1) draft.canonical_field_path = item.candidate_field_paths[0]
}
function boxStyle(box) {
  return { left: `${box[0] * 100}%`, top: `${box[1] * 100}%`,
    width: `${(box[2] - box[0]) * 100}%`, height: `${(box[3] - box[1]) * 100}%` }
}
async function save() {
  if (!canSave.value || saving.value) return
  saving.value = true
  error.value = ''
  try {
    const saved = await governanceApi.submitAliasLabel(source.value.run_id, {
      page_number: page.value, box: draft.box,
      observed_label: draft.observed_label.trim(), canonical_field_path: draft.canonical_field_path,
      reason: draft.reason.trim(),
    })
    labels.value = await governanceApi.aliasLabels(source.value.run_id)
    message.value = saved.candidate_status === 'approved'
      ? '标注已计入已有同义字段的申请次数，无需重复审批。'
      : `标注已保存，候选 ${saved.candidate_id} 待审批。`
    draft.box = null
    draft.observed_label = ''
    draft.reason = ''
    task.saved()
  } catch (cause) { error.value = errorFeedback(cause).message }
  finally { saving.value = false }
}
async function refreshJob() {
  if (!job.value) return
  const jobId = job.value.job_id
  const current = generation
  try {
    const latest = await governanceApi.aliasSuggestionJob(jobId)
    if (current !== generation || job.value?.job_id !== jobId) return
    job.value = latest
    if (['pending', 'processing'].includes(job.value.status)) pollTimer = setTimeout(refreshJob, 3000)
  } catch (cause) { if (current === generation) error.value = errorFeedback(cause).message }
}
async function suggest() {
  if (!source.value) return
  const current = generation
  const runId = source.value.run_id
  error.value = ''
  try {
    const requested = await governanceApi.requestAliasSuggestions(runId)
    if (current !== generation) return
    job.value = requested
    clearTimeout(pollTimer)
    if (['pending', 'processing'].includes(job.value.status)) pollTimer = setTimeout(refreshJob, 3000)
  } catch (cause) { if (current === generation) error.value = errorFeedback(cause).message }
}
async function chooseSuggestion(item) {
  if (!source.value || item.page_number < 1 || item.page_number > source.value.page_count) return
  const current = generation
  page.value = item.page_number
  await loadPage()
  if (current === generation && page.value === item.page_number && pageUrl.value) chooseBox(item)
}
onMounted(() => {
  void loadSources()
})
onActivated(() => {
  const recent = sessionStorage.getItem('invoice-intelligence-alias-run-id')
  if (recent) { sessionStorage.removeItem('invoice-intelligence-alias-run-id'); void openRun(recent) }
})
onBeforeUnmount(() => { generation++; clearTimeout(pollTimer); clearPage() })
</script>

<template>
  <div>
    <PageHeader eyebrow="字段治理" title="原件字段标注" description="选择发票原件，核对可见标签及标准字段，再提交映射候选。候选审批后才可用于字段绑定。" />
    <div v-if="error" class="alert error" role="alert">{{ error }}</div>
    <div v-if="message" class="alert neutral" role="status">{{ message }}</div>
    <section class="surface alias-source-section">
      <header class="section-head"><div><span>同租户受控原件</span><h2>选择发票</h2></div><button class="icon-btn" title="刷新列表" @click="loadSources(offset)"><RefreshCw :size="17" /></button></header>
      <div class="lookup"><label>按 run_id 查询<input v-model="runQuery" placeholder="run_..." @keyup.enter="openRun(runQuery)" /></label><button class="icon-btn" title="查询发票" @click="openRun(runQuery)"><Search :size="17" /></button></div>
      <div class="alias-source-list"><button v-for="item in sources" :key="item.run_id" type="button" :class="{ selected: source?.run_id === item.run_id }" @click="openRun(item.run_id)"><code>{{ item.run_id }}</code><StatusBadge :value="item.status" /><span>{{ new Date(item.created_at).toLocaleString('zh-CN') }}</span></button></div>
      <div class="button-row"><button class="icon-btn" title="上一页" :disabled="offset === 0 || loading" @click="loadSources(Math.max(0, offset - 30))"><ChevronLeft :size="17" /></button><button class="icon-btn" title="下一页" :disabled="nextOffset === null || loading" @click="loadSources(nextOffset)"><ChevronRight :size="17" /></button></div>
    </section>
    <template v-if="source">
      <div class="alias-layout">
        <section class="alias-document-section">
          <header class="section-head"><div><span>{{ source.mime_type }}</span><h2>原件第 {{ page }} / {{ source.page_count }} 页</h2></div><div class="button-row"><button class="icon-btn" title="上一页" :disabled="page <= 1" @click="selectPage(page - 1)"><ChevronLeft :size="17" /></button><button class="icon-btn" title="下一页" :disabled="page >= source.page_count" @click="selectPage(page + 1)"><ChevronRight :size="17" /></button></div></header>
          <div ref="canvas" class="alias-page" @pointerdown="startBox" @pointerup="finishBox"><img v-if="pageUrl" :src="pageUrl" alt="当前发票原件页面" draggable="false" /><div v-if="draft.box" class="alias-selected-box" :style="boxStyle(draft.box)"></div></div>
          <div v-if="ocrBoxes.length" class="alias-ocr-list"><strong>OCR 文字框</strong><button v-for="(item, index) in ocrBoxes" :key="index" type="button" @click="chooseBox(item)">{{ item.text }}</button></div>
          <p v-if="ocrNotice" class="context-note">{{ ocrNotice }}</p>
        </section>
        <section class="alias-form-section">
          <header class="section-head"><div><span>当前原件证据</span><h2>字段标签标注</h2></div></header>
          <label>原件上的标签<input v-model="draft.observed_label" maxlength="256" placeholder="例如：采票号" /></label>
          <label>标准字段<select v-model="draft.canonical_field_path"><option value="">选择字段</option><option v-for="[path, name] in fields" :key="path" :value="path">{{ name }} · {{ path }}</option></select></label>
          <label>确认原因<input v-model="draft.reason" maxlength="512" placeholder="说明标签与字段的对应关系" /></label>
          <p class="context-note">{{ draft.box ? '已选择原件区域' : '在原件上拖动框选标签，或选择 OCR 文字框' }}</p>
          <button class="primary-btn" type="button" :disabled="!canSave || saving" @click="save"><Check :size="16" />提交标注</button>
          <div class="alias-suggestions"><header><strong>模型建议</strong><button class="secondary-btn" type="button" @click="suggest"><Sparkles :size="16" />生成建议</button></header><p v-if="job">状态：{{ job.status }} · 版本：{{ job.model_version || '待运行' }}</p><button v-for="(item, index) in job?.suggestions_json || []" :key="index" type="button" @click="chooseSuggestion(item)">{{ item.observed_label }} · 第 {{ item.page_number }} 页</button><p v-if="job?.status === 'completed' && !job.suggestions_json.length">本次没有可定位的标签建议，可直接在原件上标注。</p></div>
          <div class="alias-label-list"><strong>已提交标注</strong><p v-if="!labels.length">当前原件暂无标注</p><div v-for="item in labels" :key="item.annotation_id"><span>{{ item.observed_label }} → {{ item.canonical_field_path }}</span><small>第 {{ item.page_number }} 页 · {{ item.active ? '已激活' : item.indexed ? '已索引，待评估与激活' : item.candidate_status === 'approved' ? '已审批，待投影' : item.candidate_status === 'pending' ? '待审批' : item.candidate_status }} · {{ item.catalog_version || item.candidate_id.slice(0, 12) }} · {{ item.reason }}</small></div></div>
        </section>
      </div>
    </template>
  </div>
</template>

<style scoped>
.alias-source-section{margin:16px 0}.alias-source-list{display:flex;gap:8px;overflow:auto;padding:10px 0}.alias-source-list button{display:flex;align-items:center;gap:8px;min-width:260px;border:1px solid var(--line);background:transparent;color:inherit;padding:9px;cursor:pointer}.alias-source-list button.selected{border-color:#32a999}.alias-source-list code{font-size:11px}.alias-source-list span{font-size:11px;color:var(--muted)}.alias-layout{display:grid;grid-template-columns:minmax(0,1.4fr) minmax(300px,0.8fr);gap:18px}.alias-document-section,.alias-form-section{min-width:0}.alias-page{position:relative;display:inline-block;max-width:100%;touch-action:none;cursor:crosshair}.alias-page img{display:block;max-width:100%;max-height:75vh;user-select:none}.alias-selected-box{position:absolute;border:2px solid #e7aa51;background:rgba(231,170,81,.13);pointer-events:none}.alias-form-section label{display:grid;gap:6px;margin:12px 0}.alias-form-section input,.alias-form-section select{width:100%}.alias-ocr-list,.alias-suggestions,.alias-label-list{display:flex;flex-wrap:wrap;gap:8px;margin-top:20px}.alias-ocr-list strong,.alias-suggestions header,.alias-label-list strong{width:100%}.alias-ocr-list button,.alias-suggestions>button{border:1px solid var(--line);background:transparent;color:inherit;padding:6px 8px;cursor:pointer}.alias-suggestions header{display:flex;align-items:center;justify-content:space-between}.alias-label-list div{width:100%;display:grid;gap:3px;border-top:1px solid var(--line);padding:8px 0}.alias-label-list small{color:var(--muted)}@media(max-width:850px){.alias-layout{grid-template-columns:1fr}}
</style>
