<script setup>
import { computed, ref, shallowRef } from 'vue'
import { INVOICE_FIELDS } from '../api/client.js'
import { readKnowledgeReport } from '../views/offlineKnowledgeReport.js'

const report = shallowRef(null), error = ref(''), field = ref('')
let generation = 0
async function open(event) {
  const request = ++generation, file = event.target.files[0]
  event.target.value = ''
  report.value = null
  error.value = field.value = ''
  if (!file) return
  try {
    if (file.size > 16 * 1024 * 1024) throw new Error('size')
    const parsed = readKnowledgeReport(JSON.parse(await file.text()))
    if (request === generation) report.value = parsed
  } catch { if (request === generation) error.value = '无法读取。请选择 16 MiB 以内、由 A/B/C 工具汇总或回放生成的完整 JSON 报告。' }
}
const labels = ['A→B 加入字段知识', 'B→C 再加入案例知识']
const sourceLabels = { frozen_gold: '冻结 Gold', review_corrected: '人工修正', confirmed_correct: '人工确认正确', local_confirmed: '本地已确认参考', ai_reference: 'AI 参考', confirmed_incorrect: '已确认错误' }
const reasonLabels = { historical_overlap: '原件或来源组重叠', unknown: '分组资料不足', same_template_declared: '模板重叠', supplier_overlap: '供应商重叠', missing_or_incompatible_variant: '缺少变体或版本不匹配', reference_missing: '缺少字段参考', reference_disputed: '参考有争议', non_human_or_rejected_reference: '仅有 AI 或已否定的参考', no_comparable_field_judgments: '缺少可比字段判断' }
const rows = computed(() => report.value?.pairs.map((pair, index) => ({
  label: labels[index], counts: field.value ? pair.fields?.[field.value] : pair.isolated,
  possible: report.value.total * (field.value ? 1 : Object.keys(INVOICE_FIELDS).length),
})))
</script>

<template>
  <section class="surface" aria-label="离线知识对照"><h2>离线知识对照</h2>
    <label>读取本机 A/B/C 汇总报告 <input type="file" accept=".json,application/json" @change="open" /></label>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="!report" class="context-note">选择已有报告后可查看两次变化的改善、伤害和新增误放。文件仅在本页读取。</p>
    <template v-else>
      <p>报告共 {{ report.total }} 份案例。下表只统计报告中具备人工参考、判断可比，且清单声明原件、模板和供应商均隔离的字段。来源权威尚未独立核验。</p>
      <label>查看字段 <select v-model="field"><option value="">全部字段</option><option v-for="(name, path) in INVOICE_FIELDS" :key="path" :value="path">{{ name }}</option></select></label>
      <div class="table-wrap"><table><thead><tr><th>对照</th><th>已评分</th><th>改善</th><th>伤害</th><th>新增错误自动通过</th><th>未评分</th></tr></thead><tbody><tr v-for="row in rows" :key="row.label"><th scope="row">{{ row.label }}</th><td>{{ row.counts?.[0] ?? '未报告' }}</td><td v-for="i in [1,2,3]" :key="i">{{ row.counts?.[0] ? row.counts[i] : '—' }}</td><td>{{ row.counts ? row.possible - row.counts[0] : '未报告' }}</td></tr></tbody></table></div>
      <details><summary>参考来源、排除原因与全样本诊断</summary>
        <p v-for="[kind, count] in report.sources" :key="kind">参考来源 {{ sourceLabels[kind] || kind }} · {{ count }} 条</p>
        <p v-for="[reason, count] in report.blockers" :key="reason">{{ reasonLabels[reason.replace(/^field:/, '')] || reason }} · 涉及 {{ count }} 份案例</p>
        <p v-for="(pair, i) in report.pairs" :key="i">{{ labels[i] }} · 全样本可比字段 {{ pair.diagnostic[0] }} · 改善 {{ pair.diagnostic[0] ? pair.diagnostic[1] : '—' }} · 伤害 {{ pair.diagnostic[0] ? pair.diagnostic[2] : '—' }} · 新增误放 {{ pair.diagnostic[0] ? pair.diagnostic[3] : '—' }}</p>
        <p>全样本诊断可包含历史重叠或分组未知的记录。旧报告缺少隔离字段明细时，上表显示“未报告”。</p>
      </details>
    </template>
  </section>
</template>
