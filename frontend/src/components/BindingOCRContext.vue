<script setup>
import { computed, ref } from 'vue'
import BindingCandidateTrace from './BindingCandidateTrace.vue'
import { Search, MapPin, X } from 'lucide-vue-next'
import { selectableOcrBoxes, semanticContextReasons, bindingSemanticContext, bindingDisplayLabel, bindingDiagnosticSummary } from '../views/extractionReview'

const props = defineProps({ binding: { type: Object, required: true }, modelValue: [String, Number], disabled: Boolean })
const emit = defineEmits(['update:modelValue', 'locate'])
const query = ref('')
const boxes = computed(() => selectableOcrBoxes(props.binding, query.value))
const selectedReference = computed(() => {
  if (!props.modelValue?.startsWith?.('ocr:')) return null
  const referenceId = props.modelValue.slice(4)
  return (props.binding.review_ocr_boxes || []).find(item => item.reference_id === referenceId) || null
})
const components = computed(() => bindingSemanticContext(props.binding)?.components || [])
const reasons = computed(() => semanticContextReasons(props.binding))
const diagnostic = computed(() => bindingDiagnosticSummary(props.binding))
const bestAssociation = computed(() => props.binding.association_candidates?.[0] || null)
const scores = computed(() => Object.fromEntries(props.binding.binding_decision?.component_scores || []))
const scoreNames = { alias: '同义名／标准名命中', context: '上下文', position: '位置', value_type: '值类型', retrieval: '检索排序', rerank: '重排' }
const structureNames = { key_value_rows: '同行键值结构', table_column: '表格列', label_value_table_row: '标签与值分列', label_value_table_unverified: '标签与值分列（未验证）', amount_rendering_row: '金额大小写行' }
const locate = (box) => emit('locate', { page_number: props.binding.page_number, bounding_box: box.bounding_box })
</script>

<template>
  <div class="ocr-context">
    <p v-if="components.length"><strong>{{ bindingDisplayLabel(binding) }}</strong></p>
    <div class="ocr-primary-status"><strong>{{ diagnostic.message }}</strong><span v-if="binding.current_value_text">当前值：{{ binding.current_value_text }}</span></div>
    <BindingCandidateTrace :binding="binding" />
    <details>
      <summary>评分、框引用与结构原因</summary>
      <p v-if="binding.binding_decision?.score_candidate_path">首选字段：{{ binding.binding_decision.score_candidate_path }}</p>
      <dl class="meta-list columns"><template v-for="(label, key) in scoreNames" :key="key"><dt>{{ label }}</dt><dd>{{ scores[key]?.toFixed(3) ?? '历史记录未保存该分项' }}</dd></template></dl>
      <p>关联评分：{{ binding.binding_decision?.top1_score?.toFixed(3) ?? '未保存' }} · 候选分差：{{ binding.binding_decision?.score_margin?.toFixed(3) ?? '未保存' }}（评分不是概率）</p>
      <p v-if="bestAssociation">布局关联评分：{{ bestAssociation.layout_association_score?.toFixed(3) ?? '未记录' }} · 几何：{{ bestAssociation.geometry_score?.toFixed(3) ?? '未记录' }} · 结构：{{ bestAssociation.structure_score?.toFixed(3) ?? '未记录' }}</p>
      <p>结构：{{ structureNames[binding.diagnostics?.structure_type] || '保存证据未明确结构类型' }}</p>
      <p>标签框：{{ binding.bounding_box?.join(', ') || '未保存' }}</p>
      <p>值框：{{ binding.current_value_box?.join(', ') || '未选定' }}</p>
      <p v-if="binding.diagnostics?.reason_codes?.length">原因码：{{ binding.diagnostics.reason_codes.join('；') }}</p>
    </details>
    <p v-if="binding.human_association_confirmed">框关联已人工确认；自动验证状态独立保留。</p>
    <details v-if="components.length">
      <summary>完整语义路径与原始标签</summary>
      <p>{{ bindingDisplayLabel(binding) }}</p>
      <p>原始标签：{{ binding.observed_label }}</p>
      <div v-for="component in components" :key="component.reference_id" class="ocr-box">
        <span>{{ component.text }} · {{ component.verified ? '关系已验证' : '关系未确定' }}</span>
        <button type="button" class="icon-btn" title="定位语义组件" aria-label="定位语义组件" @click="locate(component)"><MapPin :size="14" /></button>
      </div>
      <p v-if="reasons.length">{{ reasons.join('；') }}</p>
    </details>
    <details v-if="binding.structure_anchors?.length">
      <summary>表格与区域上下文</summary>
      <div v-for="anchor in binding.structure_anchors" :key="anchor.reference_id" class="ocr-box">
        <span>{{ anchor.text }} · {{ anchor.verified ? '结构已验证' : '结构未验证' }}</span>
        <button type="button" class="icon-btn" title="定位结构锚点" aria-label="定位结构锚点" @click="locate(anchor)"><MapPin :size="14" /></button>
      </div>
    </details>
    <details>
      <summary>可选：当前范围 OCR 框（{{ binding.review_ocr_boxes?.length || 0 }}）</summary>
      <template v-if="binding.review_ocr_boxes?.length">
        <label class="ocr-search"><Search :size="14" /><input v-model="query" aria-label="搜索 OCR 文字" placeholder="搜索文字" /></label>
        <div class="ocr-list">
          <div v-for="box in boxes" :key="box.reference_id" class="ocr-box">
            <label><input type="radio" :name="`raw-ocr-${binding.evidence_id}`" :checked="modelValue === `ocr:${box.reference_id}`" :disabled="disabled" @change="emit('update:modelValue', `ocr:${box.reference_id}`); locate(box)" />{{ box.text }}</label>
            <button type="button" class="icon-btn" title="定位 OCR 框" aria-label="定位 OCR 框" @click="locate(box)"><MapPin :size="14" /></button>
          </div>
        </div>
        <p v-if="!boxes.length">没有匹配的 OCR 文字框。</p>
      </template>
      <p v-else>未保存可选 OCR 框。可以审核文字值，框关联仍未验证。</p>
    </details>
    <div v-if="modelValue !== undefined" class="ocr-selection"><div><strong>已选择框关联</strong><span v-if="selectedReference">{{ selectedReference.text }} · 第 {{ binding.page_number || '-' }} 页</span><small>提交时会核验值与结构；折叠不会取消选择。</small></div><button type="button" class="secondary-btn" title="取消框关联，保留字段值和人工更正" :disabled="disabled" @click="emit('update:modelValue', undefined)"><X :size="14" />清除框关联，保留文字更正</button></div>
  </div>
</template>

<style scoped>
.ocr-context{width:100%;min-width:0}.ocr-context details{margin:8px 0}.ocr-primary-status{display:grid;gap:3px;padding:8px 10px;border-left:3px solid var(--accent,#20867b);background:var(--surface-soft,#f4f7f7);overflow-wrap:anywhere}.ocr-primary-status span{font-size:12px;color:var(--text-muted,#667085)}.ocr-box{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:4px 0;overflow-wrap:anywhere}.ocr-box label{min-width:0}.ocr-box button{flex:none}.ocr-list{max-height:240px;overflow:auto}.ocr-search{display:flex;gap:6px;align-items:center}.ocr-search input{min-width:0;width:100%}.ocr-selection{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:8px;padding:9px 10px;border:1px solid var(--line,#d8dee6);background:var(--surface-soft,#f4f7f7);overflow-wrap:anywhere}.ocr-selection div{display:grid;gap:3px;min-width:0}.ocr-selection span,.ocr-selection small{color:var(--text-muted,#667085);font-size:12px}.ocr-selection button{flex:none;display:inline-flex;align-items:center;gap:5px}@media(max-width:640px){.ocr-selection{align-items:stretch;flex-direction:column}.ocr-selection button{width:100%;justify-content:center}}
</style>
