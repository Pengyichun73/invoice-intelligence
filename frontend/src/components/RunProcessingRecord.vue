<script setup>
import { computed, onActivated, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import { invoiceApi } from '../api/invoice'
import { governanceApi } from '../api/governance'
import { formatDate } from '../api/client'
import { attemptLabel, eventWindow, failedNode, nodeLabels } from '../views/runProgress'
import StatusBadge from './StatusBadge.vue'

const props = defineProps({ run: { type: Object, required: true }, reviews: Array })
const open = ref(false), active = ref(true), progress = ref(null), events = ref(null)
const progressError = ref(''), eventError = ref(''), loading = ref(false)
const queue = { pending: '排队中', leased: 'Worker 已领取', done: '本次队列任务已结束', failed: '队列任务失败' }
const route = { no_trigger: '没有纠错上下文、合格案例或受控复核请求，已跳过二次提取分支', reviewed_context: '存在已审核上下文，进入二次提取分支', controlled_review: '已请求受控文本复核', skipped_evidence_unavailable: '证据不可用，跳过复核并保留基线', failed_refinement_kept_baseline: '二次处理失败，已保留基线' }
const operations = { vision_extraction: '视觉提取', field_pattern_batch_matching: '字段模式匹配／文本复核', targeted_reread: '局部重读', field_label_matching: '字段标签匹配' }
const checkpoint = computed(() => progress.value?.checkpoint)
const reviewOutcomes = { saved_review_reused: '沿用已保存的复核结果，本次未重新发送', previous_execution_unconfirmed: '此前执行结果待核对，本次未重复发送', no_focus_controlled_off: '没有待复核字段且受控复核关闭，本次已跳过', baseline_ineligible: '基线为空或未通过校验，本次已跳过', matcher_unavailable: '匹配关闭且缺少匹配服务，本次已跳过', missing_review_inputs: '缺少复核所需的当前事实或比对服务，本次已跳过', summary_attempted: '已进入汇总请求流程，是否收到响应未知', summary_response_received: '已收到字段汇总复核接口响应' }
const reasons = computed(() => [...new Set((props.reviews || []).map(item => item.trigger_reason).filter(Boolean))])
let controller, timer
function stop() { clearTimeout(timer); controller?.abort(); controller = null; loading.value = false }
async function read() {
  stop()
  if (!active.value || !open.value) return
  const current = new AbortController()
  controller = current
  loading.value = true
  const options = { signal: current.signal }
  const id = props.run.run_id
  const window = eventWindow(props.run)
  async function load(request, target, error, validate) {
    try {
      const payload = await request
      if (current.signal.aborted) return
      if (!validate(payload)) throw Error('invalid_response')
      target.value = payload
      error.value = ''
    } catch (cause) {
      if (current.signal.aborted) return
      target.value = null
      error.value = cause.status === 403 ? '当前账号无权读取' : '读取失败，可刷新重试'
    }
  }
  await Promise.all([
    load(invoiceApi.runProgress(id, options), progress, progressError, p => p?.run_id === id),
    load(governanceApi.modelCallEvents({ run_id: id, ...window, limit: 100 }, options), events, eventError,
      p => Array.isArray(p?.events) && p.events.every(e => e.run_id === id)),
  ])
  if (current.signal.aborted) return
  loading.value = false
  if (['received', 'processing'].includes(props.run.status)) timer = setTimeout(read, 10000)
}
watch(() => [props.run.run_id, props.run.status, open.value, active.value], (next, old) => {
  if (!old || next[0] !== old[0]) {
    progress.value = events.value = null
    progressError.value = eventError.value = ''
  }
  void read()
}, { immediate: true })
onActivated(() => { active.value = true })
onDeactivated(() => { active.value = false; stop() })
onBeforeUnmount(stop)
</script>

<template>
  <details class="run-record" @toggle="open = $event.target.open">
    <summary>本次处理记录 · <StatusBadge :value="run.status" /></summary>
    <template v-if="open">
      <button type="button" class="secondary-btn" :disabled="loading" @click="read">{{ loading ? '读取中…' : '刷新记录' }}</button>
      <p v-if="progressError" role="status">处理进度：{{ progressError }}</p>
      <template v-else-if="progress">
        <p>队列：{{ queue[progress.queue_status] || '未记录' }} · Run 更新于 {{ formatDate(progress.updated_at) }}</p>
        <p>最近完成节点：{{ nodeLabels[checkpoint?.last_finished_node] || '未记录' }} · 检查点时间：{{ formatDate(checkpoint?.checkpoint_at) }}</p>
        <p v-if="checkpoint?.next_nodes?.length">检查点后续节点：{{ checkpoint.next_nodes.map(n => nodeLabels[n] || '未知节点').join('、') }}</p>
        <p>二次处理：{{ route[checkpoint?.refinement_route_reason] || '未记录触发或跳过原因' }}</p>
        <p>汇总请求：{{ reviewOutcomes[checkpoint?.text_review_observation] || (checkpoint?.refinement_route_reason === 'no_trigger' ? '该分支已跳过' : '未记录专项回执') }}</p>
      </template>
      <p v-if="run.status === 'failed'">失败节点：{{ failedNode(run) || '未记录' }}</p>
      <p v-if="reviews?.length">已保存 {{ reviews.length }} 条字段复核记录<span v-for="reason in reasons" :key="reason"> · {{ ({field_summary_review:'字段汇总复核', current_candidates_unresolved:'当前候选未解决'})[reason] || reason }}</span></p>
      <p v-if="eventError" role="status">模型调用记录：{{ eventError }}</p>
      <template v-else-if="events">
        <p>模型事件 · {{ formatDate(events.since) }} 至 {{ formatDate(events.until) }}</p>
        <p v-if="!events.events.length">该时段未读到已保存的模型事件，发送情况未知。</p>
        <ol v-else><li v-for="event in events.events" :key="event.event_id">{{ formatDate(event.occurred_at) }} · {{ operations[event.operation] || event.operation }} · 第 {{ event.attempt_number }} 次应用尝试 · {{ attemptLabel(event) }}<small v-if="event.trace_id"> · Trace {{ event.trace_id }}</small></li></ol>
        <small v-if="events.has_more">此处最多显示最近 100 条。</small>
      </template>
    </template>
  </details>
</template>
<style scoped>
.run-record { grid-column: 1 / -1; min-width: 0; overflow-wrap: anywhere; }
.run-record summary { cursor: pointer; padding-block: 8px; }
.run-record ol { max-height: 18rem; overflow: auto; }
</style>
