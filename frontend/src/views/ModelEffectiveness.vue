<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { RefreshCw } from 'lucide-vue-next'
import PageHeader from '../components/PageHeader.vue'
import ResourceState from '../components/ResourceState.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { formatDate } from '../api/client.js'
import { governanceApi } from '../api/governance.js'
import { workspaceHref } from '../workspace.js'

const view = ref('calls')
const evaluationJobsError = ref('')
const sourceType = ref('')
const sourceId = ref('')
const runId = ref('')
const batchId = ref('')
const modelVersion = ref('')
const outcome = ref('')
const period = ref('30')
const offset = ref(0)
const state = reactive({ overview: null, events: null, decisions: null, benefit: null, benefitRun: null, evaluationJobs: [], loading: false, error: '', benefitError: '' })
const groups = computed(() => state.overview?.groups || [])
const harnessCalls = computed(() => groups.value.filter((item) => item.source_type === 'code_harness'))
const evaluationCalls = computed(() => groups.value.filter((item) => item.source_type === 'evaluation'))
const benefitVerified = computed(() => state.benefitRun?.status === 'completed'
  && state.benefitRun.metrics?.coverage_sufficient
  && !state.benefitRun.metrics?.diagnostic_only
  && !state.benefitRun.blocker_codes?.length)
const totals = computed(() => groups.value.reduce((value, group) => ({
  calls: value.calls + group.logical_call_count,
  attempts: value.attempts + group.attempt_count,
  tokens: value.tokens + (group.input_tokens || 0) + (group.output_tokens || 0),
  errors: value.errors + group.attempt_count - group.success_attempt_count,
}), { calls: 0, attempts: 0, tokens: 0, errors: 0 }))

function params() {
  const until = new Date()
  const since = new Date(until.getTime() - Number(period.value) * 86400000)
  return {
    since: since.toISOString(), until: until.toISOString(),
    source_type: sourceType.value || undefined,
    source_id: sourceId.value.trim() || undefined,
    run_id: runId.value.trim() || undefined,
    batch_id: batchId.value.trim() || undefined,
    model_version: modelVersion.value || undefined,
    outcome: outcome.value || undefined,
  }
}

async function refresh() {
  state.loading = true
  state.error = ''
  try {
    const query = params()
    const [overview, events, decisions] = await Promise.all([
      governanceApi.modelCallOverview(query),
      governanceApi.modelCallEvents({ ...query, limit: 50, offset: offset.value }),
      governanceApi.modelDecisions({ since: query.since, until: query.until,
        run_id: query.run_id, batch_id: query.batch_id, limit: 100 }),
    ])
    state.overview = overview
    state.events = events
    state.decisions = decisions
    try {
      state.benefit = await governanceApi.effectivenessOverview()
      state.benefitRun = state.benefit.latest_benefit_run_id
        ? await governanceApi.effectivenessRun(state.benefit.latest_benefit_run_id) : null
      state.benefitError = ''
    } catch (error) {
      state.benefit = null
      state.benefitRun = null
      state.benefitError = error.message || '独立评估读取失败'
    }
    try {
      evaluationJobsError.value = ''
      state.evaluationJobs = await governanceApi.evaluationJobs({ limit: 20, offset: 0 })
    } catch (error) {
      state.evaluationJobs = []
      evaluationJobsError.value = error.status === 403 ? '当前账号无权读取评估任务。' : '评估任务读取失败，请刷新重试。'
    }
  } catch (error) {
    state.error = error.status === 403 ? '当前账号没有评估查询权限。' : error.message || '模型效果读取失败'
  } finally { state.loading = false }
}

function filter() { offset.value = 0; void refresh() }
function page(delta) { offset.value += delta; void refresh() }
onMounted(refresh)
</script>

<template>
  <div>
    <PageHeader eyebrow="评估与标注" title="模型效果" description="按时间和任务查看模型调用与失败，再结合独立评估判断效果。调用成功不等于字段正确。" />
    <div class="segmented-control" aria-label="模型效果视图">
      <button :class="{ active: view === 'calls' }" @click="view = 'calls'">调用与成本</button>
      <button :class="{ active: view === 'decisions' }" @click="view = 'decisions'">决定去向</button>
      <button :class="{ active: view === 'quality' }" @click="view = 'quality'">独立评估</button>
      <button :class="{ active: view === 'other' }" @click="view = 'other'">训练与 Harness</button>
    </div>
    <section class="toolbar lookup-wide model-filters">
      <label>时间范围<select v-model="period" @change="filter"><option value="1">最近 1 天</option><option value="7">最近 7 天</option><option value="30">最近 30 天</option><option value="90">最近 90 天</option></select></label>
      <label>任务类型<select v-model="sourceType" @change="filter"><option value="">全部</option><option value="extraction">发票提取</option><option value="review_resume">审核恢复</option><option value="segmentation">发票分票</option><option value="memory_admission">记忆准入</option><option value="evaluation">离线评估</option><option value="index_projection">索引投影</option><option value="code_harness">Code Harness</option><option value="api">API 操作</option></select></label>
      <label>Run ID<input v-model="runId" placeholder="按运行编号筛选" @keyup.enter="filter" /></label>
      <label>批次 ID<input v-model="batchId" placeholder="按批次编号筛选" @keyup.enter="filter" /></label>
      <label>任务 ID<input v-model="sourceId" placeholder="按任务或文件编号筛选" @keyup.enter="filter" /></label>
      <label>模型版本<input v-model="modelVersion" placeholder="筛选事件" @keyup.enter="filter" /></label>
      <label>结果<select v-model="outcome" @change="filter"><option value="">全部</option><option value="success">成功</option><option value="transient_error">暂时错误</option><option value="request_error">请求错误</option><option value="remote_error">远程错误</option><option value="schema_error">结构错误</option><option value="circuit_open">熔断</option></select></label>
      <button class="secondary-btn" :disabled="state.loading" @click="filter"><RefreshCw :size="16" />查询</button>
    </section>
    <ResourceState :loading="state.loading" :error="state.error" :empty="!state.overview" @retry="refresh">
      <template v-if="state.overview">
        <section v-if="view === 'calls'" class="surface">
          <header class="section-head"><div><span>运行观测</span><h2>模型调用</h2></div><span>{{ formatDate(state.overview.since) }} 至 {{ formatDate(state.overview.until) }}</span></header>
          <div class="model-summary"><div><span>逻辑调用</span><strong>{{ totals.calls }}</strong></div><div><span>应用层尝试</span><strong>{{ totals.attempts }}</strong></div><div><span>失败尝试</span><strong>{{ totals.errors }}</strong></div><div><span>已报告 Token</span><strong>{{ totals.tokens }}</strong></div></div>
          <p class="context-note">失败包含本地熔断等应用层结果，不全是远程请求。Token 或成本未知时不计入合计；成本单位取决于配置单价，不跨模型解释为统一货币。OpenAI SDK 内部重试不可见。调用成功不代表识别正确。</p>
          <div class="table-wrap"><table><thead><tr><th>任务</th><th>操作 / 模型</th><th>调用 / 尝试</th><th>成功尝试</th><th>平均耗时</th><th>Token</th><th>配置单价估算值</th></tr></thead><tbody><tr v-for="item in groups" :key="`${item.source_type}:${item.operation}:${item.model_version}`"><td>{{ item.source_type }}</td><td>{{ item.operation }}<small>{{ item.provider }} · {{ item.model_version }}</small></td><td>{{ item.logical_call_count }} / {{ item.attempt_count }}</td><td>{{ item.success_attempt_count }}</td><td>{{ Math.round(item.average_latency_ms) }} 毫秒</td><td>{{ item.known_token_attempt_count ? (item.input_tokens || 0) + (item.output_tokens || 0) : '未报告' }}</td><td>{{ item.known_cost_attempt_count ? item.estimated_cost?.toFixed(4) : '未报告' }}</td></tr><tr v-if="!groups.length"><td colspan="7">所选时间范围内暂无持久化调用事件。</td></tr></tbody></table></div>
        </section>
        <section v-if="view === 'decisions'" class="surface">
          <header class="section-head"><div><span>建议去向</span><h2>规则与人工裁决</h2></div></header>
          <p class="context-note">人工列只显示与模型提案精确关联的已持久化事实；未关联不代表无人审核，也不计算采纳率或正确率。模型版本与结果筛选仅作用于调用统计。</p>
          <div class="table-wrap"><table><thead><tr><th>时间</th><th>任务 / Run / 批次</th><th>操作</th><th>字段</th><th>候选</th><th>规则去向</th><th>人工最终决定</th><th>阻塞码</th></tr></thead><tbody><tr v-for="item in state.decisions?.decisions || []" :key="item.event_id"><td>{{ formatDate(item.occurred_at) }}</td><td>{{ item.source_id }}<small>{{ item.run_id || item.batch_id || '无 Run/批次' }}</small></td><td>{{ item.operation }}</td><td>{{ item.field_path || '未报告' }}</td><td>{{ item.candidate_count }}</td><td><StatusBadge :value="item.outcome" /></td><td><div v-for="human in item.human_decisions || []" :key="human.fact_id">{{ human.outcome }}<small>{{ human.fact_type }} · {{ human.fact_id }}<template v-if="human.revision != null"> · r{{ human.revision }}</template></small></div><span v-if="!item.human_decisions?.length">未关联</span></td><td>{{ item.blocker_codes?.join('、') || '无' }}</td></tr><tr v-if="!state.decisions?.decisions?.length"><td colspan="8">所选时间范围内暂无决定事实。</td></tr></tbody></table></div>
        </section>
        <section v-if="view === 'quality'" class="surface">
          <header class="section-head"><div><span>独立评估</span><h2>业务收益</h2></div><StatusBadge :value="state.benefit?.benefit_status || 'not_reported'" /></header>
          <p class="context-note">发票识别使用冻结 Gold 的 Vision / Vision+OCR / Vision+OCR+记忆配对评估；调用统计不能代替真值验证。</p>
          <p v-if="state.benefitError" class="context-note">{{ state.benefitError }}</p>
          <dl class="meta-list columns"><div><dt>最新配对 Run</dt><dd>{{ state.benefit?.latest_benefit_run_id || '暂无' }}</dd></div><div><dt>已冻结 Gold</dt><dd>{{ state.benefit?.operational?.frozen_gold_case_count ?? '未报告' }}</dd></div><div><dt>阻塞码</dt><dd>{{ state.benefit?.benefit_blocker_codes?.join('、') || '无' }}</dd></div></dl>
          <dl v-if="state.benefitRun" class="meta-list columns"><div><dt>样本 / 模板组</dt><dd>{{ state.benefitRun.case_count }} / {{ state.benefitRun.template_group_count }}</dd></div><div><dt>模型 / Prompt / Schema</dt><dd>{{ state.benefitRun.model_version }} / {{ state.benefitRun.prompt_version }} / {{ state.benefitRun.schema_version }}</dd></div><div><dt>索引版本</dt><dd>{{ state.benefitRun.index_version }}</dd></div><div><dt>待审变化（对 OCR 组）</dt><dd>{{ benefitVerified ? `${Math.round(state.benefitRun.metrics.review_reduction_vs_ocr * 100)}%` : '证据不足' }}</dd></div><div><dt>正确字段变化</dt><dd>{{ benefitVerified ? state.benefitRun.metrics.correct_field_delta : '证据不足' }}</dd></div><div><dt>错误自动通过</dt><dd>{{ benefitVerified ? state.benefitRun.metrics.wrong_auto_passes : '证据不足' }}</dd></div></dl>
          <a href="#effectiveness">查看记忆效果与逐字段场景</a>
          <div class="table-wrap"><table><thead><tr><th>最近评估任务</th><th>证据类别</th><th>版本</th><th>状态</th><th>评估 Run</th></tr></thead><tbody>
            <tr v-for="job in state.evaluationJobs" :key="job.job_id"><td>{{ job.job_id }}</td><td>{{ job.suite || job.evidence_class }}</td><td>{{ job.model_version }}<small>{{ job.schema_version }} · {{ job.index_version }}</small></td><td><StatusBadge :value="job.status" /></td><td><a v-if="job.evaluation_run_id" :href="workspaceHref({ page: 'evaluations', refs: { evaluationRunId: job.evaluation_run_id } })">{{ job.evaluation_run_id }}</a><span v-else>未报告</span></td></tr>
            <tr v-if="evaluationJobsError"><td colspan="5" role="alert">{{ evaluationJobsError }}</td></tr>
            <tr v-else-if="!state.evaluationJobs.length"><td colspan="5">暂无可读取的独立评估任务。</td></tr>
          </tbody></table></div>
          <div class="table-wrap"><table><thead><tr><th>任务</th><th>独立证据</th><th>当前解释</th></tr></thead><tbody><tr><td>字段绑定</td><td>冻结字段绑定 Suite</td><td>需核对独立标注、版本和留出样本；本页调用数不是正确率。</td></tr><tr><td>分票边界</td><td>待建立人工页组与区域标注</td><td>证据不足</td></tr><tr><td>准入建议</td><td>待建立独立人工裁决对照</td><td>证据不足</td></tr><tr><td>Code Harness</td><td>待核对隔离验证产物</td><td>不并入发票准确率</td></tr></tbody></table></div>
          <a href="#evaluations">查看字段绑定与其他评估结果</a>
        </section>
        <section v-if="view === 'other'" class="surface">
          <header class="section-head"><div><span>独立任务</span><h2>训练与 Code Harness</h2></div></header>
          <p class="context-note">训练、晋升和 Harness 的指标口径与发票识别不同；没有可核对的任务或评估时保持“未报告”，不并入发票准确率。</p>
          <dl class="meta-list columns"><div><dt>Harness 模型调用</dt><dd>{{ harnessCalls.length ? harnessCalls.reduce((total, item) => total + item.logical_call_count, 0) : '未报告或未配置' }}</dd></div><div><dt>评估任务中的模型调用</dt><dd>{{ evaluationCalls.length ? evaluationCalls.reduce((total, item) => total + item.logical_call_count, 0) : '未报告' }}</dd></div><div><dt>训练与晋升效果</dt><dd>使用独立 Job 和门禁事实核对</dd></div></dl>
          <div class="button-row"><a href="#operations">训练与模型晋升</a><a href="#evaluations">评估结果</a></div>
          <p class="context-note">交易分析当前使用规则/Mock，不计为大模型调用。</p>
        </section>
        <section class="surface">
          <header class="section-head"><div><span>脱敏事实</span><h2>调用明细</h2></div></header>
          <div class="table-wrap"><table><thead><tr><th>时间</th><th>任务 ID / Run / 批次</th><th>操作 / 模型</th><th>序号</th><th>结果</th><th>耗时</th><th>Token</th></tr></thead><tbody><tr v-for="item in state.events?.events || []" :key="item.event_id"><td>{{ formatDate(item.occurred_at) }}</td><td>{{ item.source_id }}<small>{{ item.run_id || item.batch_id || '无 Run/批次' }}</small></td><td>{{ item.operation }}<small>{{ item.provider }} · {{ item.model_version }}</small></td><td>{{ item.call_number }} / {{ item.attempt_number }}</td><td><StatusBadge :value="item.outcome" /></td><td>{{ Math.round(item.latency_ms) }} 毫秒</td><td>{{ item.input_tokens == null && item.output_tokens == null ? '未报告' : (item.input_tokens || 0) + (item.output_tokens || 0) }}</td></tr><tr v-if="!state.events?.events?.length"><td colspan="7">暂无调用事件。</td></tr></tbody></table></div>
          <div class="button-row"><button class="secondary-btn" :disabled="offset === 0" @click="page(-50)">上一页</button><span>第 {{ Math.floor(offset / 50) + 1 }} 页</span><button class="secondary-btn" :disabled="!state.events?.has_more" @click="page(50)">下一页</button></div>
        </section>
      </template>
    </ResourceState>
  </div>
</template>

<style scoped>
.model-filters { flex-wrap: wrap; }
.model-summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 1px; background: var(--line, #d8e0e0); margin: 16px 0; }
.model-summary > div { display: grid; gap: 4px; padding: 12px; background: var(--surface, #fff); }
.model-summary strong { font-size: 20px; }
td small { display: block; margin-top: 3px; opacity: .7; }
</style>
