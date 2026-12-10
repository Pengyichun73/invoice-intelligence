<script setup>
import { computed, defineAsyncComponent, h, nextTick, onBeforeUnmount, onMounted, provide, reactive, ref, watch } from 'vue'
const sourceExampleId = ref('')
const sourceRunId = ref('')
const sourceEvidenceId = ref('')
import {
  Archive,
  BarChart3,
  BookOpenCheck,
  Database,
  FileSearch,
  GitCompareArrows,
  Home,
  Menu,
  LogOut,
  ScrollText,
  ShieldCheck,
  X,
  Search,
  Sun,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
} from 'lucide-vue-next'
import ResourceState from './components/ResourceState.vue'
import NotificationCenter from './components/NotificationCenter.vue'
import RequestProgress from './components/RequestProgress.vue'
import LoginLanding from './components/LoginLanding.vue'
import { loginEnabled, restoreSession, signIn, signOut } from './auth/session.js'
import { configureDecisionRecovery, decisionRecovery } from './views/decisionRecovery.js'
import { governanceApi } from './api/governance.js'
import { clearRequestTimings } from './api/requestTiming.js'
import WorkflowContext from './components/WorkflowContext.vue'
import { visiblePages, searchPages, parseWorkspaceRoute, workspaceHref, safeReferences, referencesForPage, taskDefinitions, isPlainNavigation } from './workspace.js'
import { taskWorkspaceKey } from './composables/useTaskPage.js'
import TaskGuide from './components/TaskGuide.vue'
import LeaveDraftDialog from './components/LeaveDraftDialog.vue'
import WorkspaceNavigation from './components/WorkspaceNavigation.vue'
import { applyTheme } from './theme.js'
import { useModalFocus } from './composables/useModalFocus.js'
import { useShellMetrics } from './composables/useShellMetrics.js'

function pageComponent(loader) {
  return defineAsyncComponent({ loader, delay: 150,
    loadingComponent: { render: () => h(ResourceState, { loading: true }) },
    errorComponent: { render: () => h('div', { class: 'alert error', role: 'alert' }, [
      '页面资源未加载，请检查网络后重新加载。',
      h('button', { class: 'secondary-btn', onClick: () => window.location.reload() }, '重新加载页面'),
    ]) },
  })
}
const AuditLog = pageComponent(() => import('./views/AuditLog.vue'))
const ConflictGovernance = pageComponent(() => import('./views/ConflictGovernance.vue'))
const Dashboard = pageComponent(() => import('./views/Dashboard.vue'))
const EvaluationResults = pageComponent(() => import('./views/EvaluationResults.vue'))
const ReviewQueue = pageComponent(() => import('./views/ReviewQueue.vue'))
const MemoryEffectiveness = pageComponent(() => import('./views/MemoryEffectiveness.vue'))
const ModelEffectiveness = pageComponent(() => import('./views/ModelEffectiveness.vue'))
const GoldAdjudication = pageComponent(() => import('./views/GoldAdjudication.vue'))
const FrozenGoldBrowser = pageComponent(() => import('./views/FrozenGoldBrowser.vue'))
const GovernanceOperations = pageComponent(() => import('./views/GovernanceOperations.vue'))
const ExampleGovernance = pageComponent(() => import('./views/ExampleGovernance.vue'))
const ExtractionWorkbench = pageComponent(() => import('./views/ExtractionWorkbench.vue'))
const FieldSemantics = pageComponent(() => import('./views/FieldSemantics.vue'))
const FieldAliasAnnotations = pageComponent(() => import('./views/FieldAliasAnnotations.vue'))
const FieldAliasList = pageComponent(() => import('./views/FieldAliasList.vue'))
const IndexGovernance = pageComponent(() => import('./views/IndexGovernance.vue'))
const MemoryAdmissions = pageComponent(() => import('./views/MemoryAdmissions.vue'))

const authRequired = loginEnabled()
const identity = ref(null)
const authLoading = ref(authRequired)
const authError = ref('')
const goldAllowed = ref(false)
const theme = ref(document.documentElement.dataset.theme || 'light')
const featureQuery = ref('')
const featureSearchRef = ref(null)
const collapsed = ref(false)
try { collapsed.value = localStorage.getItem('invoice-sidebar-collapsed') === 'true' } catch {}
function toggleSidebar() {
  collapsed.value = !collapsed.value
  try { localStorage.setItem('invoice-sidebar-collapsed', String(collapsed.value)) } catch {}
}

function focusMain() { document.getElementById('main-content')?.focus() }
function storedViewPreference() {
  try { return window.localStorage.getItem('invoice-console-view') } catch { return null }
}
function toggleTheme() {
  let storage
  try { storage = window.localStorage } catch { /* 主题仍在当前会话生效。 */ }
  theme.value = applyTheme(theme.value === 'dark' ? 'light' : 'dark', document.documentElement, storage)
}
async function loadGoldAccess() {
  goldAllowed.value = false
  try { await governanceApi.goldSources({ limit: 1 }); goldAllowed.value = true } catch { /* 未确认权限时不展示入口。 */ }
  if (!goldAllowed.value && ['gold', 'frozen-gold'].includes(activeKey.value)) {
    window.history.replaceState(null, '', '#dashboard')
    setView('dashboard')
  }
}

async function loadIdentity() {
  try {
    const user = await restoreSession()
    await configureDecisionRecovery(user && !user.expired ? user : null, authRequired)
    identity.value = user && !user.expired ? user : null
    if (identity.value) await loadGoldAccess()
    if (window.location.search.includes('code=')) {
      window.history.replaceState(null, '', window.location.pathname + window.location.hash)
    }
  } catch {
    authError.value = '登录未完成，请重试。'
  } finally {
    authLoading.value = false
  }
}

async function beginSignIn() {
  authError.value = ''
  authLoading.value = true
  try {
    await signIn()
  } catch {
    authLoading.value = false
    authError.value = '认证服务暂时不可用，请稍后重试。'
  }
}

const groups = [
  {
    key: 'home',
    label: '首页',
    items: [
      { key: 'dashboard', label: '总览', icon: Home, component: Dashboard },
    ],
  },
  {
    key: 'workbench',
    label: '发票工作台',
    items: [
      { key: 'extraction', label: '发票处理', icon: FileSearch, component: ExtractionWorkbench },
      { key: 'review-queue', label: '待审发票', icon: FileSearch, component: ReviewQueue },
    ],
  },
  {
    key: 'semantics',
    label: '知识工作台',
    items: [
      { key: 'semantics', label: '字段目录', icon: BookOpenCheck, component: FieldSemantics },
      { key: 'alias-annotations', label: '原件字段标注', icon: BookOpenCheck, component: FieldAliasAnnotations },
      { key: 'alias-list', label: '同义字段列表', icon: BookOpenCheck, component: FieldAliasList },
      { key: 'conflicts', label: '冲突处理', icon: GitCompareArrows, component: ConflictGovernance },
      { key: 'admissions', label: '记忆准入', icon: ShieldCheck, component: MemoryAdmissions },
      { key: 'examples', label: '案例库', icon: Archive, component: ExampleGovernance },
    ],
  },
  {
    key: 'evaluation',
    label: '效果分析',
    items: [
      { key: 'evaluations', label: '评估结果', icon: BarChart3, component: EvaluationResults },
      { key: 'effectiveness', label: '记忆效果', icon: BarChart3, component: MemoryEffectiveness },
      { key: 'model-effectiveness', label: '模型效果', icon: BarChart3, component: ModelEffectiveness },
    ],
  },
  {
    key: 'operations', label: '高级管理', items: [
      { key: 'gold', label: 'Gold 裁决', icon: ShieldCheck, component: GoldAdjudication },
      { key: 'frozen-gold', label: '冻结数据', icon: Archive, component: FrozenGoldBrowser },
      { key: 'indexes', label: '索引治理', icon: Database, component: IndexGovernance },
      { key: 'operations', label: '后台操作', icon: ShieldCheck, component: GovernanceOperations },
      { key: 'audits', label: '审计记录', icon: ScrollText, component: AuditLog },
    ],
  },
]

const views = groups.flatMap((group) => group.items.map((item) => ({ ...item, group: group.key })))
const route = ref(parseWorkspaceRoute(window.location.hash, storedViewPreference()))
const activeKey = computed(() => route.value.page)
const reports = reactive({})
const drafts = reactive({})
const scrollPositions = new Map()
const pageRoutes = new Map()
const pendingNavigation = ref(null)
let pendingObjectChange = null
const sessionEpoch = ref(0)
let restoringHistory = false
function publish(page, report) {
  reports[page] = report
  if (route.value.page !== page) return
  if (Object.hasOwn(report, 'dirty')) {
    if (report.dirty) drafts[page] = true
    else delete drafts[page]
  }
  const refs = { ...route.value.refs, ...safeReferences(report.refs) }
  for (const [key, value] of Object.entries(report.refs || {})) if (value === null) delete refs[key]
  if (JSON.stringify(refs) !== JSON.stringify(route.value.refs)) {
    route.value = { ...route.value, refs }
    window.history.replaceState(window.history.state, '', workspaceHref(route.value))
  }
}
function updateBatchTask(batchId) {
  publish('extraction', { available: reports.extraction?.available || ['upload'], refs: { batchId: batchId || null }, blocked: reports.extraction?.blocked || '' })
}
function trackDraft(event) {
  const input = event.target
  if (input.closest('.toolbar, .lookup, .lookup-wide, .feature-search, .field-result-toolbar, .admission-run-filter, .segmented-control, .extraction-mode, .gold-toolbar, .batch-lookup') || input.readOnly) return
  if (input.matches('input[type="file"]') && input.files?.length) { drafts[activeKey.value] = true; return }
  if (input.closest('.upload-history, .batch-lookup, .recent-ids, .record-selector, .selection-toggle')) return
  if (input.matches('textarea, input:not([type="search"]):not([type="file"]), select')) drafts[activeKey.value] = true
}
function beforeUnload(event) {
  if (!Object.values(drafts).some(Boolean)) return
  event.preventDefault()
  event.returnValue = ''
}
function clearTaskCache(preserveRecovery = false) {
  if (preserveRecovery) decisionRecovery.pause()
  else decisionRecovery.clear()
  clearRequestTimings()
  for (const object of [drafts, reports]) for (const key of Object.keys(object)) delete object[key]
  scrollPositions.clear()
  pageRoutes.clear()
  pendingNavigation.value = null
  pendingObjectChange = null
  sessionEpoch.value++
  route.value = { ...route.value, refs: {} }
  window.history.replaceState(null, '', workspaceHref(route.value))
  for (const key of ['invoice-intelligence-alias-run-id', 'catalog-publication-selected', 'invoice-intelligence-current-batch-id', 'invoice-intelligence-pending-batch-key', 'invoice-intelligence-pending-extract', 'invoice-intelligence-recent-run-id', 'invoice-index-flow-type']) {
    try { sessionStorage.removeItem(key) } catch {}
  }
}
provide(taskWorkspaceKey, { route, publish, navigate, clearDraft: page => { delete drafts[page] },
  changeObject(page, action) {
    if (!drafts[page]) return action()
    pendingObjectChange = action
    pendingNavigation.value = { page }
  },
})
const mobileOpen = ref(false)
const drawerRef = ref(null)
const menuTriggerRef = ref(null)
useShellMetrics(() => !authRequired || Boolean(identity.value))
useModalFocus({ element: drawerRef, isOpen: () => mobileOpen.value, initialFocus: () => featureSearchRef.value,
  fallbackFocus: () => menuTriggerRef.value, onClose: () => { mobileOpen.value = false } })
const reducedMotion = ref(window.matchMedia('(prefers-reduced-motion: reduce)').matches)
const accessiblePages = computed(() => visiblePages(groups, goldAllowed.value))
const filteredPages = computed(() => searchPages(accessiblePages.value, featureQuery.value))
const active = computed(() => accessiblePages.value.find((item) => item.key === activeKey.value) || accessiblePages.value[0])
const activeGroup = computed(() => groups.find((group) => group.key === active.value.group) || groups[0])
function updateDocumentTitle() {
  document.title = `${authRequired && !identity.value ? '登录' : active.value.label} · 发票智能中枢`
}
watch(identity, (user, old) => { if (old && user && user.profile?.sub !== old.profile?.sub) clearTaskCache(); updateDocumentTitle() })
let motionMediaQuery
const handleMotionPreference = (event) => { reducedMotion.value = event.matches }

watch(mobileOpen, (open) => {
  document.body.classList.toggle('drawer-open', open)
  if (open) {
    featureQuery.value = ''
  }
})

async function announceView() {
  await nextTick()
  updateDocumentTitle()
  const heading = document.querySelector('.page-container h1')
  if (heading) {
    heading.setAttribute('tabindex', '-1')
    heading.focus({ preventScroll: true })
  }
  window.scrollTo({ top: restoringHistory ? scrollPositions.get(activeKey.value) || 0 : 0, behavior: 'instant' })
  restoringHistory = false
}

function setView(key) {
  commitRoute(parseWorkspaceRoute(`#${key}`))
}
function commitRoute(next, history = false) {
  if (!accessiblePages.value.some(item => item.key === next.page)) next = parseWorkspaceRoute('#dashboard')
  scrollPositions.set(activeKey.value, window.scrollY)
  pageRoutes.set(activeKey.value, route.value)
  restoringHistory = history
  const changed = activeKey.value !== next.page
  route.value = next
  sourceExampleId.value = next.refs.exampleId || ''
  sourceRunId.value = next.refs.runId || ''
  sourceEvidenceId.value = next.refs.evidenceId || ''
  mobileOpen.value = false
  try { window.localStorage.setItem('invoice-console-view', next.page) } catch {}
  updateDocumentTitle()
  if (!changed) nextTick(() => {
    const anchor = taskDefinitions[next.flow]?.steps.find(item => item.key === next.step)?.anchor
    const element = anchor && document.querySelector(anchor)
    if (element) { element.setAttribute('tabindex', '-1'); element.focus({ preventScroll: true }); element.scrollIntoView({ block: 'start', behavior: 'instant' }) }
  })
}

function navigate(key) {
  const value = typeof key === 'string' ? { page: key } : key
  const page = value.page || value.key
  const cached = pageRoutes.get(page)
  const provided = value.refs === undefined ? { ...referencesForPage(page, route.value.refs), ...cached?.refs, ...safeReferences(value) } : safeReferences(value.refs)
  const next = parseWorkspaceRoute(workspaceHref({ ...cached, ...value, page, refs: provided }))
  if (value.mode && (value.mode === 'expert' || value.mode === 'guided')) next.mode = value.mode
  const replacing = next.page === activeKey.value && Object.keys(next.refs).some(id => route.value.refs[id] && next.refs[id] !== route.value.refs[id])
  if ((replacing && drafts[activeKey.value]) || replacesExtractionDraft(next)) { pendingNavigation.value = next; return }
  finishNavigation(next)
}
function finishNavigation(next) {
  const target = workspaceHref(next)
  if (target !== window.location.hash) window.history.pushState(null, '', target)
  commitRoute(next)
}
function replacesExtractionDraft(next) {
  return next.page === 'extraction' && activeKey.value !== 'extraction' && drafts.extraction
    && next.refs.runId && next.refs.runId !== pageRoutes.get('extraction')?.refs?.runId
}
function follow(event, key) {
  if (!isPlainNavigation(event)) return
  event.preventDefault()
  navigate(key)
}
function discardAndNavigate() {
  const next = pendingNavigation.value
  delete drafts[next?.page || activeKey.value]
  pendingNavigation.value = null
  if (pendingObjectChange) { const action = pendingObjectChange; pendingObjectChange = null; action() }
  else if (next) finishNavigation(next)
}

function handleGlobalKey(event) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    if (authRequired && !identity.value) return
    if (!mobileOpen.value && document.querySelector('[aria-modal="true"], dialog[open]')) return
    event.preventDefault()
    mobileOpen.value = !mobileOpen.value
  }
}


function restoreFromHistory() {
  const next = parseWorkspaceRoute(window.location.hash)
  const replacing = next.page === activeKey.value && Object.keys(next.refs).some(id => route.value.refs[id] && next.refs[id] !== route.value.refs[id])
  if ((replacing && drafts[activeKey.value]) || replacesExtractionDraft(next)) { window.history.replaceState(null, '', workspaceHref(route.value)); pendingNavigation.value = next; return }
  commitRoute(next, true)
}

onMounted(() => {
  if (authRequired) loadIdentity()
  else void loadGoldAccess()
  window.addEventListener('invoice:auth-expired', handleAuthExpired)
  window.history.replaceState(null, '', workspaceHref(route.value))
  window.addEventListener('beforeunload', beforeUnload)
  window.addEventListener('popstate', restoreFromHistory)
  window.addEventListener('hashchange', restoreFromHistory)
  window.addEventListener('keydown', handleGlobalKey)
  motionMediaQuery = window.matchMedia('(prefers-reduced-motion: reduce)')
  motionMediaQuery.addEventListener?.('change', handleMotionPreference)
  announceView()
})
onBeforeUnmount(() => {
  window.removeEventListener('invoice:auth-expired', handleAuthExpired)
  window.removeEventListener('popstate', restoreFromHistory)
  window.removeEventListener('hashchange', restoreFromHistory)
  window.removeEventListener('keydown', handleGlobalKey)
  window.removeEventListener('beforeunload', beforeUnload)
  motionMediaQuery?.removeEventListener?.('change', handleMotionPreference)
  document.body.classList.remove('drawer-open')
})

function handleAuthExpired() {
  clearTaskCache(true)
  identity.value = null
  goldAllowed.value = false
  authError.value = '会话已过期，请重新登录。'
}
</script>

<template>
  <LoginLanding v-if="authRequired && !identity" :loading="authLoading" :error="authError" :theme="theme" @sign-in="beginSignIn" @toggle-theme="toggleTheme" />
  <div v-else class="app-shell workspace-shell" :class="{ 'sidebar-collapsed': collapsed }">
    <a class="skip-link" href="#main-content" @click.prevent="focusMain">跳到页面内容</a>
    <RequestProgress />
    <aside class="workspace-sidebar" aria-label="工作台侧栏">
      <a class="product-brand" href="#dashboard" aria-label="返回总览" @click="follow($event, 'dashboard')">
        <img class="brand-symbol" src="/invoice-intelligence.png" alt="" width="34" height="34" />
        <span><strong>发票智能中枢</strong><small>Invoice Intelligence</small></span>
      </a>
      <WorkspaceNavigation :groups="groups" :pages="accessiblePages" :active-key="activeKey" :collapsed="collapsed" @follow="follow" />
      <footer><button class="sidebar-toggle" type="button" :aria-expanded="!collapsed" :aria-label="collapsed ? '展开侧栏' : '收起侧栏'" @click="toggleSidebar"><PanelLeftOpen v-if="collapsed" :size="19" aria-hidden="true" /><PanelLeftClose v-else :size="19" aria-hidden="true" /><span v-if="!collapsed">收起导航</span></button></footer>
    </aside>
    <header class="global-header workspace-header">
      <button class="icon-btn mobile-menu" type="button" aria-label="打开工作区导航" :aria-expanded="mobileOpen" aria-controls="feature-navigation" @click="mobileOpen = true"><Menu :size="20" aria-hidden="true" /></button>
      <div class="workspace-breadcrumb"><span>{{ activeGroup.label }}</span><span aria-hidden="true">/</span><strong>{{ active.label }}</strong></div>
      <a v-if="route.flow" class="top-task-switch" :href="workspaceHref({ ...route, mode: route.mode === 'expert' ? 'guided' : 'expert' })" @click="follow($event, { ...route, mode: route.mode === 'expert' ? 'guided' : 'expert' })">{{ route.mode === 'expert' ? '继续任务向导' : '切换专业视图' }}</a>
      <a v-else class="top-task-switch" href="#dashboard" @click="follow($event, 'dashboard')">选择任务</a>
      <div class="workspace-state">
        <i />
        <span><strong>{{ identity?.profile?.preferred_username || '项目工作区' }}</strong><small>{{ identity ? '已登录' : '访问权限由服务端校验' }}</small></span>
      </div>
      <button v-if="authRequired" class="icon-btn account-signout" title="退出登录" aria-label="退出登录" @click="clearTaskCache(); signOut()"><LogOut :size="18" /></button>
      <button class="icon-btn theme-toggle" :title="theme === 'dark' ? '切换浅色主题' : '切换深色主题'" :aria-label="theme === 'dark' ? '切换浅色主题' : '切换深色主题'" @click="toggleTheme"><Sun v-if="theme === 'dark'" :size="19" /><Moon v-else :size="19" /></button>
      <button ref="menuTriggerRef" class="icon-btn menu-trigger" title="检索全部功能（Ctrl+K）" aria-label="检索全部功能" aria-controls="feature-navigation" :aria-expanded="mobileOpen" @click="mobileOpen = true">
        <Search :size="20" />
      </button>
    </header>

    <main id="main-content" class="main-area" tabindex="-1">
      <div class="page-container" @input.capture="trackDraft" @change.capture="trackDraft">
        <TaskGuide v-if="route.flow" :route="route" :report="reports[activeKey]" @navigate="navigate" />
        <Transition name="page-swap" mode="out-in" @after-enter="announceView">
          <KeepAlive :key="sessionEpoch">
            <component :is="active.component" :key="active.key" :data-workspace-page="active.key" v-bind="active.key === 'admissions' ? { sourceExampleId, sourceRunId, sourceEvidenceId } : active.key === 'dashboard' ? { goldAllowed } : active.key === 'evaluations' ? { evaluationRunId: route.refs.evaluationRunId || '' } : {}" @navigate="navigate" @task-batch="updateBatchTask" />
          </KeepAlive>
        </Transition>
        <WorkflowContext v-if="!route.flow" :page="active" :pages="accessiblePages" @navigate="navigate" />
      </div>
    </main>

    <NotificationCenter />

    <LeaveDraftDialog :open="Boolean(pendingNavigation)" @cancel="pendingNavigation = null; pendingObjectChange = null" @discard="discardAndNavigate" />

    <Transition name="drawer-scrim">
      <div v-if="mobileOpen" class="nav-scrim" @click="mobileOpen = false" />
    </Transition>
    <Transition name="drawer-panel">
      <aside id="feature-navigation" ref="drawerRef" v-if="mobileOpen" class="function-drawer" aria-label="检索全部功能" aria-modal="true" role="dialog" tabindex="-1">
      <header>
        <div><small>功能导航</small><strong>全部工作区</strong></div>
        <button class="icon-btn" title="关闭菜单" aria-label="关闭功能检索" @click="mobileOpen = false"><X :size="19" /></button>
      </header>
      <label class="feature-search"><Search :size="18" /><input ref="featureSearchRef" v-model="featureQuery" type="search" placeholder="检索功能、流程或页面" aria-label="检索功能" @keydown.enter="filteredPages[0] && navigate(filteredPages[0].key)" /><kbd>Esc</kbd></label>
      <p class="feature-results" role="status">{{ filteredPages.length }} 个可用页面 · Enter 打开首个结果</p>
      <WorkspaceNavigation :groups="groups" :pages="filteredPages" :active-key="activeKey" @follow="follow" />
      </aside>
    </Transition>
  </div>
</template>
