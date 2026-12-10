<script setup>
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { BarChart3, Search, ShieldAlert } from 'lucide-vue-next'
import PageHeader from '../components/PageHeader.vue'
import ResourceState from '../components/ResourceState.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { displayLabel, formatDate, formatScore } from '../api/client'
import { governanceApi } from '../api/governance'

const runId = ref('')
const props = defineProps({ evaluationRunId: { type: String, default: '' } })
const state = reactive({ run: null, loading: false, error: '' })
let readGeneration = 0
onBeforeUnmount(() => { readGeneration++ })
const selectedVariant = ref('')
const selectedBucket = ref('overall')
const result = computed(() => state.run?.results?.find((item) => item.variant === selectedVariant.value) || null)
const bucket = computed(() => selectedBucket.value === 'overall' ? result.value?.overall : result.value?.buckets?.[Number(selectedBucket.value)] || null)
const variantComparison = computed(() => (state.run?.results || []).map((item) => {
  const retrieval = item.overall?.retrieval_metrics?.[0] || {}
  const trusted = item.overall?.trusted_memory_field_metrics?.[0] || {}
  return { variant: item.variant, recall: retrieval.recall_at_k, emptyRate: retrieval.empty_retrieval_rate, fieldAccuracy: item.overall?.extraction_metric?.field_accuracy, aliasAccuracy: trusted.alias_binding_accuracy, harmfulRate: trusted.harmful_memory_admission_rate }
}))
const metrics = computed(() => {
  const value = bucket.value
  if (!value) return []
  const retrieval = value.retrieval_metrics?.[0] || {}
  const extraction = value.extraction_metric || {}
  const trusted = value.trusted_memory_field_metrics?.[0] || {}
  return [
    ['前 K 项召回率', retrieval.recall_at_k], ['前 K 项命中率', retrieval.hit_rate_at_k], ['平均倒数排名', retrieval.mrr], ['排序质量', retrieval.ndcg_at_k], ['正负例区分度', retrieval.positive_negative_separation], ['空检索比例', retrieval.empty_retrieval_rate],
    ['非空字段准确率', extraction.field_accuracy], ['缺失／非缺失判断准确率', extraction.missing_recognition_accuracy], ['候选命中率', extraction.candidate_hit_rate], ['错误自动填充数', extraction.erroneous_auto_filled_value_count], ['需审核判断准确率', extraction.review_required_precision], ['需审核召回率', extraction.review_required_recall],
    ['记忆批准准确率', trusted.memory_approval_precision], ['有害记忆准入率', trusted.harmful_memory_admission_rate], ['隔离比例', trusted.quarantine_rate], ['别名绑定准确率', trusted.alias_binding_accuracy], ['前 K 项字段召回率', trusted.top_k_field_recall], ['错误字段自动填充数', trusted.wrong_field_auto_fill_count], ['预标注有帮助记忆命中率', trusted.memory_helpfulness_rate], ['预标注误导记忆命中率', trusted.misleading_retrieval_rate],
  ]
})
function shownCount(value) { return Number.isInteger(value) && value >= 0 ? value : '未返回' }
function sumCounts(left, right) {
  return Number.isInteger(left) && left >= 0 && Number.isInteger(right) && right >= 0 ? left + right : null
}
const metricCounts = computed(() => {
  const extraction = bucket.value?.extraction_metric || {}
  const trusted = bucket.value?.trusted_memory_field_metrics?.[0] || {}
  return [
    ['非空字段准确率', null, extraction.field_accuracy_denominator, '仅评分预期非空字段；正确数未单列，不从舍入比率反推'],
    ['缺失／非缺失判断', extraction.missing_recognition_correct_count, extraction.evaluation_case_count, '比较预测缺失与参考缺失是否一致，不只是空值子集'],
    ['候选命中', extraction.candidate_hit_count, extraction.candidate_case_count, '分母是具有候选评分条件的案例'],
    ['需审核判断准确率', extraction.review_true_positive_count, sumCounts(extraction.review_true_positive_count, extraction.review_false_positive_count), 'TP / (TP＋FP)'],
    ['需审核召回率', extraction.review_true_positive_count, sumCounts(extraction.review_true_positive_count, extraction.review_false_negative_count), 'TP / (TP＋FN)，不代替全部提取错误拦截率'],
    ['记忆批准准确率', trusted.correct_approved_count, trusted.approved_prediction_count, '已批准预测中与准入参考一致的数量'],
    ['有害记忆准入率', trusted.harmful_admitted_count, trusted.harmful_ground_truth_count, '预标注有害案例被批准，不等于当前原件已实际受损'],
    ['别名绑定准确率', trusted.correct_alias_binding_count, trusted.alias_binding_case_count, '按绑定参考判断，不证明字段值正确'],
    ['预标注有帮助记忆命中率', trusted.helpful_hit_count, trusted.helpful_opportunity_count, `前 K 项命中已预标注 helpful 的案例；K=${shownCount(trusted.k)}，不是生成正确改善率`],
    ['预标注误导记忆命中率', trusted.misleading_hit_count, trusted.memory_effect_case_count, '命中预标注 misleading 的记忆，不等于已发生错误填值'],
  ]
})
const riskSignals = computed(() => {
  const value = bucket.value
  if (!value) return []
  const extraction = value.extraction_metric || {}
  const trusted = value.trusted_memory_field_metrics?.[0] || {}
  return [['错误自动填充数', extraction.erroneous_auto_filled_value_count], ['错误字段自动填充数', trusted.wrong_field_auto_fill_count], ['有害记忆准入率', trusted.harmful_memory_admission_rate], ['预标注误导记忆命中率', trusted.misleading_retrieval_rate]].filter(([, value]) => value !== null && value !== undefined)
})
const runHardFailures = computed(() => state.run?.hard_failures || state.run?.hard_failure_codes || [])

async function load() {
  if (!runId.value.trim()) { state.error = '请输入评估批次编号'; return }
  const request = ++readGeneration
  state.loading = true
  state.error = ''
  state.run = null
  try {
    const run = await governanceApi.evaluation(runId.value.trim())
    if (request !== readGeneration) return
    state.run = run
    selectedVariant.value = state.run.results?.[0]?.variant || ''
    selectedBucket.value = 'overall'
  } catch (error) {
    if (request === readGeneration) state.error = error.message
  } finally {
    if (request === readGeneration) state.loading = false
  }
}
watch(() => props.evaluationRunId, id => {
  readGeneration++
  runId.value = id
  state.run = null
  state.error = ''
  state.loading = false
  if (id) void load()
}, { immediate: true })
</script>

<template>
  <div>
    <PageHeader eyebrow="评估与标注" title="评估结果" description="选择评估报告，查看字段指标、失败项和版本绑定，再判断候选方案是否满足要求。" context="离线指标不代表线上实时健康；查看报告不会修改生产配置。" />
    <section class="toolbar lookup-wide"><label>评估批次编号<input v-model="runId" placeholder="输入评估批次编号" @keyup.enter="load" /></label><button class="primary-btn" :disabled="state.loading" @click="load"><Search :size="16" />查询</button></section>
    <section class="surface">
      <ResourceState :loading="state.loading" :error="state.error" :empty="!state.run" empty-text="输入 evaluation_run_id 查看结果" @retry="load">
        <template v-if="state.run">
          <header class="section-head"><div><span>{{ displayLabel(state.run.suite, 'evaluation_suite') }}</span><h2>{{ state.run.evaluation_run_id }}</h2></div><StatusBadge :value="state.run.status || 'not_reported'" /></header>
          <div class="evaluation-summary">
            <div><span>评估状态</span><strong><StatusBadge :value="state.run.status || 'not_reported'" /></strong><small>{{ formatDate(state.run.completed_at) }}</small></div>
            <div><span>方案数量</span><strong>{{ state.run.results?.length || 0 }}</strong><small>仅展示后端已返回结果</small></div>
            <div><span>硬失败</span><strong :class="{ 'value-warn': runHardFailures.length }">{{ runHardFailures.length }}</strong><small>{{ runHardFailures.length ? '存在门禁风险' : '未返回硬失败' }}</small></div>
            <div><span>晋升候选</span><strong>{{ state.run.promotion_candidates?.length || 0 }}</strong><small>仍需遵守人工审批门禁</small></div>
          </div>
          <div v-if="runHardFailures.length" class="alert warning"><ShieldAlert :size="18" /><span>该批次包含后端报告的硬失败，晋升候选不能视为可直接发布。</span></div>
          <h3 class="subheading">方案总体对比</h3>
          <div class="table-wrap"><table><thead><tr><th>方案</th><th>前 K 项召回率</th><th>空检索比例</th><th>非空字段准确率</th><th>别名绑定准确率</th><th>有害准入率</th></tr></thead><tbody><tr v-for="item in variantComparison" :key="item.variant"><td>{{ displayLabel(item.variant, 'evaluation_variant') }}</td><td>{{ formatScore(item.recall) }}</td><td>{{ formatScore(item.emptyRate) }}</td><td>{{ formatScore(item.fieldAccuracy) }}</td><td>{{ formatScore(item.aliasAccuracy) }}</td><td>{{ formatScore(item.harmfulRate) }}</td></tr></tbody></table></div>
          <div class="comparison-controls"><label>评估方案<select v-model="selectedVariant"><option v-for="item in state.run.results || []" :key="item.variant" :value="item.variant">{{ displayLabel(item.variant, 'evaluation_variant') }}</option></select></label><label>数据分组<select v-model="selectedBucket"><option value="overall">总体</option><option v-for="(item, index) in result?.buckets || []" :key="`${item.bucket.dimension}-${item.bucket.value}`" :value="String(index)">{{ displayLabel(item.bucket.dimension, 'bucket_dimension') }} / {{ item.bucket.value }}</option></select></label></div>
          <h3 class="subheading">核心指标（未校准分数不表示概率）</h3>
          <p class="context-note">记忆帮助／误导指标表示前 K 项命中预标注记忆，不是端到端正确改善／有害变化；评估案例可能是单个字段，不等于整票数。</p>
          <div v-if="metrics.length" class="metric-table"><div v-for="item in metrics" :key="item[0]"><span>{{ item[0] }}</span><strong>{{ formatScore(item[1]) }}</strong></div></div><div v-else class="empty-row"><BarChart3 :size="18" />当前方案未返回指标。</div>
          <details v-if="bucket" class="technical-details"><summary>核对当前方案与分组的分子、分母</summary>
            <p class="context-note">评估案例数：{{ shownCount(bucket.extraction_metric?.evaluation_case_count) }}；可信记忆指标 K：{{ shownCount(bucket.trusted_memory_field_metrics?.[0]?.k) }}。分母为0或缺失时不解释为0%正确率；不会由百分比反推未知数量。</p>
            <div class="table-wrap"><table><thead><tr><th>指标</th><th>分子</th><th>分母</th><th>口径</th></tr></thead><tbody><tr v-for="row in metricCounts" :key="row[0]"><th scope="row">{{ row[0] }}</th><td>{{ shownCount(row[1]) }}</td><td>{{ shownCount(row[2]) }}</td><td>{{ row[3] }}</td></tr></tbody></table></div>
            <p class="context-note">报告的数据集隔离门禁：{{ state.run.leakage_check_passed === true ? '通过已有门禁' : '未确认通过' }}。该门禁不自动证明重扫图、供应商和时间切分均已隔离；AI-only和未裁决样本不能当作独立泛化成功。</p>
          </details>
          <div v-if="riskSignals.length" class="risk-signal-panel"><h3 class="subheading">风险信号</h3><div class="signal-list"><div v-for="item in riskSignals" :key="item[0]"><ShieldAlert :size="15" /><span>{{ item[0] }}</span><strong>{{ formatScore(item[1]) }}</strong></div></div></div>
          <h3 class="subheading">晋升候选</h3>
          <div class="record-list"><article v-for="item in state.run.promotion_candidates || []" :key="item.candidate_id"><header><strong>{{ displayLabel(item.candidate_variant, 'evaluation_variant') }}</strong><StatusBadge :value="item.status || 'not_reported'" /></header><p>基线方案：{{ displayLabel(item.baseline_variant, 'evaluation_variant') }} · 评估依据 {{ item.rationale_codes?.length || 0 }} 项</p><footer>必须人工审批：{{ item.requires_human_approval ? '是' : '否' }} · 可直接改生产：{{ item.may_modify_production ? '是' : '否' }}</footer></article><div v-if="!state.run.promotion_candidates?.length" class="empty-row"><BarChart3 :size="18" />没有后端报告的晋升候选</div></div>
          <details class="technical-details"><summary>查看数据集、版本绑定与门禁详情</summary><dl class="meta-list columns"><div><dt>评估数据集</dt><dd>{{ state.run.dataset_id }} / {{ state.run.dataset_version }}</dd></div><div><dt>索引版本</dt><dd>{{ state.run.bindings?.index_version || '未报告' }}</dd></div><div><dt>模型版本</dt><dd>{{ state.run.bindings?.model_version || '未报告' }}</dd></div><div><dt>提示词版本</dt><dd>{{ state.run.bindings?.prompt_version || '未报告' }}</dd></div><div><dt>阈值策略版本</dt><dd>{{ state.run.bindings?.threshold_version || '未报告' }}</dd></div><div><dt>硬失败编码</dt><dd>{{ runHardFailures.length ? runHardFailures.join('、') : '未报告' }}</dd></div></dl></details>
        </template>
      </ResourceState>
    </section>
  </div>
</template>
