<script setup>
import { FileImage, FileText, LoaderCircle, Play, UploadCloud, X } from 'lucide-vue-next'

defineProps({
  file: { type: Object, default: null },
  hasDocument: { type: Boolean, default: false },
  mimeType: { type: String, default: '' },
  busy: { type: Boolean, default: false },
  pending: { type: Boolean, default: false },
})
const emit = defineEmits(['choose', 'drop', 'remove', 'start'])
</script>

<template>
  <div class="document-toolbar" :class="{ 'document-toolbar-empty': !file && !hasDocument && !pending }" aria-label="发票原件与提取操作" @dragover.prevent @drop.prevent="emit('drop', $event)">
    <div class="document-identity">
      <FileText v-if="mimeType === 'application/pdf' || file?.type === 'application/pdf'" :size="22" aria-hidden="true" />
      <FileImage v-else-if="file || hasDocument" :size="22" aria-hidden="true" />
      <UploadCloud v-else :size="22" aria-hidden="true" />
      <div>
        <strong>{{ file?.name || (pending ? '待确认的提取请求' : hasDocument ? '当前原件已登记' : '尚未选择原件') }}</strong>
        <small><span v-if="file">{{ Math.ceil(file.size / 1024) }} KB · </span><span v-else-if="!hasDocument && !pending">拖入文件或选择本地文件 · </span>PNG · JPG · WEBP · PDF</small>
      </div>
    </div>
    <div class="document-actions">
      <button type="button" class="secondary-btn" :disabled="pending || busy" @click="emit('choose')">{{ file || hasDocument ? '重新选择' : '选择文件' }}</button>
      <button v-if="file" type="button" class="icon-btn" :disabled="busy || pending" title="移除文件" aria-label="移除文件" @click="emit('remove')"><X :size="16" /></button>
      <button type="button" class="primary-btn" :disabled="(!file && !pending) || busy" @click="emit('start')"><LoaderCircle v-if="busy" class="spin" :size="16" /><Play v-else :size="16" />{{ pending ? '继续提取请求' : busy ? '正在处理发票' : '开始提取' }}</button>
    </div>
  </div>
</template>

<style scoped>
.document-toolbar { display: flex; align-items: center; gap: 16px; min-height: 64px; min-width: 0; }
.document-identity { display: flex; align-items: center; gap: 12px; min-width: 0; flex: 1; }
.document-identity > svg { flex-shrink: 0; color: var(--cyan, var(--accent)); }
.document-identity > div { display: grid; gap: 5px; min-width: 0; }
.document-identity strong { font-size: 15px; font-weight: 600; line-height: 1.5; overflow-wrap: anywhere; }
.document-identity small { color: var(--muted); font-size: 12px; line-height: 1.6; overflow-wrap: anywhere; }
.document-actions { display: flex; align-items: center; gap: 12px; flex-shrink: 0; }
.document-actions button { white-space: nowrap; }
@container workspace (max-width: 700px) {
  .document-toolbar { align-items: stretch; flex-direction: column; gap: 12px; }
  .document-actions { flex-wrap: wrap; }
  .document-actions > .primary-btn { flex: 1; }
}
@media (max-width: 600px) {
  .document-toolbar { align-items: stretch; flex-direction: column; gap: 12px; }
  .document-actions { flex-wrap: wrap; gap: 8px; }
  .document-actions > .primary-btn { flex: 1; }
}
</style>
