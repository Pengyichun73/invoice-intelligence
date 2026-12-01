<script setup>
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { History, RefreshCw, RotateCcw, Save, X } from 'lucide-vue-next'
import { invoiceApi } from '../api/invoice'
import { errorFeedback, formatFieldValue, INVOICE_FIELDS } from '../api/client'
import { revisionDraft, revisionSubmission, revisionStatus, selectRevisionObservation, setRevisionNull, selectedRevisionBox, selectRevisionBox, useRevisionBoxValue, revisionBoxValue } from '../views/reviewRevisions'
import BindingOCRContext from './BindingOCRContext.vue'

const props = defineProps({ runId: { type: String, required: true } })
const state = ref(null), busy = ref(false), error = ref(''), selected = ref([]), reason = ref('')
const preview = ref(null), dialog = ref(null), draft = ref({}), historyOpen = ref(false)
const previewUrl = ref(''), previewType = ref(''), previewError = ref(''), beginKey = ref('')
let generation = 0
let timer = null
let loading = null
const task = computed(() => state.value?.history?.find((t) => t.status !== 'completed') || null)
const names = INVOICE_FIELDS
const bindings = computed(() => task.value?.baseline?.field_binding_evidence || [])
const observation = (path) => bindings.value.find((b) => b.evidence_id === draft.value[path]?.evidenceId)
const title = (path) => names[path] || state.value?.field_definitions?.find((f) => f.field_path === path)?.title || path
const feedback = (e) => errorFeedback(e)?.message || e?.message || '操作失败，请核对最新状态'

function load() {
  if (loading) return loading
  const current = generation, runId = props.runId
  const request = read(current, runId)
  loading = request
  return request
}

async function read(current, runId) {
  try {
    const result = await invoiceApi.reviewRevision(runId)
    if (current !== generation || runId !== props.runId) return
    state.value = result
    if (task.value?.status === 'pending_review') draft.value = reactive(revisionDraft(runId, task.value))
    clearTimeout(timer)
    if (dialog.value?.open && task.value?.status === 'submitted') timer = setTimeout(load, 3000)
  } catch (e) { if (current === generation) error.value = feedback(e) }
  finally { if (current === generation) loading = null }
}

async function open() {
  const current = generation
  error.value = ''; busy.value = true
  await load()
  if (current !== generation) return
  busy.value = false
  if (!state.value) return
  await nextTick()
  if (!dialog.value.open) dialog.value.showModal()
  if (!previewUrl.value) {
    const current = generation
    try {
      const blob = await invoiceApi.documentPreview(state.value.document_id)
      if (current !== generation) return
      previewType.value = blob.type
      previewUrl.value = URL.createObjectURL(blob)
    } catch (e) { if (current === generation) previewError.value = feedback(e) }
  }
  if (task.value?.status === 'submitted') timer = setTimeout(load, 3000)
}

async function inspect() {
  if (!selected.value.length || !reason.value.trim()) { error.value = '请选择字段并填写重新审核原因'; return }
  busy.value = true; error.value = ''
  const current = generation, selection = JSON.stringify([selected.value, reason.value])
  try {
    const result = await invoiceApi.previewReviewRevision(props.runId, selected.value)
    if (current === generation && selection === JSON.stringify([selected.value, reason.value])) preview.value = result
  }
  catch (e) { if (current === generation) error.value = feedback(e) }
  finally { if (current === generation) busy.value = false }
}

async function begin() {
  const current = generation
  clearTimeout(timer)
  busy.value = true; error.value = ''; beginKey.value ||= crypto.randomUUID()
  try {
    await invoiceApi.beginReviewRevision(props.runId, { fields: [...selected.value].sort(),
      reason: reason.value.trim(), snapshot: preview.value.snapshot }, beginKey.value)
    if (current !== generation) return
    preview.value = null
    await load()
  } catch (e) { if (current === generation) { error.value = feedback(e); await load() } }
  finally { if (current === generation) busy.value = false }
}

async function submit() {
  const current = generation
  clearTimeout(timer)
  let body
  try { body = revisionSubmission(task.value, draft.value) }
  catch (e) { error.value = e.message; return }
  busy.value = true; error.value = ''
  try { await invoiceApi.submitReviewRevision(props.runId, task.value.task_id, body); if (current === generation) await load() }
  catch (e) { if (current === generation) { error.value = feedback(e); await load() } }
  finally { if (current === generation) busy.value = false }
}

async function recover() {
  const current = generation
  clearTimeout(timer)
  busy.value = true; error.value = ''
  try { await invoiceApi.recoverReviewRevision(props.runId, task.value.task_id); if (current === generation) await load() }
  catch (e) { if (current === generation) { error.value = feedback(e); await load() } }
  finally { if (current === generation) busy.value = false }
}

function close() { dialog.value?.close(); clearTimeout(timer) }
function cleanup() {
  generation += 1; clearTimeout(timer)
  loading = null; busy.value = false
  if (previewUrl.value) URL.revokeObjectURL(previewUrl.value)
  previewUrl.value = ''
}
watch(() => props.runId, () => {
  close(); cleanup(); state.value = null; selected.value = []; reason.value = ''
  preview.value = null; beginKey.value = ''; error.value = ''; previewError.value = ''
})
watch([selected, reason], () => { preview.value = null; beginKey.value = '' }, { deep: true })
onBeforeUnmount(cleanup)
</script>

<template>
  <div class="revision-entry">
    <button type="button" class="secondary-btn" :disabled="busy" @click="historyOpen = false; open()"><RotateCcw :size="16" />重新审核</button>
    <button type="button" class="secondary-btn" :disabled="busy" @click="historyOpen = true; open()"><History :size="16" />查看审核历史</button>
    <span v-if="state?.history?.length">已有后续更正</span>
    <p v-if="error && !dialog?.open" class="revision-error" role="alert">{{ error }}</p>
    <Teleport to="body">
      <dialog ref="dialog" class="revision-dialog" @close="clearTimeout(timer)">
        <header><strong>{{ historyOpen ? '审核历史' : '重新审核' }}</strong><code>{{ runId }}</code><button class="icon-btn" title="关闭" aria-label="关闭" @click="close"><X :size="18" /></button></header>
        <p v-if="error" class="revision-error" role="alert">{{ error }}</p>
        <div v-if="state" class="revision-layout">
          <aside><p v-if="previewError" role="alert">{{ previewError }}</p><img v-if="previewUrl && previewType.startsWith('image/')" :src="previewUrl" alt="当前发票原件" /><iframe v-else-if="previewUrl" :src="previewUrl" title="当前发票 PDF" /></aside>
          <section class="revision-content">
            <template v-if="historyOpen">
              <p>原提取结果与旧审核记录保留；下方为独立更正记录。</p>
              <details v-for="entry in state.review_history || []" :key="entry.correction_id"><summary>{{ entry.review_revision_id ? '后续审核事实' : '原审核事实' }} · {{ new Date(entry.created_at).toLocaleString('zh-CN') }}</summary><p>审核人：{{ entry.reviewer_id || '历史未记录' }}</p><p v-for="field in entry.fields" :key="field.field_path">{{ title(field.field_path) }} · {{ { confirm_correct: '确认正确', correct: '已更正', confirm_incorrect: '确认错误' }[field.action] || field.action }}</p></details>
              <details v-for="item in state.history" :key="item.task_id"><summary>{{ revisionStatus(item) }} · {{ new Date(item.created_at).toLocaleString('zh-CN') }}</summary><p>{{ item.reason }}</p><p>审核人：{{ item.actor_id }}</p><div v-for="path in item.fields" :key="path"><strong>{{ title(path) }}</strong>：{{ formatFieldValue(path, item.baseline?.invoice?.[path]) }} → {{ formatFieldValue(path, item.submission?.result?.invoice?.[path]) }}</div><p v-if="item.example_ids.length">待重新准入案例：{{ item.example_ids.length }}</p></details>
              <p v-if="!state.history.length">暂无后续更正记录。</p>
            </template>
            <template v-else-if="task">
              <p><strong>{{ revisionStatus(task) }}</strong></p><p>相关旧案例已暂停用于记忆；{{ task.reason }}</p>
              <template v-if="task.status === 'pending_review'">
                <article v-for="path in task.fields" :key="path" class="revision-field">
                  <header><strong>{{ title(path) }}</strong><code>{{ path }}</code></header>
                  <p>原提取值：{{ formatFieldValue(path, state.extracted?.invoice?.[path]) }}</p><p>上次审核值：{{ formatFieldValue(path, task.baseline?.invoice?.[path]) }}</p>
                  <label><input v-model="draft[path].isNull" type="checkbox" :disabled="busy" @change="setRevisionNull(draft[path])" />原图未提供，设为 NULL</label>
                  <label v-if="!draft[path].isNull">本次审核值<input v-model="draft[path].value" :disabled="busy" @input="draft[path].checked = false" /></label>
                  <details v-if="!draft[path].isNull"><summary>可选：重新选择标签与值框</summary><select :value="draft[path].evidenceId" :disabled="busy" @change="selectRevisionObservation(draft[path], $event.target.value)"><option value="">不提交新的框关联</option><option v-for="binding in bindings.filter(b => b.binding_decision)" :key="binding.evidence_id" :value="binding.evidence_id">第 {{ binding.page_number }} 页 · {{ binding.semantic_context?.display_label || binding.observed_label }} · {{ binding.bounding_box?.join(', ') }}</option></select><BindingOCRContext v-if="observation(path)" :binding="observation(path)" :disabled="busy" :model-value="draft[path].ocrReference ? `ocr:${draft[path].ocrReference}` : undefined" @update:model-value="selectRevisionBox(draft[path], $event)" /></details>
                  <label><input v-model="draft[path].checked" type="checkbox" :disabled="busy" />已核对本字段的原图和值</label>
                  <div v-if="selectedRevisionBox(draft[path], observation(path))" class="revision-box-value"><p>原始 OCR 框文字：{{ selectedRevisionBox(draft[path], observation(path)).text }}</p><p>框内可核验值：{{ revisionBoxValue(draft[path], observation(path), path) }}</p><button type="button" class="secondary-btn" :disabled="busy" @click="useRevisionBoxValue(draft[path], observation(path), path)">采用框内值</button></div>
                  <div v-if="draft[path].evidenceId || draft[path].ocrReference"><button type="button" class="secondary-btn" :disabled="busy" @click="selectRevisionObservation(draft[path], '')">清除选框，保留文字更正</button><p>多框合并或 OCR 文字有误时，可先保存人工更正；来源仍需独立复核，不能据此自动生成模式。</p></div>
                </article>
                <button class="primary-btn" :disabled="busy" @click="submit"><Save :size="16" />保存新的审核决定</button>
              </template>
              <template v-else><p>决定已保存，正在生成待准入案例。</p><button class="secondary-btn" :disabled="busy" @click="load"><RefreshCw :size="16" />读取最新状态</button><button class="secondary-btn" :disabled="busy" @click="recover">继续保存已提交决定</button></template>
            </template>
            <template v-else-if="state.can_reopen">
              <div class="revision-selection"><label v-for="field in state.field_definitions" :key="field.field_path"><input v-model="selected" type="checkbox" :value="field.field_path" :disabled="busy" />{{ title(field.field_path) }}<span>{{ formatFieldValue(field.field_path, state.baseline?.invoice?.[field.field_path]) }}</span></label></div>
              <label>重新审核原因<textarea v-model="reason" maxlength="2000" :disabled="busy" /></label>
              <button class="secondary-btn" :disabled="busy" @click="inspect">查看受影响的数据</button>
              <div v-if="preview" class="revision-impact"><p>关联案例 {{ preview.sources.length }} · 索引成员 {{ preview.index_members.length }} · 别名候选 {{ preview.alias_candidates.length }}</p><details><summary>查看影响明细</summary><p v-for="source in preview.sources" :key="source.example_id">{{ title(source.field_path) }} · {{ source.admission_status }} · {{ source.example_id }}</p><p v-for="alias in preview.alias_candidates" :key="alias.candidate_id">别名候选 · {{ title(alias.field_path) }} · {{ alias.status }} · {{ alias.candidate_id }}</p></details><p>确认后暂停相关旧案例用于记忆；新决定需重新准入，已发布别名与封存索引保持原记录。</p><button class="primary-btn" :disabled="busy || !preview.can_reopen" @click="begin">确认原决定有误并退回</button></div>
            </template>
            <template v-else><p>当前不能重新审核：运行或审核恢复尚未完成，或尚无人工审核事实。</p><button class="secondary-btn" :disabled="busy" @click="load"><RefreshCw :size="16" />读取最新状态</button></template>
            <details v-if="!historyOpen && state.history.length"><summary>最近更正记录</summary><p v-for="item in state.history" :key="item.task_id">{{ revisionStatus(item) }} · {{ item.reason }}</p></details>
          </section>
        </div>
      </dialog>
    </Teleport>
  </div>
</template>

<style scoped>
.revision-entry{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:12px 0}.revision-entry>p{width:100%}.revision-dialog{width:min(1180px,94vw);max-height:92dvh;border:1px solid var(--line);border-radius:8px;padding:18px;background:var(--surface,#fff);color:var(--text,#25343b)}.revision-dialog::backdrop{background:rgba(0,0,0,.5)}.revision-dialog>header,.revision-field>header{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.revision-dialog>header code{flex:1;overflow-wrap:anywhere}.revision-layout{display:grid;grid-template-columns:minmax(0,.9fr) minmax(0,1.1fr);gap:20px;margin-top:16px;align-items:start}.revision-layout aside{position:sticky;top:0;min-width:0}.revision-layout img{width:100%;max-height:73dvh;object-fit:contain}.revision-layout iframe{width:100%;height:73dvh;border:0}.revision-content{min-width:0;overflow-wrap:anywhere}.revision-content p{font-size:13px}.revision-content label{display:flex;gap:8px;margin:10px 0;align-items:center}.revision-content input:not([type=checkbox]),.revision-content select,.revision-content textarea{width:100%;min-width:0;box-sizing:border-box}.revision-content textarea{min-height:70px}.revision-selection label{display:grid;grid-template-columns:auto minmax(80px,.7fr) minmax(0,1fr);font-size:13px}.revision-selection span{overflow-wrap:anywhere}.revision-field{padding:14px 0;border-bottom:1px solid var(--line)}.revision-field>label:last-child{font-weight:600}.revision-impact{border-top:1px solid var(--line);margin-top:14px}.revision-error{color:var(--danger,#c93442)}.revision-content details{margin:10px 0}.revision-content button{margin:6px 6px 6px 0}@media(max-width:760px){.revision-layout{grid-template-columns:minmax(0,1fr)}.revision-layout aside{position:static}.revision-layout img{max-height:35dvh}.revision-dialog{padding:12px}.revision-selection label{grid-template-columns:auto minmax(0,1fr)}.revision-selection span{grid-column:2}}
</style>
