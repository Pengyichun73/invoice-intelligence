<script setup>
import { computed, ref, watch } from 'vue'
import { ArrowRight, CheckCircle2, FilePlus2, RefreshCw, Search, ShieldAlert, X } from 'lucide-vue-next'
import { formatDate } from '../api/client'
import { catalogPublicationLabel, catalogPublicationStatus, filterCatalogVersions } from '../views/catalogPublication.js'
import { anchorRelationLabel, catalogConflictLabel, contextConflictGroups } from '../views/catalogMergeDiagnostics.js'
import PublicationSummary from './PublicationSummary.vue'

const props = defineProps({
  catalogs: { type: Object, required: true },
  activeCatalog: { type: Object, default: null },
  overview: { type: Object, default: null },
  canPreview: { type: Boolean, default: false },
  historyOnly: { type: Boolean, default: false },
})
const emit = defineEmits(['refresh', 'preview', 'create', 'toggle-version', 'update-reason', 'navigate', 'inspect', 'impact'])
const filter = ref('pending')
watch(() => props.historyOnly, value => { filter.value = value ? 'history' : 'pending' }, { immediate: true })
const search = ref('')
const pendingCount = computed(() => filterCatalogVersions(props.catalogs.versions, 'pending').length)
const visibleCatalogs = computed(() => {
  const keyword = search.value.trim().toLowerCase()
  return filterCatalogVersions(props.catalogs.versions, filter.value).filter(item => !keyword
    || `${item.catalog_version} ${catalogPublicationLabel(item)}`.toLowerCase().includes(keyword))
})
const selectedCatalogs = computed(() => props.catalogs.versions.filter(item => props.catalogs.selected.includes(item.catalog_version)))
const contextConflicts = computed(() => contextConflictGroups(props.catalogs.preview))
const previewConflicts = computed(() => props.catalogs.preview?.conflicts || [])
const canCreate = computed(() => !!props.catalogs.preview && !previewConflicts.value.length
  && !props.catalogs.busy && !!props.catalogs.reason.trim())
const statusLabel = computed(() => props.catalogs.draft ? '草稿已创建'
  : props.catalogs.busy ? '正在处理' : previewConflicts.value.length ? '预检阻断'
    : props.catalogs.preview ? '预检通过' : '待预览')
</script>

<template>
  <section class="surface catalog-merge-panel">
    <header class="section-head">
      <div><span>版本治理</span><h2>{{ historyOnly ? '历史及失效目录' : '集中发布变更' }}</h2></div>
      <button class="icon-btn" title="刷新目录版本" aria-label="刷新目录版本" :disabled="catalogs.loading || catalogs.busy" @click="emit('refresh')"><RefreshCw :size="16" /></button>
    </header>

    <dl v-if="activeCatalog" class="catalog-active-summary">
      <div><dt>当前活动目录</dt><dd><code :title="activeCatalog.catalog_version">{{ activeCatalog.catalog_version }}</code></dd></div>
      <div><dt>当前字段索引</dt><dd><code :title="activeCatalog.active_index_version || undefined">{{ activeCatalog.active_index_version || '未确认匹配活动索引' }}</code></dd></div>
      <div class="catalog-active-count"><dt>批准别名</dt><dd><strong>{{ activeCatalog.approved_alias_count }}</strong><span>条</span></dd></div>
    </dl>

    <div class="catalog-merge-workspace">
      <div class="catalog-selection">
        <div class="catalog-selection-toolbar">
          <label>目录状态<select v-model="filter"><option value="pending">待发布来源（{{ pendingCount }}）</option><option value="included">已纳入活动目录</option><option value="history">历史及失效版本</option><option value="historical">历史版本</option><option value="invalid">已失效</option><option value="active">当前活动目录</option><option value="all">全部版本（{{ catalogs.versions.length }}）</option></select></label>
          <label class="catalog-search">搜索目录<div><Search :size="16" aria-hidden="true" /><input v-model="search" type="search" aria-label="搜索目录" placeholder="版本号或发布状态" /><button v-if="search" class="icon-btn" title="清除目录搜索" aria-label="清除目录搜索" @click="search = ''"><X :size="14" /></button></div></label>
        </div>
        <p v-if="catalogs.loading" class="catalog-empty" role="status">正在读取目录发布关系…</p>
        <div v-else class="catalog-version-list" aria-label="来源目录列表">
          <div v-if="visibleCatalogs.length" class="catalog-version-head" aria-hidden="true"><span>来源目录</span><span>发布状态</span><span>批准</span><span>待发布</span><span>创建时间</span></div>
          <label v-for="item in visibleCatalogs" :key="item.catalog_version" class="catalog-version-row" :class="{ 'is-selected': catalogs.selected.includes(item.catalog_version) }">
            <span class="catalog-version-name"><input v-if="!historyOnly" type="checkbox" :checked="catalogs.selected.includes(item.catalog_version)" :value="item.catalog_version" :aria-label="`选择 ${item.catalog_version}`" :disabled="item.is_active || !item.is_valid || !item.approved_alias_count || catalogs.busy" @change="emit('toggle-version', item.catalog_version, $event.target.checked)" /><button v-if="historyOnly" class="icon-btn" title="查看目录影响与作废资格" aria-label="查看目录影响与作废资格" @click.prevent="emit('impact', item)"><Search :size="15" /></button><code :title="item.catalog_version">{{ item.catalog_version }}</code></span>
            <span class="catalog-status" :data-status="catalogPublicationStatus(item)">{{ catalogPublicationLabel(item) }}</span>
            <span class="catalog-number"><small>批准</small>{{ item.approved_alias_count }}</span>
            <span class="catalog-number"><small>待发布</small>{{ item.pending_alias_count ?? 0 }}</span>
            <time>{{ formatDate(item.created_at) }}</time>
          </label>
          <div v-if="!visibleCatalogs.length && !catalogs.error" class="catalog-empty">
            <Search v-if="search" :size="22" aria-hidden="true" /><CheckCircle2 v-else-if="filter === 'pending'" :size="22" aria-hidden="true" />
            <p>{{ search ? '没有匹配的目录版本。' : filter === 'pending' ? '没有新增待发布来源，无需重复构建字段索引。' : '没有此状态的目录版本。' }}</p>
          </div>
        </div>
      </div>

      <aside v-if="!historyOnly" class="catalog-operation" aria-label="合并操作">
        <header><h3>合并预检</h3><span class="catalog-stage" :class="{ 'is-blocked': previewConflicts.length }">{{ statusLabel }}</span></header>
        <dl class="catalog-selection-summary"><div><dt>已选择目录</dt><dd>{{ catalogs.selected.length }}</dd></div><div><dt>待发布来源</dt><dd>{{ pendingCount }}</dd></div></dl>
        <details v-if="selectedCatalogs.length" class="catalog-selected-details"><summary>已选择的目录（{{ selectedCatalogs.length }}）</summary><ul><li v-for="item in selectedCatalogs" :key="item.catalog_version"><span>{{ catalogPublicationLabel(item) }}</span><code>{{ item.catalog_version }}</code><small>当前目录已覆盖 {{ item.included_alias_count ?? 0 }} 条</small></li></ul></details>
        <button class="secondary-btn catalog-preview-button" :disabled="!canPreview" @click="emit('preview')"><Search :size="16" />{{ catalogs.busy ? '处理中…' : '预览合并' }}</button>

        <template v-if="catalogs.preview">
          <p v-if="catalogs.preview.runtime_versions" class="context-note">本次快照：视觉 {{ catalogs.preview.runtime_versions.vision_model }} · 文本 {{ catalogs.preview.runtime_versions.matching_model }}</p>
          <dl v-if="catalogs.preview.added" class="catalog-preview-summary"><div><dt>新增规则</dt><dd>{{ catalogs.preview.added.length }}</dd></div><div><dt>保留规则</dt><dd>{{ catalogs.preview.retained.length }}</dd></div><div><dt>移除规则</dt><dd>{{ catalogs.preview.removed.length }}</dd></div></dl>
          <dl class="catalog-preview-summary"><div><dt>来源别名</dt><dd>{{ catalogs.preview.sources.length }}</dd></div><div><dt>合并后别名</dt><dd>{{ catalogs.preview.projected_alias_count }}</dd></div><div><dt>冲突</dt><dd :class="{ 'conflict-count': previewConflicts.length }">{{ previewConflicts.length }}</dd></div></dl>
          <label class="catalog-reason">发布原因<textarea :value="catalogs.reason" rows="3" maxlength="2000" :disabled="catalogs.busy" @input="emit('update-reason', $event.target.value)" /></label>
          <button class="primary-btn catalog-create-button" :disabled="!canCreate || catalogs.preview.has_changes === false" @click="emit('create')"><FilePlus2 :size="16" />固定发布快照</button>
        </template>
        <div v-if="catalogs.draft" class="catalog-draft" role="status"><CheckCircle2 :size="18" /><div><strong>发布快照已固定</strong><code>{{ catalogs.draft.publication_id }}</code><button class="secondary-btn" @click="emit('navigate', 'publication-progress')">发布进度<ArrowRight :size="15" /></button></div></div>
      </aside>
    </div>

    <p v-if="catalogs.error" class="alert error catalog-error" role="alert">{{ catalogs.error }}</p>
    <section v-if="catalogs.preview" class="catalog-preview-results">
      <PublicationSummary :preview="catalogs.preview" :overview="overview" />
      <div v-if="previewConflicts.length" class="alert warning catalog-conflict-notice" role="alert"><ShieldAlert :size="19" /><div><strong>暂不能创建草稿</strong><p>{{ previewConflicts.map(catalogConflictLabel).join('；') }}。填写发布原因不能解除冲突。</p></div></div>
      <div v-for="group in contextConflicts" :key="group.key" class="catalog-conflict-group">
        <header><div><h3>{{ group.label }}</h3><code>{{ group.fieldPath }}</code></div><button class="secondary-btn" @click="emit('inspect', group.fieldPath)"><Search :size="16" />已批准别名</button></header>
        <div class="catalog-context-comparison">
          <section v-for="(source, index) in group.sources" :key="source.alias_id" class="catalog-context-source">
            <header><strong>约束 {{ index + 1 }}</strong><span>{{ source.is_negative ? '负向别名' : '正向别名' }}</span></header>
            <code class="catalog-source-version">{{ source.catalog_version }}</code>
            <ul v-if="source.context_anchors?.length" class="catalog-anchor-list"><li v-for="anchor in source.context_anchors" :key="anchor.anchor_id"><strong>{{ anchor.text }}</strong><span>{{ anchorRelationLabel(anchor.relation) }} · {{ anchor.is_negative ? '排除条件' : '支持条件' }}</span><small>{{ anchor.max_distance === null ? '未设置像素距离上限' : `距离上限 ${anchor.max_distance} 像素` }}</small></li></ul>
            <p v-else class="catalog-context-empty">无上下文约束</p>
            <details class="catalog-reference-details"><summary>来源与批准引用</summary><dl><div><dt>别名 ID</dt><dd><code>{{ source.alias_id }}</code></dd></div><div><dt>批准决定</dt><dd><code>{{ source.decision_id || '未保存' }}</code></dd></div><div><dt>Run</dt><dd><code>{{ source.source_run_id || '未保存' }}</code></dd></div><div><dt>文档</dt><dd><code>{{ source.source_document_id || '未保存' }}</code></dd></div><div><dt>证据</dt><dd><code>{{ source.source_evidence_id || '未保存' }}</code></dd></div></dl></details>
            <button v-if="source.source_run_id" class="secondary-btn" @click="emit('navigate', { key: 'admissions', runId: source.source_run_id })"><Search :size="16" />查看来源证据</button>
          </section>
        </div>
        <p class="catalog-governance-note">先核对原图与真实结构，再治理错误或失效的批准来源；仍有效的约束应保留。不要仅为消除冲突取消目录勾选。</p>
      </div>
      <p v-if="previewConflicts.includes('context_anchor_conflict') && !contextConflicts.length" class="alert warning">当前服务未返回可对比的约束明细；请更新 API 后重新预览，不应据此删除来源。</p>
      <details class="catalog-source-details"><summary>合并来源明细<span>{{ catalogs.preview.sources.length }} 条</span></summary><div class="catalog-source-table"><div v-for="source in catalogs.preview.sources" :key="source.alias_id" class="catalog-source-row"><strong>{{ source.alias_text }}</strong><code>{{ source.canonical_field_path }}</code><span>{{ source.is_negative ? '负向' : '正向' }}</span><code :title="source.catalog_version">{{ source.catalog_version }}</code></div></div></details>
    </section>
  </section>
</template>

<style scoped>
.catalog-merge-panel { margin-bottom: 24px; }
.catalog-active-summary { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) 100px; margin: 0 0 20px; border-block: 1px solid var(--line); }
.catalog-active-summary > div { min-width: 0; padding: 14px 18px; border-right: 1px solid var(--line); }
.catalog-active-summary > div:first-child { padding-left: 0; }
.catalog-active-summary > div:last-child { border: 0; }
dt { color: var(--muted); font-size: 12px; }
dd { margin: 7px 0 0; }
.catalog-active-summary code { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; }
.catalog-active-count dd { display: flex; align-items: baseline; gap: 6px; }
.catalog-active-count strong { font-size: 22px; font-weight: 600; }
.catalog-active-count span { font-size: 12px; color: var(--muted); }
.catalog-merge-workspace { display: grid; grid-template-columns: minmax(0, 1fr) 280px; gap: 24px; align-items: start; }
.catalog-selection, .catalog-operation { min-width: 0; }
.catalog-selection-toolbar { display: grid; grid-template-columns: 220px minmax(0, 1fr); align-items: end; gap: 14px; margin-bottom: 14px; }
.catalog-selection-toolbar label, .catalog-reason { display: grid; gap: 7px; color: var(--muted); font-size: 12px; min-width: 0; }
.catalog-selection-toolbar select { width: 100%; }
.catalog-search > div { display: flex; align-items: center; gap: 8px; min-height: 40px; padding: 0 10px; border: 1px solid var(--line); border-radius: 6px; }
.catalog-search input { width: 100%; min-width: 0; padding: 8px 0; border: 0; background: transparent; box-shadow: none; }
.catalog-search .icon-btn { flex: 0 0 24px; width: 24px; height: 24px; min-height: 24px; border: 0; padding: 0; }
.catalog-version-list { max-height: 360px; overflow: auto; scrollbar-gutter: stable; border-block: 1px solid var(--line); }
.catalog-version-head, .catalog-version-row { display: grid; grid-template-columns: minmax(160px, 1fr) 120px 42px 54px 122px; gap: 10px; align-items: center; }
.catalog-version-head { position: sticky; top: 0; z-index: 1; padding: 10px 8px; background: var(--surface); color: var(--muted); font-size: 11px; }
.catalog-version-row { min-height: 60px; padding: 10px 8px; border-top: 1px solid var(--line); cursor: pointer; font-size: 12px; }
.catalog-version-row:hover { background: var(--surface-raised); }
.catalog-version-row.is-selected { background: var(--surface-soft); }
.catalog-version-name { display: flex; align-items: center; gap: 10px; min-width: 0; }
.catalog-version-name input { width: 16px; height: 16px; min-height: 16px; flex: 0 0 16px; margin: 0; padding: 0; }
.catalog-version-name code { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; }
.catalog-status { color: var(--muted); font-size: 11px; }
.catalog-status[data-status="pending"], .catalog-status[data-status="partial"] { color: #dfbb7b; }
.catalog-status[data-status="active"], .catalog-status[data-status="included"] { color: #8dccb3; }
.catalog-number { font-variant-numeric: tabular-nums; }
.catalog-number small { display: none; }
time { color: var(--muted); font-size: 11px; overflow-wrap: anywhere; }
.catalog-empty { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; min-height: 150px; margin: 0; padding: 24px 16px; color: var(--muted); text-align: center; }
.catalog-empty > p { margin: 0; font-size: 13px; }
.catalog-operation { border-left: 1px solid var(--line); padding-left: 24px; }
.catalog-operation > header, .catalog-conflict-group > header, .catalog-context-source > header { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
h3 { margin: 0; font-size: 14px; font-weight: 600; }
.catalog-stage { color: var(--muted); font-size: 11px; }
.catalog-stage.is-blocked, .conflict-count { color: #dfbb7b; }
.catalog-selection-summary, .catalog-preview-summary { display: grid; gap: 10px; margin: 18px 0; }
.catalog-selection-summary > div, .catalog-preview-summary > div { display: flex; justify-content: space-between; gap: 12px; align-items: center; }
.catalog-selection-summary dd, .catalog-preview-summary dd { margin: 0; font-size: 14px; font-variant-numeric: tabular-nums; }
summary { cursor: pointer; color: var(--muted); font-size: 12px; padding: 10px 0; }
summary:hover { color: var(--text); }
.catalog-selected-details { margin-bottom: 12px; border-top: 1px solid var(--line); }
.catalog-selected-details ul { margin: 0; padding: 0 0 8px; list-style: none; max-height: 180px; overflow: auto; }
.catalog-selected-details li { display: grid; gap: 4px; padding: 8px 0; font-size: 11px; }
.catalog-selected-details li > span, .catalog-selected-details small { color: var(--muted); }
.catalog-selected-details code { overflow-wrap: anywhere; }
.catalog-preview-button, .catalog-create-button { width: 100%; }
.catalog-preview-summary { border-top: 1px solid var(--line); padding-top: 16px; }
.catalog-reason { margin: 14px 0; }
.catalog-reason textarea { width: 100%; min-height: 88px; resize: vertical; }
.catalog-draft { display: flex; align-items: flex-start; gap: 9px; margin-top: 18px; padding-top: 16px; border-top: 1px solid var(--line); color: #8dccb3; }
.catalog-draft > div { display: grid; gap: 10px; min-width: 0; font-size: 12px; }
.catalog-draft code { font-size: 11px; color: var(--text); overflow-wrap: anywhere; }
.catalog-draft button { justify-self: start; }
.catalog-error, .catalog-preview-results { margin-top: 20px; }
.catalog-preview-results { border-top: 1px solid var(--line); padding-top: 20px; }
.catalog-conflict-notice { display: flex; align-items: flex-start; gap: 10px; }
.catalog-conflict-notice > svg { flex: 0 0 19px; }
.catalog-conflict-notice p { margin: 5px 0 0; }
.catalog-conflict-group { padding: 18px 0; border-bottom: 1px solid var(--line); }
.catalog-conflict-group > header > div { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; min-width: 0; }
.catalog-conflict-group > header code { font-size: 12px; overflow-wrap: anywhere; color: var(--muted); }
.catalog-context-comparison { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 300px), 1fr)); margin-top: 14px; }
.catalog-context-source { min-width: 0; padding: 14px 18px; border-left: 1px solid var(--line); }
.catalog-context-source:first-child { border-left: 0; padding-left: 0; }
.catalog-context-source header { font-size: 12px; }
.catalog-context-source header span { color: var(--muted); font-size: 11px; }
.catalog-source-version { display: block; font-size: 11px; color: var(--muted); margin-top: 8px; overflow-wrap: anywhere; }
.catalog-anchor-list { list-style: none; margin: 14px 0; padding: 0; }
.catalog-anchor-list li { display: grid; gap: 4px; padding: 8px 0; border-bottom: 1px solid var(--line); font-size: 12px; }
.catalog-anchor-list span, .catalog-anchor-list small, .catalog-context-empty, .catalog-governance-note { color: var(--muted); font-size: 12px; }
.catalog-reference-details { margin: 12px 0; }
.catalog-reference-details dl { display: grid; gap: 8px; margin: 0 0 12px; }
.catalog-reference-details dl > div { display: grid; grid-template-columns: 65px minmax(0, 1fr); gap: 8px; }
.catalog-reference-details dd { margin: 0; font-size: 11px; overflow-wrap: anywhere; }
.catalog-governance-note { margin: 16px 0 0; }
.catalog-source-details { margin-top: 16px; }
.catalog-source-details summary > span { margin-left: 10px; color: var(--text); }
.catalog-source-table { max-height: 300px; overflow: auto; }
.catalog-source-row { display: grid; grid-template-columns: minmax(100px, 1fr) minmax(150px, 1fr) 40px minmax(150px, 1.5fr); gap: 14px; align-items: center; padding: 10px 0; border-top: 1px solid var(--line); font-size: 12px; }
.catalog-source-row > * { min-width: 0; overflow-wrap: anywhere; }
.catalog-source-row > code:last-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); font-size: 11px; }
@media (max-width: 1180px) {
  .catalog-merge-workspace { grid-template-columns: minmax(0, 1fr) 250px; gap: 16px; }
  .catalog-operation { padding-left: 16px; }
  .catalog-version-head, .catalog-version-row { grid-template-columns: minmax(120px, 1fr) 104px 32px 44px; }
  .catalog-version-head > span:last-child, .catalog-version-row > time { display: none; }
}
@media (max-width: 850px) {
  .catalog-merge-workspace { grid-template-columns: minmax(0, 1fr); gap: 20px; }
  .catalog-operation { border-left: 0; border-top: 1px solid var(--line); padding: 18px 0 0; }
  .catalog-selection-summary { grid-template-columns: 1fr 1fr; }
  .catalog-selected-details ul { max-height: 130px; }
  .catalog-preview-summary { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .catalog-preview-summary > div { flex-direction: column; align-items: flex-start; gap: 6px; }
}
@media (max-width: 600px) {
  .catalog-active-summary { grid-template-columns: minmax(0, 1fr) 72px; }
  .catalog-active-summary > div { padding: 12px 0; border: 0; }
  .catalog-active-summary > div:nth-child(2) { grid-column: 1; border-top: 1px solid var(--line); }
  .catalog-active-summary .catalog-active-count { grid-column: 2; grid-row: 1 / 3; padding-left: 12px; align-self: center; }
  .catalog-active-summary code { font-size: 11px; white-space: normal; overflow-wrap: anywhere; }
  .catalog-selection-toolbar { grid-template-columns: minmax(0, 1fr); gap: 10px; }
  .catalog-version-head { display: none; }
  .catalog-version-row { grid-template-columns: minmax(0, 1fr) auto; gap: 10px 12px; min-height: 100px; padding: 12px 6px; }
  .catalog-version-name { grid-column: 1 / -1; align-items: flex-start; }
  .catalog-version-name input { margin-top: 2px; }
  .catalog-version-name code { white-space: normal; overflow-wrap: anywhere; }
  .catalog-status { grid-column: 1 / -1; margin-left: 26px; }
  .catalog-number { margin-left: 26px; font-size: 11px; }
  .catalog-number small { display: inline; margin-right: 6px; color: var(--muted); }
  .catalog-number + .catalog-number { margin-left: 0; }
  .catalog-conflict-group > header { align-items: flex-start; flex-direction: column; }
  .catalog-context-source, .catalog-context-source:first-child { padding: 14px 0; border-left: 0; border-bottom: 1px solid var(--line); }
  .catalog-context-source:last-child { border-bottom: 0; }
  .catalog-source-row { grid-template-columns: minmax(0, 1fr) auto; gap: 6px 12px; }
  .catalog-source-row > code { grid-column: 1 / -1; }
  .catalog-source-row > span { grid-column: 2; grid-row: 1; }
  .catalog-source-row > code:last-child { white-space: normal; }
}
</style>
