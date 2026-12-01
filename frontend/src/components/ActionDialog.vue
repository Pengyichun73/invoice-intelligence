<script setup>
import { computed, ref, useId, watch } from 'vue'
import { AlertTriangle, LoaderCircle, X } from 'lucide-vue-next'
import { useModalFocus } from '../composables/useModalFocus.js'

const props = defineProps({
  open: Boolean,
  title: { type: String, default: '确认治理操作' },
  confirmLabel: { type: String, default: '确认' },
  danger: Boolean,
  revision: { type: Number, default: null },
  itemCount: { type: Number, default: 1 },
  busy: Boolean,
  blocked: Boolean,
  returnFocusSelector: { type: String, default: '' },
})
const emit = defineEmits(['close', 'confirm'])
const reason = ref('')
const dialogRef = ref(null)
const reasonRef = ref(null)
const descriptionId = useId()
useModalFocus({ element: dialogRef, isOpen: () => props.open, initialFocus: () => reasonRef.value,
  fallbackFocus: () => props.returnFocusSelector ? document.querySelector(props.returnFocusSelector) : null,
  isBusy: () => props.busy, onClose: close })
const canSubmit = computed(() => reason.value.trim().length > 0 && !props.busy && !props.blocked)
watch(() => props.open, open => { if (open) reason.value = '' })

function close() {
  if (!props.busy) emit('close')
}

</script>

<template>
  <Teleport to="body">
    <Transition name="dialog-motion" mode="out-in">
      <div v-if="open" class="dialog-backdrop" @click.self="close">
        <section ref="dialogRef" class="dialog" role="dialog" aria-modal="true" :aria-label="title" :aria-describedby="descriptionId" :aria-busy="busy" tabindex="-1">
          <header><div><AlertTriangle :size="19" aria-hidden="true" /><strong>{{ title }}</strong></div><button class="icon-btn" title="关闭" aria-label="关闭治理确认" :disabled="busy" @click="close"><X :size="17" aria-hidden="true" /></button></header>
          <p :id="descriptionId">该动作会写入不可变审计记录。请输入明确原因。<template v-if="itemCount > 1">同一原因将应用到 {{ itemCount }} 条记录。</template></p>
          <slot />
          <label>操作原因<textarea ref="reasonRef" v-model="reason" maxlength="2000" rows="4" :disabled="busy" placeholder="说明判断依据和期望结果" /></label>
          <div v-if="revision !== null" class="revision-note">提交修订号 {{ revision }}；数据变化时系统会要求读取最新状态。</div>
          <div v-else-if="itemCount > 1" class="revision-note">每条记录按当前修订号独立提交；失败项不会阻断其他记录。</div>
          <div v-if="busy" class="dialog-busy" role="status" aria-live="polite"><LoaderCircle class="spin" :size="16" />正在提交并等待后端确认，请勿重复操作</div>
          <footer><button class="secondary-btn" :disabled="busy" @click="close">取消</button><button class="primary-btn" :class="{ danger }" :disabled="!canSubmit" @click="emit('confirm', reason.trim())"><LoaderCircle v-if="busy" class="spin" :size="16" />{{ busy ? '正在提交...' : confirmLabel }}</button></footer>
        </section>
      </div>
    </Transition>
  </Teleport>
</template>
