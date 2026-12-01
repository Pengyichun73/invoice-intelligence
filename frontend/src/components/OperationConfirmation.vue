<script setup>
import { nextTick, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import { LoaderCircle, ShieldCheck, X } from 'lucide-vue-next'

const props = defineProps({ operation: Object, busy: Boolean, error: { type: String, default: '' } })
const emit = defineEmits(['close', 'confirm'])
const dialog = ref(null)
let previousFocus = null
watch(() => props.operation, async (operation) => {
  if (operation) {
    previousFocus = document.activeElement
    await nextTick()
    if (props.operation && !dialog.value.open) dialog.value.showModal()
  } else {
    dialog.value?.close()
    previousFocus?.isConnected && previousFocus.focus()
  }
})
function close() { if (!props.busy) emit('close') }
onDeactivated(close)
onBeforeUnmount(() => dialog.value?.close())
</script>

<template>
  <Teleport to="body">
    <dialog ref="dialog" class="dialog operation-dialog" aria-label="确认治理操作" @cancel.prevent="close" @click.self="close">
      <template v-if="operation">
        <header><div><ShieldCheck :size="19" /><strong>{{ operation.title }}</strong></div><button class="icon-btn" aria-label="关闭操作确认" :disabled="busy" @click="close"><X :size="18" /></button></header>
        <p>请核对本次目标。只有服务端确认后才显示已保存；请求失败时不会自动重复提交。</p>
        <div class="operation-confirmation"><dl><dt>目标记录</dt><dd><code>{{ operation.id }}</code></dd><dt>已读取的修订号</dt><dd>{{ operation.revision }}</dd><template v-for="(value, key) in operation.body" :key="key"><dt v-if="key !== 'expected_revision'">{{ { reason: '操作原因', target_status: '目标状态', target_candidate_id: '回滚目标', decision: '复核决定' }[key] || key }}</dt><dd v-if="key !== 'expected_revision'">{{ value }}</dd></template></dl></div>
        <p v-if="error" class="alert error" role="alert">{{ error }}</p>
        <p v-if="busy" role="status"><LoaderCircle class="spin" :size="16" />正在等待服务端确认，请勿重复操作</p>
        <footer><button class="secondary-btn" :disabled="busy" autofocus @click="close">取消</button><button class="primary-btn" :class="{ danger: operation.danger }" :disabled="busy || Boolean(error)" @click="emit('confirm')">{{ busy ? '正在提交…' : operation.title }}</button></footer>
      </template>
    </dialog>
  </Teleport>
</template>
