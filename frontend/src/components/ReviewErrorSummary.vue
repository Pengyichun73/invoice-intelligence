<script setup>
import { ref } from 'vue'
import { AlertCircle } from 'lucide-vue-next'
import { INVOICE_FIELDS } from '../api/client.js'

defineProps({ errors: { type: Object, required: true } })
defineEmits(['focus-field'])
const summary = ref(null)
defineExpose({ focus: () => summary.value?.focus({ preventScroll: false }) })
function label(target) {
  return target.startsWith('field:') ? INVOICE_FIELDS[target.slice(6)] || '字段审核' : '标签映射'
}
</script>

<template>
  <section ref="summary" class="review-error-summary" role="alert" tabindex="-1" aria-label="审核表单错误汇总">
    <h3><AlertCircle :size="18" aria-hidden="true" />请处理以下 {{ Object.keys(errors).length }} 项问题</h3>
    <ul><li v-for="(message, target) in errors" :key="target"><button type="button" @click="$emit('focus-field', target)">{{ label(target) }}：{{ message }}</button></li></ul>
  </section>
</template>
