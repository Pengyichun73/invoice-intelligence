<script setup>
import { computed } from 'vue'
import { displayLabel } from '../api/client'
import { reviewValueCandidates } from '../views/extractionReview'

const props = defineProps({
  field: { type: Object, required: true },
  evidence: { type: Array, default: () => [] },
  bindings: { type: Array, default: () => [] },
  disabled: Boolean,
})
const emit = defineEmits(['choose'])
const candidates = computed(() => reviewValueCandidates(props.field, props.evidence, props.bindings))
function choose(event) {
  const candidate = candidates.value.find((item) => item.id === event.target.value)
  if (candidate && !props.disabled) emit('choose', candidate)
  event.target.value = ''
}
function optionLabel(candidate) {
  const source = displayLabel(candidate.source, 'evidence_source') || '来源未记录'
  const page = candidate.page ? `第 ${candidate.page} 页` : '页码未记录'
  const location = candidate.box?.length ? `框 ${candidate.box.join(', ')}` : '框未记录'
  return `${candidate.label} · ${candidate.value} · ${source} · ${page} · ${location}${candidate.scope ? ` · ${candidate.scope}` : ''} · ${candidate.verified ? '关联已核实' : '关联待核实'}${candidate.reference ? ` · ${candidate.reference}` : ''}`
}
</script>

<template>
  <select v-if="candidates.length" class="review-value-candidates" :aria-label="`${field.field_path} 候选修正值`" :disabled="disabled" @change="choose">
    <option value="">选择候选修正值（可选）</option>
    <option v-for="candidate in candidates" :key="candidate.id" :value="candidate.id">{{ optionLabel(candidate) }}</option>
  </select>
  <small v-else>未记录该字段的候选值，可对照原件手工修正。</small>
</template>

<style scoped>
.review-value-candidates { width: 100%; min-width: 0; max-width: 100%; }
</style>
