<script setup>
import { computed, ref } from 'vue'
import { INVOICE_FIELDS, formatFieldValue } from '../api/client'
import { fieldValueStatus } from '../views/extractionReview'
import { invoiceFieldRows } from '../views/invoiceSession'
import StatusBadge from './StatusBadge.vue'
import OCRAuxiliaryNote from './OCRAuxiliaryNote.vue'
import { Crosshair } from 'lucide-vue-next'
import { filterFieldRows } from '../views/fieldResults.js'

const props = defineProps({
  invoice: { type: Object, default: null }, evidence: { type: Array, default: () => [] },
  locations: { type: Object, default: () => ({}) }, activeField: { type: String, default: '' },
  ocrComparisons: { type: Array, default: () => [] }, ocrObservations: { type: Array, default: () => [] },
  reviewEvidence: { type: Array, default: () => [] },
})
const emit = defineEmits(['locate'])
const rows = computed(() => invoiceFieldRows(props.invoice, INVOICE_FIELDS))
const query = ref('')
const missingOnly = ref(false)
const visibleRows = computed(() => filterFieldRows(rows.value, query.value, missingOnly.value))
</script>

<template>
  <div class="invoice-fields" aria-label="发票字段结果">
    <div class="field-result-toolbar">
      <label><span>字段检索</span><input v-model="query" type="search" placeholder="名称或标识" aria-label="检索结果字段" /></label>
      <label><input v-model="missingOnly" type="checkbox" />仅看空值</label>
      <small role="status">显示 {{ visibleRows.length }} / {{ rows.length }} 个字段</small>
    </div>
    <p v-if="!visibleRows.length" class="context-note">没有匹配字段。<button type="button" class="text-btn" @click="query = ''; missingOnly = false">清除筛选</button></p>
    <div v-for="field in visibleRows" :key="field.path" class="invoice-field" :class="{ 'invoice-field-active': activeField === field.path, 'invoice-field-locatable': locations[field.path] }">
      <div><strong>{{ field.name }}</strong><code>{{ field.path }}</code></div>
      <span class="invoice-value">{{ formatFieldValue(field.path, field.value) }}</span>
      <StatusBadge :value="fieldValueStatus(field, evidence)" />
      <button v-if="locations[field.path]" type="button" class="icon-btn" :aria-label="`定位${field.name}原件证据`" :title="`定位${field.name}原件证据`" @click="emit('locate', field.path)"><Crosshair :size="16" /></button>
      <OCRAuxiliaryNote :field-path="field.path" :primary-value="field.value" :comparisons="ocrComparisons" :observations="ocrObservations" :evidence="reviewEvidence" />
    </div>
  </div>
</template>

<style scoped>
.invoice-fields{min-width:0}.invoice-field{display:grid;grid-template-columns:minmax(145px,1fr) minmax(0,1.2fr) auto;gap:12px;align-items:center;padding:10px 0;border-bottom:1px solid var(--line,#d8dee6)}.invoice-field>div{display:grid;gap:3px;min-width:0}.invoice-field strong{font-size:14px}.invoice-field code{font-size:12px;color:var(--text-muted,#667085);overflow-wrap:anywhere}.invoice-value{overflow-wrap:anywhere;font-size:14px}@media(max-width:640px){.invoice-field{grid-template-columns:minmax(0,1fr) auto}.invoice-value{grid-row:2;grid-column:1/-1}}
</style>

<style scoped>
.invoice-field-locatable { grid-template-columns: minmax(145px, 1fr) minmax(0, 1.2fr) auto 36px; }
.invoice-field-active { outline: 1px solid var(--cyan, var(--accent)); outline-offset: -1px; background: var(--surface-soft); }
@media (max-width: 640px) {
  .invoice-field-locatable { grid-template-columns: minmax(0, 1fr) auto 36px; }
}
</style>
