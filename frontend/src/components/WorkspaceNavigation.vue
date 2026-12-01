<script setup>
defineProps({ groups: Array, pages: Array, activeKey: String, collapsed: Boolean })
defineEmits(['follow'])
</script>
<template>
  <nav class="workspace-navigation" aria-label="工作区页面">
    <section v-for="group in groups.filter(item => pages.some(page => page.group === item.key))" :key="group.key">
      <h2>{{ group.label }}</h2>
      <a v-for="page in pages.filter(item => item.group === group.key)" :key="page.key" :href="`#${page.key}`" :title="collapsed ? page.label : undefined" :aria-label="page.label" :aria-current="activeKey === page.key ? 'page' : undefined" @click="$emit('follow', $event, page.key)"><component :is="page.icon" :size="18" aria-hidden="true" /><span>{{ page.label }}</span></a>
    </section>
  </nav>
</template>
