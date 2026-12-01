<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { ChevronLeft, ChevronRight, RefreshCw, Search, ShieldCheck } from 'lucide-vue-next'
import PageHeader from '../components/PageHeader.vue'
import { INVOICE_FIELDS, errorFeedback, formatCalendarDate, formatFieldValue } from '../api/client.js'
import { governanceApi } from '../api/governance.js'
import { invoiceApi } from '../api/invoice.js'
import { CURRENT_GOLD_SCHEMA_VERSION, isGoldDateField, normalizeGoldDate } from '../api/goldValidation.js'
import { copyGoldFields, goldDraftDifferences, prefillGoldDraft } from './goldDraft.js'
import { useTaskPage } from '../composables/useTaskPage.js'
import { goldReferenceContext, loadCurrentGoldSource, loadGoldReferenceDrafts } from './goldIndependence.js'

const fields = Object.entries(INVOICE_FIELDS)
const independent = ref(true)
const acceptanceReference = ref(null)
function receiveAcceptanceReference(event) {
  acceptanceReference.value = goldReferenceContext(event.detail, selected.value?.document_id,
    sourceDetail.value?.document_checksum, fields.map(([path]) => path))
}
onMounted(() => window.addEventListener('invoice:acceptance-reference', receiveAcceptanceReference))
onBeforeUnmount(() => window.removeEventListener('invoice:acceptance-reference', receiveAcceptanceReference))
const filters = reactive({ run_id: '', document_id: '', date: '' })
const sources = ref([])
const nextOffset = ref(null)
const offset = ref(0)
const selected = ref(null)
const task = useTaskPage('gold', () => ({
  available: ['select', ...(selected.value ? ['annotate'] : []), ...(caseFact.value?.status === 'open' && caseFact.value?.annotation_count ? ['adjudicate', ...(comparison.value && !changes.value.length ? ['freeze'] : [])] : []), ...(caseFact.value?.status === 'frozen' ? ['freeze'] : [])],
  refs: { documentId: selected.value?.document_id || null },
  blocked: selected.value && sourceDetail.value ? '' : selected.value ? '正在读取原件及当前 Gold 状态；读取失败时请重新读取。' : '请选择当前原件。旧 Schema 记录保留查看和显式修订边界。',
}), async refs => {
  if (!refs.documentId || refs.documentId === selected.value?.document_id) return
  const item = sources.value.find(source => source.document_id === refs.documentId)
  if (item) await openSource(item)
  else {
    filters.document_id = refs.documentId; await loadSources(0)
    const found = sources.value.find(source => source.document_id === refs.documentId)
    if (found) await openSource(found)
  }
})
const sourceDetail = ref(null)
const caseFact = ref(null)
const comparison = ref(null)
const page = ref(1)
const pageUrl = ref('')
const canvas = ref(null)
const drawing = ref(null)
const box = ref(null)
const targetField = ref(fields[0][0])
const templateGroup = ref('')
const versions = reactive({ schema_version: CURRENT_GOLD_SCHEMA_VERSION, model_version: '', prompt_version: '', catalog_version: '' })
const annotation = reactive(Object.fromEntries(fields.map(([path]) => [path, {
  state: '', value: '', page_number: '', bounding_box: '', observed_text: '',
}])))
const draftSources = reactive({})
const runValues = reactive({})
const runLoadError = ref(false)
const approvedValues = reactive({})
const approvedLoadError = ref(false)
const approvedLoading = ref(false)
const choices = reactive({})
const error = ref('')
const submitError = ref('')
const message = ref('')
const busy = ref(false)
const revision = reactive({ source: '', target: '', field: 'seller_name', value: '' })
const revisionMessage = ref('')
const revisionBusy = ref(false)
const sourceSlot = ref('')
const revisionSnapshot = ref(null)
const revisionSourceFields = ref(null)
const savedRevisionSource = ref('')
const revising = computed(() => caseFact.value?.status === 'open' && caseFact.value.annotation_count > 0)
const sourceSnapshotChanged = computed(() => comparison.value && revisionSnapshot.value &&
  (comparison.value.document_checksum !== revisionSnapshot.value.document_checksum ||
   JSON.stringify(comparison.value.annotation_checksums) !== JSON.stringify(revisionSnapshot.value.annotation_checksums)))
const changes = computed(() => goldDraftDifferences(annotation, revisionSourceFields.value))
let generation = 0

async function changeReferenceMode(event) {
  const next = event.target.value === 'true'
  await task.changeObject(async () => {
    independent.value = next
    if (selected.value) await openSource(selected.value, { discard: true })
  })
  event.target.value = String(independent.value)
}

async function draftRevision() {
  if (revisionBusy.value) return
  revisionBusy.value = true
  revisionMessage.value = ''
  try {
    const source = await governanceApi.frozenGoldDetail(revision.source.trim())
    const draft = await governanceApi.draftGoldRevision(revision.source.trim(), {
      target_document_id: revision.target.trim(), expected_gold_checksum: source.gold_checksum,
      field_path: revision.field, value: revision.value,
    })
    revisionMessage.value = `待裁决标注已建立：${draft.document_id} · ${draft.status}；旧 Gold 未修改。`
    filters.document_id = draft.document_id
    await loadSources(0)
  } catch (cause) { revisionMessage.value = failure(cause) }
  finally { revisionBusy.value = false }
}

function failure(cause) {
  if (cause.goldConflict) return cause.goldConflict
  if (cause.goldValidationError) return cause.goldValidationError
  if (cause.status === 503) return 'Gold 私有 Bucket 或依赖尚未配置，当前不能保存或读取标注。'
  return errorFeedback(cause).message
}
function displayGoldField(path, item) {
  if (!item || path !== 'invoice_date' || item.state !== 'present') return JSON.stringify(item)
  return JSON.stringify({ ...item, value: formatFieldValue(path, item.value) })
}
function clearPage() {
  if (pageUrl.value) URL.revokeObjectURL(pageUrl.value)
  pageUrl.value = ''
  box.value = null
}
function resetDraft() {
  for (const [path] of fields) Object.assign(annotation[path], {
    state: '', value: '', page_number: '', bounding_box: '', observed_text: '',
  })
  for (const key of Object.keys(draftSources)) delete draftSources[key]
  for (const key of Object.keys(runValues)) delete runValues[key]
  runLoadError.value = false
  for (const key of Object.keys(approvedValues)) delete approvedValues[key]
  approvedLoadError.value = false
  approvedLoading.value = false
  for (const key of Object.keys(choices)) delete choices[key]
}
async function loadApprovedDrafts(item, current, prefill = false) {
  approvedLoading.value = true
  const candidates = new Map()
  let cursor = null
  const seenCursors = new Set()
  do {
    const page = await governanceApi.admissions({ status: 'approved', run_id: item.run_id,
      limit: 100, ...(cursor ? { cursor } : {}) })
    if (current !== generation) return
    for (const admission of page.items || []) {
      if (admission.document_id !== item.document_id || admission.schema_version !== versions.schema_version ||
        !admission.is_reviewed || !admission.is_valid ||
        !['confirmed_correct', 'corrected'].includes(admission.label_type) ||
        !Object.hasOwn(annotation, admission.field_path) ||
        (admission.reviewed_value !== null &&
          !['string', 'number', 'boolean'].includes(typeof admission.reviewed_value))) continue
      const values = candidates.get(admission.field_path) || new Set()
      values.add(admission.reviewed_value === null ? null : String(admission.reviewed_value))
      candidates.set(admission.field_path, values)
    }
    cursor = page.next_cursor
    if (cursor && seenCursors.has(cursor)) throw new Error('已批准案例分页游标重复')
    if (cursor) seenCursors.add(cursor)
  } while (cursor)
  let applied = 0
  let conflicts = 0
  for (const [path, values] of candidates) {
    approvedValues[path] = [...values].map((value) => value === null ? '空值（已批准）' : value)
    if (values.size !== 1) { conflicts++; continue }
    if (values.has(null)) continue
    if (prefill && !annotation[path].state && !annotation[path].value) {
      annotation[path].value = path === 'invoice_date'
        ? formatFieldValue(path, [...values][0]) : [...values][0]
    }
    if (prefill) draftSources[path] = '已批准案例草稿'
    applied++
  }
  approvedLoadError.value = false
  approvedLoading.value = false
  if (applied || conflicts) message.value = `${applied} 个字段有人工作参考；${conflicts} 个字段存在不同批准值。${prefill ? '已提供辅助草稿，仍须核对原件。' : '独立核对未预填字段，请保留原件依据。'}`
}
async function loadSources(next = 0) {
  error.value = ''
  try {
    const params = { offset: next, limit: 30 }
    if (filters.run_id.trim()) params.run_id = filters.run_id.trim()
    if (filters.document_id.trim()) params.document_id = filters.document_id.trim()
    if (filters.date) {
      params.created_from = `${filters.date}T00:00:00+08:00`
      const end = new Date(`${filters.date}T00:00:00+08:00`)
      end.setUTCDate(end.getUTCDate() + 1)
      params.created_to = end.toISOString()
    }
    const result = await governanceApi.goldSources(params)
    sources.value = result.items
    nextOffset.value = result.next_offset
    offset.value = next
  } catch (cause) { error.value = failure(cause) }
}
async function loadPage(current = generation) {
  if (!selected.value) return
  clearPage()
  try {
    const blob = await governanceApi.goldPage(selected.value.document_id, page.value)
    if (current !== generation) return
    pageUrl.value = URL.createObjectURL(blob)
  } catch (cause) { if (current === generation) error.value = failure(cause) }
}
async function refreshCase(current = generation) {
  if (!selected.value) return
  try {
    const documentId = selected.value.document_id
    const found = await governanceApi.goldCase(documentId)
    if (current !== generation) return
    caseFact.value = found
    if (found.source_document_id) savedRevisionSource.value = found.source_document_id
    templateGroup.value = found.template_group
    for (const key of Object.keys(versions)) versions[key] = found.versions[key] || ''
    const read = found.status === 'open' && found.annotation_count
      ? await governanceApi.goldComparison(documentId) : null
    if (current === generation) {
      comparison.value = read
      if (read && !revisionSnapshot.value) {
        revisionSnapshot.value = {
          document_checksum: read.document_checksum,
          annotation_checksums: [...read.annotation_checksums],
        }
        if (found.annotation_count === 1) {
          sourceSlot.value = 'first'
          revisionSourceFields.value = copyGoldFields(read.first_fields)
          prefillGoldDraft(annotation, read.first_fields)
        }
      }
    }
    return current === generation
  } catch (cause) {
    if (current !== generation) return
    if (cause.status === 404) { caseFact.value = null; comparison.value = null }
    else if (current === generation) error.value = failure(cause)
    return false
  }
}
async function adoptLatestSnapshot() {
  if (!await refreshCase()) return
  if (!revising.value || !comparison.value || !sourceSnapshotChanged.value) return
  if (!window.confirm('请核对最新来源标注。确认采用最新快照继续修订？当前表单输入将保留。')) return
  revisionSnapshot.value = {
    document_checksum: comparison.value.document_checksum,
    annotation_checksums: [...comparison.value.annotation_checksums],
  }
  if (sourceSlot.value) {
    revisionSourceFields.value = copyGoldFields(comparison.value[`${sourceSlot.value}_fields`])
  }
  submitError.value = ''
  message.value = '已采用最新来源快照，当前修改已保留；请核对差异后保存。'
}
async function openSource(item, options = {}) {
  if (!options.discard && selected.value && changes.value.length &&
    !window.confirm('当前表单有未保存修改。确认放弃修改并切换原件？')) return
  const current = ++generation
  selected.value = item
  acceptanceReference.value = null
  sourceDetail.value = null
  caseFact.value = null
  comparison.value = null
  page.value = 1
  clearPage()
  resetDraft()
  if (!options.discard) savedRevisionSource.value = ''
  sourceSlot.value = ''
  revisionSnapshot.value = null
  revisionSourceFields.value = null
  templateGroup.value = ''
  Object.assign(versions, { schema_version: CURRENT_GOLD_SCHEMA_VERSION, model_version: '',
    prompt_version: '', catalog_version: '' })
  error.value = ''
  submitError.value = ''
  message.value = ''
  try {
    if (!await loadCurrentGoldSource({ load: () => governanceApi.goldSource(item.document_id),
      current: () => current === generation, apply: detail => { sourceDetail.value = detail } })) return
    await Promise.all([
      loadPage(current),
      ...(item.gold_status === 'unannotated' ? [] : [refreshCase(current)]),
    ])
    if (current !== generation) return
    await loadGoldReferenceDrafts({ independent: independent.value,
      current: () => current === generation,
      loadRun: async () => { try {
      const result = item.run_id ? await invoiceApi.result(item.run_id) : null
      if (current !== generation) return
      const invoice = result?.result?.invoice
      if (invoice && typeof invoice === 'object') {
        const legacy = 'attribute_2' in invoice
        for (const [path] of fields) {
          if (!Object.hasOwn(invoice, path)) continue
          runValues[path] = invoice[path]
          if (invoice[path] === null || invoice[path] === undefined) continue
          if (!annotation[path].state && !annotation[path].value) {
            annotation[path].value = path === 'invoice_date'
              ? formatFieldValue(path, invoice[path]) : String(invoice[path])
          }
          draftSources[path] = legacy ? '旧 Run 提取结果草稿' : '本次提取结果草稿'
        }
        message.value = '提取结果仅作草稿。请逐项核对原件并选择字段状态；可读字段仍须框选并录入可见原文。'
      }
    } catch { if (current === generation) runLoadError.value = true } },
      loadHuman: async prefill => { try { if (item.run_id) await loadApprovedDrafts(item, current, prefill) }
    catch (cause) {
      if (current === generation) {
        approvedLoadError.value = true
        approvedLoading.value = false
        message.value = `${message.value} 已批准案例暂不可读取，请继续核对当前草稿。`.trim()
      }
    }
    } })
  } catch (cause) { if (current === generation) error.value = failure(cause) }
}
function selectSourceSlot(event) {
  const slot = event.target.value
  if (!slot) return
  if (changes.value.length && !window.confirm('当前表单有未保存修改。确认放弃修改并读取所选标注？')) {
    event.target.value = sourceSlot.value
    return
  }
  sourceSlot.value = slot
  const source = slot === 'first' ? comparison.value.first_fields : comparison.value.second_fields
  revisionSourceFields.value = copyGoldFields(source)
  prefillGoldDraft(annotation, source, true)
}
function movePage(delta) {
  const next = page.value + delta
  if (next < 1 || next > (sourceDetail.value?.page_count || 0)) return
  page.value = next
  void loadPage()
}
function point(event) {
  const bounds = canvas.value.getBoundingClientRect()
  return [Math.max(0, Math.min(1, (event.clientX - bounds.left) / bounds.width)),
    Math.max(0, Math.min(1, (event.clientY - bounds.top) / bounds.height))]
}
function beginBox(event) {
  if (!pageUrl.value) return
  drawing.value = point(event)
  canvas.value.setPointerCapture(event.pointerId)
}
function finishBox(event) {
  if (!drawing.value) return
  const [x, y] = point(event)
  const [sx, sy] = drawing.value
  drawing.value = null
  if (Math.abs(x - sx) < 0.01 || Math.abs(y - sy) < 0.01) return
  box.value = [Math.min(x, sx), Math.min(y, sy), Math.max(x, sx), Math.max(y, sy)]
  annotation[targetField.value].page_number = String(page.value)
  annotation[targetField.value].bounding_box = box.value.map((value) => value.toFixed(5)).join(',')
}
function buildFields() {
  const payload = {}
  for (const [path, label] of fields) {
    const item = annotation[path]
    if (!item.state) throw new Error(`${label}需要选择存在或不可辨认状态。`)
    if (item.state !== 'present') { payload[path] = { state: item.state, value: null }; continue }
    const coords = item.bounding_box.split(',').map(Number)
    if (!item.value.trim() || !Number.isInteger(Number(item.page_number)) || Number(item.page_number) < 1 ||
      Number(item.page_number) > sourceDetail.value.page_count || coords.length !== 4 ||
      coords.some((value) => !Number.isFinite(value) || value < 0 || value > 1) ||
      coords[2] <= coords[0] || coords[3] <= coords[1] || !item.observed_text.trim()) {
      throw new Error(`${label}需要当前原件的值、页码、有效框和可见原文。`)
    }
    let value = item.value.trim()
    if (isGoldDateField(path, versions.schema_version)) {
      value = normalizeGoldDate(value)
      if (!value) throw new Error(`${label}必须使用有效的 YYYY-MM-DD 或 YYYY/MM/DD 格式。`)
    }
    payload[path] = { state: 'present', value, page_number: Number(item.page_number),
      bounding_box: coords, observed_text: item.observed_text.trim() }
  }
  return payload
}
async function submit() {
  if (!selected.value || busy.value) return
  error.value = ''
  submitError.value = ''
  message.value = ''
  busy.value = true
  try {
    if (revising.value) {
      if (!revisionSnapshot.value || !sourceSlot.value) throw new Error('请先选择修订来源标注。')
      const sourceId = selected.value.document_id
      const saved = await governanceApi.reviseGoldDraft(sourceId, {
        ...revisionSnapshot.value, fields: buildFields(),
      })
      savedRevisionSource.value = sourceId
      filters.document_id = saved.document_id
      filters.run_id = ''
      filters.date = ''
      const item = { document_id: saved.document_id, run_id: null, gold_status: saved.status,
        annotation_count: saved.annotation_count }
      sources.value = [item, ...sources.value.filter((entry) => entry.document_id !== saved.document_id)]
      await openSource(item, { discard: true })
      task.saved()
      message.value = `独立修订草稿已保存：${saved.document_id}；来源 ${sourceId} 保持不变。`
      return
    }
    if (!templateGroup.value.trim() || Object.values(versions).some((value) => !value.trim())) {
      throw new Error('请填写模板组、Schema、模型、Prompt 和目录版本。')
    }
    await governanceApi.submitGoldAnnotation(selected.value.document_id, {
      template_group: templateGroup.value.trim(),
      versions: { ...versions },
      fields: buildFields(),
    })
    task.saved()
    await refreshCase()
    message.value = '标注已保存。请对照原件读取标注内容，再确认冻结。'
  } catch (cause) {
    submitError.value = cause instanceof Error && !cause.status ? cause.message : failure(cause)
    error.value = submitError.value
    if (cause.status === 409) await refreshCase()
  }
  finally { busy.value = false }
}
async function freeze() {
  if (!comparison.value || !caseFact.value || busy.value) return
  const differences = comparison.value.disagreements
  if (differences.some((path) => !choices[path])) { error.value = '请逐项选择分歧字段。'; return }
  const single = caseFact.value.annotation_count === 1
  if (!window.confirm(single ? '确认单人核对原件并冻结 Gold？这不是独立复核。' : '确认逐字段裁决并冻结 Gold？')) return
  busy.value = true
  error.value = ''
  try {
    await governanceApi.adjudicateGold(selected.value.document_id,
      Object.fromEntries(differences.map((path) => [path, choices[path]])), comparison.value)
    await refreshCase()
    task.saved()
    message.value = single ? '已单人确认并冻结，审计保留确认人。' : '分歧裁决已冻结。'
  } catch (cause) {
    error.value = failure(cause)
    if (cause.status === 409) await refreshCase()
  } finally { busy.value = false }
}
onMounted(() => { if (!task.refs.value.documentId) void loadSources() })
onBeforeUnmount(() => { generation++; clearPage() })
</script>

<template>
  <div>
    <PageHeader eyebrow="评估与标注" title="Gold 裁决" description="在当前原件上独立标注，比较并裁决分歧，确认后冻结。旧版记录保留原版本与显式修订入口。" />
    <details class="surface">
      <summary>冻结 Gold 的待裁决修订</summary>
      <form class="gold-toolbar" @submit.prevent="draftRevision">
        <label>原冻结文档 ID<input v-model="revision.source" required maxlength="36" /></label>
        <label>同原件新文档 ID<input v-model="revision.target" required maxlength="36" /></label>
        <label>修订字段<select v-model="revision.field"><option v-for="[path, label] in fields" :key="path" :value="path">{{ label }}</option></select></label>
        <label>原件确认值<input v-model="revision.value" required maxlength="4096" /></label>
        <button class="secondary-btn" :disabled="revisionBusy" type="submit"><ShieldCheck :size="16" />建立待裁决标注</button>
      </form>
      <p v-if="revisionMessage" role="status" class="context-note">{{ revisionMessage }}</p>
    </details>
    <section v-show="task.show('select')" class="surface">
      <div class="gold-toolbar">
        <label>Run ID<input v-model="filters.run_id" placeholder="run_id" /></label>
        <label>文档 ID<input v-model="filters.document_id" placeholder="document_id" /></label>
        <label>创建日期<input v-model="filters.date" type="date" /></label>
        <button class="icon-btn" title="查询原件" @click="loadSources(0)"><Search :size="17" /></button>
      </div>
      <p v-if="error" role="alert" class="context-note">{{ error }}</p>
      <div class="gold-sources">
        <button v-for="item in sources" :key="`${item.document_id}:${item.run_id || ''}`" :class="{ selected: selected?.document_id === item.document_id }" @click="task.changeObject(async () => { await openSource(item, { discard: true }); task.go('annotate') })">
          <code>{{ item.run_id || item.document_id }}</code><span>{{ formatCalendarDate(item.created_at) }} · {{ item.gold_status }} · {{ item.annotation_count }} 份标注</span>
        </button>
      </div>
      <div class="button-row">
        <button v-if="offset" class="icon-btn" title="上一页" @click="loadSources(Math.max(0, offset - 30))"><ChevronLeft :size="16" /></button>
        <button v-if="nextOffset !== null" class="icon-btn" title="下一页" @click="loadSources(nextOffset)"><ChevronRight :size="16" /></button>
      </div>
    </section>
    <section v-if="selected && sourceDetail" class="gold-workspace">
      <div class="gold-preview">
        <div class="button-row"><strong>原件 {{ selected.document_id }}</strong>
          <button class="icon-btn" title="上一页" :disabled="page <= 1" @click="movePage(-1)"><ChevronLeft :size="16" /></button>
          <span>{{ page }} / {{ sourceDetail.page_count }}</span>
          <button class="icon-btn" title="下一页" :disabled="page >= sourceDetail.page_count" @click="movePage(1)"><ChevronRight :size="16" /></button>
        </div>
        <label>正在框选字段<select v-model="targetField"><option v-for="[path, label] in fields" :key="path" :value="path">{{ label }}</option></select></label>
        <div v-if="pageUrl" ref="canvas" class="gold-page" @pointerdown="beginBox" @pointerup="finishBox" @pointercancel="drawing = null">
          <img :src="pageUrl" alt="当前发票原件页" draggable="false" />
          <i v-if="box" :style="{ left: `${box[0] * 100}%`, top: `${box[1] * 100}%`, width: `${(box[2] - box[0]) * 100}%`, height: `${(box[3] - box[1]) * 100}%` }" />
        </div>
      </div>
      <div class="gold-fields">
        <div class="button-row"><label>参考方式<select aria-label="参考方式" :value="independent" :disabled="busy" @change="changeReferenceMode"><option :value="true">独立核对（不读取本轮模型建议）</option><option :value="false">辅助草稿（仅作参考）</option></select></label></div>
        <p v-if="independent" class="context-note">既有人工作参考与原件分别核对，不自动预填。AI 补缺或本轮模型草稿不等于人工 Gold，须明确保存、裁决和冻结。</p>
        <div v-if="acceptanceReference" class="context-note" aria-label="本轮验收参考来源">
          <p>既有人工作参考：{{ acceptanceReference.human.length }} 个字段</p>
          <p>AI 补缺（未经确认，不计正式评分）：{{ acceptanceReference.ai.map(item => INVOICE_FIELDS[item.path]).join('、') || '无' }}</p>
          <p>需要裁定：{{ acceptanceReference.disputed.map(item => INVOICE_FIELDS[item.path]).join('、') || '无冲突' }}</p>
          <p>缺少参考：{{ acceptanceReference.missing.map(item => INVOICE_FIELDS[item.path]).join('、') || '无' }}</p>
        </div>
        <div class="button-row"><strong>真值标注</strong><button class="icon-btn" title="重读裁决状态" @click="refreshCase()"><RefreshCw :size="16" /></button></div>
        <p v-if="caseFact">{{ caseFact.status }} · {{ caseFact.annotation_count }} 份标注</p>
        <p v-if="message" role="status" class="context-note">{{ message }}</p>
        <template v-if="caseFact?.status !== 'frozen' && task.show('annotate')">
          <p v-if="revising" class="context-note">修订来源：<code>{{ selected.document_id }}</code></p>
          <div v-if="revising && sourceSnapshotChanged" role="alert"><p>来源标注已变化，当前输入已保留。请核对下方最新标注后采用新快照。</p><button class="secondary-btn" :disabled="busy" @click="adoptLatestSnapshot">核对并采用最新来源快照</button></div>
          <p v-if="savedRevisionSource" class="context-note">上一份来源：<code>{{ savedRevisionSource }}</code></p>
          <label v-if="revising && caseFact.annotation_count === 2">修订初值<select :value="sourceSlot" @change="selectSourceSlot"><option value="">请选择来源标注</option><option value="first">第一份</option><option value="second">第二份</option></select></label>
          <div class="gold-bindings"><label>模板组<input v-model="templateGroup" :readonly="revising" /></label><label v-for="(_, key) in versions" :key="key">{{ key }}<input v-model="versions[key]" :readonly="revising || key === 'schema_version'" /></label></div>
          <p v-if="caseFact" class="context-note">标注时案例索引版本：<code>{{ caseFact.versions.index_version || '未绑定' }}</code></p>
          <p class="context-note">“当前原件可读”的字段须填写框内可见原文；原件 ID 不属于字段原文。</p>
          <div v-for="[path, label] in fields" :key="path" class="gold-field">
            <strong>{{ label }} <code>{{ path }}</code><span v-if="draftSources[path] && draftSources[path] !== '已批准案例草稿'" class="context-note"> · {{ draftSources[path] }}，待 Gold 原件核对</span></strong>
            <p v-if="!independent" class="gold-approved-value"><span>本次提取值 · AI 辅助草稿：</span><span v-if="runLoadError">提取结果暂不可读取</span><span v-else-if="Object.hasOwn(runValues, path)">{{ formatFieldValue(path, runValues[path]) }}</span><span v-else>无提取结果</span></p>
            <p class="gold-approved-value"><span>已批准案例值 · 待 Gold 原件核对：</span><span v-if="approvedLoading">正在读取准入记录…</span><span v-else-if="approvedLoadError">准入记录暂不可读取，请稍后重试。</span><span v-else-if="approvedValues[path]?.length">{{ approvedValues[path].join('、') }}</span><span v-else>无已批准案例值</span></p>
            <label>{{ label }}的原件状态<select v-model="annotation[path].state" :name="`${path}-state`"><option value="">待核对（不可提交）</option><option value="present">当前原件可读（需框选）</option><option value="absent">原件不存在（值为 null）</option><option value="unreadable">无法辨认（评估不计分）</option></select></label>
            <template v-if="annotation[path].state === 'present'">
              <label>核对后的值<input v-model="annotation[path].value" :name="path" type="text" autocomplete="off" :placeholder="isGoldDateField(path, versions.schema_version) ? 'YYYY-MM-DD / YYYY/MM/DD' : '填写原件可读值…'" /></label>
              <label>原件页码<input v-model="annotation[path].page_number" type="number" min="1" inputmode="numeric" /></label>
              <label>边界坐标<input v-model="annotation[path].bounding_box" autocomplete="off" spellcheck="false" placeholder="x1,y1,x2,y2…" /></label>
              <label>框内可见原文<input v-model="annotation[path].observed_text" autocomplete="off" /></label>
            </template>
          </div>
          <details v-if="revising && sourceSlot && changes.length" class="gold-differences"><summary>本次修改：{{ changes.length }} 个字段</summary><div v-for="change in changes" :key="change.path"><strong>{{ INVOICE_FIELDS[change.path] }}</strong><p>原标注：{{ change.before }}</p><p>本次修改：{{ change.after }}</p></div></details>
          <button class="primary-btn" :disabled="busy || (revising && !sourceSlot)" @click="submit"><ShieldCheck :size="16" />{{ revising ? '保存为独立修订草稿' : '提交原件标注' }}</button>
          <p v-if="submitError" role="alert" class="context-note">{{ submitError }}</p>
        </template>
        <template v-if="comparison && caseFact?.status === 'open' && task.show('adjudicate', 'freeze')">
          <p class="context-note">{{ caseFact.annotation_count === 1 ? '单人确认：请逐项对照原件；不代表独立复核。' : '两份独立标注：逐项裁决分歧。' }}</p>
          <div v-for="[path, label] in fields" :key="path" class="gold-field gold-comparison">
            <strong>{{ label }}</strong>
            <div>第一份：{{ displayGoldField(path, comparison.first_fields[path]) }}</div>
            <div v-if="comparison.second_fields">第二份：{{ displayGoldField(path, comparison.second_fields[path]) }}</div>
            <select v-if="comparison.disagreements.includes(path)" v-model="choices[path]" :aria-label="`${label}的最终标注`">
              <option value="">选择最终标注</option><option value="first">第一份</option><option value="second">第二份</option>
            </select>
          </div>
          <button class="secondary-btn" :disabled="busy || changes.length > 0" @click="freeze"><ShieldCheck :size="16" />确认并冻结 Gold</button>
        </template>
      </div>
    </section>
  </div>
</template>

<style scoped>
.gold-toolbar,.gold-bindings{display:flex;gap:10px;flex-wrap:wrap;align-items:end}.gold-toolbar label,.gold-bindings label{display:grid;gap:5px;min-width:170px}.gold-sources{display:flex;gap:8px;overflow:auto;padding:12px 0}.gold-sources button{display:grid;gap:5px;text-align:left;min-width:270px;border:1px solid var(--line);background:transparent;color:inherit;padding:10px;cursor:pointer}.gold-sources button.selected{border-color:#32a999}.gold-sources span{font-size:11px;color:var(--muted)}.gold-workspace{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(320px,1fr);gap:20px;margin-top:18px}.gold-preview,.gold-fields{min-width:0}.gold-page{position:relative;display:inline-block;max-width:100%;touch-action:none;cursor:crosshair}.gold-page img{display:block;max-width:100%;max-height:75vh;user-select:none}.gold-page i{position:absolute;border:2px solid #d89030;background:#d8903026;pointer-events:none}.gold-field{display:grid;gap:6px;padding:10px 0;border-bottom:1px solid var(--line)}.gold-field code{font-size:11px}.gold-approved-value{margin:0;color:var(--muted);font-size:12px;white-space:nowrap;overflow-x:auto}.gold-comparison div{overflow-wrap:anywhere;font-size:12px}.gold-fields input,.gold-fields select{width:100%}@media(max-width:850px){.gold-workspace{grid-template-columns:1fr}}
</style>
