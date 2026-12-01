<script setup>
import { ChevronLeft, ChevronRight } from 'lucide-vue-next'
defineProps({ canPrevious: Boolean, canNext: Boolean, busy: Boolean, count: { type: Number, default: 0 } })
defineEmits(['previous', 'next'])
</script>

<template>
  <nav class="pagination-bar" aria-label="分页">
    <span aria-live="polite">本页 {{ count }} 条<span v-if="canNext"> · 还有后续记录</span></span>
    <div>
      <button class="icon-btn" title="上一页" aria-label="读取上一页" :disabled="busy || !canPrevious" @click="$emit('previous')"><ChevronLeft :size="17" /></button>
      <button class="icon-btn" title="下一页" aria-label="读取下一页" :disabled="busy || !canNext" @click="$emit('next')"><ChevronRight :size="17" /></button>
    </div>
  </nav>
</template>
