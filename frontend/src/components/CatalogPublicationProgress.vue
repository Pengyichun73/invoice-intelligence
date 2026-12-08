<script setup>
import { computed, ref, watch } from 'vue'
import { Check, Play, Plus, RefreshCw, Search } from 'lucide-vue-next'
import ActionDialog from './ActionDialog.vue'
import GovernancePublicationProgress from './GovernancePublicationProgress.vue'
import PublicationSummary from './PublicationSummary.vue'
import { projectionRecoveryReason, publicationBudgetLabel, publicationFreshSubmission, publicationManualAcceptanceAllowed, publicationStageLabel } from '../views/catalogPublication.js'
import { remoteFailureHint } from '../views/remoteFailure.js'

const props = defineProps({ current: { type: Object, default: null }, records: { type: Array, default: () => [] }, busy: Boolean, preparingCases: Boolean, progressWarning: String, error: String, fields: { type: Array, default: () => [] }, recoveryPreview: { type: Object, default: null } })
const emit = defineEmits(['read', 'prepare', 'project', 'validation', 'confirm-cost', 'attach', 'activate', 'refresh', 'issue', 'cases', 'project-cases', 'recover', 'new-request', 'preview-recovery', 'recover-cases', 'resubmit', 'governance-check'])
const gold = ref('')
const targets = ref([])
const objectId = ref('')
const checksum = ref('')
const confirmOpen = ref(false)
const recoveryOpen = ref(false)
const resubmitOpen = ref(false)
const freshSubmission = computed(() => publicationFreshSubmission(props.current))
watch(freshSubmission, eligible => { if (!eligible) resubmitOpen.value = false })
const recoverableCount = computed(() => props.recoveryPreview?.items.filter(item => item.eligible).length || 0)
watch(() => props.recoveryPreview, () => { recoveryOpen.value = false })
const selected = computed(() => props.current?.publication_id)
const actionBlocked = computed(() => !!props.current?.new_request_required)
const validationKind = computed(() => props.current?.stages?.memory_validation ? 'memory' : 'catalog')
const validation = computed(() => validationKind.value === 'memory' ? props.current?.memory_validation : props.current?.validation)
watch(() => [props.current?.publication_id, validation.value?.run_id], () => { resubmitOpen.value = false })
const validationFailure = computed(() => remoteFailureHint({
  status: validation.value?.run_status || validation.value?.status,
  failure_message: validation.value?.legacy_failure_code || validation.value?.provider_failure_code || '',
}))
const costReady = computed(() => validation.value?.status === 'ready' && props.current?.request_limits
  && !props.current?.stages?.[validationKind.value === 'memory' ? 'memory_cost' : 'cost']
  && ['waiting_cost_confirmation', 'waiting_memory_cost_confirmation'].includes(props.current?.status))
watch(costReady, ready => { if (!ready) confirmOpen.value = false })
function confirmCost(reason) {
  emit('confirm-cost', { kind: validationKind.value, preview_reference: validation.value.preview_reference, reason })
}
function confirmRecovery(reason) {
  emit('recover-cases', { expected_digest: props.recoveryPreview.expected_digest,
    after_projection_id: props.recoveryPreview.after_projection_id, reason })
  recoveryOpen.value = false
}
</script>

<template>
  <section class="publication-progress">
    <header class="section-head"><h2>发布进度</h2><button class="icon-btn" title="读取保存状态" aria-label="读取保存状态" :disabled="busy" @click="emit('refresh')"><RefreshCw :size="16" /></button></header>
    <button class="secondary-btn" :disabled="busy" @click="emit('new-request')"><Plus :size="15" />按最新规则新建发布</button>
    <div class="publication-list" aria-label="发布记录"><button v-for="record in records" :key="record.publication_id" class="secondary-btn" :disabled="busy" :aria-pressed="record.publication_id === selected" @click="emit('read', record.publication_id)"><Search :size="15" /><span>{{ record.publication_id.slice(0, 16) }}</span></button><p v-if="!records.length" class="context-note">暂无集中发布记录</p></div>
    <p v-if="error" class="alert error" role="alert">{{ error }}</p>
    <p v-if="preparingCases" class="alert info" role="status" aria-live="polite" aria-busy="true">正在核对配套案例索引准备进度，状态自动更新，请勿重复提交。</p>
    <p v-if="progressWarning" class="context-note" role="status">{{ progressWarning }}</p>
    <PublicationSummary v-if="current" :current="current" />
    <GovernancePublicationProgress v-if="current?.validation_mode === 'governance'" :current="current" :busy="busy" @prepare="emit('prepare')" @project="emit('project')" @cases="emit('cases')" @project-cases="emit('project-cases')" @governance-check="emit('governance-check', $event)" @activate="emit('activate')" @recover="emit('recover')" />
    <template v-else-if="current">
      <p v-if="actionBlocked" class="alert warning" role="status">运行版本已变化，此记录只供查看。请按最新规则新建发布。</p>
      <p v-if="current.verification_scope === 'saved_metadata'" class="context-note">当前展示保存进度和发布配对状态；来源资格将在实际操作时重新核验。</p>
      <dl class="publication-facts"><div><dt>阶段</dt><dd>{{ publicationStageLabel(current.status) }}</dd></div><div><dt>来源规则</dt><dd>新增 {{ current.snapshot.preview.added.length }} · 保留 {{ current.snapshot.preview.retained.length }}</dd></div><div><dt>目标目录</dt><dd><code>{{ current.stages.prepare?.catalog_version || '尚未生成' }}</code></dd></div><div><dt>目标字段索引</dt><dd><code>{{ current.stages.prepare?.index_version || '尚未准备' }}</code></dd></div></dl>
      <p v-if="current.cumulative_budget" class="context-note">{{ publicationBudgetLabel(current) }}</p>
      <dl class="publication-facts"><div><dt>目标案例索引</dt><dd><code>{{ current.stages.case_prepare?.index_version || '尚未准备' }}</code></dd></div><div v-if="current.case_projection_counts"><dt>案例投影</dt><dd>已索引 {{ current.case_projection_counts.indexed }} · 待处理 {{ current.case_projection_counts.pending }} · 处理中 {{ current.case_projection_counts.processing }} · 失败 {{ current.case_projection_counts.failed }} · 已失效 {{ current.case_projection_counts.invalidated }}</dd></div></dl>
      <p v-if="current.case_projection_counts?.failed" class="alert warning" role="status">存在失败的案例投影，尚未达到验收条件。</p>
      <button v-if="current.case_projection_counts?.failed" class="secondary-btn" :disabled="busy || actionBlocked" @click="emit('preview-recovery', {})"><Search :size="15" />查看失败并重新核验</button>
      <section v-if="recoveryPreview" aria-label="失败案例核验结果">
        <p>本批 {{ recoveryPreview.items.length }} 条，可重新排队 {{ recoverableCount }} 条</p>
        <div v-for="item in recoveryPreview.items" :key="item.projection_id" class="recovery-item">
          <strong>{{ item.field_path || '字段未记录' }}</strong>
          <span>{{ item.eligible ? '来源已核验，可重新排队' : item.reason_codes.map(projectionRecoveryReason).join('；') }}</span>
          <details><summary>技术详情</summary><p>案例 {{ item.example_id }}</p><p>原错误 {{ item.last_error_code }} · 已尝试 {{ item.attempt_count }} 次</p></details>
        </div>
        <div class="button-row"><button class="secondary-btn" :disabled="busy || !recoverableCount" @click="recoveryOpen = true"><RefreshCw :size="15" />重新排队合格案例</button><button v-if="recoveryPreview.next_cursor" class="secondary-btn" :disabled="busy" @click="emit('preview-recovery', { after_projection_id: recoveryPreview.next_cursor })">下一批</button></div>
        <ActionDialog :open="recoveryOpen" title="重新排队已核验案例" confirm-label="确认重新排队" :busy="busy" @close="recoveryOpen = false" @confirm="confirmRecovery"><p>保留原尝试次数与失败审计；不发送模型，不激活索引。</p></ActionDialog>
      </section>
      <p v-if="current.case_recovery_result" class="context-note">已重新排队 {{ current.case_recovery_result.requeued }} 条，尚未执行投影。</p>
      <div class="button-row">
        <button v-if="current.status === 'snapshot'" class="primary-btn" :disabled="busy || actionBlocked" @click="emit('prepare')"><Play :size="15" />准备目录与索引</button>
        <button v-if="current.status === 'index_pending'" class="primary-btn" :disabled="busy || actionBlocked" @click="emit('project')"><Play :size="15" />执行一批投影</button>
        <button v-if="current.status === 'catalog_issued'" class="primary-btn" :disabled="busy || actionBlocked" @click="emit('cases')"><Play :size="15" />准备配套案例索引</button>
        <button v-if="current.status === 'case_index_pending'" class="primary-btn" :disabled="busy || actionBlocked" @click="emit('project-cases')"><Play :size="15" />执行一批案例投影</button>
        <button class="secondary-btn" :disabled="busy" @click="emit('read', selected)"><RefreshCw :size="15" />读取最新状态</button>
      </div>
      <form v-if="!actionBlocked && ['index_ready', 'case_index_ready'].includes(current.status)" class="publication-form" @submit.prevent="emit('validation', { kind: current.status === 'case_index_ready' ? 'memory' : 'catalog', gold_document_id: gold.trim(), targets })">
        <label>冻结 Gold 文档 ID<input v-model="gold" required maxlength="64" /></label>
        <fieldset><legend>验收目标字段</legend><label v-for="field in fields" :key="field.canonical_field_path" class="field-choice"><input v-model="targets" type="checkbox" :value="field.canonical_field_path" />{{ field.display_name }}</label></fieldset>
        <button class="secondary-btn" :disabled="busy || !gold.trim() || !targets.length"><Search :size="15" />生成零模型预检</button>
      </form>
      <section v-if="validation" class="validation-status"><h3>{{ validationKind === 'memory' ? '完整组合验收' : '字段索引验收' }}</h3><p>当前状态：{{ validation.status === 'awaiting_issue_check' ? '执行完成，等待签发核验' : validation.status }}</p><p v-if="validation.run_id"><code>{{ validation.run_id }}</code></p><p v-for="check in (validation.checks || []).filter(item => !item.passed)" :key="check.code" class="alert warning">未通过：{{ check.code }}</p><button v-if="costReady" class="primary-btn" :disabled="busy" @click="confirmOpen = true"><Check :size="15" />单独确认验收费用</button><p v-if="!current.request_limits" class="alert warning">当前 Provider 请求预算尚未核验，不能从此入口启动收费验收。</p><button v-if="['ready_to_issue','awaiting_issue_check','issued'].includes(validation.status) && !current.stages[validationKind === 'memory' ? 'memory_issue' : 'catalog_issue']" class="primary-btn" :disabled="busy" @click="emit('issue', { kind: validationKind })"><Check :size="15" />核验并签发</button></section>
      <p v-if="validationFailure" class="alert error" role="alert">{{ validationFailure }}</p>
      <p v-if="validationFailure" class="context-note">这是上次验收 Run 的保存结果；模型连接测试成功不会更新历史失败状态。</p>
      <button v-if="freshSubmission" class="secondary-btn" :disabled="busy || actionBlocked" @click="resubmitOpen = true"><RefreshCw :size="15" />重新验收 / 独立重提</button>
      <details v-if="publicationManualAcceptanceAllowed(current)">
        <summary>关联已有组合验收（高级）</summary>
        <form class="publication-form" @submit.prevent="emit('attach', { acceptance_reference: { object_id: objectId.trim(), checksum: checksum.trim() } })">
          <p>仅用于已有完整组合验收记录的关联；当前发布内验收请使用核验并签发。</p>
          <label>对象引用<input v-model="objectId" required maxlength="128" /></label><label>Checksum<input v-model="checksum" required pattern="[a-f0-9]{64}" maxlength="64" /></label><button class="secondary-btn" :disabled="busy"><Check :size="15" />关联已有验收记录</button>
        </form>
      </details>
      <p v-if="current.status === 'waiting_switch' && !current.overview.runtime_available" class="alert warning">等待运维受控切换：尚未配置可信入口暂停、任务排空及跨服务配置同步适配器。</p>
      <p v-if="current.status === 'rolled_back'" class="context-note">原发布组合已恢复，成功验收和签发记录保留。可重新执行受控切换，无需再次验收。</p>
      <button v-if="['waiting_switch', 'rolled_back'].includes(current.status) && current.overview.runtime_available" class="primary-btn" :disabled="busy || actionBlocked" @click="emit('activate')"><Play :size="15" />{{ current.status === 'rolled_back' ? '重新执行受控切换' : '执行受控切换' }}</button>
      <p v-if="current.status === 'in_progress_or_unknown'" class="alert warning">执行结果尚未确认。请核对保存的验收 Run 和发布审计，不要另建任务重试。</p>
      <button v-if="['in_progress_or_unknown', 'waiting_resume'].includes(current.status)" class="secondary-btn" :disabled="busy" @click="emit('recover')"><RefreshCw :size="15" />从保存事实恢复状态</button>
      <details><summary>技术引用与阻断码</summary><p>{{ current.reason_code }}</p><code>{{ current.publication_id }}</code><p v-if="current.stages.acceptance">{{ current.stages.acceptance.acceptance_reference.object_id }}</p></details>
    </template>
    <ActionDialog :open="confirmOpen" :busy="busy" title="确认本次验收费用" confirm-label="确认费用并启动一次验收" @close="confirmOpen = false" @confirm="confirmCost"><p>仅启动当前预检快照对应的一次验收 Run；读取状态不创建任务。失败后不会自动创建新验收。</p><p v-if="current">视觉模型：{{ current.snapshot.preview.runtime_versions.vision_model }}；匹配模型：{{ current.snapshot.preview.runtime_versions.matching_model }}</p><p v-if="current?.request_limits">本次验收会调用视觉和文本模型；首次验收与普通恢复累计最多 {{ current.request_limits.publication_total_requests }} 次发送。</p><p v-if="current?.manual_resubmission_unlimited">人工独立验收不限次数，不受累计发送额度限制，每次均需单独确认费用。</p></ActionDialog>
    <ActionDialog :open="resubmitOpen" :busy="busy" :blocked="!freshSubmission" title="确认独立重提验收及费用" confirm-label="确认费用并独立重提" @close="resubmitOpen = false" @confirm="reason => emit('resubmit', { reason })"><p>确认已核对视觉服务凭据与权限后，重新提取原件并创建一次独立验收。文本连接测试不能证明图片提取已恢复。</p><p>旧 Run、审核事实及累计发送记录保留；每次独立验收均需确认费用，不会自动重试。</p><p v-if="current?.cumulative_budget">{{ publicationBudgetLabel(current) }}</p></ActionDialog>
  </section>
</template>

<style scoped>
.publication-progress { min-width: 0; }
.publication-list { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 20px; max-height: 180px; overflow: auto; }
.publication-facts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; padding-block: 16px; border-block: 1px solid var(--line); }
dt { color: var(--muted); font-size: 12px; } dd { margin: 6px 0 0; overflow-wrap: anywhere; font-size: 13px; }
.publication-form, .validation-status { display: grid; gap: 12px; padding-block: 20px; border-bottom: 1px solid var(--line); }
.publication-form > label { display: grid; gap: 6px; font-size: 13px; }
.publication-form input:not([type=checkbox]) { width: 100%; max-width: 600px; }
fieldset { display: flex; flex-wrap: wrap; gap: 12px; padding: 12px; border: 1px solid var(--line); }
.field-choice { display: flex; gap: 6px; align-items: center; font-size: 13px; }.field-choice input { width: 16px; height: 16px; }
.recovery-item { display: grid; gap: 6px; padding: 10px 0; border-bottom: 1px solid var(--line); overflow-wrap: anywhere; }
button { justify-self: start; } details { margin-top: 20px; overflow-wrap: anywhere; font-size: 12px; } summary { cursor: pointer; }
h3 { font-size: 14px; margin: 0; } @media(max-width:600px) { .publication-facts { grid-template-columns: minmax(0,1fr); } }
</style>
