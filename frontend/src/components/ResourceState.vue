<script setup>
import { AlertCircle, Inbox, LoaderCircle, RefreshCw } from 'lucide-vue-next'
import { computed, ref, watch } from 'vue'

const props = defineProps({
  loading: Boolean,
  error: { type: String, default: '' },
  unavailable: { type: String, default: '' },
  empty: Boolean,
  emptyText: { type: String, default: '暂无数据' },
  hasContent: { type: Boolean, default: undefined },
})
defineEmits(['retry'])
const shown = ref(false)
watch(() => [props.loading, props.error, props.empty, props.unavailable], () => {
  if (!props.loading && !props.error && !props.empty && !props.unavailable) shown.value = true
}, { immediate: true })
const retain = computed(() => props.hasContent ?? (shown.value && !props.empty))
</script>

<template>
  <template v-if="retain && (loading || error || unavailable)"><div class="resource-refresh" :class="{ error }" role="status" aria-live="polite"><LoaderCircle v-if="loading" class="spin" :size="16" aria-hidden="true" /><AlertCircle v-else :size="16" aria-hidden="true" /><span>{{ loading ? '正在刷新，保留上次已读取的内容…' : error || unavailable }}</span><button v-if="!loading" class="secondary-btn" @click="$emit('retry')">重新读取</button></div><slot /></template>
  <div v-else-if="loading" class="resource-state" role="status" aria-live="polite"><LoaderCircle class="spin" :size="22" aria-hidden="true" /><span>正在读取数据…</span></div>
  <div v-else-if="error" class="resource-state error" role="alert" aria-live="assertive"><AlertCircle :size="22" aria-hidden="true" /><span>{{ error }}</span><button class="icon-text-btn" @click="$emit('retry')"><RefreshCw :size="15" aria-hidden="true" />重新读取</button></div>
  <div v-else-if="unavailable" class="resource-state unavailable" role="status" aria-live="polite"><AlertCircle :size="22" aria-hidden="true" /><span>{{ unavailable }}</span><button class="icon-text-btn" @click="$emit('retry')"><RefreshCw :size="15" aria-hidden="true" />重新读取</button></div>
  <div v-else-if="empty" class="resource-state" role="status" aria-live="polite"><Inbox :size="24" aria-hidden="true" /><span>{{ emptyText }}</span></div>
  <slot v-else />
</template>
