<script setup>
import { computed } from 'vue'
import { Crosshair } from 'lucide-vue-next'
import { fullText, localizedText } from '../api/client'
import { associationEvidenceStatus } from '../views/extractionReview'
import { fieldPresentation, compactText, reviewBindingsForField, textReviewPresentation } from '../views/dataPresentation'
import StatusBadge from './StatusBadge.vue'

const props = defineProps({ field: { type: Object, required: true }, evidence: { type: Array, default: () => [] }, bindings: { type: Array, default: () => [] }, fields: { type: Array, default: () => [] }, reviews: { type: Array, default: () => [] } })
const emit = defineEmits(['locate', 'open-bindings'])
const sources = computed(() => props.evidence.filter(item => item.field_path === props.field.field_path))
const reasons = computed(() => props.field.reasons || [])
const presentation = computed(() => fieldPresentation(props.field, props))
const textReview = computed(() => textReviewPresentation(props.reviews, props.field.field_path))
</script>

<template>
  <div class="review-field-evidence">
  <p v-if="textReview" class="review-next-action"><strong>{{ textReview.label }}</strong> · {{ textReview.detail }}</p>
  <details class="review-evidence-details">
    <summary>
      <span class="review-reason-preview">{{ presentation.blocker }}</span>
      <StatusBadge :value="presentation.status" />
      <span class="review-evidence-count">{{ sources.length }} 条证据 · {{ presentation.next }}</span>
    </summary>
    <div class="review-evidence-content">
      <p class="review-next-action"><strong>下一步：</strong>{{ presentation.next }}</p>
      <ul v-if="reasons.length" class="review-reasons"><li v-for="(reason, index) in reasons" :key="index">{{ localizedText(reason) }}</li></ul>
      <p v-if="!sources.length" class="context-note">未保存可展示的字段证据。</p>
      <section v-for="(item, index) in sources" :key="index" class="review-evidence-source">
        <header><strong>{{ associationEvidenceStatus(item) || '字段比对证据' }}</strong><span>第 {{ item.page_number || '-' }} 页</span><button v-if="item.bounding_box" type="button" class="icon-btn" title="定位证据框" @click="emit('locate', item)"><Crosshair :size="15" /></button></header>
        <p>候选值：{{ compactText(item.candidate_values?.map(fullText).join('、') || '未保存') }}</p>
        <details class="review-technical"><summary>查看技术详情</summary><p class="review-evidence-coordinates">位置：{{ item.bounding_box?.join(', ') || '无法定位' }}</p><p>评分：{{ presentation.score }} · 分差：{{ presentation.margin }}（评分不是概率）</p></details>
      </section>
    </div>
  </details>
  <button v-if="reviewBindingsForField(bindings, field.field_path).length" type="button" class="secondary-btn review-binding-entry" @click="emit('open-bindings', field.field_path)"><Crosshair :size="15" />选择标签与值框</button>
  </div>
</template>

<style scoped>
.review-binding-entry{margin-top:8px;max-width:100%;white-space:normal}
.review-evidence-details{min-width:0;font-size:13px}.review-evidence-details summary{cursor:pointer;line-height:1.5;overflow-wrap:anywhere;display:flex;align-items:center;gap:8px;flex-wrap:wrap}.review-reason-preview{flex:1;min-width:0;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}.review-evidence-count{display:block;width:100%;color:var(--text-muted,#667085);font-size:12px}.review-evidence-content{max-height:280px;overflow:auto;overscroll-behavior:contain;margin-top:8px;padding-right:4px;overflow-wrap:anywhere}.review-next-action{margin:0 0 8px;padding:7px 9px;border-left:3px solid var(--accent,#20867b);background:var(--surface-soft,#f4f7f7)}.review-reasons{padding-left:18px;margin:0 0 8px}.review-reasons li+li{margin-top:4px}.review-evidence-source{border-top:1px solid var(--line,#d8dee6);padding:8px 0}.review-evidence-source header{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.review-evidence-source header span{color:var(--text-muted,#667085)}.review-evidence-source p{margin:5px 0;line-height:1.5}.review-evidence-coordinates{font-size:12px;color:var(--text-muted,#667085)}.review-technical{margin-top:6px;color:var(--text-muted,#667085);font-size:12px}.review-technical summary{display:block;color:inherit}
</style>
