<script setup>
import { ref } from 'vue'
import { useModalFocus } from '../composables/useModalFocus.js'
const props = defineProps({ open: Boolean })
const emit = defineEmits(['cancel', 'discard'])
const root = ref(null)
const cancel = ref(null)
useModalFocus({ element: root, isOpen: () => props.open, initialFocus: () => cancel.value, onClose: () => emit('cancel') })
</script>
<template>
  <Teleport to="body"><div v-if="open" class="dialog-backdrop" @click.self="emit('cancel')"><section ref="root" class="dialog" role="dialog" aria-modal="true" aria-labelledby="leave-draft-title" tabindex="-1"><header><strong id="leave-draft-title">切换对象前，确认未保存内容</strong></header><p>当前对象有尚未提交的修改。切换后需要重新填写；已经保存的审核事实不受影响。</p><footer><button ref="cancel" type="button" class="secondary-btn" @click="emit('cancel')">继续编辑</button><button type="button" class="primary-btn danger" @click="emit('discard')">放弃草稿并切换</button></footer></section></div></Teleport>
</template>
