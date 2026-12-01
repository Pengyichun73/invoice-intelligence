<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { LockKeyhole, RefreshCw, Trash2 } from 'lucide-vue-next'
import ActionDialog from '../components/ActionDialog.vue'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import ResourceState from '../components/ResourceState.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { displayLabel, formatDate } from '../api/client.js'
import { governanceApi } from '../api/governance.js'
import { useNotifications } from '../composables/useNotifications.js'
import { aliasPublicationLabel, groupAliasRecords, isOwnCanonicalLabel } from './aliasGrouping.js'

const notices = useNotifications()
const status = ref('all')
const field = ref('')
const state = reactive({ payload: null, loading: false, error: '', cursor: null, history: [] })
const decision = reactive({ open: false, action: '', item: null, busy: false })
let controller = null

const groups = computed(() => (state.payload?.definitions || []).map((definition) => {
  const candidates = (state.payload?.alias_candidates || []).filter(
    (item) => item.canonical_field_path === definition.canonical_field_path
      && !isOwnCanonicalLabel(item, [definition]),
  )
  const legacyAliases = [...definition.aliases, ...(definition.negative_aliases || [])].filter((alias) =>
    status.value === 'all' || status.value === alias.status,
  ).map((alias) => ({ ...alias, schema_version: definition.schema_version,
    document_type: definition.document_type, canonical_field_path: definition.canonical_field_path, catalogAlias: true }))
  return { ...definition, entries: groupAliasRecords([...candidates, ...legacyAliases]
    .filter(item => !isOwnCanonicalLabel(item, [definition]))) }
}).filter((definition) => !field.value || definition.canonical_field_path === field.value))

async function load(reset = false) {
  controller?.abort()
  if (reset) { state.cursor = null; state.history = [] }
  const current = new AbortController()
  controller = current
  state.loading = true
  state.error = ''
  try {
    const result = await governanceApi.fieldSemantics({
      alias_status: status.value === 'all' ? undefined : status.value,
      canonical_field_path: field.value || undefined,
      cursor: state.cursor,
      limit: 100,
    }, { signal: current.signal })
    if (controller === current) state.payload = result
  } catch (error) {
    if (!current.signal.aborted) state.error = error.message
  } finally {
    if (controller === current) { controller = null; state.loading = false }
  }
}
async function next() {
  if (!state.payload?.next_cursor) return
  state.history.push(state.cursor)
  state.cursor = state.payload.next_cursor
  await load()
}
async function previous() {
  if (!state.history.length) return
  state.cursor = state.history.pop() ?? null
  await load()
}
function openDecision(action, item) { Object.assign(decision, { open: true, action, item }) }
async function submitDecision(reason) {
  if (!decision.item || decision.busy) return
  decision.busy = true
  try {
    if (decision.item.catalogAlias) {
      await governanceApi.decideCatalogAlias(decision.item.alias_id, decision.action, reason)
    } else {
      await governanceApi.decideAlias(
        decision.item.alias_id, decision.action, reason, decision.item.revision,
      )
    }
    decision.open = false
    notices.success(decision.action === 'delete' ? '同义字段已撤销' : '同义字段已锁定',
      '历史标注和治理审计仍保留。')
    await load(true)
  } catch (error) {
    decision.open = false
    if (error.status === 409) await load(true)
    notices.error('操作未完成', error.status === 409
      ? '记录状态或修订号已变化，请核对最新列表。' : error.message)
  } finally { decision.busy = false }
}
onMounted(() => load(true))
onBeforeUnmount(() => controller?.abort())
</script>

<template>
  <div>
    <PageHeader eyebrow="字段治理" title="同义字段列表" description="按标准字段检查同义标签、来源支持与审批状态，找到需要补充或处理的映射。">
      <button class="secondary-btn" @click="load(true)"><RefreshCw :size="16" />刷新</button>
    </PageHeader>
    <section class="toolbar">
      <label>标准字段
        <select v-model="field" @change="load(true)">
          <option value="">全部字段</option>
          <option v-for="item in state.payload?.definitions || []" :key="item.canonical_field_path" :value="item.canonical_field_path">{{ item.display_name }} · {{ item.canonical_field_path }}</option>
        </select>
      </label>
      <label>治理状态
        <select v-model="status" @change="load(true)">
          <option value="all">全部状态</option>
          <option v-for="item in ['pending', 'approved', 'rejected', 'suspended', 'invalidated']" :key="item" :value="item">{{ displayLabel(item, 'alias_status') }}</option>
        </select>
      </label>
    </section>
    <ResourceState :loading="state.loading" :error="state.error" :empty="!state.payload" @retry="load(true)">
      <div v-if="state.payload" class="alias-groups">
        <section v-for="group in groups" :key="group.canonical_field_path" class="alias-group">
          <header class="section-head"><div><span>{{ group.canonical_field_path }}</span><h2>{{ group.display_name }}</h2></div><b>{{ group.entries.length }}</b></header>
          <div v-if="group.entries.length" class="alias-rows">
            <div v-for="entry in group.entries" :key="entry.key" class="alias-row">
              <div class="alias-main"><strong>{{ entry.primary.alias_text }}</strong><StatusBadge :value="entry.primary.status" /><span v-if="entry.primary.is_negative">负向标签</span><span v-if="aliasPublicationLabel(entry.primary, group)">{{ aliasPublicationLabel(entry.primary, group) }}</span></div>
              <div class="alias-meta"><span>本页相关记录 {{ entry.records.length }} 条</span><span v-if="entry.primary.support">当前支持窗口来源 {{ entry.primary.support.source_count }} 条</span><span>其他治理／目录记录 {{ entry.historyCount }} 条</span><span v-if="entry.primary.revision">修订号 {{ entry.primary.revision }}</span></div>
              <div class="button-row">
                <button v-if="entry.primary.status === 'approved'" class="icon-btn" type="button" title="锁定主记录" :aria-label="`锁定 ${entry.primary.alias_text}`" @click="openDecision('disable', entry.primary)"><LockKeyhole :size="17" /></button>
                <button v-if="['pending', 'approved', 'suspended'].includes(entry.primary.status)" class="icon-btn danger-text" type="button" title="撤销主记录" :aria-label="`删除 ${entry.primary.alias_text}`" @click="openDecision('delete', entry.primary)"><Trash2 :size="17" /></button>
              </div>
              <details class="alias-history"><summary>来源数量／治理记录与约束（{{ entry.records.length }}）</summary>
                <article v-for="item in entry.records" :key="`${item.catalogAlias}:${item.alias_id}`">
                  <header><strong>{{ item.catalogAlias ? '目录记录' : '治理候选' }}</strong><StatusBadge :value="item.status" /><span v-if="item.revision">修订 {{ item.revision }}</span></header>
                  <code>{{ item.alias_id }}</code>
                  <p v-if="item.support">支持窗口来源 {{ item.support.source_count }} 条 · 独立文档 {{ item.support.distinct_documents }} 份 · 累计申请 {{ item.application_count }} 次</p>
                  <p v-if="item.updated_at || item.reviewed_at">{{ formatDate(item.updated_at || item.reviewed_at) }}</p>
                  <p v-if="item.review_reason">治理原因：{{ item.review_reason }}</p>
                  <ul v-if="item.context_anchors?.length"><li v-for="anchor in item.context_anchors" :key="anchor.anchor_id">{{ anchor.text }} · {{ anchor.relation }} · {{ anchor.is_negative ? '负向' : '正向' }} · 距离 {{ anchor.max_distance ?? '无固定限制' }}</li></ul>
                  <p v-else>{{ item.context_anchors ? '无额外上下文约束' : '旧响应未提供约束，保持独立记录' }}</p>
                  <div v-if="item !== entry.primary" class="button-row"><button v-if="item.status === 'approved'" class="icon-btn" title="锁定此原始记录" @click="openDecision('disable', item)"><LockKeyhole :size="17" /></button><button v-if="['pending', 'approved', 'suspended'].includes(item.status)" class="icon-btn danger-text" title="撤销此原始记录" @click="openDecision('delete', item)"><Trash2 :size="17" /></button></div>
                </article>
              </details>
            </div>
          </div>
          <p v-else class="empty-row">当前页无同义字段</p>
        </section>
      </div>
      <PaginationBar v-if="state.payload" :count="state.payload.alias_candidates.length" :can-previous="Boolean(state.history.length)" :can-next="Boolean(state.payload.next_cursor)" @previous="previous" @next="next" />
    </ResourceState>
    <ActionDialog :open="decision.open" :busy="decision.busy" danger :revision="decision.item?.revision ?? null" :title="decision.action === 'delete' ? '确认删除同义字段' : '确认锁定同义字段'" :confirm-label="decision.action === 'delete' ? '确认删除' : '确认锁定'" @close="decision.open = false" @confirm="submitDecision" />
  </div>
</template>

<style scoped>
.alias-groups{display:grid;gap:18px;margin-top:16px}.alias-group{min-width:0}.alias-rows{border-top:1px solid var(--line)}.alias-row{display:grid;grid-template-columns:minmax(200px,1fr) minmax(260px,1fr) auto;align-items:center;gap:16px;padding:12px 0;border-bottom:1px solid var(--line)}.alias-main,.alias-meta{display:flex;align-items:center;flex-wrap:wrap;gap:10px;min-width:0}.alias-main strong{overflow-wrap:anywhere}.alias-main>span:last-child,.alias-meta{color:var(--muted);font-size:12px}.alias-row .button-row{min-width:84px;justify-content:flex-end}@media(max-width:760px){.alias-row{grid-template-columns:1fr auto}.alias-meta{grid-column:1 / -1;grid-row:2}}
</style>

<style scoped>
.alias-history { grid-column: 1 / -1; min-width: 0; font-size: 13px; }
.alias-history summary { cursor: pointer; color: var(--cyan); }
.alias-history article { padding: 12px 0; border-bottom: 1px solid var(--line); }
.alias-history header { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.alias-history code, .alias-history p, .alias-history li { overflow-wrap: anywhere; }
.alias-history code { display: block; margin-top: 8px; }
.alias-history ul { padding-left: 20px; }
.alias-group > .section-head { display: grid; width: 100%; grid-template-columns: minmax(0, 1fr) auto; gap: 8px; }
.alias-group > .section-head > div { min-width: 0; }
.alias-group > .section-head span { overflow-wrap: anywhere; white-space: normal; }
.alias-group > .section-head h2 { overflow-wrap: anywhere; }
.alias-group > .section-head b { flex-shrink: 0; }
</style>
