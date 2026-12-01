<script setup>
import { computed } from 'vue'
import { ArrowRight, Route } from 'lucide-vue-next'
import { isPlainNavigation, workspaceHref, defaultFlow } from '../workspace.js'

const props = defineProps({ page: { type: Object, required: true }, pages: { type: Array, required: true } })
const emit = defineEmits(['navigate'])
function follow(event, destination) {
  if (!isPlainNavigation(event)) return
  event.preventDefault()
  emit('navigate', destination)
}
const related = computed(() => (props.page.next || [])
  .map(key => props.pages.find(page => page.key === key)).filter(Boolean))
</script>

<template>
  <section class="workflow-context" aria-label="当前流程与相关页面">
    <div><Route :size="17" /><span>{{ page.purpose }}</span></div>
    <nav aria-label="相关操作"><a v-if="defaultFlow(page.key)" :href="workspaceHref({ page: page.key, flow: defaultFlow(page.key) })" @click="follow($event, { page: page.key, flow: defaultFlow(page.key) })">开始{{ page.key === 'extraction' ? '处理发票' : '任务向导' }}<ArrowRight :size="14" /></a><a v-for="item in related" :key="item.key" :href="workspaceHref({ page: item.key })" @click="follow($event, item.key)">{{ item.label }}<ArrowRight :size="13" /></a></nav>
  </section>
</template>
