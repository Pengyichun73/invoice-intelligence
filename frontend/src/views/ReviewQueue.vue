<script setup>
import { onActivated, onBeforeUnmount, onDeactivated, ref } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { usePagedResource } from '../composables/usePagedResource.js'
import { invoiceApi } from '../api/invoice.js'
import { formatDate } from '../api/client.js'

const emit = defineEmits(['navigate'])
const status = ref('pending_review')
const pager = usePagedResource((cursor, options) => invoiceApi.myReviews({
  status: status.value, cursor, limit: 20,
}, options), { latestOnly: true })
function refresh(reset = false) {
  return pager.load({ reset }).catch(() => {})
}
function openReview(item) {
  emit('navigate', { page: 'extraction', step: 'review', refs: { runId: item.run_id } })
}
onActivated(() => refresh())
onDeactivated(pager.cancel)
onBeforeUnmount(pager.cancel)
</script>

<template>
  <div class="review-queue-page">
    <PageHeader eyebrow="发票工作台" title="待审发票" description="查看我提交的单张和批量发票，选择一张继续审核。" />
    <section class="surface">
      <div class="toolbar">
        <label>审核状态
          <select v-model="status" @change="refresh(true)">
            <option value="pending_review">待领取</option>
            <option value="claimed">已领取</option>
            <option value="expired">租约已过期</option>
          </select>
        </label>
        <button class="secondary-btn" :disabled="pager.state.loading" @click="refresh()">刷新列表</button>
      </div>
      <p v-if="pager.state.error" role="alert">{{ pager.state.error }}</p>
      <p v-else-if="pager.state.loading" role="status">正在读取审核任务…</p>
      <template v-else>
        <p v-if="!pager.state.items.length">当前页没有符合条件的发票。</p>
        <ul v-else class="record-list">
          <li v-for="item in pager.state.items" :key="item.review_id">
            <button class="secondary-btn" @click="openReview(item)">查看发票 <code>{{ item.run_id }}</code></button>
            <StatusBadge :value="item.status" /> <small>{{ formatDate(item.created_at) }}</small>
          </li>
        </ul>
        <PaginationBar :count="pager.state.items.length" :can-previous="Boolean(pager.state.history.length)"
          :can-next="Boolean(pager.state.nextCursor)" @previous="pager.previous" @next="pager.next" />
      </template>
    </section>
  </div>
</template>
