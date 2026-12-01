<script setup>
import { computed, onBeforeUnmount, onDeactivated, onMounted, reactive, ref } from 'vue'
import { Activity, CheckCircle2, FileSearch, RefreshCw, RotateCcw, ShieldAlert, XCircle } from 'lucide-vue-next'
import PageHeader from '../components/PageHeader.vue'
import ResourceState from '../components/ResourceState.vue'
import StatusBadge from '../components/StatusBadge.vue'
import OperationConfirmation from '../components/OperationConfirmation.vue'
import { governanceDecision } from './governanceDecision.js'
import { displayLabel, errorFeedback, formatDate } from '../api/client'
import { governanceApi } from '../api/governance'
import { useNotifications } from '../composables/useNotifications'
import { useTaskPage } from '../composables/useTaskPage.js'
import { createCandidateLookup } from './candidateLookup.js'

const notices = useNotifications()
const mode = ref('evaluation')
const state = reactive({ loading: false, error: '', jobs: [], selectedJob: null })
const training = reactive({ id: '', item: null, reason: '', busy: false, error: '' })
const promotion = reactive({ candidateId: '', evaluationRunId: '', artifactId: '', targetStatus: 'shadow', reason: '', targetCandidateId: '', item: null, busy: false, reading: false, error: '' })
const transaction = reactive({ candidateId: '', runId: '', item: null, decision: 'confirmed', busy: false, reading: false, error: '' })
const pendingDecision = ref(null)
const decisionBusy = ref(false)
const decisionError = ref('')
const promotionQueryId = ref('')
const transactionQueryId = ref('')
let evaluationGeneration = 0
const task = useTaskPage('operations', () => {
  const resolved = mode.value === 'evaluation' ? state.selectedJob?.job_id : mode.value === 'training' ? training.item?.job_id : mode.value === 'promotion' ? promotion.item?.candidate_id : transaction.item?.candidate_transaction_id
  return {
    available: ['select', ...(resolved ? ['inspect', 'decision', 'result'] : [])],
    refs: {
      jobType: mode.value,
      jobId: mode.value === 'evaluation' ? state.selectedJob?.job_id || null : mode.value === 'training' ? training.item?.job_id || null : null,
      candidateId: mode.value === 'promotion' ? promotion.item?.candidate_id || promotionQueryId.value || null : null,
      transactionId: mode.value === 'transaction' ? transaction.item?.candidate_transaction_id || transactionQueryId.value || null : null,
    },
    blocked: resolved ? '确认操作继续使用目标当前 revision；后台完成状态以读取到的服务端结果为准。' : '请输入目标编号并执行查询；创建交易候选仅在用户明确提交分析操作时发生。',
  }
}, restoreOperation)
const promotionLookup = createCandidateLookup({
  read: governanceApi.promotionCandidate, model: promotion,
  apply(item) { promotion.item = item; promotionQueryId.value = item.candidate_id },
  onError: error => showError(promotion, error),
})
const transactionLookup = createCandidateLookup({
  read: governanceApi.transactionCandidate, model: transaction,
  apply(item) { transaction.item = item; transaction.candidateId = item.candidate_transaction_id; transactionQueryId.value = item.candidate_transaction_id },
  onError: error => showError(transaction, error),
})
async function loadPromotion() {
  if (promotion.busy || decisionBusy.value || !promotionQueryId.value.trim()) return
  pendingDecision.value = null
  promotionQueryId.value = promotionQueryId.value.trim()
  await promotionLookup.load(promotionQueryId.value)
}
async function loadTransaction() {
  if (transaction.busy || decisionBusy.value || !transaction.candidateId.trim()) return
  pendingDecision.value = null
  transactionQueryId.value = transaction.candidateId.trim()
  await transactionLookup.load(transactionQueryId.value)
}
function cancelCandidateReads() { promotionLookup.cancel(); transactionLookup.cancel() }
onDeactivated(cancelCandidateReads)
onBeforeUnmount(cancelCandidateReads)

function requestDecision(kind) {
  if (decisionBusy.value) return
  const model = kind.endsWith('Training') ? training : kind === 'reviewTransaction' ? transaction : promotion
  if (model.reading || model.busy) return
  try {
    pendingDecision.value = governanceDecision(kind, model)
    decisionError.value = ''
    model.error = ''
  } catch (error) { model.error = error.message }
}

async function confirmDecision() {
  if (!pendingDecision.value || decisionBusy.value) return
  const operation = pendingDecision.value
  const model = operation.kind.endsWith('Training') ? training : operation.kind === 'reviewTransaction' ? transaction : promotion
  decisionBusy.value = true
  model.busy = true
  model.error = ''
  try {
    const actions = {
      cancelTraining: () => governanceApi.cancelTrainingJob(operation.id, operation.body.reason),
      retryTraining: () => governanceApi.retryTrainingJob(operation.id),
      approvePromotion: () => governanceApi.approvePromotionCandidate(operation.id, operation.body),
      rejectPromotion: () => governanceApi.rejectPromotionCandidate(operation.id, operation.body),
      rollbackPromotion: () => governanceApi.rollbackPromotionCandidate(operation.id, operation.body),
      reviewTransaction: () => governanceApi.reviewTransaction(operation.id, operation.body),
    }
    model.item = await actions[operation.kind]()
    pendingDecision.value = null
    task.saved()
    notices.success('治理决定已保存', '页面已采用服务端返回状态；登记任务不代表后台执行已经完成。')
  } catch (error) {
    decisionError.value = errorFeedback(error).message
    showError(model, error)
    if (error.status === 409) model.item = null
  } finally { decisionBusy.value = false; model.busy = false }
}

const modeLabel = computed(() => ({ evaluation: '离线评估任务', training: '训练任务', promotion: '模型晋升', transaction: '交易分析' }[mode.value]))

function showError(target, error) {
  const feedback = errorFeedback(error)
  target.error = feedback.message
  notices.error('治理操作未完成', feedback.message)
}

async function loadEvaluations() {
  state.loading = true
  state.error = ''
  try {
    state.jobs = await governanceApi.evaluationJobs({ limit: 50, offset: 0 })
  } catch (error) {
    state.error = errorFeedback(error).message
  } finally {
    state.loading = false
  }
}

async function loadEvaluation(job) {
  mode.value = 'evaluation'
  const generation = ++evaluationGeneration
  state.selectedJob = null
  try {
    const result = await governanceApi.evaluationJob(job.job_id)
    if (generation === evaluationGeneration) state.selectedJob = result
  } catch (error) { if (generation === evaluationGeneration) showError(state, error) }
}

async function loadTraining() {
  if (!training.id.trim() || training.busy) return
  training.busy = true
  training.error = ''
  training.item = null
  mode.value = 'training'
  try {
    training.item = await governanceApi.trainingJob(training.id.trim())
  } catch (error) {
    showError(training, error)
  } finally {
    training.busy = false
  }
}

async function createPromotion() {
  if (promotion.busy || promotion.reading || !promotion.candidateId.trim() || !promotion.evaluationRunId.trim() || !promotion.artifactId.trim()) return
  promotion.busy = true
  mode.value = 'promotion'
  promotion.error = ''
  try {
    promotion.item = await governanceApi.createPromotionCandidate({
      candidate_id: promotion.candidateId.trim(),
      evaluation_run_id: promotion.evaluationRunId.trim(),
      artifact_id: promotion.artifactId.trim(),
    })
    promotionQueryId.value = promotion.item.candidate_id
    task.saved()
    notices.success('晋升候选已登记', '门禁事实由后端 Evaluation、Artifact 和版本 Registry 校验。')
  } catch (error) { showError(promotion, error) } finally { promotion.busy = false }
}

async function analyzeTransaction() {
  if (transaction.busy || transaction.reading || !transaction.runId.trim()) return
  transaction.busy = true
  mode.value = 'transaction'
  transaction.error = ''
  try {
    transaction.item = await governanceApi.analyzeTransaction(transaction.runId.trim())
    transaction.candidateId = transaction.item.candidate_transaction_id
    transactionQueryId.value = transaction.item.candidate_transaction_id
    notices.success('交易候选已生成', '来源必须是同租户已完成且已持久化的提取结果。')
  } catch (error) { showError(transaction, error) } finally { transaction.busy = false }
}

async function restoreOperation(refs) {
  if (['evaluation', 'training', 'promotion', 'transaction'].includes(refs.jobType)) mode.value = refs.jobType
  if (refs.jobType === 'training' && refs.jobId && refs.jobId !== training.item?.job_id) { training.id = refs.jobId; return loadTraining() }
  if (refs.jobType === 'evaluation' && refs.jobId) {
    if (refs.jobId !== state.selectedJob?.job_id) return loadEvaluation({ job_id: refs.jobId })
  }
  if (refs.jobType === 'promotion' && refs.candidateId && refs.candidateId !== promotion.item?.candidate_id) {
    promotionQueryId.value = refs.candidateId
    await loadPromotion()
  }
  if (refs.jobType === 'transaction' && refs.transactionId && refs.transactionId !== transaction.item?.candidate_transaction_id) {
    transaction.candidateId = refs.transactionId
    await loadTransaction()
  }
}
onMounted(loadEvaluations)
</script>

<template>
  <div>
    <PageHeader eyebrow="运行管理" title="后台治理操作" description="查询评估与训练任务，核对晋升或交易候选，再按当前版本提交治理决定。">
      <button class="secondary-btn" :disabled="state.loading" @click="loadEvaluations"><RefreshCw :size="16" />刷新任务</button>
    </PageHeader>

    <div class="segmented-control index-mode">
      <button :class="{ active: mode === 'evaluation' }" @click="mode = 'evaluation'"><Activity :size="16" />评估任务</button>
      <button :class="{ active: mode === 'training' }" @click="mode = 'training'"><RotateCcw :size="16" />训练任务</button>
      <button :class="{ active: mode === 'promotion' }" @click="mode = 'promotion'"><CheckCircle2 :size="16" />模型晋升</button>
      <button :class="{ active: mode === 'transaction' }" @click="mode = 'transaction'"><FileSearch :size="16" />交易分析</button>
    </div>

    <section v-if="mode === 'evaluation'" class="surface">
      <header class="section-head"><div><span>评估任务</span><h2>{{ state.loading ? '正在读取任务' : `本页 ${state.jobs.length} 个任务` }}</h2></div></header>
      <p class="context-note">诊断型任务仅汇总预先提交的判断值，不能作为晋升证据。Suite 任务已绑定冻结数据集与版本；缺少真实 Runner 时会被隔离，只有真实完成的 Run 和报告产物才可进入晋升门禁。</p>
      <ResourceState :loading="state.loading" :error="state.error" :empty="!state.jobs.length" empty-text="当前租户没有评估任务" @retry="loadEvaluations">
        <div class="record-list selectable"><article v-for="job in state.jobs" :key="job.job_id" role="button" tabindex="0" :aria-label="`查看评估任务 ${job.job_id}`" @click="loadEvaluation(job)" @keydown.enter.prevent="loadEvaluation(job)" @keydown.space.prevent="loadEvaluation(job)"><header><code>{{ job.job_id }}</code><StatusBadge :value="job.status" /></header><p>{{ job.evidence_class === 'suite_run' ? `Suite ${job.suite || '未知'}` : '诊断型' }} · {{ job.dataset_version }} · {{ job.model_version }} · {{ job.prompt_version }}</p><footer>尝试 {{ job.attempt_count }} 次 · {{ formatDate(job.updated_at) }}<span v-if="job.failure_code">不可用原因 {{ job.failure_code }}</span></footer></article></div>
      </ResourceState>
      <article v-if="state.selectedJob" class="detail-surface"><header class="section-head"><div><span>评估详情</span><h2>{{ state.selectedJob.job_id }}</h2></div><StatusBadge :value="state.selectedJob.status" /></header><dl class="meta-list columns"><div><dt>证据类型</dt><dd>{{ state.selectedJob.evidence_class === 'suite_run' ? (state.selectedJob.evaluation_run_id ? 'Suite Run 已确认' : 'Suite 任务登记') : '诊断结果' }}</dd></div><div><dt>Suite</dt><dd>{{ state.selectedJob.suite || '不适用' }}</dd></div><div><dt>Evaluation Run</dt><dd>{{ state.selectedJob.evaluation_run_id || '尚未确认' }}</dd></div><div><dt>数据集版本</dt><dd>{{ state.selectedJob.dataset_version }}</dd></div><div><dt>索引版本</dt><dd>{{ state.selectedJob.index_version }}</dd></div><div><dt>模型版本</dt><dd>{{ state.selectedJob.model_version }}</dd></div><div><dt>提示词版本</dt><dd>{{ state.selectedJob.prompt_version }}</dd></div><div><dt>阈值版本</dt><dd>{{ state.selectedJob.threshold_version }}</dd></div><div><dt>不可用原因</dt><dd>{{ state.selectedJob.failure_code || '无' }}</dd></div></dl></article>
    </section>

    <section v-else-if="mode === 'training'" class="surface">
      <header class="section-head"><div><span>训练任务</span><h2>状态查询与控制</h2></div><ShieldAlert :size="20" /></header>
      <div class="toolbar lookup-wide"><label>任务 ID<input v-model="training.id" placeholder="输入训练任务 ID" @keyup.enter="loadTraining" /></label><button class="secondary-btn" :disabled="training.busy" @click="loadTraining"><RefreshCw :size="16" />查询</button></div>
      <p v-if="training.error" class="alert error">{{ training.error }}</p>
      <article v-if="training.item" class="record-list"><header><strong>{{ training.item.job_id }}</strong><StatusBadge :value="training.item.status" /></header><dl class="meta-list columns"><div><dt>数据集版本</dt><dd>{{ training.item.dataset_version }}</dd></div><div><dt>模型版本</dt><dd>{{ training.item.model_version }}</dd></div><div><dt>训练运行</dt><dd>{{ training.item.training_run_id }}</dd></div><div><dt>revision</dt><dd>{{ training.item.revision }}</dd></div><div><dt>失败码</dt><dd>{{ training.item.failure_code || '无' }}</dd></div><div><dt>更新时间</dt><dd>{{ formatDate(training.item.updated_at) }}</dd></div></dl><div class="form-grid"><label>取消原因<input v-model="training.reason" maxlength="512" placeholder="填写取消原因" /></label></div><div class="button-row"><button class="secondary-btn" :disabled="training.busy || !training.reason.trim()" @click="requestDecision('cancelTraining')">取消任务</button><button class="primary-btn" :disabled="training.busy" @click="requestDecision('retryTraining')">登记重试</button></div></article>
    </section>

    <section v-else-if="mode === 'promotion'" class="surface">
      <header class="section-head"><div><span>晋升候选</span><h2>可信门禁与人工审批</h2></div><ShieldAlert :size="20" /></header>
      <form class="toolbar lookup-wide" @submit.prevent="task.changeObject(loadPromotion)"><label>查询晋升候选 ID<input v-model="promotionQueryId" maxlength="128" autocomplete="off" spellcheck="false" placeholder="输入已有晋升候选 ID…" :disabled="promotion.busy" /></label><button type="submit" class="secondary-btn" :disabled="promotion.busy || !promotionQueryId.trim()">{{ promotion.reading ? '重新查询候选' : '查询晋升候选' }}</button></form>
      <p v-if="promotion.reading" role="status" aria-live="polite">正在读取晋升候选及当前修订号…</p>
      <details class="technical-details"><summary>登记新的晋升候选</summary><div class="form-grid"><label>候选 ID<input v-model="promotion.candidateId" maxlength="128" autocomplete="off" /></label><label>Evaluation Run ID<input v-model="promotion.evaluationRunId" maxlength="128" autocomplete="off" /></label><label>Artifact ID<input v-model="promotion.artifactId" maxlength="64" autocomplete="off" /></label></div><button class="primary-btn" :disabled="promotion.busy || promotion.reading || !promotion.candidateId.trim() || !promotion.evaluationRunId.trim() || !promotion.artifactId.trim()" @click="createPromotion">{{ promotion.busy ? '正在登记…' : '创建候选' }}</button></details>
      <p v-if="promotion.error" class="alert error" role="alert">{{ promotion.error }}</p>
      <p class="context-note">客户端不提交指标、hard failure 或兼容性诊断；缺少可信证据时后端 fail closed。</p>
      <article v-if="promotion.item" class="record-list">
        <header><strong>{{ promotion.item.candidate_id }}</strong><StatusBadge :value="promotion.item.status" /></header>
        <p>评估 {{ promotion.item.evaluation_run_id }} · Artifact {{ promotion.item.artifact_id || '无' }}</p>
        <footer>revision {{ promotion.item.revision }} · 硬失败 {{ promotion.item.hard_failure_code || '无' }} · 兼容性错误 {{ promotion.item.compatibility_errors.length }}</footer>
        <div class="form-grid"><label>目标状态<select v-model="promotion.targetStatus"><option value="shadow">影子运行</option><option value="canary">小流量验证</option><option value="active">正式启用</option></select></label><label>拒绝原因码<input v-model="promotion.reason" maxlength="128" placeholder="例如 operator_rejected" /></label><label>回滚目标候选 ID<input v-model="promotion.targetCandidateId" maxlength="128" /></label></div>
        <p class="context-note">提交采用服务端返回的 revision {{ promotion.item.revision }}，无需手工填写。</p>
        <div class="button-row"><button class="primary-btn" :disabled="promotion.busy" @click="requestDecision('approvePromotion')">审批</button><button class="secondary-btn" :disabled="promotion.busy || !promotion.reason.trim()" @click="requestDecision('rejectPromotion')">拒绝</button><button class="secondary-btn" :disabled="promotion.busy || !promotion.targetCandidateId.trim()" @click="requestDecision('rollbackPromotion')">回滚</button></div>
      </article>
    </section>

    <section v-else class="surface">
      <header class="section-head"><div><span>交易分析</span><h2>候选分析与复核</h2></div><FileSearch :size="20" /></header>
      <form class="toolbar lookup-wide" @submit.prevent="task.changeObject(loadTransaction)"><label>查询交易候选 ID<input v-model="transaction.candidateId" maxlength="64" autocomplete="off" spellcheck="false" placeholder="输入已有交易候选 ID…" :disabled="transaction.busy" /></label><button type="submit" class="secondary-btn" :disabled="transaction.busy || !transaction.candidateId.trim()">{{ transaction.reading ? '重新查询候选' : '查询交易候选' }}</button></form>
      <p v-if="transaction.reading" role="status" aria-live="polite">正在读取交易候选评估及当前修订号…</p>
      <div class="toolbar lookup-wide"><label>已完成提取 Run ID<input v-model="transaction.runId" placeholder="输入 run_id" @keyup.enter="analyzeTransaction" /></label><button class="primary-btn" :disabled="transaction.busy || transaction.reading || !transaction.runId.trim()" @click="analyzeTransaction">{{ transaction.busy ? '正在提交…' : '分析候选' }}</button></div>
      <p v-if="transaction.error" class="alert error" role="alert">{{ transaction.error }}</p>
      <p class="context-note">仅允许同租户已完成 Run；不在请求中接收 tenant_id 或 reviewer_id。</p>
      <article v-if="transaction.item" class="record-list"><header><strong>{{ transaction.item.candidate_transaction_id }}</strong><StatusBadge :value="transaction.item.status" /></header><p>评估状态：{{ displayLabel(transaction.item.status) }} · revision {{ transaction.item.revision }}</p><footer>审核人由可信上下文提供 · advisory score 不表示概率</footer><div class="form-grid"><label>复核决定<select v-model="transaction.decision"><option value="confirmed">确认</option><option value="dismissed">忽略</option><option value="escalated">升级处理</option></select></label></div><button class="primary-btn" :disabled="transaction.busy" @click="requestDecision('reviewTransaction')">提交复核</button></article>
    </section>
    <OperationConfirmation
      :operation="pendingDecision"
      :busy="decisionBusy"
      :error="decisionError"
      @close="pendingDecision = null"
      @confirm="confirmDecision"
    />
  </div>
</template>
