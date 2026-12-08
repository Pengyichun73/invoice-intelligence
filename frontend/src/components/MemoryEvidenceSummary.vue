<script setup>
import { computed } from 'vue'
import { INVOICE_FIELDS } from '../api/client.js'

const props = defineProps({
  overview: { type: Object, default: null },
  run: { type: Object, default: null },
  scenarios: { type: Object, default: null },
})
const paired = computed(() => props.run?.status === 'completed'
  && props.scenarios?.run_id === props.run.run_id)
const metrics = computed(() => paired.value ? props.run.metrics : null)
const count = value => Number.isInteger(value) && value >= 0 ? value : null
const number = value => typeof value === 'number' && Number.isFinite(value) ? value : null
const shown = value => value === null || value === undefined ? '未报告' : String(value)
const fields = computed(() => paired.value ? (props.run.scenarios || []).filter(item =>
  item.dimension === 'field_path' && Object.hasOwn(INVOICE_FIELDS, item.field_path)) : [])
const applied = computed(() => {
  const rows = fields.value
  if (!rows.length || new Set(rows.map(item => item.field_path)).size !== rows.length
    || rows.some(item => count(item.region_reread_applied_count) === null)) return null
  return rows.reduce((sum, item) => sum + item.region_reread_applied_count, 0)
})
const unknownReasons = computed(() => [
  ...(!paired.value ? ['尚无同一已完成运行的成对查询结果'] : []),
  ...(paired.value && !metrics.value ? ['当前运行未返回完整指标'] : []),
  ...(metrics.value?.diagnostic_only ? ['同图知识重叠，仅可诊断'] : []),
  ...(metrics.value && metrics.value.coverage_sufficient !== true ? ['服务端样本覆盖门禁未通过'] : []),
  ...(count(metrics.value?.single_annotation_case_count) > 0 ? ['部分参考只有单份标注，缺少独立复核'] : []),
  '当前汇总未完整证明重扫、供应商、未见模板及知识发布时间隔离',
])
const layers = computed(() => [
  { title: 'Retrieved · 非空召回', value: count(props.overview?.operational?.nonempty_retrieval_count) === null ? '未报告' : `${props.overview.operational.nonempty_retrieval_count} 次`,
    detail: '时间窗口内成功的非空召回次数；不是独立发票数，也不证明候选已使用或当前仍具备资格。' },
  { title: 'Used · 实际参与', value: applied.value === null ? '完整参与情况未知' : `已返回字段组中重读应用 ${applied.value} 次`,
    detail: '仅表示本配对运行已报告的重读应用；排序、评分等完整参与情况未在当前汇总充分暴露，不推算总 Used。' },
  { title: 'Changed · 与基线变化', value: number(metrics.value?.correct_field_delta) === null ? '字段变化未知' : `正确字段净差值 ${metrics.value.correct_field_delta}`,
    detail: '这是相对视觉＋OCR基线的正确字段净差，不是逐项值变化次数；正向与有害变化可能相互抵消。' },
  { title: 'Verified Helpful · 独立正确改善', value: '未单独证实',
    detail: '当前只读汇总未提供逐项正确改善数及对应独立参考来源。服务端收益门禁结论另行展示，不把召回、使用或净差当作本项数量。' },
  { title: 'Verified Harmful · 独立有害变化', value: count(metrics.value?.new_wrong_auto_passes) > 0 ? '报告存在风险，独立性待核对' : '未单独证实',
    detail: `配对报告新增错误自动通过：${shown(count(metrics.value?.new_wrong_auto_passes))} 个字段。这是风险子指标；零值不证明全部有害变化为零。` },
  { title: 'Unknown · 未决范围', value: '保留未知', detail: unknownReasons.value.join('；') },
])
const metricRows = computed(() => [
  ['样本与模板组', `${shown(count(paired.value ? props.run.case_count : null))} 份／${shown(count(paired.value ? props.run.template_group_count : null))} 组`, '运行级数量；不等于可评分字段分母'],
  ['字段准确率／非空字段准确率', '未知', '当前查询未返回正确字段数及可评分／非空字段分母'],
  ['评分覆盖率', '未知', 'coverage_sufficient是样本门禁，不是字段评分覆盖百分比；不能用样本数×18代替实际可评分数'],
  ['空值正确性／整票准确率', '未知', '缺少空值混淆计数与整票全部正确计数'],
  ['错误自动通过率', `${shown(count(metrics.value?.wrong_auto_passes))} 个错误自动通过字段；率未知`, '未返回全部自动通过字段分母，不能把数量称为比率'],
  ['错误拦截召回率', '未知', '缺少全部错误及其拦截计数，不能以待审下降代替'],
  ['人工审核率／单票待审字段数', '未知', '当前查询未返回全部基线与记忆组待审字段分子、分母'],
  ['相对基线待审下降', number(metrics.value?.review_reduction_vs_ocr) === null ? '未报告' : `${(metrics.value.review_reduction_vs_ocr * 100).toFixed(1)}%`, '服务端配对相对量；原始待审字段分母未返回，不能称为人工审核率'],
  ['基线／新增／被拦截或纠正的错误自动通过', `${shown(count(metrics.value?.baseline_wrong_auto_passes))}／${shown(count(metrics.value?.new_wrong_auto_passes))}／${shown(count(metrics.value?.corrected_wrong_auto_passes))}`, '字段计数；最后一项只说明不再错误自动通过，可能仍待人工核对，不等于值已变正确'],
  ['主动人工审核耗时', '未知', '未采集可靠的主动操作时段，不用租约时长或页面停留时间替代'],
  ['单文档请求数与成本', '本汇总未返回', '在模型效果按技术编号查看实际调用／尝试和已知费用；估算单价不是实际账单，缺失费用不记零'],
])
</script>

<template>
  <section class="surface memory-evidence" aria-label="记忆证据分层">
    <header class="section-head"><div><span>先看证据，再看收益</span><h2>命中、参与和收益分别判断</h2></div></header>
    <p class="context-note">以下各项范围不同，不是同一分母的递进漏斗。运行召回来自时间窗口；配对指标只对应已完成且编号一致的评估，不用于宣称未见版式泛化。</p>
    <div class="evidence-layers"><article v-for="layer in layers" :key="layer.title"><h3>{{ layer.title }}</h3><strong>{{ layer.value }}</strong><p>{{ layer.detail }}</p></article></div>
    <details>
      <summary>核心指标口径与当前缺口</summary>
      <div class="table-wrap"><table><thead><tr><th>指标</th><th>当前可用事实</th><th>分母与解释边界</th></tr></thead><tbody><tr v-for="row in metricRows" :key="row[0]"><th scope="row">{{ row[0] }}</th><td>{{ row[1] }}</td><td>{{ row[2] }}</td></tr></tbody></table></div>
      <p class="context-note">AI-only、未评分、未裁决争议和知识重叠样本不计作独立泛化成功；没有逐项参考来源时保持未知。</p>
    </details>
    <details>
      <summary>现有对照与 A／B／C 方案的区别</summary>
      <p>现有配对：视觉、视觉＋OCR、视觉＋OCR＋记忆。它固定版本并复用基线，但不能单独分离字段知识收益。</p>
      <p>计划对照：A 为 Schema 基础语义，B 增加已批准字段知识，C 再增加已批准案例记忆；三组需固定原件、模型、基础 Prompt、预处理、辅助证据和验证策略。</p>
      <p>历史结果与判断摘要读取不调用模型。重算绑定／检索可能调用 Embedding 或 Reranker；已有配对任务仍可能调用视觉及定向重读，不承诺免费。知识若改变视觉输入，离线回放不能证明端到端生成收益。</p>
      <p class="context-note">本页尚未新增 A／B／C 执行器，不将现有变体改名冒充。具体复用与泄漏门禁见本地 Phase 5 评估方案。</p>
    </details>
  </section>
</template>

<style scoped>
.memory-evidence { min-width: 0; }
.evidence-layers { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,260px),1fr)); gap: 14px; margin: 16px 0; }
.evidence-layers article { min-width: 0; padding: 14px; border: 1px solid var(--line); border-radius: 8px; background: var(--surface-soft); }
.evidence-layers h3 { margin: 0 0 10px; font-size: 14px; line-height: 1.6; }
.evidence-layers strong { display: block; font-size: 16px; overflow-wrap: anywhere; }
.evidence-layers p { color: var(--text-muted,var(--muted)); font-size: 13px; line-height: 1.7; margin-bottom: 0; }
.memory-evidence details { margin-top: 16px; line-height: 1.7; }
.memory-evidence summary { cursor: pointer; font-size: 14px; }
.memory-evidence summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; }
.memory-evidence th,.memory-evidence td { white-space: normal; overflow-wrap: anywhere; min-width: 130px; }
</style>
