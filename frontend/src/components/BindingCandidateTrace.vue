<script setup>
import { INVOICE_FIELDS, localizedText } from '../api/client.js'
import { bindingDiagnosticSummary } from '../views/extractionReview.js'
defineProps({ binding: { type: Object, required: true } })
</script>

<template>
  <details><summary>候选来源与判断依据</summary>
    <p>第 {{ binding.page_number ?? '未知' }} 页 · 原始标签 {{ binding.observed_label || '未保存' }} · {{ bindingDiagnosticSummary(binding).message }}</p>
    <p v-if="binding.binding_decision?.reason_codes?.length">标签判断：{{ localizedText(binding.binding_decision.reason_codes.join(' · ')) }}</p>
    <ul v-if="binding.association_candidates?.length"><li v-for="(candidate, index) in binding.association_candidates" :key="index">
      <strong>{{ INVOICE_FIELDS[candidate.field_path] || candidate.field_path }}</strong> · {{ candidate.value_text }}
      <div>来源 {{ candidate.source_scope || '未保存' }} · 空间关系 {{ candidate.relation || '未保存' }} · 值框 {{ candidate.value_box?.join(', ') || '未保存' }}</div>
      <div>候选依据：{{ candidate.reason_codes?.length ? localizedText(candidate.reason_codes.join(' · ')) : '未保存' }}</div>
    </li></ul>
    <p v-else>这条标签记录没有保存值框候选。</p>
  </details>
</template>
