<script setup>
import { computed, ref, watch } from 'vue'
import ActionDialog from './ActionDialog.vue'
const props = defineProps({ current: { type: Object, required: true }, busy: Boolean })
const emit = defineEmits(['prepare', 'project', 'cases', 'project-cases', 'governance-check', 'activate', 'recover'])
const confirmOpen = ref(false)
const fieldsOnly = computed(() => props.current.release_scope === 'field_only')
const blocked = computed(() => props.busy || props.current.new_request_required)
const switchAllowed = computed(() => !blocked.value && props.current.overview?.runtime_available === true && ['rolled_back', 'waiting_switch'].includes(props.current.status))
watch(switchAllowed, allowed => { if (!allowed) confirmOpen.value = false })
watch(() => [props.current.publication_id, props.current.snapshot?.preview?.digest,
  props.current.status, props.current.new_request_required], () => { confirmOpen.value = false })
</script>

<template>
  <section aria-label="日常治理发布" class="surface">
    <h3>{{ fieldsOnly ? '字段语义先行发布' : '字段与案例组合发布' }}</h3>
    <p class="context-note">准确性评估：未进行。治理检查通过仅表示来源与索引满足发布条件。</p>
    <p v-if="fieldsOnly" class="context-note">本次只启用字段目录和同义名索引，案例记忆不启用。</p>
    <p v-if="current.new_request_required" class="alert warning">运行版本已变化，请按最新规则重新预览。</p>
    <p v-if="['snapshot_changed', 'publication_changed', 'in_progress_or_unknown'].includes(current.status)" class="alert warning" role="status">结果或快照需要重新核对，请读取保存状态，不要重复创建任务。</p>
    <div class="button-row">
      <button v-if="current.status === 'snapshot'" class="primary-btn" :disabled="blocked" @click="emit('prepare')">准备字段目录和索引</button>
      <button v-if="current.status === 'index_pending'" class="primary-btn" :disabled="blocked" @click="emit('project')">执行字段投影</button>
      <button v-if="!fieldsOnly && current.status === 'catalog_issued'" class="primary-btn" :disabled="blocked" @click="emit('cases')">准备案例索引</button>
      <button v-if="!fieldsOnly && current.status === 'case_index_pending'" class="primary-btn" :disabled="blocked" @click="emit('project-cases')">执行案例投影</button>
      <button v-if="(fieldsOnly && current.status === 'index_ready') || (!fieldsOnly && current.status === 'case_index_ready')" class="primary-btn" :disabled="blocked" @click="emit('governance-check', { expected_digest: current.snapshot.preview.digest })">检查来源与索引</button>
      <button v-if="['waiting_switch', 'rolled_back'].includes(current.status)" class="primary-btn" :disabled="!switchAllowed" @click="confirmOpen = true">{{ current.status === 'rolled_back' ? '重新执行受控切换' : '确认发布与切换' }}</button>
      <button v-if="['waiting_resume', 'in_progress_or_unknown'].includes(current.status)" class="secondary-btn" :disabled="busy" @click="emit('recover')">读取事实并恢复</button>
    </div>
    <p v-if="current.governance_check" role="status" class="context-note">治理检查已通过，来源和版本会在切换前再次核对。</p>
    <p v-if="current.status === 'completed'" role="status" class="context-note">{{ fieldsOnly ? '字段语义已发布，案例记忆未启用。' : '字段与案例组合已发布。' }}尚未进行 Gold 准确性评估。</p>
    <details><summary>技术引用与状态原因</summary><p>{{ current.reason_code }}</p><code>{{ current.release_reference?.object_id || current.publication_id }}</code></details>
    <ActionDialog :open="confirmOpen" :busy="busy" :blocked="!switchAllowed" title="确认切换当前发布" confirm-label="确认发布" @close="confirmOpen = false" @confirm="confirmOpen = false; switchAllowed && emit('activate')">
      <p>{{ fieldsOnly ? '将启用当前字段目录和索引，案例记忆保持关闭。' : '将切换到已检查的字段和案例索引组合。' }}</p>
      <p>系统会暂停接收、排空已有任务并重新核对来源。此操作不执行 Gold 准确性评估或创建提取任务。</p>
    </ActionDialog>
  </section>
</template>
