<script setup>
import { INVOICE_FIELDS, fullText, localizedText } from '../api/client'
import { bindingDisplayLabel, fieldBindingFeedback } from '../views/extractionReview'
import { Crosshair } from 'lucide-vue-next'
import StatusBadge from './StatusBadge.vue'

defineProps({ bindings: { type: Array, default: () => [] }, evidence: { type: Array, default: () => [] } })
const emit = defineEmits(['locate'])
</script>

<template>
  <section class="invoice-evidence" aria-label="字段来源证据">
    <p v-if="!bindings.length && !evidence.length" class="context-note">未保存可展示的字段证据。</p>
    <article v-for="binding in bindings" :key="binding.evidence_id">
      <header><strong>{{ bindingDisplayLabel(binding) }}</strong><StatusBadge :value="binding.binding_decision?.status || 'not_reported'" /></header>
      <p>{{ fieldBindingFeedback(binding, INVOICE_FIELDS) }}</p>
      <p>原始标签：{{ fullText(binding.observed_label) }} · 第 {{ binding.page_number || '-' }} 页</p>
      <p>{{ binding.association_verified ? '关联已核验' : '关联未核验' }} · {{ binding.local_region_verified ? '区域已核验' : '区域未核验' }}</p>
      <p v-if="binding.role_conflicts?.length">角色冲突：{{ binding.role_conflicts.join('、') }}</p>
      <p>{{ localizedText(binding.association_reason_codes?.join(' · ') || '未记录关联原因') }}</p>
      <div class="evidence-position"><span>标签框：{{ binding.bounding_box?.join(', ') || '未保存' }}</span><button v-if="binding.bounding_box" class="icon-btn" title="定位标签框" @click="emit('locate', { page_number: binding.page_number, bounding_box: binding.bounding_box, evidence_id: binding.evidence_id })"><Crosshair :size="16" /></button></div>
      <div class="evidence-position"><span>值：{{ fullText(binding.current_value_text) }} · {{ binding.current_value_box?.join(', ') || '未保存值框' }}</span><button v-if="binding.current_value_box" class="icon-btn" title="定位当前值框" @click="emit('locate', { page_number: binding.page_number, bounding_box: binding.current_value_box, evidence_id: binding.evidence_id })"><Crosshair :size="16" /></button></div>
      <details v-if="binding.association_candidates?.length"><summary>关联候选 {{ binding.association_candidates.length }}</summary><p v-for="(candidate, index) in binding.association_candidates" :key="index">{{ candidate.field_path }} · {{ fullText(candidate.value_text) }} · {{ candidate.value_box?.join(', ') }}</p></details>
      <details v-if="binding.pattern_references?.length"><summary>模式来源 {{ binding.pattern_references.length }}</summary><p v-for="reference in binding.pattern_references" :key="`${reference.example_id}-${reference.field_path}`">{{ reference.version }} · {{ reference.label_type }} · 形态排序分 {{ reference.value_shape_score }} · 原运行 {{ reference.source_run_id }} · checksum {{ reference.source_checksum }} · 验证目录 {{ reference.validation_catalog_version || '未保存' }} · 来源裁决 {{ reference.source_validation_reference || '机器关联' }}</p></details>
      <details v-if="binding.pattern_matches?.length"><summary>模式匹配 {{ binding.pattern_matches.length }}</summary><p v-for="match in binding.pattern_matches" :key="match.candidate_id">{{ match.field_path }} · {{ match.relation }} · {{ match.applied_to_ranking ? '已参与排序' : '未参与排序' }} · {{ match.applied_to_scoring ? `已重算评分 ${match.rescored_top1}` : '未应用评分' }} · {{ localizedText(match.reason_codes?.join(' · ')) }}</p></details>
    </article>
    <article v-for="(item, index) in evidence" :key="`field-${index}`"><header><strong>{{ INVOICE_FIELDS[item.field_path] || item.field_path }}</strong><code>{{ item.field_path }}</code></header><p>{{ localizedText((item.validation_signals || item.reason_codes || []).join(' · ')) }}</p><p>候选：{{ item.candidate_values?.map(fullText).join('、') || '未保存' }}</p><button v-if="item.bounding_box" class="secondary-btn" @click="emit('locate', item)"><Crosshair :size="16" />定位字段框</button></article>
  </section>
</template>

<style scoped>
.invoice-evidence{min-width:0}.invoice-evidence article{padding:14px 0;border-bottom:1px solid var(--line,#d8dee6);overflow-wrap:anywhere}.invoice-evidence header{display:flex;gap:12px;justify-content:space-between;flex-wrap:wrap}.invoice-evidence p{font-size:13px;line-height:1.6;margin:8px 0}.evidence-position{display:flex;align-items:center;gap:8px;font-size:13px;margin-top:8px}.evidence-position span{min-width:0;overflow-wrap:anywhere}.invoice-evidence details{font-size:13px;margin-top:8px}
</style>
