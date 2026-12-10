<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { Ban, Check, CheckCheck, RefreshCw, Search, X } from 'lucide-vue-next'
import ActionDialog from '../components/ActionDialog.vue'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import ResourceState from '../components/ResourceState.vue'
import StatusBadge from '../components/StatusBadge.vue'
import CatalogMergePanel from '../components/CatalogMergePanel.vue'
import CatalogPublicationProgress from '../components/CatalogPublicationProgress.vue'
import { displayLabel, formatDate } from '../api/client'
import { governanceApi } from '../api/governance'
import { useNotifications } from '../composables/useNotifications'
import { aliasPublicationLabel, casePreparationRunning, catalogPublicationStatus, createCaseProgressPoller, createPublicationResubmission, defaultCatalogSelection, issuePublicationWithRecovery, prepareCasesWithRecovery, preserveCatalogSelection } from './catalogPublication.js'
import { aliasBatchAllowed, executeAliasBatch } from './aliasBatch.js'
import { isOwnCanonicalLabel } from './aliasGrouping.js'
import { useTaskPage } from '../composables/useTaskPage.js'
import { defaultGovernancePublication } from './catalogPublication.js'

const emit = defineEmits(['navigate'])
const notices = useNotifications()
const directoryView = ref('current')
const publication = reactive({ overview: null, records: [], current: null, busy: false, error: '', recordsError: '', casePreparing: false, progressWarning: '' })
const publicationOptions = reactive(defaultGovernancePublication(null))
let publicationOptionsInitialized = false
function selectedPublicationId() { try { return sessionStorage.getItem('catalog-publication-selected') || '' } catch { return '' } }
const task = useTaskPage('semantics', () => ({
  available: ['labels', 'aliases', 'prepare', ...(publication.current && ['index_ready', 'case_index_ready'].includes(publication.current.status) ? ['validation'] : []), ...(publication.current?.stages?.catalog_issue || publication.current?.stages?.memory_issue ? ['validation'] : []), ...(['waiting_switch', 'rolled_back', 'active', 'completed'].includes(publication.current?.status) ? ['activate'] : [])],
  refs: { publicationId: publication.current?.publication_id || selectedPublicationId() || null },
  blocked: !publication.current && !publication.records.length ? '发布流程尚无可读取记录；请先批准字段候选并创建受控快照。' : '准备索引、发布前检查和正式切换分别执行；日常治理不要求 Gold，准确性评估保留独立入口。',
}), refs => refs.publicationId ? readPublication(refs.publicationId) : undefined)
const casePreparing = computed(() => publication.casePreparing || casePreparationRunning(publication.current))
const caseProgress = createCaseProgressPoller(governanceApi, saved => {
  publication.current = saved
  publication.progressWarning = ''
}, () => { publication.progressWarning = '暂未读到最新状态，正在重新读取；保留当前进度。' })
watch(() => casePreparing.value ? publication.current?.publication_id : null, id => {
  if (id) caseProgress.start(id)
  else { caseProgress.stop(); publication.progressWarning = '' }
})
watch(() => publication.current?.publication_id, id => {
  if (id) { try { sessionStorage.setItem('catalog-publication-selected', id) } catch { /* 存储不可用时仍可手动选择。 */ } }
})
const recoveryPreview = ref(null)
const resubmissionBody = createPublicationResubmission()
const impact = reactive({ open: false, value: null, busy: false, error: '' })

const filter = ref('pending')
const pathDraft = ref('')
const pathFilter = ref('')
const fieldOptions = ref([])
const operationMessage = ref('')
const state = reactive({ payload: null, loading: false, error: '', cursor: null, history: [] })
const action = reactive({ open: false, type: '', item: null, busy: false })
const selectedAliases = ref(new Set())
const batch = reactive({ open: false, type: 'approve', items: [], busy: false, results: [] })
let pageActive = true
const visibleAliases = computed(() => (state.payload?.alias_candidates || []).filter(
  item => !isOwnCanonicalLabel(item, state.payload?.definitions || []),
))
const selectableAliases = computed(() => visibleAliases.value.filter(item => aliasBatchAllowed(item, 'reject')))
const selectedCandidates = computed(() => selectableAliases.value.filter(item => selectedAliases.value.has(item.alias_id)))
const allAliasesSelected = computed(() => selectableAliases.value.length > 0 && selectableAliases.value.every(item => selectedAliases.value.has(item.alias_id)))
const selectedApprovable = computed(() => selectedCandidates.value.filter(item => aliasBatchAllowed(item, 'approve')))
function toggleAlias(id, checked) {
  const ids = new Set(selectedAliases.value)
  checked ? ids.add(id) : ids.delete(id)
  selectedAliases.value = ids
}
function toggleAllAliases(checked) { selectedAliases.value = new Set(checked ? selectableAliases.value.map(item => item.alias_id) : []) }
function openBatch(type) {
  if (action.busy || batch.busy || state.loading) return
  batch.type = type
  batch.items = selectedCandidates.value.filter(item => aliasBatchAllowed(item, type)).map(item => ({ ...item }))
  batch.open = batch.items.length > 0
}
async function decideBatch(reason) {
  if (batch.busy || !batch.items.length) return
  batch.busy = true
  batch.results = []
  try {
    await executeAliasBatch(batch.items, batch.type, reason, governanceApi.decideAlias,
      result => { batch.results.push(result) }, () => pageActive)
    batch.open = false
    if (!pageActive) return
    await load()
    await loadCatalogs()
  } finally { batch.busy = false }
}
const catalogs = reactive({ versions: [], selected: [], preview: null, draft: null, reason: '', busy: false, loading: false, error: '' })
watch(() => [publicationOptions.validation_mode, publicationOptions.release_scope], () => {
  if (publicationOptions.validation_mode === 'accuracy') publicationOptions.release_scope = 'paired'
  catalogs.preview = null; catalogs.draft = null
})
const activeCatalog = computed(() => catalogs.versions.find(item => item.is_active && item.is_valid))
const unavailableCatalogSelection = computed(() => catalogs.selected.filter(version => !catalogs.versions.some(item => item.catalog_version === version && item.is_valid)))
const canPreviewCatalogs = computed(() => !catalogs.busy && !catalogs.loading
  && catalogs.selected.some(version => catalogs.versions.some(item => item.catalog_version === version
    && (['pending', 'partial', 'unknown'].includes(catalogPublicationStatus(item))
      || (item.is_active && publicationOptions.validation_mode === 'governance'
        && publicationOptions.release_scope === 'paired'
        && !publication.overview?.released_binding?.index_version)))))
watch(() => [...catalogs.selected], () => { catalogs.preview = null; catalogs.draft = null })
function toggleCatalogVersion(version, selected) {
  catalogs.selected = selected
    ? [...new Set([...catalogs.selected, version])]
    : catalogs.selected.filter(item => item !== version)
}
function inspectApprovedSources(fieldPath) {
  filter.value = 'approved'
  pathDraft.value = fieldPath
  applySearch()
  document.querySelector('.toolbar')?.scrollIntoView({ behavior: 'smooth' })
}
let catalogLoadGeneration = 0
let catalogSelectionInitialized = false
async function loadCatalogs() {
  const generation = ++catalogLoadGeneration
  catalogs.loading = true
  catalogs.error = ''
  try {
    const versions = await governanceApi.catalogVersions()
    if (generation !== catalogLoadGeneration) return
    catalogs.versions = versions
    catalogs.selected = catalogSelectionInitialized
      ? preserveCatalogSelection(versions, catalogs.selected) : defaultCatalogSelection(versions)
    catalogSelectionInitialized = true
  } catch (error) { if (generation === catalogLoadGeneration) catalogs.error = error.message }
  finally { if (generation === catalogLoadGeneration) catalogs.loading = false }
}
async function previewCatalogs() {
  if (!canPreviewCatalogs.value) return
  const selected = [...catalogs.selected]
  const options = { ...publicationOptions }
  catalogs.busy = true
  catalogs.error = ''
  catalogs.preview = null
  try {
    const preview = await governanceApi.previewCatalogPublication(selected.filter(version => version !== activeCatalog.value?.catalog_version), options)
    if (JSON.stringify(selected) !== JSON.stringify(catalogs.selected) || JSON.stringify(options) !== JSON.stringify(publicationOptions)) {
      catalogs.error = '来源目录选择已变化，请重新预览。'
      return
    }
    catalogs.preview = preview
  }
  catch (error) { catalogs.error = error.message }
  finally { catalogs.busy = false }
}
async function createCatalogDraft() {
  if (!catalogs.preview || catalogs.preview.conflicts.length || !catalogs.reason.trim()) return
  if (!window.confirm(`确认固定发布快照：新增 ${catalogs.preview.added.length} 条，保留 ${catalogs.preview.retained.length} 条规则？本操作不发送模型或激活。`)) return
  catalogs.busy = true
  catalogs.error = ''
  try {
    const draft = await governanceApi.createCatalogPublication({
      source_versions: catalogs.preview.source_versions,
      expected_digest: catalogs.preview.digest,
      reason: catalogs.reason.trim(),
      validation_mode: publicationOptions.validation_mode,
      release_scope: publicationOptions.release_scope,
    })
    await loadCatalogs()
    catalogs.draft = draft
    publication.current = draft
    directoryView.value = 'progress'
    await loadPublicationRecords()
    notices.success('发布快照已固定', publicationOptions.validation_mode === 'governance' ? '准备索引、治理检查和正式切换分别留痕，不要求 Gold。' : '准确性验收、费用确认和正式切换分别留痕。')
  } catch (error) {
    catalogs.error = error.message
    if (error.status === 409) { catalogs.preview = null; await loadCatalogs() }
  }
  finally { catalogs.busy = false }
}
async function loadPublicationRecords() {
  publication.recordsError = ''
  const results = await Promise.allSettled([
    governanceApi.catalogPublicationOverview().then(value => {
      publication.overview = value
      if (!publicationOptionsInitialized) { Object.assign(publicationOptions, defaultGovernancePublication(value)); publicationOptionsInitialized = true }
    }),
    governanceApi.catalogPublications().then(value => { publication.records = value }),
  ])
  publication.recordsError = results.filter(item => item.status === 'rejected')
    .map(item => item.reason.message).join('；')
  if (!publication.current && !publication.busy && typeof sessionStorage !== 'undefined') {
    let selected
    try { selected = sessionStorage.getItem('catalog-publication-selected') } catch { return }
    if (publication.records.some(item => item.publication_id === selected)) {
      await readPublication(selected)
      directoryView.value = 'progress'
    }
  }
}
async function refreshPublication() {
  const id = publication.current?.publication_id
  await loadPublicationRecords()
  if (id && publication.current?.publication_id === id) await readPublication(id)
}
async function publicationAction(action, body) {
  if (publication.busy || !publication.current) return
  publication.busy = true
  publication.error = ''
  const id = publication.current.publication_id
  if (action === 'cases') publication.casePreparing = true
  try {
    if (action === 'preview-recovery') {
      recoveryPreview.value = await governanceApi.previewCaseProjectionRecovery(id, body)
      return
    }
    const handlers = {
      prepare: governanceApi.prepareCatalogPublication, project: governanceApi.projectCatalogPublication,
      validation: governanceApi.previewPublicationValidation, cost: governanceApi.confirmPublicationCost,
      attach: governanceApi.attachPublicationAcceptance, activate: governanceApi.activateCatalogPublication,
      issue: (id, body) => issuePublicationWithRecovery(id, body, governanceApi), cases: id => prepareCasesWithRecovery(id, governanceApi),
      'project-cases': governanceApi.projectPublicationCases, recover: governanceApi.recoverCatalogPublication,
      'recover-cases': governanceApi.recoverCaseProjections,
      resubmit: governanceApi.confirmPublicationCost,
      'governance-check': governanceApi.checkCatalogGovernance,
    }
    if (action === 'resubmit') body = resubmissionBody(publication.current, body.reason)
    publication.current = await handlers[action](id, body)
    recoveryPreview.value = null
    task.saved()
    await loadPublicationRecords()
  } catch (error) { publication.error = error.message }
  finally { publication.busy = false; if (action === 'cases') publication.casePreparing = false }
}
async function readPublication(id) {
  if (publication.busy) return
  publication.busy = true
  publication.error = ''
  try { publication.current = await governanceApi.catalogPublication(id); directoryView.value = 'progress'; recoveryPreview.value = null }
  catch (error) {
    publication.current = null
    recoveryPreview.value = null
    publication.error = `发布详情读取失败，请重新选择记录。${error.message}`
  }
  finally { publication.busy = false }
}
async function previewLatestPublication() {
  if (publication.busy || catalogs.busy) return
  publication.busy = true
  publication.error = ''
  try {
    const preview = await governanceApi.previewLatestCatalogPublication({ ...publicationOptions })
    catalogs.selected = [...preview.source_versions]
    await nextTick()
    catalogs.preview = preview
    catalogs.draft = null
    directoryView.value = 'pending'
  } catch (error) { publication.error = error.message }
  finally { publication.busy = false }
}
async function inspectCatalog(item) {
  impact.error = ''
  impact.busy = true
  try { impact.value = await governanceApi.catalogImpact(item.catalog_version); impact.open = true }
  catch (error) { catalogs.error = error.message }
  finally { impact.busy = false }
}
async function discardCatalog(reason) {
  if (impact.busy || !impact.value) return
  impact.busy = true
  try {
    await governanceApi.discardCatalog(impact.value.catalog_version, { expected_digest: impact.value.digest, reason })
    impact.open = false
    await loadCatalogs()
  } catch (error) { impact.error = error.message }
  finally { impact.busy = false }
}
function catalogNavigate(target) {
  if (target === 'publication-progress') directoryView.value = 'progress'
  else emit('navigate', target)
}
let loadController = null
async function load(reset = false) {
  if (batch.busy && batch.open) return
  selectedAliases.value = new Set()
  loadController?.abort()
  if (reset) { state.cursor = null; state.history = [] }
  const controller = new AbortController()
  loadController = controller
  state.loading = true
  state.error = ''
  try {
    const payload = await governanceApi.fieldSemantics(
      { alias_status: filter.value === 'all' ? undefined : filter.value, canonical_field_path: pathFilter.value, limit: 50, cursor: state.cursor },
      { signal: controller.signal },
    )
    if (loadController === controller) {
      state.payload = payload
      if (!pathFilter.value) fieldOptions.value = payload.definitions.map(
        ({ canonical_field_path, display_name }) => ({ canonical_field_path, display_name }),
      )
    }
  } catch (error) {
    if (!controller.signal.aborted) state.error = error.message
  } finally {
    if (loadController === controller) {
      loadController = null
      state.loading = false
    }
  }
}
function applySearch() { pathFilter.value = pathDraft.value.trim(); load(true) }
function clearSearch() { pathDraft.value = ''; applySearch() }
async function next() { if (!state.payload?.next_cursor) return; state.history.push(state.cursor); state.cursor = state.payload.next_cursor; await load() }
async function previous() { if (!state.history.length) return; state.cursor = state.history.pop() ?? null; await load() }
function openAction(type, item) { if (!batch.busy && !action.busy) Object.assign(action, { open: true, type, item }) }
function conflictMessage(error) {
  if (error.aliasConflict === 'already_exists') return '该同义字段已存在，无需重复审批。'
  if (error.aliasConflict === 'unresolved_mapping') return '该标签存在未解决的字段映射冲突，请先治理冲突。'
  if (error.aliasConflict === 'canonical_collision') return '该标签与标准字段名称冲突，不能批准。'
  if (error.aliasConflict === 'stale_revision') return '候选修订号已变化，请核对最新状态后重试。'
  if (error.aliasConflict === 'wrong_status') return '候选状态已变化，当前不能执行此决定。'
  if (error.aliasConflict === 'schema_mismatch') return '候选所属数据结构版本与当前版本不一致。'
  if (error.aliasConflict === 'catalog_conflict') return '该标签与已审批目录中的其他字段映射冲突，请先治理冲突。'
  if (error.aliasConflict === 'catalog_unavailable') return '当前字段目录不可用于审批，请核对目录状态。'
  if (error.aliasConflict === 'catalog_persistence') return '目录草稿或别名写入未完成，候选仍待审批；请用技术关联标识排查，勿反复提交。'
  return '审批条件或候选状态不满足，请核对最新记录及技术关联标识。'
}
async function decide(reason) {
  action.busy = true
  try {
    const result = await governanceApi.decideAlias(
      action.item.alias_id,
      action.type,
      reason,
      action.item.revision,
    )
    operationMessage.value = result.trace_id
      ? `别名治理决定已保存，技术关联标识：${result.trace_id}`
      : '别名治理决定已保存；该历史重放未采集技术关联标识'
    const decisionText = { approve: '已批准', reject: '已拒绝', disable: '已禁用' }
    notices.success(`字段别名${decisionText[action.type]}`, action.type === 'approve'
      ? '已生成未激活的目录版本；请准备语义投影、完成所选发布检查并确认切换。'
      : action.type === 'reject' ? '候选已拒绝，不会进入字段语义索引。' : '派生索引将按治理流程失效。')
    action.open = false
    await load()
    await loadCatalogs()
    if (state.error) {
      notices.warning('操作已保存，但最新状态未读取', '请只重新读取别名列表，不要重复提交治理决定。', {
        actionLabel: '重新读取',
        onAction: () => load(true),
      })
    }
  } catch (error) {
    action.open = false
    if (error.status === 409) {
      const detail = `${conflictMessage(error)}${error.traceId ? ` 技术关联标识：${error.traceId}` : ''}`
      action.item = null
      await load(true)
      if (state.error) {
        notices.error('决定未保存，最新状态读取失败', detail, { duration: 0 })
      } else {
        notices.warning('决定未保存', detail)
      }
    } else {
      state.error = error.message
      notices.error('别名治理未完成', error.recovery ? `${error.message}。${error.recovery}` : '操作未完成，请稍后重试。')
    }
  } finally {
    action.busy = false
  }
}
onMounted(() => {
  load(true); loadCatalogs(); loadPublicationRecords()
  watch(() => [task.guided.value, task.step.value], () => {
    if (!task.guided.value) return
    directoryView.value = task.step.value === 'aliases' ? 'current' : task.step.value === 'prepare' && !publication.current ? 'pending' : 'progress'
  }, { immediate: true })
})
onBeforeUnmount(() => { pageActive = false; caseProgress.stop(); loadController?.abort(); catalogLoadGeneration++ })
</script>

<template>
  <div>
    <PageHeader eyebrow="字段治理" title="字段目录" description="选择批准的同义名来源，准备目录和索引，通过治理检查后确认发布。Gold 用于独立的准确性评估。"><button class="secondary-btn" :disabled="batch.busy || action.busy" @click="load(true)"><RefreshCw :size="16" />刷新字段</button></PageHeader>
    <nav class="directory-tabs" aria-label="字段目录视图"><button v-for="tab in [{ id: 'current', label: '正式使用' }, { id: 'pending', label: '待发布变更' }, { id: 'progress', label: '发布进度' }, { id: 'history', label: '历史及失效版本' }]" :key="tab.id" :aria-current="directoryView === tab.id ? 'page' : undefined" @click="directoryView = tab.id">{{ tab.label }}</button></nav>
    <section v-if="directoryView === 'current'" class="release-summary">
      <h2>正式发布绑定</h2>
      <p v-if="publication.recordsError || !publication.overview" class="alert warning">{{ publication.recordsError || publication.error || '正在核验正式发布绑定' }}</p>
      <template v-else>
        <p :class="publication.overview.release_status === 'consistent' ? 'context-note' : 'alert warning'">{{ { consistent: '本 API 已核验活动目录、字段索引与正式发布绑定一致', mismatch: '发布组合不一致', check_failed: '正式发布核验失败，不能视为已生效', not_published: '尚未配置正式发布引用' }[publication.overview.release_status] }}</p>
        <dl>
          <div><dt>活动目录</dt><dd><code>{{ publication.overview.active_catalog_version || '无' }}</code></dd></div>
          <div><dt>活动字段索引</dt><dd><code>{{ publication.overview.active_index_version || '无' }}</code></dd></div>
          <div><dt>正式发布引用</dt><dd><code>{{ publication.overview.release_reference?.object_id || '无' }}</code></dd></div>
        </dl>
      </template>
    </section>
    <p v-if="directoryView !== 'current' && publication.recordsError" class="alert warning" role="alert">{{ publication.recordsError }}</p>
    <section v-if="directoryView === 'pending'" class="surface">
      <h2>选择发布方式</h2>
      <div class="toolbar">
        <label>发布方式<select v-model="publicationOptions.validation_mode" :disabled="publication.busy || catalogs.busy"><option value="governance">日常治理发布（不要求 Gold）</option><option value="accuracy">准确性评估发布（原流程）</option></select></label>
        <label>发布范围<select v-model="publicationOptions.release_scope" :disabled="publication.busy || catalogs.busy || publicationOptions.validation_mode === 'accuracy'"><option value="field_only" :disabled="!!publication.overview?.released_binding?.index_version">仅字段语义（案例记忆不启用）</option><option value="paired">字段与案例组合</option></select></label>
      </div>
      <p class="context-note">日常治理检查核对批准来源、冲突、版本与投影，不声明准确率通过。已有案例记忆时不能通过字段先行隐式关闭。</p>
    </section>
    <CatalogMergePanel v-if="['pending','history'].includes(directoryView)" :catalogs="catalogs" :active-catalog="activeCatalog" :overview="publication.overview" :can-preview="canPreviewCatalogs" :history-only="directoryView === 'history'" @refresh="loadCatalogs" @preview="previewCatalogs" @create="createCatalogDraft" @toggle-version="toggleCatalogVersion" @update-reason="catalogs.reason = $event" @navigate="catalogNavigate" @inspect="inspectApprovedSources" @impact="inspectCatalog" />
    <p v-if="directoryView === 'pending' && unavailableCatalogSelection.length" class="alert warning">原选择中有 {{ unavailableCatalogSelection.length }} 个目录已失效或不可读取；已保留选择，请核对后移除并重新预览。<button class="secondary-btn" @click="catalogs.selected = catalogs.selected.filter(version => !unavailableCatalogSelection.includes(version))"><X :size="15" />移除不可用选择</button></p>
      <CatalogPublicationProgress v-if="directoryView === 'progress'" :current="publication.current" :records="publication.records" :busy="publication.busy || casePreparing" :preparing-cases="casePreparing" :progress-warning="publication.progressWarning" :error="publication.error" :fields="fieldOptions" :recovery-preview="recoveryPreview" @new-request="previewLatestPublication" @preview-recovery="publicationAction('preview-recovery', $event)" @recover-cases="publicationAction('recover-cases', $event)" @read="readPublication" @prepare="publicationAction('prepare')" @project="publicationAction('project')" @validation="publicationAction('validation', $event)" @confirm-cost="publicationAction('cost', $event)" @resubmit="publicationAction('resubmit', $event)" @attach="publicationAction('attach', $event)" @activate="publicationAction('activate')" @refresh="refreshPublication" @issue="publicationAction('issue', $event)" @cases="publicationAction('cases')" @project-cases="publicationAction('project-cases')" @recover="publicationAction('recover')" @governance-check="publicationAction('governance-check', $event)" />
    <div v-show="['current','pending'].includes(directoryView)">
    <div v-if="operationMessage" class="alert neutral"><span>{{ operationMessage }}</span></div>
    <section class="toolbar"><label>候选状态<select v-model="filter" @change="load(true)"><option value="all">全部状态</option><option v-for="item in ['pending','approved','rejected','suspended','invalidated']" :key="item" :value="item">{{ displayLabel(item, 'alias_status') }}</option></select></label><form class="admission-run-filter" @submit.prevent="applySearch"><label>标准字段路径<select v-model="pathDraft"><option value="">全部字段</option><option v-for="item in fieldOptions" :key="item.canonical_field_path" :value="item.canonical_field_path">{{ item.display_name }} · {{ item.canonical_field_path }}</option></select></label><button class="secondary-btn" type="submit"><Search :size="15" />查询</button><button v-if="pathFilter" class="icon-btn" type="button" title="清除筛选" @click="clearSearch"><X :size="17" /></button></form></section>
    <ResourceState :loading="state.loading" :error="state.error" :empty="!state.payload" @retry="load">
      <div v-if="state.payload" class="semantics-grid">
        <section class="surface field-definitions"><header class="section-head"><div><span>标准字段定义</span><h2>当前字段目录</h2></div><b>{{ state.payload.definitions.length }}</b></header>
          <div class="definition-list"><details v-for="item in state.payload.definitions" :key="`${item.catalog_version}-${item.canonical_field_path}`" class="field-definition">
            <summary><strong>{{ item.display_name }}</strong><span>{{ item.aliases.length }} 个别名</span><code>{{ item.canonical_field_path }}</code></summary>
            <p>{{ item.description }}</p><div class="tag-row"><span>{{ displayLabel(item.value_type, 'value_type') }}</span><span>Schema {{ item.schema_version }}</span><StatusBadge :value="item.is_valid ? 'completed' : 'invalidated'" /></div>
            <dl><div><dt>已审批别名</dt><dd>{{ item.aliases.map(alias => alias.alias_text).join('、') || '无' }}</dd></div><div><dt>负向别名</dt><dd>{{ item.negative_aliases.map(alias => alias.alias_text).join('、') || '无' }}</dd></div><div><dt>上下文锚点</dt><dd>{{ item.context_anchors.map(anchor => anchor.text).join('、') || '无' }}</dd></div><div><dt>目录版本</dt><dd><code>{{ item.catalog_version }}</code></dd></div></dl>
          </details></div>
        </section>
        <section class="surface alias-candidates"><header class="section-head"><div><span>租户别名候选</span><h2>待治理别名</h2></div><b>{{ visibleAliases.length }}</b></header>
          <div class="alias-batch-toolbar"><label><input type="checkbox" :checked="allAliasesSelected" :disabled="batch.busy || action.busy || !selectableAliases.length" @change="toggleAllAliases($event.target.checked)" />本页待审批全选</label><span>已选 {{ selectedCandidates.length }}</span>
            <button class="secondary-btn" :disabled="!selectedApprovable.length || batch.busy || action.busy" @click="openBatch('approve')"><CheckCheck :size="16" />批量同意 {{ selectedApprovable.length || '' }}</button>
            <button class="secondary-btn danger-text" :disabled="!selectedCandidates.length || batch.busy || action.busy" @click="openBatch('reject')"><Ban :size="16" />批量拒绝</button>
          </div>
          <p v-if="selectedCandidates.length > selectedApprovable.length" class="context-note">{{ selectedCandidates.length - selectedApprovable.length }} 条与标准字段重名，仅可纳入批量拒绝。</p>
          <details v-if="batch.results.length" class="alias-batch-results" open><summary>本次结果：已保存 {{ batch.results.filter(row => row.status === 'saved').length }} / {{ batch.items.length }}</summary>
            <p v-for="row in batch.results" :key="row.item.alias_id"><strong>{{ row.item.alias_text }}</strong> → {{ row.item.canonical_field_path }} · {{ { saved:'已保存', failed:'失败', skipped:'未提交', unconfirmed:'结果未确认', not_sent:'未发送' }[row.status] }}：{{ row.message }}<span v-if="row.traceId"> · Trace {{ row.traceId }}</span></p>
          </details>
          <div class="record-list"><article v-for="item in visibleAliases" :key="item.alias_id" class="alias-candidate-row" :class="{ 'is-selected': selectedAliases.has(item.alias_id) }">
            <header><label class="candidate-choice"><input type="checkbox" :checked="selectedAliases.has(item.alias_id)" :disabled="!aliasBatchAllowed(item, 'reject') || batch.busy || action.busy" :aria-label="`选择 ${item.alias_text} ${item.canonical_field_path}`" @change="toggleAlias(item.alias_id, $event.target.checked)" /><strong>{{ item.alias_text }}</strong></label><StatusBadge :value="item.status" /></header>
            <p class="candidate-target"><code>{{ item.canonical_field_path }}</code><span>修订 {{ item.revision }} · {{ formatDate(item.updated_at) }}</span></p>
            <p v-if="item.status === 'approved'" class="context-note">{{ aliasPublicationLabel(item, catalogs.versions, publication.overview) }}<span v-if="aliasPublicationLabel(item, catalogs.versions, publication.overview) === '已纳入正式使用目录'"> · {{ publication.overview.active_catalog_version }}</span></p>
            <div class="candidate-metrics"><span>申请 <b>{{ item.application_count }}</b></span><span>文档 <b>{{ item.support.distinct_documents }}</b></span><span>审核人 <b>{{ item.support.distinct_reviewers }}</b></span></div>
            <p v-if="item.status === 'pending' && item.canonical_collision" class="context-note">与标准字段名称重合，不能批准为别名。</p>
            <p v-if="item.conflict_ids?.length" class="context-note">{{ item.conflict_ids.length }} 条冲突引用；批准时由后端核验是否仍未解决。</p>
            <details class="candidate-details"><summary>上下文、来源统计与治理版本</summary><p v-if="item.context_anchors === undefined">当前响应未提供上下文，请查看来源治理记录。</p><p v-else-if="!item.context_anchors.length">无额外上下文约束</p><ul v-else><li v-for="anchor in item.context_anchors" :key="anchor.anchor_id">{{ anchor.text }} · {{ anchor.relation }} · {{ anchor.is_negative ? '负向' : '正向' }} · 距离 {{ anchor.max_distance ?? '无固定限制' }}</li></ul><p>策略 {{ item.policy_version }} · 支持窗口 {{ formatDate(item.support.window_started_at) }} 至 {{ formatDate(item.support.window_ended_at) }}</p><p>候选 ID：<code>{{ item.alias_id }}</code></p><p v-if="item.review_reason">治理原因：{{ item.review_reason }}</p></details>
            <div v-if="['pending','approved'].includes(item.status)" class="button-row"><button v-if="item.status === 'approved'" class="secondary-btn danger-text" :disabled="batch.busy || action.busy" @click="openAction('disable', item)">禁用</button><template v-if="item.status === 'pending'"><button class="secondary-btn danger-text" :disabled="batch.busy || action.busy" @click="openAction('reject', item)"><Ban :size="15" />拒绝</button><button class="primary-btn" :disabled="batch.busy || action.busy || !aliasBatchAllowed(item, 'approve')" @click="openAction('approve', item)"><Check :size="15" />同意</button></template></div>
          </article><p v-if="!visibleAliases.length" class="empty-row">当前无候选</p></div>
        </section>
      </div>
      <PaginationBar v-if="state.payload" :count="visibleAliases.length" :can-previous="state.history.length > 0" :can-next="Boolean(state.payload.next_cursor)" @previous="previous" @next="next" />
    </ResourceState>
    </div>
    <ActionDialog :open="impact.open" :busy="impact.busy" :blocked="Boolean(impact.value && (!impact.value.is_valid || impact.value.is_active || impact.value.was_published || impact.value.indexes.length))" title="未发布目录作废影响" confirm-label="确认作废未引用草稿" danger @close="impact.open = false" @confirm="discardCatalog"><template v-if="impact.value"><p><code>{{ impact.value.catalog_version }}</code></p><p>历史发布：{{ impact.value.was_published ? '是，必须保留' : '否' }}；关联索引 {{ impact.value.indexes.length }} 个。</p><p v-if="impact.value.is_active || impact.value.was_published || impact.value.indexes.length" class="alert warning">存在活动、历史发布或索引引用，不能通过此入口作废。</p><p v-if="impact.error" class="alert error">{{ impact.error }}</p></template></ActionDialog>
    <ActionDialog :open="action.open" :busy="action.busy" :danger="action.type !== 'approve'" :revision="action.item?.revision ?? null" :title="`${{ approve: '同意', reject: '拒绝', disable: '禁用' }[action.type] || '治理'}租户别名`" confirm-label="提交决定" @close="action.open = false" @confirm="decide" />
    <ActionDialog :open="batch.open" :busy="batch.busy" :danger="batch.type === 'reject'" :title="`批量${batch.type === 'approve' ? '同意' : '拒绝'} ${batch.items.length} 条租户别名`" confirm-label="确认并逐条提交" @close="batch.open = false" @confirm="decideBatch">
      <p>同一原因应用到清单内每条候选；结果未确认时停止后续提交，请先刷新核对。</p>
      <ul class="batch-confirm-items"><li v-for="item in batch.items" :key="item.alias_id">{{ item.alias_text }} → {{ item.canonical_field_path }} · 修订 {{ item.revision }}</li></ul>
    </ActionDialog>
  </div>
</template>

<style scoped>
.directory-tabs { display: flex; gap: 16px; overflow-x: auto; margin-bottom: 24px; border-bottom: 1px solid var(--line); }
.directory-tabs button { background: transparent; border: 0; border-bottom: 2px solid transparent; border-radius: 0; white-space: nowrap; padding: 12px 4px; color: var(--muted); }
.directory-tabs button[aria-current] { color: var(--text); border-bottom-color: var(--cyan); }
.release-summary { padding-bottom: 20px; border-bottom: 1px solid var(--line); margin-bottom: 20px; }.release-summary h2 { font-size: 18px; }.release-summary dd { margin: 6px 0 16px; overflow-wrap: anywhere; }
.semantics-grid { grid-template-columns: minmax(260px,.65fr) minmax(0,1.35fr); }
.field-definition { padding: 12px 0; border-bottom: 1px solid var(--line); min-width: 0; }
.field-definition summary { cursor: pointer; display: grid; grid-template-columns: minmax(0,1fr) auto; gap: 6px; }
.field-definition summary span { font-size: 12px; color: var(--muted); }
.field-definition summary code { grid-column: 1 / -1; font-size: 12px; }
.field-definition p, .field-definition dd, .candidate-details, .alias-batch-results { font-size: 13px; overflow-wrap: anywhere; line-height: 1.6; }
.alias-batch-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 12px 0; border-bottom: 1px solid var(--line); }
.alias-batch-toolbar label, .candidate-choice { display: flex; align-items: center; gap: 8px; min-width: 0; }
.alias-batch-toolbar input, .candidate-choice input { width: 16px; height: 16px; flex-shrink: 0; }
.alias-candidate-row { border-radius: 0; }
.alias-candidate-row.is-selected { border-color: var(--cyan); }
.candidate-target { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; }
.candidate-target span { font-size: 12px; color: var(--muted); }
.candidate-metrics { display: flex; flex-wrap: wrap; gap: 18px; font-size: 13px; }
.candidate-metrics b { margin-left: 4px; }
.candidate-details { margin: 12px 0; }
.candidate-details summary, .alias-batch-results summary { cursor: pointer; color: var(--cyan); }
.alias-batch-results { max-height: 320px; overflow: auto; padding: 12px 0; }
.batch-confirm-items { max-height: 220px; overflow: auto; padding-left: 20px; font-size: 13px; overflow-wrap: anywhere; }
@media(max-width:1000px) { .semantics-grid { grid-template-columns: minmax(0,1fr); } }
@media(max-width:600px) { .alias-batch-toolbar { align-items: stretch; } .alias-batch-toolbar label { flex-basis: 100%; } .candidate-choice strong, .candidate-target code { overflow-wrap: anywhere; } }
</style>
