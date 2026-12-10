<script setup>
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { AlertCircle, BookOpenCheck, LoaderCircle, RefreshCw, ShieldCheck, X } from 'lucide-vue-next'
import { invoiceApi } from '../api/invoice'
import { INVOICE_FIELDS, errorFeedback, formatFieldValue, localizedText } from '../api/client'
import { actionableReviewFields, bindingDisplayLabel, buildReviewSubmission, buildReviewSubmissionEnvelope, fieldBindingFeedback, selectedReviewAssociation, reviewDocumentNotices } from '../views/extractionReview'
import BindingOCRContext from './BindingOCRContext.vue'
import ReviewFieldEditor from './ReviewFieldEditor.vue'
import ReviewFieldCrop from './ReviewFieldCrop.vue'
import ReviewFieldEvidence from './ReviewFieldEvidence.vue'
import ReviewConfirmationDialog from './ReviewConfirmationDialog.vue'
import { createReviewConfirmation, reviewConfirmationIsCurrent } from '../views/reviewConfirmation'
import { mapBoxToSource, reviewLeaseUsable, reviewTaskChanged } from '../views/invoiceSession'
import { fieldPresentation, compactText, reviewBindingsForField, reviewFieldLocation } from '../views/dataPresentation'
import StatusBadge from './StatusBadge.vue'
import OCRAuxiliaryNote from './OCRAuxiliaryNote.vue'
import { useModalFocus } from '../composables/useModalFocus.js'
import { decisionRecovery, pendingReview, canAcknowledgeRecovery } from '../views/decisionRecovery.js'

const props = defineProps({ open: Boolean, embedded: Boolean, taskSnapshot: { type: Object, default: null }, runId: { type: String, default: '' }, regions: { type: Array, default: () => [] }, derivedPages: { type: Array, default: () => [] }, preview: Object, previewPage: Number })
const emit = defineEmits(['close', 'updated', 'locate', 'annotate'])
const task = ref(null)
const run = ref(null)
const leaseToken = ref(null)
const busy = ref(false)
const modalRoot = ref(null)
useModalFocus({ element: modalRoot, isOpen: () => props.open && !props.embedded,
  isBusy: () => busy.value, onClose: () => emit('close') })
const error = ref('')
const feedback = ref('')
const actions = reactive({})
const values = reactive({})
const reasons = reactive({})
const nulls = reactive({})
const bindingSelections = reactive({})
const bindingReasons = reactive({})
const bindingAssociations = reactive({})
const confirmationSnapshot = ref(null)
const draftStale = ref(false)
const recoveryItem = computed(() => pendingReview(props.runId))
const recoveryRead = ref(null)
const canAcknowledge = computed(() => recoveryItem.value && canAcknowledgeRecovery(recoveryItem.value, recoveryRead.value))
let objectGeneration = 0
let readGeneration = 0
const clock = ref(Date.now())
const clockTimer = setInterval(() => { clock.value = Date.now() }, 1000)
const fields = computed(() => actionableReviewFields(task.value?.request))
const bindings = computed(() => task.value?.request?.field_bindings || [])
const evidence = computed(() => task.value?.request?.evidence_sources || [])
const activeField = ref('')
const activeLocation = ref(null)
const fieldEditors = new Map()
function focusField(path, selected = null) {
  activeField.value = path
  activeLocation.value = selected || reviewFieldLocation(bindings.value, evidence.value, path)
  locate(activeLocation.value || { page_number: props.previewPage, bounding_box: null })
}
function applyBinding(binding) {
  const path = bindingSelections[binding.evidence_id]
  const selected = selectedReviewAssociation(binding, path, bindingAssociations[binding.evidence_id])
  if (!selected || !canSubmit.value) return
  const editor = fieldEditors.get(path)
  editor?.choose(selected)
  nextTick(() => editor?.$el.querySelector('textarea,input:not([type=checkbox])')?.focus())
}
const bindingFilter = ref('')
const bindingDetails = ref(null)
const bindingElements = new Map()
const visibleBindings = computed(() => bindingFilter.value ? reviewBindingsForField(bindings.value, bindingFilter.value) : bindings.value)
async function openFieldBindings(path) {
  bindingFilter.value = path
  if (bindingDetails.value) bindingDetails.value.open = true
  await nextTick()
  const element = bindingElements.get(visibleBindings.value[0]?.evidence_id)
  if (!element) return
  element.open = true
  element.scrollIntoView({ behavior: 'smooth', block: 'center' })
  element.querySelector('select')?.focus({ preventScroll: true })
}
const documentNotices = computed(() => reviewDocumentNotices(task.value?.request))
let submissionTimer = null
let trackingSubmission = false
let trackingStartedAt = 0

function stopTracking() {
  trackingSubmission = false
  clearTimeout(submissionTimer)
  submissionTimer = null
}

async function trackSubmission(runId) {
  const generation = objectGeneration
  if (!trackingSubmission || !props.open || props.runId !== runId) { stopTracking(); return }
  if (!busy.value) await refresh()
  if (generation !== objectGeneration) return
  if (!trackingSubmission || !props.open || props.runId !== runId) { stopTracking(); return }
  if (run.value?.status === 'completed') {
    feedback.value = '审核已完成，可查看提取结果。'
    stopTracking()
  } else if (run.value?.status === 'failed') {
    error.value = run.value.failure_message || '审核后处理失败，请重新读取运行状态。'
    stopTracking()
  } else if (run.value?.status === 'pending_review'
    && (run.value.failure_message || ['pending_review', 'expired'].includes(task.value?.status))) {
    error.value = run.value.failure_message || '审核后仍有待确认项，请重新领取审核任务。'
    feedback.value = ''
    stopTracking()
  } else if (Date.now() - trackingStartedAt >= 90000) {
    feedback.value = '审核已提交，后端尚未完成处理。请刷新当前 Run 状态。'
    stopTracking()
  } else {
    submissionTimer = setTimeout(() => { void trackSubmission(runId) }, 3000)
  }
}
const canSubmit = computed(() => reviewLeaseUsable(task.value, leaseToken.value, clock.value) && !busy.value && !draftStale.value && !recoveryItem.value
  && (fields.value.length || bindings.value.length))
const canReclaim = computed(() => task.value?.status === 'claimed'
  && new Date(task.value.lease_expires_at).getTime() <= clock.value)

function clearInputs() {
  activeField.value = ''
  activeLocation.value = null
  bindingFilter.value = ''
  for (const map of [actions, values, reasons, nulls, bindingSelections, bindingReasons, bindingAssociations]) {
    for (const key of Object.keys(map)) delete map[key]
  }
  draftStale.value = false
}

function acceptTask(nextTask) {
  const changed = reviewTaskChanged(task.value, nextTask)
  if (changed && [actions, values, reasons, nulls, bindingSelections, bindingReasons, bindingAssociations].some(map => Object.values(map).some(value => value !== '' && value !== undefined))) draftStale.value = true
  if (changed) { leaseToken.value = null; confirmationSnapshot.value = null }
  task.value = nextTask
}

async function refresh() {
  if (!props.runId) return
  const generation = objectGeneration
  const request = ++readGeneration
  const runId = props.runId
  const previousTask = task.value
  const previousToken = leaseToken.value
  busy.value = true
  error.value = ''
  try {
    const nextRun = await invoiceApi.run(runId)
    const nextTask = nextRun.status === 'pending_review' ? await invoiceApi.review(runId) : null
    if (props.runId !== runId || generation !== objectGeneration || request !== readGeneration || !props.open) return
    run.value = nextRun
    acceptTask(nextTask)
    recoveryRead.value = { run: { run_id: nextRun.run_id, status: nextRun.status },
      task: nextTask && { review_id: nextTask.review_id, revision: nextTask.revision, status: nextTask.status } }
    const keepLease = nextTask?.status === 'claimed' && previousToken
      && previousTask?.review_id === nextTask.review_id
      && previousTask.revision === nextTask.revision
      && new Date(nextTask.lease_expires_at).getTime() > Date.now()
    leaseToken.value = keepLease && !recoveryItem.value ? previousToken : null
    if (!trackingSubmission && nextRun.status === 'pending_review' && nextRun.failure_message) {
      error.value = nextRun.failure_message
    }
  } catch (cause) { if (generation === objectGeneration && request === readGeneration) error.value = errorFeedback(cause).message }
  finally { if (generation === objectGeneration && request === readGeneration) busy.value = false }
}

watch(() => [props.open, props.runId], ([open, runId], previous) => {
  objectGeneration++
  busy.value = false
  recoveryRead.value = null
  if (!open || runId !== previous?.[1]) confirmationSnapshot.value = null
  if (!open || runId !== previous?.[1]) stopTracking()
  if (runId !== previous?.[1]) {
    task.value = null
    leaseToken.value = null
    clearInputs()
  }
  if (open) void refresh()
}, { immediate: true })
watch(() => props.taskSnapshot, (next) => { if (!busy.value && next) acceptTask(next) })
onBeforeUnmount(() => { objectGeneration++; stopTracking(); clearInterval(clockTimer) })

function acknowledgeRecovery() {
  try {
    decisionRecovery.acknowledge(recoveryItem.value, recoveryRead.value)
    leaseToken.value = null
    confirmationSnapshot.value = null
    feedback.value = '已核对当前状态，不代表原提交成功；请重新领取租约并核对草稿。'
  } catch (cause) { error.value = cause.message }
}

async function claim() {
  if (recoveryItem.value || !task.value || (!['pending_review', 'expired'].includes(task.value.status) && !canReclaim.value)) return
  const generation = objectGeneration
  const runId = props.runId
  busy.value = true
  error.value = ''
  try {
    const response = await invoiceApi.claimReview(task.value.review_id, task.value.revision, 3600)
    if (props.runId !== runId || generation !== objectGeneration) return
    task.value = response.task
    leaseToken.value = response.lease_token || null
    if (!draftStale.value) confirmationSnapshot.value = null
    if (!leaseToken.value) error.value = '后端未返回审核租约，不能提交。'
  } catch (cause) {
    if (generation !== objectGeneration) return
    if (cause.status === 409) await refresh()
    if (generation !== objectGeneration) return
    error.value = errorFeedback(cause).message
  }
  finally { if (generation === objectGeneration) busy.value = false }
}

async function resume() {
  if (recoveryItem.value || !task.value?.can_resume || leaseToken.value || busy.value) return
  const generation = objectGeneration
  const runId = props.runId
  busy.value = true
  error.value = ''
  try {
    const response = await invoiceApi.resumeReview(task.value.review_id, task.value.revision)
    if (props.runId !== runId || generation !== objectGeneration) return
    task.value = response.task
    leaseToken.value = response.lease_token || null
    if (!draftStale.value) confirmationSnapshot.value = null
    if (!leaseToken.value) error.value = '后端未返回审核租约，不能提交。'
  } catch (cause) {
    if (generation !== objectGeneration) return
    if (cause.status === 409) await refresh()
    if (generation !== objectGeneration) return
    error.value = errorFeedback(cause).message
  } finally { if (generation === objectGeneration) busy.value = false }
}

async function submit(confirmed = false) {
  if (!canSubmit.value) {
    if (confirmed === true) {
      confirmationSnapshot.value = null
      error.value = '审核状态或租约已变化，请重新领取并确认'
    }
    return
  }
  error.value = ''
  feedback.value = ''
  let correction
  try {
    correction = buildReviewSubmission({
      currentInvoice: task.value.current_invoice,
      reviewFields: fields.value,
      reviewBindings: bindings.value,
      reviewActions: actions,
      reviewValues: values,
      reviewReasons: reasons,
      bindingSelections,
      bindingReasons,
      bindingAssociations,
      reviewNulls: nulls,
    })
  } catch (cause) { error.value = cause.message; return }
  const input = { runId: props.runId, documentId: run.value.document_id, task: task.value,
    leaseToken: leaseToken.value, correction,
    pageQuality: props.derivedPages.map((item, index) => ({ ...item, page_number: index + 1 })) }
  if (confirmed !== true) {
    confirmationSnapshot.value = createReviewConfirmation(input)
    return
  }
  if (!reviewConfirmationIsCurrent(confirmationSnapshot.value, input)) {
    confirmationSnapshot.value = null
    error.value = '审核内容或租约已变化，请重新确认提交'
    return
  }
  correction = confirmationSnapshot.value.correction
  const generation = objectGeneration
  const submittedRunId = props.runId
  busy.value = true
  try {
    const envelope = buildReviewSubmissionEnvelope({
        expectedRevision: task.value.revision,
        leaseToken: leaseToken.value,
        correction,
      })
    const response = await decisionRecovery.run([{ kind: 'review', id: task.value.review_id, runId: submittedRunId, revision: task.value.revision }],
      () => invoiceApi.submitClaimedReview(task.value.review_id, envelope))
    if (generation !== objectGeneration || props.runId !== submittedRunId) return
    confirmationSnapshot.value = null
    task.value = response.task
    run.value = response.run
    leaseToken.value = null
    feedback.value = '审核决定已保存，后端正在继续处理。'
    stopTracking()
    trackingSubmission = true
    trackingStartedAt = Date.now()
    submissionTimer = setTimeout(() => { void trackSubmission(props.runId) }, 3000)
    emit('updated', props.runId)
  } catch (cause) {
    if (generation !== objectGeneration) return
    confirmationSnapshot.value = null
    leaseToken.value = null
    error.value = errorFeedback(cause).message
    if (recoveryItem.value) error.value = '审核结果待确认，服务端可能已经保存。请读取原任务，不要重复提交。'
    if (cause.status === 409) {
      await refresh()
      error.value = errorFeedback(cause).message
    }
  } finally { if (generation === objectGeneration) busy.value = false }
}

function locate(item) {
  const index = (item.page_number || 1) - 1
  const region = props.regions[index]
  const dimensions = props.derivedPages[index]
  const originalBox = mapBoxToSource(item.bounding_box, dimensions, region)
  emit('locate', { runId: props.runId, evidence: item, region, originalBox })
}
</script>

<template>
  <Teleport to="body" :disabled="embedded">
    <ReviewConfirmationDialog :snapshot="confirmationSnapshot" :busy="busy" @cancel="confirmationSnapshot = null" @confirm="submit(true)" />
    <div v-show="open" :class="embedded ? 'inline-review' : 'dialog-backdrop'" @click.self="!embedded && !busy && emit('close')">
      <section ref="modalRoot" :class="embedded ? 'batch-review-inline' : 'dialog batch-review-dialog'" :role="embedded ? 'region' : 'dialog'" :aria-modal="embedded ? undefined : true" :aria-busy="busy" aria-label="发票人工审核" tabindex="-1">
        <header><div><ShieldCheck :size="18" /><strong>发票人工审核</strong></div><button v-if="!embedded" class="icon-btn" type="button" title="关闭" aria-label="关闭发票审核" :disabled="busy" @click="emit('close')"><X :size="17" /></button></header>
        <p class="run-fields-id">运行编号：<code>{{ runId }}</code></p>
        <p v-if="busy" role="status"><LoaderCircle class="spin" :size="16" />正在读取...</p>
        <p v-if="error" class="alert error" role="alert"><AlertCircle :size="16" />{{ error }}</p>
        <p v-if="feedback" class="alert neutral" role="status">{{ feedback }}</p>
        <div v-if="recoveryItem" class="alert neutral" role="status"><span>该任务存在待确认提交，禁止再次提交或领取租约。</span><button type="button" class="secondary-btn" :disabled="busy" @click="refresh">读取待确认审核状态</button><button v-if="canAcknowledge" type="button" class="secondary-btn" :disabled="busy" @click="acknowledgeRecovery">已核对当前审核状态，解除保护</button></div>
        <p v-if="draftStale" class="alert error" role="alert">审核任务已变化，草稿已保留但不能直接提交。<button type="button" class="secondary-btn" @click="clearInputs">清除过期草稿</button></p>
        <p v-if="task?.status === 'claimed' && !leaseToken" class="context-note">{{ task.can_resume ? '当前账号已领取此任务，可继续审核。' : canReclaim ? '租约已到期，可重新领取。' : '该任务由其他审核人领取，当前窗口只读。' }}</p>
        <p v-if="task?.status === 'claimed' && leaseToken" class="context-note">租约到期：{{ new Date(task.lease_expires_at).toLocaleString('zh-CN') }}</p>
        <p v-if="task && !fields.length && !bindings.length" class="context-note">当前没有可提交的字段审核项。</p>
        <p v-for="(notice, index) in documentNotices" :key="index" class="alert error" role="alert">{{ localizedText(notice.reasons?.join('；')) }}</p>
        <div v-if="task" class="table-wrap batch-review-table">
          <table><colgroup><col class="review-field-col"><col class="review-value-col"><col class="review-evidence-col"><col class="review-decision-col"></colgroup><thead><tr><th scope="col">字段</th><th scope="col">当前值</th><th scope="col">原因及证据</th><th scope="col">审核操作</th></tr></thead>
            <tbody><tr v-for="field in fields" :key="field.field_path" tabindex="0" @focusin="activeField !== field.field_path && focusField(field.field_path)">
              <td class="review-field-cell"><strong>{{ INVOICE_FIELDS[field.field_path] || field.field_path }}</strong><StatusBadge :value="fieldPresentation(field, { bindings, evidence, fields }).status" /><span class="review-blocker">{{ fieldPresentation(field, { bindings, evidence, fields }).blocker }}</span><code :title="field.field_path">{{ field.field_path }}</code></td>
              <td data-label="当前值"><details v-if="formatFieldValue(field.field_path, field.current_value).length > 80" class="review-long-value"><summary><span>{{ compactText(formatFieldValue(field.field_path, field.current_value), 80) }}</span></summary><p>{{ formatFieldValue(field.field_path, field.current_value) }}</p></details><span v-else class="review-current-value">{{ formatFieldValue(field.field_path, field.current_value) }}</span><OCRAuxiliaryNote :field-path="field.field_path" :primary-value="field.current_value" :evidence="evidence" /></td>
              <td data-label="原因及证据"><ReviewFieldEvidence :field="field" :evidence="evidence" :bindings="bindings" :fields="fields" :reviews="task?.current_evidence_reviews || []" @locate="locate" @open-bindings="openFieldBindings" /></td>
              <td data-label="审核操作"><div class="review-controls"><select v-model="actions[field.field_path]" :aria-label="`${INVOICE_FIELDS[field.field_path] || field.field_path} 审核决定`" :disabled="!canSubmit"><option value="">选择审核决定</option><option value="confirm_correct">确认正确</option><option value="correct">人工修正</option><option value="confirm_incorrect">确认错误</option></select>
                <template v-if="activeField === field.field_path">
                  <ReviewFieldCrop :url="preview?.url" :page="previewPage" :location="activeLocation" :dimensions="derivedPages[previewPage - 1]" :actual="preview" />
                  <details v-if="preview?.url"><summary>查看整页原件 · 第 {{ previewPage }} 页</summary><img class="review-whole-page" :src="preview.url" alt="当前票据整页原件" /></details>
                </template>
                <ReviewFieldEditor :key="`${task.review_id}:${task.revision}`" :ref="el => el ? fieldEditors.set(field.field_path, el) : fieldEditors.delete(field.field_path)"
                  :field="field" :evidence="evidence" :bindings="bindings" :disabled="!canSubmit"
                  v-model:action="actions[field.field_path]" v-model:value="values[field.field_path]" v-model:empty="nulls[field.field_path]"
                  @locate="focusField(field.field_path, $event)" />
                <label class="review-input-label">审核原因<input v-model="reasons[field.field_path]" :disabled="!canSubmit" placeholder="修正或否定时必填" /></label>
              </div></td>
            </tr></tbody>
          </table>
        </div>
        <details v-if="bindings.length" ref="bindingDetails" class="batch-binding-review">
          <summary>标签归属辅助证据（可选，{{ bindings.length }}条）</summary>
          <p v-if="bindingFilter"><strong>{{ INVOICE_FIELDS[bindingFilter] }} · 标签与值框</strong> <button type="button" class="secondary-btn" @click="bindingFilter = ''">查看全部标签</button></p>
          <details v-for="binding in visibleBindings" :key="binding.evidence_id" :ref="element => element ? bindingElements.set(binding.evidence_id, element) : bindingElements.delete(binding.evidence_id)" class="batch-binding-row">
            <summary>{{ bindingDisplayLabel(binding) }}<span class="context-note"> · {{ binding.association_verified ? '关联已核实' : '关联未核实' }}</span></summary>
            <span class="context-note">原始标签：{{ binding.observed_label }}；确认其对应的18字段之一或非目标字段。</span>
            <span v-if="!binding.semantic_context?.display_label" class="context-note">完整语义路径未验证，不按附近文字补拼表头。</span>
            <span class="context-note">{{ fieldBindingFeedback(binding, INVOICE_FIELDS) }}</span>
            <span class="context-note">{{ binding.association_verified ? '关联已核实' : '关联未核实' }}</span>
            <span class="context-note">{{ binding.local_region_verified ? '局部结构已核实' : '局部结构未核实' }} · {{ binding.local_region_box?.join(', ') || '无区域框' }}</span>
            <details v-if="binding.local_region_anchor_ids?.length" class="binding-associations"><summary>当前区域锚点</summary><code>{{ binding.local_region_anchor_ids.join(' · ') }}</code></details>
            <select v-model="bindingSelections[binding.evidence_id]" :disabled="!canSubmit" @change="delete bindingAssociations[binding.evidence_id]"><option value="">选择标准字段路径</option><option value="__not_invoice_field__">非目标字段（不映射）</option><option v-for="[path, name] in Object.entries(INVOICE_FIELDS)" :key="path" :value="path">{{ name }} · {{ path }}{{ binding.candidate_field_paths?.includes(path) ? '（候选）' : '' }}</option></select>
            <input v-model="bindingReasons[binding.evidence_id]" :disabled="!canSubmit" placeholder="确认原因" />
            <details v-if="binding.association_candidates?.length" class="binding-associations">
              <summary>关联候选 {{ binding.association_candidates.length }}</summary>
              <label v-for="(candidate, index) in binding.association_candidates" :key="index" class="batch-evidence-line">
                <input v-model="bindingAssociations[binding.evidence_id]" type="radio" :name="`association-${binding.evidence_id}`" :value="index" :disabled="!canSubmit || bindingSelections[binding.evidence_id] !== candidate.field_path" />
                <code>{{ candidate.field_path }}</code>
                <span>{{ candidate.value_text }} · {{ candidate.value_box.join(', ') }}</span>
                <button class="link-button" type="button" @click.prevent.stop="locate({ page_number: binding.page_number, bounding_box: candidate.value_box, field_path: candidate.field_path })">定位</button>
              </label>
              <p class="context-note">{{ binding.association_reason_codes?.join('；') }}</p>
              <p v-if="binding.role_conflicts?.length" class="context-note">角色冲突：{{ binding.role_conflicts.join('、') }}</p>
            </details>
            <p v-if="!binding.association_candidates?.length" class="context-note">未记录可选择的当前 OCR 值框；修正值不会补造框关联。</p>
            <BindingOCRContext v-model="bindingAssociations[binding.evidence_id]" :binding="binding" :disabled="!canSubmit || !bindingSelections[binding.evidence_id] || bindingSelections[binding.evidence_id] === '__not_invoice_field__'" @locate="locate" />
            <button v-if="fields.some(field => field.field_path === bindingSelections[binding.evidence_id]) && selectedReviewAssociation(binding, bindingSelections[binding.evidence_id], bindingAssociations[binding.evidence_id])"
              class="secondary-btn" type="button" :disabled="!canSubmit" @click="applyBinding(binding)">填入人工修正草稿</button>
            <details v-if="binding.pattern_references?.length" class="binding-associations">
              <summary>模式来源 {{ binding.pattern_references.length }}</summary>
              <p v-for="reference in binding.pattern_references" :key="`${reference.example_id}-${reference.field_path}`" class="context-note">
                <code>{{ reference.version }}</code> · {{ reference.label_type }} · 形态排序分 {{ reference.value_shape_score }}
                · 原运行 <code>{{ reference.source_run_id }}</code> · checksum <code>{{ reference.source_checksum }}</code>
                <template v-if="reference.validation_catalog_version">
                  · 验证目录 <code>{{ reference.validation_catalog_version }}</code>
                  · 清单 <code>{{ reference.index_manifest_checksum }}</code>
                  · 来源裁决 <code>{{ reference.source_validation_reference || '机器关联' }}</code>
                </template>
              </p>
            </details>
            <details v-if="binding.pattern_matches?.length" class="binding-associations">
              <summary>模式匹配 {{ binding.pattern_matches.length }}</summary>
              <p v-for="match in binding.pattern_matches" :key="match.candidate_id" class="context-note">
                {{ match.candidate_id }} · {{ match.field_path }} · {{ match.relation }} · {{ match.applied_to_ranking ? '已参与候选排序' : '当前证据未消歧' }}
                <template v-if="match.applied_to_scoring"> · 已重算评分 · 建议 {{ match.proposed_binding_status }} · {{ match.rescored_top1 }}</template>
                <template v-if="match.reason_codes?.includes('field_pattern.shadow_suggestion')"> · shadow（未应用）</template>
                <br>支持：{{ match.supporting_example_ids.join(' · ') || '无' }}；冲突：{{ match.conflicting_example_ids.join(' · ') || '无' }}
              </p>
            </details>
          </details>
        </details>
        <footer class="button-row"><button v-if="task && (['pending_review', 'expired'].includes(task.status) || canReclaim)" class="secondary-btn" type="button" :disabled="busy || !!recoveryItem" @click="claim">领取审核</button><button v-if="task?.can_resume && !leaseToken" class="secondary-btn" type="button" :disabled="busy || !!recoveryItem" @click="resume">继续审核</button><button v-if="task" class="secondary-btn" type="button" :disabled="busy" @click="emit('annotate', runId)"><BookOpenCheck :size="16" />标注字段同义名</button><button class="icon-btn" type="button" title="刷新审核状态" :disabled="busy" @click="refresh"><RefreshCw :size="16" /></button><button class="primary-btn" type="button" :disabled="!canSubmit" @click="submit">提交该票审核</button></footer>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.review-whole-page { display: block; width: 100%; height: auto; }
.batch-review-table table{min-width:0}.batch-review-table .review-controls{grid-template-columns:minmax(0,1fr)}.batch-review-table .review-input-label{min-width:0}
.batch-review-inline input[type=checkbox]{width:16px;height:16px;min-width:16px;min-height:16px;padding:0;vertical-align:middle;margin-right:6px}
.batch-review-dialog{width:min(1180px,96vw);max-height:92vh;overflow:auto}.batch-review-table{max-height:55vh;overflow:auto}.batch-review-table table{width:100%;table-layout:fixed}.batch-review-table td{vertical-align:top;overflow-wrap:anywhere;font-size:13px;padding:12px 10px}.review-field-col{width:18%}.review-value-col{width:23%}.review-evidence-col{width:26%}.review-decision-col{width:33%}.batch-review-table input:not([type=checkbox]),.batch-review-table select{width:100%;max-width:100%;min-width:0}.review-field-cell strong{display:block;font-size:14px}.review-field-cell .status-badge{display:inline-flex;margin-top:6px}.review-field-cell code{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--text-muted,#667085);font-size:11px;margin-top:5px}.review-blocker{display:block;margin-top:6px;color:var(--text-muted,#667085);font-size:12px;line-height:1.45;overflow-wrap:anywhere}.review-current-value{line-height:1.6;overflow-wrap:anywhere}.review-controls{display:grid;gap:8px;min-width:0}.review-input-label{display:grid;gap:4px;font-size:12px;color:var(--text-muted,#667085)}.review-null-label{display:flex;align-items:center;font-size:12px}.review-long-value summary{cursor:pointer;line-height:1.6}.review-long-value summary span{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}.review-long-value p{max-height:200px;overflow:auto;line-height:1.6;margin:8px 0;white-space:pre-wrap}.batch-evidence-line{display:flex;gap:5px;flex-wrap:wrap;padding-top:4px;font-size:13px}.batch-binding-review{padding:12px 0}.batch-binding-row{padding:10px 0;border-bottom:1px solid var(--line,#d8dee6);min-width:0}.batch-binding-row>summary{cursor:pointer;font-size:13px;overflow-wrap:anywhere}.batch-binding-row>span{display:block;margin:6px 0}.batch-binding-row .context-note{max-width:100%;overflow-wrap:anywhere}.batch-binding-row>select,.batch-binding-row>input{display:block;width:100%;max-width:100%;margin:8px 0}.batch-review-dialog footer{position:sticky;bottom:0;background:inherit;padding:12px 0}
</style>
<style scoped>
.binding-associations{min-width:0;overflow-wrap:anywhere;margin-top:8px}
.batch-review-inline{border-top:1px solid var(--line,#d8dee6);margin-top:24px;padding-top:18px;min-width:0}.batch-review-inline>header>div{display:flex;gap:8px;align-items:center}.batch-review-inline .run-fields-id{overflow-wrap:anywhere}.batch-review-inline .batch-review-table{max-height:none}.batch-review-inline footer{position:static;display:flex;gap:8px;flex-wrap:wrap;padding-top:14px}@media(max-width:900px){.batch-review-table table,.batch-review-table tbody{display:block}.batch-review-table colgroup,.batch-review-table thead{display:none}.batch-review-table tr{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);border-bottom:1px solid var(--line,#d8dee6);padding:10px 0;gap:8px}.batch-review-table td{display:block;border:0;padding:4px;min-width:0;max-width:none}.batch-review-table td:nth-child(n+3){grid-column:1/-1}.batch-review-table td[data-label]::before{content:attr(data-label);display:block;font-size:12px;color:var(--text-muted,#667085);margin-bottom:5px}.batch-review-table .review-controls{grid-template-columns:minmax(0,1fr)}.batch-review-table .review-current-value{font-size:14px}}
</style>
