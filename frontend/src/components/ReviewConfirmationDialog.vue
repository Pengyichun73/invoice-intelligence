<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { Check, LoaderCircle, RefreshCw, X, ZoomIn, ZoomOut } from 'lucide-vue-next'
import { invoiceApi } from '../api/invoice'
import { formatFieldValue } from '../api/client'
import { containedBoxStyle } from '../views/invoiceSession'
import { useModalFocus } from '../composables/useModalFocus.js'

const props = defineProps({ snapshot: Object, busy: Boolean })
const emit = defineEmits(['cancel', 'confirm'])
const url = ref('')
const mime = ref('')
const loading = ref(false)
const ready = ref(false)
const error = ref('')
const zoom = ref(1)
const page = ref(1)
const selected = ref(null)
const dimensions = ref({ width: 0, height: 0 })
const renderedDimensions = ref({ width: 0, height: 0 })
const dialog = ref(null)
useModalFocus({ element: dialog, isOpen: () => Boolean(props.snapshot), initialFocus: () => dialog.value,
  isBusy: () => props.busy, onClose: () => emit('cancel') })
let generation = 0
let abort = null
const boxStyle = computed(() => selected.value?.page_number === 1
  && props.snapshot?.pageQuality?.some((item) => item.page_number === 1
    && item.width === dimensions.value.width && item.height === dimensions.value.height)
  ? containedBoxStyle(selected.value.bounding_box, dimensions.value, renderedDimensions.value) : null)
function syncImageMetrics(event) {
  ready.value = true
  dimensions.value = { width: event.target.naturalWidth, height: event.target.naturalHeight }
  renderedDimensions.value = { width: event.target.clientWidth, height: event.target.clientHeight }
}
function dispose() {
  abort?.abort()
  if (url.value) URL.revokeObjectURL(url.value)
  url.value = ''
}
async function load() {
  const current = ++generation
  dispose()
  if (!props.snapshot) return
  abort = new AbortController()
  loading.value = true; ready.value = false; error.value = ''
  try {
    const blob = await invoiceApi.documentPreview(props.snapshot.documentId, abort.signal)
    if (current !== generation) return
    if (!blob.type.startsWith('image/') && blob.type !== 'application/pdf') throw new Error('原件格式不可预览')
    mime.value = blob.type
    url.value = URL.createObjectURL(blob)
  } catch (cause) {
    if (current === generation && cause.name !== 'AbortError') error.value = '原图读取失败，请重试'
  } finally { if (current === generation) loading.value = false }
}
function locate(row) {
  selected.value = props.snapshot.evidence.find((item) => item.field_path === row.path && item.bounding_box) || null
  page.value = selected.value?.page_number || 1
}
watch(() => props.snapshot, () => {
  zoom.value = 1; page.value = 1; selected.value = null; renderedDimensions.value = { width: 0, height: 0 }; void load()
}, { immediate: true })
onBeforeUnmount(() => { generation++; dispose() })
</script>

<template>
  <Teleport to="body">
    <div v-if="snapshot" class="dialog-backdrop confirmation-backdrop">
      <section ref="dialog" class="dialog confirmation-dialog" role="dialog" aria-modal="true" aria-label="确认提交审核" :aria-busy="busy" tabindex="-1">
        <header><strong>确认提交审核</strong><button type="button" class="icon-btn" title="关闭" :disabled="busy" @click="emit('cancel')"><X :size="18" /></button></header>
        <div class="confirmation-body">
          <div class="confirmation-original">
            <div class="confirmation-toolbar">
              <button type="button" class="icon-btn" title="缩小" :disabled="zoom <= 0.5" @click="zoom = Math.max(0.5, zoom - 0.25)"><ZoomOut :size="18" /></button>
              <span>{{ Math.round(zoom * 100) }}%</span>
              <button type="button" class="icon-btn" title="放大" :disabled="zoom >= 3" @click="zoom = Math.min(3, zoom + 0.25)"><ZoomIn :size="18" /></button>
              <label v-if="mime === 'application/pdf'">页 <input v-model.number="page" type="number" min="1" aria-label="原件页码" /></label>
              <button type="button" class="icon-btn" title="重新读取原图" :disabled="loading" @click="load"><RefreshCw :size="18" /></button>
            </div>
            <p v-if="loading" role="status"><LoaderCircle class="spin" :size="18" />正在读取原图</p>
            <p v-if="error" role="alert">{{ error }}</p>
            <div v-if="url && mime.startsWith('image/')" class="confirmation-image" :style="{ width: `${zoom * 100}%` }">
              <img :src="url" alt="本次审核原图" @load="syncImageMetrics" @error="ready = false; error = '原图显示失败，请重试'" />
              <div v-if="boxStyle" class="confirmation-highlight" :style="boxStyle"></div>
            </div>
            <iframe v-else-if="url" :src="`${url}#page=${Math.max(1, page)}&zoom=${zoom * 100}`" title="本次审核 PDF 原件" @load="ready = true" @error="ready = false; error = '原件显示失败，请重试'"></iframe>
          </div>
          <div class="confirmation-data">
            <p><code>{{ snapshot.runId }}</code></p>
            <table><thead><tr><th>字段</th><th>本次值</th><th>状态</th></tr></thead><tbody>
              <tr v-for="row in snapshot.rows" :key="row.path" tabindex="0" :aria-label="`定位${row.path}证据`" @click="locate(row)" @keydown.enter.prevent="locate(row)" @keydown.space.prevent="locate(row)">
                <td>{{ row.label }}</td><td>{{ formatFieldValue(row.path, row.value) }}<del v-if="JSON.stringify(row.before) !== JSON.stringify(row.value)">{{ formatFieldValue(row.path, row.before) }}</del></td>
                <td>{{ row.status }}<span v-if="row.reason">{{ row.reason }}</span></td>
              </tr>
            </tbody></table>
            <div v-if="snapshot.correction.field_bindings.length" class="confirmation-mappings">
              <strong>标签归属决定</strong>
              <p v-for="binding in snapshot.correction.field_bindings" :key="binding.evidence_id">{{ binding.selected_canonical_field_path || '非目标字段' }} · {{ binding.reason }} · {{ binding.selected_ocr_reference || Number.isInteger(binding.selected_association_index) ? '已选择当前框' : '未选择框' }}</p>
            </div>
          </div>
        </div>
        <footer><button type="button" class="secondary-btn" :disabled="busy" @click="emit('cancel')">返回修改</button><button type="button" class="primary-btn" :disabled="busy || !ready || loading || !!error" @click="emit('confirm')"><LoaderCircle v-if="busy" class="spin" :size="16" /><Check v-else :size="16" />确认提交</button></footer>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.confirmation-backdrop{z-index:1000}.confirmation-dialog{width:min(1320px,96vw);height:min(900px,94vh);display:flex;flex-direction:column;padding:16px;gap:12px}.confirmation-dialog header,.confirmation-dialog footer,.confirmation-toolbar{display:flex;align-items:center;gap:12px}.confirmation-dialog header{justify-content:space-between}.confirmation-dialog footer{justify-content:flex-end}.confirmation-body{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:20px;flex:1;min-height:0}.confirmation-original,.confirmation-data{min-width:0;overflow:auto}.confirmation-toolbar{position:sticky;top:0;background:white;z-index:2;padding-bottom:8px}.confirmation-toolbar input{width:70px}.confirmation-image{position:relative;min-width:50%;max-width:300%}.confirmation-image img{display:block;width:100%}.confirmation-highlight{position:absolute;border:2px solid #13836e;background:#13836e22;pointer-events:none}.confirmation-original iframe{width:100%;height:calc(100% - 44px);border:0}.confirmation-data table{width:100%;table-layout:fixed;border-collapse:collapse}.confirmation-data th,.confirmation-data td{text-align:left;padding:10px 6px;border-bottom:1px solid #d8dee6;overflow-wrap:anywhere;vertical-align:top}.confirmation-data tr{cursor:pointer}.confirmation-data del,.confirmation-data td span{display:block;font-size:12px;color:#667085}.confirmation-data code{overflow-wrap:anywhere}.confirmation-mappings{padding-top:12px}@media(max-width:760px){.confirmation-body{grid-template-columns:1fr;grid-template-rows:minmax(220px,40vh) minmax(0,1fr)}.confirmation-dialog{height:94vh}.confirmation-data th,.confirmation-data td{font-size:13px}}
</style>
<style scoped>
.confirmation-data table{min-width:0}
.confirmation-data th,.confirmation-data td{white-space:normal;overflow:visible;text-overflow:clip}
.confirmation-data th:first-child,.confirmation-data td:first-child{width:26%}
.confirmation-data th:last-child,.confirmation-data td:last-child{width:30%}
.confirmation-toolbar{background:var(--surface,#101a20);color:inherit}
</style>
