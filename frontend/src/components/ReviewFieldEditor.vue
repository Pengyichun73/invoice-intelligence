<script setup>
import { nextTick, ref, watch } from 'vue'
import ReviewValueCandidates from './ReviewValueCandidates.vue'
import { reviewInputMetadata } from '../views/extractionReview'

const props = defineProps({
  field: { type: Object, required: true }, evidence: Array, bindings: Array, disabled: Boolean,
  inputId: String, errorId: String,
})
const action = defineModel('action')
const value = defineModel('value')
const empty = defineModel('empty')
const emit = defineEmits(['locate', 'edited'])
const previous = ref(null)
const editor = ref(null)
function choose(candidate, decision = 'correct') {
  if (props.disabled) return
  previous.value = { action: action.value, value: value.value, empty: empty.value, applied: candidate.value, decision }
  action.value = decision
  value.value = candidate.value
  empty.value = false
  emit('locate', { page_number: candidate.page, bounding_box: candidate.box })
  emit('edited')
}
function undo() {
  if (props.disabled || !previous.value) return
  const snapshot = previous.value
  previous.value = null
  action.value = snapshot.action
  value.value = snapshot.value
  empty.value = snapshot.empty
  emit('locate', null)
  emit('edited')
  nextTick(() => editor.value?.querySelector('select:not([disabled]),textarea:not([disabled]),input:not([disabled])')?.focus())
}
watch([action, value, empty], () => {
  if (previous.value && (action.value !== previous.value.decision || value.value !== previous.value.applied || empty.value)) previous.value = null
})
defineExpose({ choose })
</script>

<template>
  <div ref="editor" class="field-draft-editor">
    <ReviewValueCandidates :field="field" :evidence="evidence" :bindings="bindings" :disabled="disabled" @choose="choose" />
    <template v-if="action === 'correct'">
      <label class="draft-value">修正值
        <input v-if="reviewInputMetadata(field.field_path).type === 'date'" :id="inputId" v-model="value" type="date"
          data-review-control :disabled="disabled || empty" :aria-invalid="Boolean(errorId)" :aria-describedby="errorId" @input="emit('edited')" />
        <textarea v-else :id="inputId" v-model="value" rows="2" data-review-control :disabled="disabled || empty"
          :aria-invalid="Boolean(errorId)" :aria-describedby="errorId" @input="emit('edited')"></textarea>
      </label>
      <label><input v-model="empty" type="checkbox" :disabled="disabled" @change="emit('edited')" />设为空</label>
    </template>
    <div v-if="previous" class="draft-feedback"><span role="status">已填入修正草稿</span>
      <button type="button" class="text-btn" :disabled="disabled" @click="undo">撤回填入</button>
    </div>
  </div>
</template>

<style scoped>
.field-draft-editor { display: grid; grid-column: 1 / -1; gap: 8px; min-width: 0; }
.draft-value { display: grid; gap: 4px; min-width: 0; }
.draft-value textarea,.draft-value input { box-sizing: border-box; width: 100%; min-width: 0; font: inherit; }
.draft-value textarea { resize: vertical; min-height: 3.5em; overflow-wrap: anywhere; }
.draft-feedback { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
</style>
