<script setup>
import { computed, onActivated, onDeactivated, onMounted, reactive, ref } from 'vue'
import {
  BookOpenCheck,
  CheckCircle2,
  Database,
  Play,
  RefreshCw,
  RotateCcw,
} from 'lucide-vue-next'
import ActionDialog from '../components/ActionDialog.vue'
import CatalogAccuracyValidation from '../components/CatalogAccuracyValidation.vue'
import PageHeader from '../components/PageHeader.vue'
import ResourceState from '../components/ResourceState.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { displayLabel, errorFeedback, formatDate, formatScore } from '../api/client'
import { governanceApi } from '../api/governance'
import { useNotifications } from '../composables/useNotifications'
import { sourceReason } from './sourceDiagnostics.js'
import { semanticActivationProblems } from './semanticActivation.js'
import { useTaskPage } from '../composables/useTaskPage.js'

const notices = useNotifications()
const emit = defineEmits(['navigate'])

const mode = ref('examples')
const caseVersion = ref('')
const semanticVersion = ref('')
const caseVersions = ref([])
const semanticVersions = ref([])
const isActiveView = ref(true)
let caseRequestId = 0
let semanticRequestId = 0
let caseVersionsRequestId = 0
let semanticVersionsRequestId = 0
let caseHealthRequestId = 0
let semanticHealthRequestId = 0
onActivated(() => { isActiveView.value = true })
onDeactivated(() => {
  isActiveView.value = false
  caseRequestId++; semanticRequestId++
  caseVersionsRequestId++; semanticVersionsRequestId++
  caseHealthRequestId++; semanticHealthRequestId++
  caseState.loading = false; semanticState.loading = false
  caseHealth.loading = false; semanticHealth.loading = false
})
const semanticAcceptanceObjectId = ref('')
const memoryAcceptanceObjectId = ref('')
const memoryAcceptanceChecksum = ref('')
const memoryActivationBlocked = computed(() => !memoryAcceptanceObjectId.value.trim() ||
  memoryAcceptanceObjectId.value.trim().length > 128 ||
  !/^[a-f0-9]{64}$/.test(memoryAcceptanceChecksum.value.trim()))
const semanticAcceptanceChecksum = ref('')
const semanticActivationReason = ref('')
const catalogAccuracy = reactive({ runId: '', goldDocumentId: '', targets: '', error: '', busy: false })
const semanticActivationBlockers = computed(() => semanticActivationProblems(
  semanticAcceptanceObjectId.value, semanticAcceptanceChecksum.value, semanticActivationReason.value,
))
const task = useTaskPage('indexes', () => ({
  available: ['select', ...(caseState.index || semanticState.index ? ['health', 'action'] : []), ...(operation.message || operation.busy || caseState.index?.is_active || semanticState.index?.is_active ? ['result'] : [])],
  refs: { indexType: mode.value === 'semantics' ? 'semantic' : 'case', indexVersion: mode.value === 'semantics' ? semanticState.index?.index_version || null : caseState.index?.index_version || null },
  blocked: caseState.error || semanticState.error || '先选择索引类型和版本，再读取健康与投影状态。写操作只会沿用页面已有的确认步骤。',
}), async refs => {
  if (refs.indexType === 'semantic') mode.value = 'semantics'
  else if (refs.indexType === 'case') mode.value = 'examples'
  if (!refs.indexVersion) return
  if (refs.indexType === 'semantic') { mode.value = 'semantics'; semanticVersion.value = refs.indexVersion; await loadSemanticIndex() }
  else if (refs.indexType === 'case') { mode.value = 'examples'; caseVersion.value = refs.indexVersion; await loadCaseIndex() }
}, () => isActiveView.value)
function rememberIndexType(indexType) {
  try { sessionStorage.setItem('invoice-index-flow-type', indexType) } catch {}
  task.publish()
}
const publishIndexTask = () => task.publish()
const caseState = reactive({ index: null, loading: false, error: '' })
const caseHealth = reactive({ result: null, loading: false, error: '' })
const semanticState = reactive({ index: null, loading: false, error: '' })
const semanticHealth = reactive({ result: null, loading: false, error: '' })
const operation = reactive({ busy: false, message: '' })
const ocr = reactive({ metrics: null, error: '' })
const caseRebuild = reactive({
  configOpen: false,
  confirmOpen: false,
  busy: false,
  index_version: '',
  schema_version: '',
  dense_model_version: '',
  sparse_model_version: '',
  rerank_model_version: '',
  prompt_version: '',
})
const semanticRebuild = reactive({
  open: false,
  busy: false,
  index_version: '',
  schema_version: '',
  catalog_version: '',
  dense_model_version: '',
  sparse_model_version: '',
})

const caseCounts = computed(() => caseState.index?.projection_counts || {})
const semanticCounts = computed(() => {
  const index = semanticState.index
  if (!index) return {}
  return {
    pending: index.pending_count,
    processing: index.processing_count,
    indexed: index.indexed_count,
    failed: index.failed_count,
    invalidated: index.invalidated_count,
    total: index.pending_count + index.processing_count + index.indexed_count + index.failed_count + index.invalidated_count,
  }
})
const projectionStatuses = ['pending', 'processing', 'indexed', 'failed', 'invalidated', 'total']

function resetOperation() {
  operation.message = ''
}

async function loadCaseVersions({ readSelected = true } = {}) {
  const requestId = ++caseVersionsRequestId
  if (readSelected) { caseState.loading = true; caseState.error = '' }
  try {
    const versions = (await governanceApi.indexes()).versions
    if (requestId !== caseVersionsRequestId) return
    caseVersions.value = versions
    // 带版本链接由任务恢复读取详情；列表不另读，也不替换明确指定的版本。
    if (!readSelected) return
    if (!caseVersions.value.includes(caseVersion.value)) caseVersion.value = caseVersions.value[0] || ''
    if (caseVersion.value) await loadCaseIndex()
    else {
      caseState.index = null
      caseHealth.result = null
    }
  } catch (error) {
    if (requestId === caseVersionsRequestId) caseState.error = error.message
  } finally {
    if (readSelected && requestId === caseVersionsRequestId) caseState.loading = false
  }
}

async function loadSemanticVersions({ readSelected = true } = {}) {
  const requestId = ++semanticVersionsRequestId
  if (readSelected) { semanticState.loading = true; semanticState.error = '' }
  try {
    const versions = (await governanceApi.fieldSemanticIndexes()).versions
    if (requestId !== semanticVersionsRequestId) return
    semanticVersions.value = versions
    if (!readSelected) return
    if (!semanticVersions.value.includes(semanticVersion.value)) semanticVersion.value = semanticVersions.value[0] || ''
    if (semanticVersion.value) await loadSemanticIndex()
    else semanticState.index = null
  } catch (error) {
    if (requestId === semanticVersionsRequestId) semanticState.error = error.message
  } finally {
    if (readSelected && requestId === semanticVersionsRequestId) semanticState.loading = false
  }
}

const caseAccuracyOpen = ref(false)
const caseVerificationBusy = ref(false)

async function verifyCaseIndex() {
  const version = caseState.index?.index_version
  const requestId = caseRequestId
  if (!version || caseVerificationBusy.value) return
  caseVerificationBusy.value = true
  try {
    const result = await governanceApi.index(version)
    if (requestId === caseRequestId) caseState.index = result
  } catch (error) {
    if (requestId === caseRequestId) caseState.error = error.message
  } finally {
    caseVerificationBusy.value = false
  }
}

async function loadCaseIndex() {
  if (!caseVersion.value.trim()) {
    caseState.error = '请选择案例索引版本'
    return
  }
  const requestId = ++caseRequestId
  caseHealthRequestId++
  caseHealth.loading = false
  caseAccuracyOpen.value = false
  memoryAcceptanceObjectId.value = ''
  memoryAcceptanceChecksum.value = ''
  caseState.loading = true
  caseState.error = ''
  caseState.index = null
  caseHealth.result = null
  caseHealth.error = ''
  resetOperation()
  try {
    const index = await governanceApi.index(caseVersion.value.trim(), { summaryOnly: true })
    if (requestId === caseRequestId) {
      caseState.index = index
      task.publish()
    }
  } catch (error) {
    if (requestId === caseRequestId) caseState.error = error.message
  } finally {
    if (requestId === caseRequestId) caseState.loading = false
  }
}

async function loadCaseHealth(version = caseState.index?.index_version) {
  if (!version) return
  const requestId = ++caseHealthRequestId
  caseHealth.loading = true
  caseHealth.result = null
  caseHealth.error = ''
  try {
    const result = await governanceApi.exampleIndexHealth(version)
    if (requestId === caseHealthRequestId && caseState.index?.index_version === version) caseHealth.result = result
  } catch (error) {
    if (requestId === caseHealthRequestId && caseState.index?.index_version === version) caseHealth.error = error.message
  } finally {
    if (requestId === caseHealthRequestId) caseHealth.loading = false
  }
}

const caseHealthLabel = computed(() => ({
  manifest_matched: 'Milvus 清单与 PostgreSQL 一致',
  manifest_mismatch: 'Milvus 清单与 PostgreSQL 不一致',
  projection_incomplete: '投影尚未完成',
  projection_empty: '暂无可核对的案例投影',
  index_invalidated: '该索引版本已失效',
  integrity_verifier_unconfigured: '完整性检查未配置',
  integrity_check_failed: '健康检查未能完成',
})[caseHealth.result?.reason_code] || caseHealth.error || '尚未检查')
const caseHealthBadge = computed(() => {
  if (caseHealth.loading) return 'processing'
  if (caseHealth.result?.status === 'healthy') return 'passed'
  if (caseHealth.result?.status === 'not_ready') return 'waiting'
  return caseHealth.result || caseHealth.error ? 'error' : 'not_reported'
})

async function loadSemanticIndex() {
  if (!semanticVersion.value.trim()) {
    semanticState.error = '请选择字段语义索引版本'
    return
  }
  const requestId = ++semanticRequestId
  semanticHealthRequestId++
  semanticHealth.loading = false
  semanticState.loading = true
  semanticState.error = ''
  semanticState.index = null
  semanticHealth.result = null
  semanticHealth.error = ''
  semanticAcceptanceObjectId.value = ''
  semanticAcceptanceChecksum.value = ''
  semanticActivationReason.value = ''
  catalogAccuracy.runId = ''
  catalogAccuracy.goldDocumentId = ''
  catalogAccuracy.targets = ''
  catalogAccuracy.error = ''
  resetOperation()
  try {
    const index = await governanceApi.fieldSemanticIndex(semanticVersion.value.trim())
    if (requestId !== semanticRequestId) return
    semanticState.index = index
    task.publish()
    // 详情先展示；健康状态独立加载，写操作仍使用原服务端门禁。
    void loadSemanticHealth(index.index_version)
  } catch (error) {
    if (requestId === semanticRequestId) semanticState.error = error.message
  } finally {
    if (requestId === semanticRequestId) semanticState.loading = false
  }
}

async function loadSemanticHealth(version = semanticState.index?.index_version) {
  if (!version) return
  const requestId = ++semanticHealthRequestId
  semanticHealth.loading = true
  semanticHealth.result = null
  semanticHealth.error = ''
  try {
    const result = await governanceApi.fieldSemanticIndexHealth(version)
    if (requestId === semanticHealthRequestId && semanticState.index?.index_version === version) semanticHealth.result = result
  } catch (error) {
    if (requestId === semanticHealthRequestId && semanticState.index?.index_version === version) semanticHealth.error = error.message
  } finally {
    if (requestId === semanticHealthRequestId) semanticHealth.loading = false
  }
}

const semanticHealthLabel = computed(() => ({
  manifest_matched: 'Milvus 清单与 PostgreSQL 一致',
  manifest_mismatch: 'Milvus 清单与 PostgreSQL 不一致',
  projection_incomplete: '投影尚未完成',
  index_invalidated: '该索引版本已失效',
  integrity_verifier_unconfigured: '完整性检查未配置',
  integrity_check_failed: '健康检查未能完成',
})[semanticHealth.result?.reason_code] || semanticHealth.error || '尚未检查')
const semanticHealthBadge = computed(() => {
  if (semanticHealth.loading) return 'processing'
  if (semanticHealth.result?.status === 'healthy') return 'passed'
  if (semanticHealth.result?.status === 'not_ready') return 'waiting'
  return semanticHealth.result || semanticHealth.error ? 'error' : 'not_reported'
})

async function projectCaseIndex() {
  const version = caseState.index.index_version
  operation.busy = true
  resetOperation()
  caseState.error = ''
  try {
    const result = await governanceApi.projectIndex(version)
    caseState.index = result.index
    await loadCaseHealth(result.index.index_version)
    operation.message = '本批领取 ' + result.claimed + ' 条，成功 ' + result.indexed + ' 条，失败 ' + result.failed + ' 条'
    const notify = result.failed > 0 ? notices.warning : notices.success
    notify('案例索引批次已处理', operation.message)
  } catch (error) {
    if (error.code === 'request_timeout') {
      try {
        const index = await governanceApi.index(version)
        if (caseVersion.value === version) {
          caseState.index = index
          await loadCaseHealth(version)
        }
        const counts = index.projection_counts
        operation.message = counts.pending || counts.processing
          ? '请求等待超时，投影仍在后台处理；已刷新当前状态'
          : counts.failed
            ? '请求等待超时，部分投影失败；已刷新当前状态'
            : '请求等待超时，但投影已完成；已刷新当前状态'
        notices.warning('案例索引状态已更新', operation.message)
        return
      } catch {
        operation.message = '请求等待超时，暂时无法读取投影状态；请刷新后核对'
        notices.warning('案例索引状态待核对', operation.message)
        return
      }
    }
    caseState.error = error.message
    notices.error('案例索引处理未完成', error.recovery ? `${error.message}。${error.recovery}` : '操作未完成，请稍后重试。')
  } finally {
    operation.busy = false
  }
}

async function projectSemanticIndex() {
  operation.busy = true
  resetOperation()
  semanticState.error = ''
  try {
    const result = await governanceApi.projectFieldSemanticIndex(semanticState.index.index_version)
    semanticState.index = result.index
    await loadSemanticHealth(result.index.index_version)
    operation.message = '本批领取 ' + result.claimed + ' 条，成功 ' + result.indexed + ' 条，失败 ' + result.failed + ' 条'
    const notify = result.failed > 0 ? notices.warning : notices.success
    notify('字段索引批次已处理', operation.message)
  } catch (error) {
    semanticState.error = error.message
    notices.error('字段索引处理未完成', error.recovery ? `${error.message}。${error.recovery}` : '操作未完成，请稍后重试。')
  } finally {
    operation.busy = false
  }
}

async function activateCaseIndex() {
  if (memoryActivationBlocked.value) {
    caseState.error = '请先签发该案例索引的记忆准确性验收记录'
    return
  }
  operation.busy = true
  resetOperation()
  caseState.error = ''
  try {
    caseState.index = await governanceApi.activateIndex(caseState.index.index_version, {
      object_id: memoryAcceptanceObjectId.value.trim(),
      checksum: memoryAcceptanceChecksum.value.trim(),
    })
    await loadCaseHealth(caseState.index.index_version)
    operation.message = '案例索引版本已激活'
    notices.success('案例索引已切换', '后端已记录当前激活版本；这不等于实时检查 Milvus 健康状态。')
  } catch (error) {
    caseState.error = error.message
    notices.error('案例索引切换未完成', error.recovery ? `${error.message}。${error.recovery}` : '操作未完成，请稍后重试。')
  } finally {
    operation.busy = false
  }
}

async function issueCatalogAccuracy() {
  const version = semanticState.index?.index_version
  if (!version || catalogAccuracy.busy) return
  catalogAccuracy.busy = true
  catalogAccuracy.error = ''
  try {
    const reference = await governanceApi.issueCatalogAccuracy(version, {
      run_id: catalogAccuracy.runId.trim(),
      gold_document_id: catalogAccuracy.goldDocumentId.trim(),
      targets: catalogAccuracy.targets.split(',').map(value => value.trim()).filter(Boolean),
    })
    if (semanticState.index?.index_version !== version) return
    semanticAcceptanceObjectId.value = reference.object_id
    semanticAcceptanceChecksum.value = reference.checksum
    notices.success('目录验收记录已签发', '激活参数已回填，索引尚未激活。')
  } catch (error) {
    if (semanticState.index?.index_version === version) catalogAccuracy.error = error.message
  } finally {
    catalogAccuracy.busy = false
  }
}

function receiveCatalogAcceptance(reference) {
  semanticAcceptanceObjectId.value = reference?.object_id || ''
  semanticAcceptanceChecksum.value = reference?.checksum || ''
}

async function activateSemanticIndex() {
  if (semanticActivationBlockers.value.length) {
    semanticState.error = semanticActivationBlockers.value.join('；')
    return
  }
  if (!window.confirm(`确认发布目录 ${semanticState.index.catalog_version} 并激活索引 ${semanticState.index.index_version}？`)) return
  operation.busy = true
  resetOperation()
  semanticState.error = ''
  try {
    semanticState.index = await governanceApi.activateFieldSemanticIndex(
      semanticState.index.index_version,
      {
        object_id: semanticAcceptanceObjectId.value.trim(),
        checksum: semanticAcceptanceChecksum.value.trim(),
      },
      semanticActivationReason.value.trim(),
    )
    await loadSemanticHealth(semanticState.index.index_version)
    operation.message = '字段语义索引版本已激活'
    notices.success('字段语义索引已切换', '后端已记录当前激活版本；这不等于实时检查 Milvus 健康状态。')
  } catch (error) {
    semanticState.error = errorFeedback(error).message
    notices.error('字段索引切换未完成', semanticState.error)
  } finally {
    operation.busy = false
  }
}

function openCaseRebuild() {
  caseRebuild.index_version ||= caseVersion.value.trim()
  caseRebuild.configOpen = true
}

function confirmCaseRebuild() {
  const required = ['index_version', 'schema_version', 'dense_model_version', 'prompt_version']
  if (required.some((key) => !caseRebuild[key].trim())) {
    caseState.error = '请填写索引、数据结构、向量模型和提示词版本'
    return
  }
  caseRebuild.configOpen = false
  caseRebuild.confirmOpen = true
}

async function submitCaseRebuild(reason) {
  caseRebuild.busy = true
  caseState.error = ''
  try {
    caseState.index = await governanceApi.rebuildIndex({
      reason,
      index_version: caseRebuild.index_version.trim(),
      schema_version: caseRebuild.schema_version.trim(),
      dense_model_version: caseRebuild.dense_model_version.trim(),
      sparse_model_version: caseRebuild.sparse_model_version.trim() || null,
      rerank_model_version: caseRebuild.rerank_model_version.trim() || null,
      prompt_version: caseRebuild.prompt_version.trim(),
    })
    caseVersion.value = caseRebuild.index_version.trim()
    await loadCaseVersions()
    caseRebuild.confirmOpen = false
    operation.message = '案例索引重建任务已登记，等待投影处理'
    notices.success('案例索引重建已登记', 'PostgreSQL 已创建投影任务，Milvus 尚未被本次响应确认完成。')
  } catch (error) {
    caseState.error = error.message
    caseRebuild.confirmOpen = false
    notices.error('案例索引登记未完成', error.recovery ? `${error.message}。${error.recovery}` : '操作未完成，请稍后重试。')
  } finally {
    caseRebuild.busy = false
  }
}

async function openSemanticRebuild() {
  semanticRebuild.index_version ||= semanticVersion.value.trim()
  semanticRebuild.open = true
  semanticState.error = ''
  try {
    const response = await governanceApi.fieldSemantics({ document_type: 'InvoiceExtraction', limit: 1 })
    const definition = response.definitions?.[0]
    if (!definition) throw new Error('当前字段目录没有可用的标准字段')
    semanticRebuild.schema_version = definition.schema_version
    semanticRebuild.catalog_version = definition.catalog_version
  } catch (error) {
    semanticState.error = `未能读取当前字段目录版本：${error.message}`
  }
}

async function submitSemanticRebuild() {
  const required = ['index_version', 'schema_version', 'catalog_version', 'dense_model_version']
  if (required.some((key) => !semanticRebuild[key].trim())) {
    semanticState.error = '请填写索引、数据结构、字段目录和向量模型版本'
    return
  }
  semanticRebuild.busy = true
  semanticState.error = ''
  try {
    semanticState.index = await governanceApi.rebuildFieldSemanticIndex({
      index_version: semanticRebuild.index_version.trim(),
      schema_version: semanticRebuild.schema_version.trim(),
      catalog_version: semanticRebuild.catalog_version.trim(),
      dense_model_version: semanticRebuild.dense_model_version.trim(),
      sparse_model_version: semanticRebuild.sparse_model_version.trim() || null,
    })
    semanticVersion.value = semanticRebuild.index_version.trim()
    await loadSemanticVersions()
    semanticRebuild.open = false
    operation.message = '字段语义索引重建任务已登记，等待投影处理'
    notices.success('字段索引重建已登记', 'PostgreSQL 已创建投影任务，Milvus 尚未被本次响应确认完成。')
  } catch (error) {
    semanticState.error = error.message
    notices.error('字段索引登记未完成', error.recovery ? `${error.message}。${error.recovery}` : '操作未完成，请稍后重试。')
  } finally {
    semanticRebuild.busy = false
  }
}

async function loadOcrMetrics() {
  try {
    ocr.metrics = await governanceApi.ocrMetrics()
  } catch (error) {
    ocr.error = error.message
  }
}

onMounted(() => {
  const refs = task.refs.value
  try { if (!refs.indexType && sessionStorage.getItem('invoice-index-flow-type') === 'semantic') mode.value = 'semantics' } catch {}
  void loadOcrMetrics()
  void loadCaseVersions({ readSelected: !(refs.indexType === 'case' && refs.indexVersion) })
  void loadSemanticVersions({ readSelected: !(refs.indexType === 'semantic' && refs.indexVersion) })
})
</script>

<template>
  <div>
    <PageHeader eyebrow="运行管理" title="索引治理" description="选择索引版本，核对投影、健康与验收状态，再执行明确的维护操作。登记重建不会立即完成投影。">
      <button v-if="mode === 'examples'" id="case-rebuild-trigger" class="primary-btn" @click="openCaseRebuild"><RotateCcw :size="16" />登记案例索引</button>
      <button v-else class="primary-btn" @click="openSemanticRebuild"><RotateCcw :size="16" />登记字段索引</button>
    </PageHeader>

    <div class="segmented-control index-mode" aria-label="索引类型">
      <button :class="{ active: mode === 'examples' }" @click="mode = 'examples'; rememberIndexType('case'); publishIndexTask(); caseVersion && loadCaseIndex()"><Database :size="16" />案例记忆索引</button>
      <button :class="{ active: mode === 'semantics' }" @click="mode = 'semantics'; rememberIndexType('semantic'); publishIndexTask(); semanticVersion && loadSemanticIndex()"><BookOpenCheck :size="16" />字段语义索引</button>
    </div>

    <div class="alert warning"><Database :size="18" /><span>“登记重建”只创建 PostgreSQL 投影任务；“已索引”是登记状态。激活时后端才执行完整性校验，页面查询和 /ready 均不是生产验收证明。</span></div>

    <template v-if="mode === 'examples'">
      <section class="toolbar lookup-wide">
        <label>案例索引版本<select v-model="caseVersion" :disabled="!caseVersions.length" @change="loadCaseIndex"><option v-if="!caseVersions.length" value="">暂无索引版本</option><option v-for="version in caseVersions" :key="version" :value="version">{{ version }}</option></select></label>
        <button class="secondary-btn" :disabled="caseState.loading" @click="loadCaseVersions"><RefreshCw :size="16" />刷新列表</button>
      </section>
      <section class="surface">
        <ResourceState :loading="caseState.loading" :error="caseState.error" :empty="!caseState.index" empty-text="暂无案例索引版本" @retry="loadCaseVersions">
          <template v-if="caseState.index">
            <header class="section-head"><div><span>案例记忆索引</span><h2>{{ caseState.index.index_version }}</h2></div><StatusBadge :value="caseState.index.is_valid ? (caseState.index.is_active ? 'index_active' : 'ready_to_activate') : 'invalidated'" /></header>
            <div class="index-facts">
              <div><span>记忆有效模式</span><strong>{{ caseState.index.effective_memory_mode || '尚未核验' }}</strong><small>{{ caseState.index.memory_release_status === 'not_checked' ? '当前仅展示版本登记状态' : caseState.index.memory_release_status === 'valid' ? '租户验收记录及活动版本有效' : '尚无有效放行记录或绑定已失效' }}</small><button class="secondary-btn" :disabled="caseVerificationBusy" @click="verifyCaseIndex"><RefreshCw :size="14" />{{ caseVerificationBusy ? '核验中' : '完整核验' }}</button></div>
              <div><span>PostgreSQL 投影登记</span><strong><StatusBadge :value="caseCounts.failed ? 'warning' : 'indexed'" /></strong><small>权威状态已读取</small></div>
              <div><div class="index-health-title"><span>Milvus 索引完整性</span><button class="icon-btn" title="重新检查 Milvus 索引" :disabled="caseHealth.loading" @click="loadCaseHealth()"><RefreshCw :size="14" /></button></div><strong><StatusBadge :value="caseHealthBadge" /></strong><small>{{ caseHealthLabel }}<template v-if="caseHealth.result"> · {{ formatDate(caseHealth.result.checked_at) }}</template></small></div>
              <div><span>案例索引状态</span><strong><StatusBadge :value="caseState.index.is_active ? 'approved' : 'review_required'" /></strong><small>{{ caseState.index.is_active ? '索引已激活；应用状态由租户发布凭证决定' : '需要批准来源、投影完整性及有效发布凭证' }}</small></div>
            </div>
            <div v-if="caseState.index.projection_contract === 'legacy_values_v1'" class="alert warning">旧版索引已停止投影与提取召回。请登记新案例索引并完成投影、核对与激活。</div>
            <details :key="`accuracy-${caseState.index.index_version}`" class="technical-details" @toggle="caseAccuracyOpen = $event.target.open">
              <summary>正式案例记忆准确性验收</summary>
            <CatalogAccuracyValidation v-if="caseAccuracyOpen" :key="`memory-${caseState.index.index_version}`" kind="memory"
              :index-version="caseState.index.index_version" :index-active="caseState.index.is_active"
              @acceptance="reference => { memoryAcceptanceObjectId = reference?.object_id || ''; memoryAcceptanceChecksum = reference?.checksum || '' }" />
            </details>
            <details class="technical-details"><summary>查看或手填记忆激活验收引用</summary><div class="toolbar lookup-wide"><label>记忆验收对象<input v-model="memoryAcceptanceObjectId" /></label><label>验收checksum<input v-model="memoryAcceptanceChecksum" /></label></div></details>
            <div class="button-row">
              <button class="secondary-btn" :disabled="operation.busy || caseState.index.projection_contract !== 'field_pattern_v1' || !(caseCounts.pending || caseCounts.failed)" @click="projectCaseIndex"><Play :size="15" />处理待投影</button>
              <button class="primary-btn" :disabled="operation.busy || memoryActivationBlocked || caseState.index.projection_contract !== 'field_pattern_v1' || caseState.index.is_active || caseCounts.pending || caseCounts.processing || caseCounts.failed" @click="activateCaseIndex"><CheckCircle2 :size="15" />激活版本</button>
              <span v-if="operation.message" class="context-note">{{ operation.message }}</span>
            </div>
            <div class="count-grid"><div v-for="key in projectionStatuses" :key="key"><span>{{ key === 'total' ? '总数' : displayLabel(key, 'projection_status') }}</span><strong>{{ caseCounts[key] ?? 0 }}</strong></div></div>
            <details class="technical-details"><summary>查看版本与模型绑定</summary><dl class="meta-list columns"><div><dt>投影契约</dt><dd>{{ caseState.index.projection_contract === 'field_pattern_v1' ? '值盲字段模式' : caseState.index.projection_contract === 'legacy_values_v1' ? '旧版案例值投影' : '未报告' }}</dd></div><div><dt>数据结构版本</dt><dd>{{ caseState.index.schema_version }}</dd></div><div><dt>向量模型版本</dt><dd>{{ caseState.index.dense_model_version }}</dd></div><div><dt>关键词模型版本</dt><dd>{{ caseState.index.sparse_model_version || '未配置' }}</dd></div><div><dt>重排模型版本</dt><dd>{{ caseState.index.rerank_model_version || '未配置' }}</dd></div><div><dt>提示词版本</dt><dd>{{ caseState.index.prompt_version }}</dd></div><div><dt>创建时间</dt><dd>{{ formatDate(caseState.index.created_at) }}</dd></div></dl></details>
            <details v-if="caseState.index.source_preflight" class="technical-details"><summary>封存时来源预检与排除报告</summary><div v-for="item in caseState.index.source_preflight.items" :key="item.example_id"><p>{{ item.field_path }} · {{ item.status === 'eligible' ? '已登记合格模式' : '已排除' }} · {{ item.example_id }}</p><p v-for="code in item.reason_codes" :key="code">{{ sourceReason(code) }} <code>{{ code }}</code></p><button class="secondary-btn" @click="emit('navigate', { key: 'admissions', exampleId: item.example_id })">查看当前准入与来源诊断</button></div><code>{{ caseState.index.source_preflight.artifact_reference?.checksum }}</code></details>
            <h3 class="subheading">检索运行指标（分数不是概率）</h3>
            <div class="metric-table"><div><span>空检索比例</span><strong>{{ formatScore(caseState.index.metrics.empty_retrieval_rate) }}</strong></div><div><span>正例命中率</span><strong>{{ formatScore(caseState.index.metrics.positive_hit_rate) }}</strong></div><div><span>负例命中率</span><strong>{{ formatScore(caseState.index.metrics.negative_hit_rate) }}</strong></div><div><span>需人工审核比例</span><strong>{{ formatScore(caseState.index.metrics.review_required_rate) }}</strong></div><div><span>远程模型错误率</span><strong>{{ formatScore(caseState.index.metrics.remote_model_error_rate) }}</strong></div><div><span>模型处理量</span><strong>{{ caseState.index.metrics.total_input_tokens + caseState.index.metrics.total_output_tokens }}</strong></div></div>
          </template>
        </ResourceState>
      </section>
    </template>

    <template v-else>
      <section class="toolbar lookup-wide">
        <label>字段语义索引版本<select v-model="semanticVersion" :disabled="!semanticVersions.length" @change="loadSemanticIndex"><option v-if="!semanticVersions.length" value="">暂无索引版本</option><option v-for="version in semanticVersions" :key="version" :value="version">{{ version }}</option></select></label>
        <button class="secondary-btn" :disabled="semanticState.loading" @click="loadSemanticVersions"><RefreshCw :size="16" />刷新列表</button>
      </section>
      <section class="surface">
        <ResourceState :loading="semanticState.loading" :error="semanticState.error" :empty="!semanticState.index" empty-text="暂无字段语义索引版本" @retry="loadSemanticVersions">
          <template v-if="semanticState.index">
            <header class="section-head"><div><span>字段语义索引</span><h2>{{ semanticState.index.index_version }}</h2></div><StatusBadge :value="semanticState.index.is_valid ? (semanticState.index.is_active ? 'index_active' : 'ready_to_activate') : 'invalidated'" /></header>
            <div class="index-facts">
              <div><span>PostgreSQL 投影登记</span><strong><StatusBadge :value="semanticCounts.failed ? 'warning' : 'indexed'" /></strong><small>权威状态已读取</small></div>
              <div><div class="index-health-title"><span>Milvus 索引完整性</span><button class="icon-btn" title="重新检查 Milvus 索引" :disabled="semanticHealth.loading" @click="loadSemanticHealth()"><RefreshCw :size="14" /></button></div><strong><StatusBadge :value="semanticHealthBadge" /></strong><small>{{ semanticHealthLabel }}<template v-if="semanticHealth.result"> · {{ formatDate(semanticHealth.result.checked_at) }}</template></small></div>
              <div><span>目录发布状态</span><strong><StatusBadge :value="semanticState.index.is_active ? 'approved' : 'review_required'" /></strong><small>{{ semanticState.index.is_active ? '目录与语义索引已发布' : '需要18字段覆盖、来源有效及索引一致性检查' }}</small></div>
            </div>
            <div class="button-row">
              <button class="secondary-btn" :disabled="operation.busy || !(semanticCounts.pending || semanticCounts.failed)" @click="projectSemanticIndex"><Play :size="15" />处理待投影</button>
              <button class="primary-btn" :disabled="operation.busy || semanticState.index.is_active || semanticCounts.pending || semanticCounts.processing || semanticCounts.failed || !!semanticActivationBlockers.length" :title="semanticActivationBlockers.join('；')" @click="activateSemanticIndex"><CheckCircle2 :size="15" />激活版本</button>
              <span v-if="operation.message" class="context-note">{{ operation.message }}</span>
            </div>
            <p class="context-note">日常发布请在字段目录完成治理检查与受控切换，无需 Gold。无活动案例记忆时可先发布字段能力。<button class="secondary-btn" @click="emit('navigate', 'semantics')">前往字段目录发布</button></p>
            <details class="technical-details"><summary>独立准确性评估（可选）</summary><CatalogAccuracyValidation :index-version="semanticState.index.index_version" :index-active="semanticState.index.is_active" @acceptance="receiveCatalogAcceptance" /></details>
            <details class="technical-details"><summary>查看或手填激活验收引用</summary><div class="toolbar lookup-wide"><label>准确性验收对象<input v-model="semanticAcceptanceObjectId" /></label><label>验收checksum<input v-model="semanticAcceptanceChecksum" /></label></div></details>
            <details v-if="!semanticState.index.is_active" class="technical-details">
              <summary>兼容入口：使用已有 Run 手填签发</summary>
              <div class="toolbar lookup-wide">
                <label>正式验收 Run ID<input v-model="catalogAccuracy.runId" maxlength="64" /></label>
                <label>冻结 Gold 文档 ID<input v-model="catalogAccuracy.goldDocumentId" maxlength="64" /></label>
                <label>验收目标字段<input v-model="catalogAccuracy.targets" placeholder="例如 is_seal，多项用英文逗号分隔" /></label>
                <button class="secondary-btn" :disabled="catalogAccuracy.busy || operation.busy || !catalogAccuracy.runId.trim() || !catalogAccuracy.goldDocumentId.trim() || !catalogAccuracy.targets.trim()" @click="issueCatalogAccuracy"><BookOpenCheck :size="15" />{{ catalogAccuracy.busy ? '正在核验' : '核验并签发' }}</button>
              </div>
              <p>仅接受绑定当前索引的正式目录验收 Run 和 checksum 一致的冻结 Gold。尚无正式验收 Run 时，需先完成 shadow 目录验收。</p>
              <p v-if="catalogAccuracy.error" role="alert">{{ catalogAccuracy.error }}</p>
            </details>
            <div class="toolbar lookup-wide"><label>发布原因<input v-model="semanticActivationReason" maxlength="2000" placeholder="填写目录与索引发布依据" /></label></div>
            <p v-if="!semanticState.index.is_active && semanticActivationBlockers.length" role="status">此专业激活入口尚缺：{{ semanticActivationBlockers.join('；') }}。日常治理请从字段目录发布，检查通过不代表准确性评估通过。</p>
            <div class="count-grid"><div v-for="key in projectionStatuses" :key="key"><span>{{ key === 'total' ? '总数' : displayLabel(key, 'projection_status') }}</span><strong>{{ semanticCounts[key] ?? 0 }}</strong></div></div>
            <details class="technical-details"><summary>查看目录与模型绑定</summary><dl class="meta-list columns"><div><dt>数据结构版本</dt><dd>{{ semanticState.index.schema_version }}</dd></div><div><dt>字段目录版本</dt><dd>{{ semanticState.index.catalog_version }}</dd></div><div><dt>向量模型版本</dt><dd>{{ semanticState.index.dense_model_version }}</dd></div><div><dt>关键词模型版本</dt><dd>{{ semanticState.index.sparse_model_version || '未配置' }}</dd></div><div><dt>创建时间</dt><dd>{{ formatDate(semanticState.index.created_at) }}</dd></div><div><dt>激活时间</dt><dd>{{ formatDate(semanticState.index.activated_at) }}</dd></div></dl></details>
          </template>
        </ResourceState>
      </section>
    </template>

    <section v-if="ocr.metrics" class="surface">
      <header class="section-head"><div><span>运行概览</span><h2>多源文字识别</h2></div><StatusBadge :value="ocr.metrics.unavailable_count ? 'warning' : 'completed'" /></header>
      <div class="metric-table"><div><span>调用次数 / 页面数</span><strong>{{ ocr.metrics.provider_call_count }} / {{ ocr.metrics.page_call_count }}</strong></div><div><span>平均调用耗时</span><strong>{{ Math.round(ocr.metrics.average_call_latency_ms) }} 毫秒</strong></div><div><span>结果一致 / 结果冲突</span><strong>{{ ocr.metrics.corroborated_count }} / {{ ocr.metrics.conflicting_count }}</strong></div><div><span>仅文字识别 / 仅视觉识别</span><strong>{{ ocr.metrics.ocr_only_count }} / {{ ocr.metrics.vision_only_count }}</strong></div></div>
      <details class="technical-details"><summary>查看识别服务与版本</summary><div class="record-list"><article v-for="provider in ocr.metrics.providers" :key="provider.provider_name + ':' + provider.config_version"><header><strong>{{ displayLabel(provider.provider_name, 'provider') }}</strong><span>调用 {{ provider.call_count }} 次</span></header><p>{{ provider.provider_version }} · {{ provider.model_version }} · {{ provider.config_version }}</p></article></div></details>
    </section>

    <div v-if="caseRebuild.configOpen" class="floating-form">
      <header><div><small>案例记忆索引</small><strong>登记重建版本</strong></div><button class="icon-btn" title="关闭" @click="caseRebuild.configOpen = false">×</button></header>
      <div class="form-grid"><label>索引版本<input v-model="caseRebuild.index_version" /></label><label>数据结构版本<input v-model="caseRebuild.schema_version" /></label><label>向量模型版本<input v-model="caseRebuild.dense_model_version" /></label><label>关键词模型版本（可选）<input v-model="caseRebuild.sparse_model_version" /></label><label>重排模型版本（可选）<input v-model="caseRebuild.rerank_model_version" /></label><label>提示词版本<input v-model="caseRebuild.prompt_version" /></label></div>
      <button class="primary-btn" @click="confirmCaseRebuild">下一步填写登记原因</button>
    </div>

    <div v-if="semanticRebuild.open" class="floating-form">
      <header><div><small>字段语义索引</small><strong>登记重建版本</strong></div><button class="icon-btn" title="关闭" @click="semanticRebuild.open = false">×</button></header>
      <div class="form-grid"><label>索引版本<input v-model="semanticRebuild.index_version" /></label><label>数据结构版本<input v-model="semanticRebuild.schema_version" /></label><label>字段目录版本<input v-model="semanticRebuild.catalog_version" /></label><label>向量模型版本<input v-model="semanticRebuild.dense_model_version" /></label><label>关键词模型版本（可选）<input v-model="semanticRebuild.sparse_model_version" /></label></div>
      <button class="primary-btn" :disabled="semanticRebuild.busy" @click="submitSemanticRebuild">{{ semanticRebuild.busy ? '正在登记...' : '登记字段语义索引' }}</button>
    </div>

    <ActionDialog :open="caseRebuild.confirmOpen" :busy="caseRebuild.busy" danger return-focus-selector="#case-rebuild-trigger" title="确认登记案例索引重建" confirm-label="登记重建" @close="caseRebuild.confirmOpen = false" @confirm="submitCaseRebuild" />
  </div>
</template>
