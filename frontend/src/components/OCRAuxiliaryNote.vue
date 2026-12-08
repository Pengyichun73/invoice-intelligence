<script setup>
import { computed } from 'vue'
import { auxiliaryDifferences } from '../views/ocrAuxiliary.js'

const props = defineProps({
  fieldPath: { type: String, required: true }, primaryValue: { default: null },
  comparisons: { type: Array, default: () => [] }, observations: { type: Array, default: () => [] },
  evidence: { type: Array, default: () => [] },
})
const differences = computed(() => auxiliaryDifferences(props.fieldPath, props.primaryValue, props))
</script>

<template>
  <aside v-if="differences.length" class="ocr-auxiliary-note" :aria-label="`${fieldPath}辅助识取差异`" role="note">
    <strong>{{ primaryValue === null || primaryValue === undefined ? '主值为空，辅助识取有候选' : '辅助识取值有差异' }}</strong>
    <ul><li v-for="(item, index) in differences" :key="index"><span>{{ item.source }}<template v-if="item.page"> · 第 {{ item.page }} 页</template>：</span><span class="ocr-candidate">{{ item.value }}</span><small v-if="item.unresolved">字段归属／来源未确认</small></li></ul>
    <p>当前主值保留，OCR 不自动覆盖；辅助原文不同，请结合原件核对。格式等价按服务端字段规则判断，既有人工修正仍优先保留。</p>
  </aside>
</template>

<style scoped>
.ocr-auxiliary-note { grid-column: 1 / -1; min-width: 0; margin: 8px 0; padding: 10px 12px; border-left: 3px solid var(--amber, #b7791f); border-radius: 6px; background: var(--surface-soft); font-size: 13px; line-height: 1.7; }
.ocr-auxiliary-note > strong { font-size: 13px; color: var(--text); }
.ocr-auxiliary-note ul { margin: 6px 0; padding-left: 18px; }
.ocr-auxiliary-note li { overflow-wrap: anywhere; }
.ocr-candidate { color: var(--text); white-space: pre-wrap; }
.ocr-auxiliary-note p,.ocr-auxiliary-note small { margin: 4px 0 0; color: var(--text-muted, var(--muted)); }
.ocr-auxiliary-note small { display: block; }
</style>
