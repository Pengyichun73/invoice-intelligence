<script setup>
import { computed } from 'vue'
import { verifiedBoxStyle } from '../views/invoiceSession.js'

const props = defineProps({ url: String, page: Number, dimensions: Object, actual: Object, location: Object })
const crop = computed(() => {
  const box = props.location?.bounding_box
  if (!props.url || props.location?.page_number !== props.page || !verifiedBoxStyle(box, props.dimensions, props.actual)) return null
  const [left, top, right, bottom] = box
  const padding = Math.max(12, (bottom - top) * 0.75)
  const x = Math.max(0, left - padding * 3)
  const y = Math.max(0, top - padding)
  return { left, top, width: right - left, height: bottom - top,
    viewBox: [x, y, Math.min(props.dimensions.width, right + padding) - x, Math.min(props.dimensions.height, bottom + padding) - y].join(' ') }
})
</script>
<template>
  <figure v-if="crop" class="field-crop">
    <figcaption>原件局部 · 第 {{ page }} 页</figcaption>
    <svg :viewBox="crop.viewBox" role="img" aria-label="当前字段在原件中的位置">
      <image :href="url" :width="dimensions.width" :height="dimensions.height" />
      <rect :x="crop.left" :y="crop.top" :width="crop.width" :height="crop.height" fill="none" stroke="currentColor" stroke-width="2" vector-effect="non-scaling-stroke" />
    </svg>
  </figure>
  <small v-else>暂无可核对的原件局部，请查看整页。</small>
</template>
<style scoped>
.field-crop { margin: 6px 0; min-width: 0; }
.field-crop svg { display: block; width: 100%; height: 88px; color: #007a80; overflow: hidden; }
</style>
