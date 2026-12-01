<script setup>
import { computed } from 'vue'
import { ArrowLeft, ArrowRight, Compass, Copy } from 'lucide-vue-next'
import { taskDefinitions, workspaceHref } from '../workspace.js'
const props = defineProps({ route: Object, report: Object })
const emit = defineEmits(['navigate'])
const task = computed(() => taskDefinitions[props.route.flow])
const selected = computed(() => task.value?.steps.find(item => item.key === props.route.step) || task.value?.steps.find(item => item.page === props.route.page))
const index = computed(() => selected.value ? task.value.steps.indexOf(selected.value) : -1)
const copied = computed(() => Object.entries(props.route.refs || {}))
const labels = { runId: '运行编号', batchId: '批次编号', documentId: '原件编号', admissionId: '准入编号', exampleId: '案例编号', publicationId: '发布编号', indexVersion: '索引版本', indexType: '索引类型', jobId: '任务编号', jobType: '任务类型', candidateId: '候选编号', transactionId: '交易候选', evidenceId: '证据编号' }
function allowed(item) { return props.report?.available?.includes(item.key) || (item.page !== props.route.page && ['labels', 'aliases', 'prepare'].includes(item.key)) }
function destination(item) { return { ...props.route, page: item.page, step: item.key } }
function move(event, item, mode = props.route.mode) {
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return
  event.preventDefault()
  emit('navigate', { ...destination(item), mode })
}
async function copy(event, value) {
  const button = event.currentTarget
  try { await navigator.clipboard.writeText(value); button.title = '已复制' }
  catch { button.title = '复制不可用，请选择编号手动复制' }
}
</script>

<template>
  <section v-if="task" class="task-guide" aria-label="任务操作向导">
    <header><div><Compass :size="18" aria-hidden="true" /><strong>{{ task.label }}</strong><span>操作步骤 · 不代表后台进度</span></div></header>
    <template v-if="route.mode === 'guided'">
      <nav aria-label="操作步骤"><template v-for="(item, ordinal) in task.steps" :key="item.key"><a v-if="allowed(item)" :href="workspaceHref(destination(item))" :aria-current="item.key === route.step ? 'step' : undefined" @click="move($event, item)"><span>{{ ordinal + 1 }}</span>{{ item.label }}</a><span v-else class="task-step-blocked" :title="report?.blocked || '请先选择对象并读取当前状态'"><span>{{ ordinal + 1 }}</span>{{ item.label }}</span></template></nav>
      <div class="task-guide-body"><div><strong>{{ selected?.label }}</strong><p>{{ selected?.description }}</p><p v-if="report?.blocked" class="task-blocker">{{ report.blocked }}</p></div><div class="task-step-actions"><a v-if="index > 0 && allowed(task.steps[index - 1])" class="secondary-btn" :href="workspaceHref(destination(task.steps[index - 1]))" @click="move($event, task.steps[index - 1])"><ArrowLeft :size="15" aria-hidden="true" />上一步</a><a v-if="index + 1 < task.steps.length && allowed(task.steps[index + 1])" class="secondary-btn" :href="workspaceHref(destination(task.steps[index + 1]))" @click="move($event, task.steps[index + 1])">{{ task.steps[index + 1].label }}<ArrowRight :size="15" aria-hidden="true" /></a></div></div>
    </template>
    <details v-if="copied.length" class="task-reference"><summary>查看当前任务编号</summary><dl><div v-for="[key, value] in copied" :key="key"><dt>{{ labels[key] }}</dt><dd><code>{{ value }}</code><button type="button" class="icon-btn" :aria-label="`复制${labels[key]}`" @click="copy($event, value)"><Copy :size="14" aria-hidden="true" /></button></dd></div></dl></details>
  </section>
</template>
