// 页面只连接现有能力；流程顺序不代表后台任务进度。
export const workspacePages = {
  'review-queue': { purpose: '按状态查找我提交的发票，继续人工审核', next: ['extraction'] },
  dashboard: { purpose: '集中查看待办与运行事实', next: ['extraction', 'admissions', 'conflicts'] },
  extraction: { purpose: '上传原件 → 提取 → 核对证据 → 提交审核', next: ['admissions', 'alias-annotations'] },
  admissions: { purpose: '核对来源和质量 → 作出准入决定 → 查看案例', next: ['examples', 'conflicts', 'audits'] },
  examples: { purpose: '分区查看正例、纠错例和负例 → 核对来源与投影', next: ['admissions', 'indexes', 'effectiveness'] },
  semantics: { purpose: '审批字段映射 → 合并目录 → 准备发布 → 验收与切换', next: ['alias-annotations', 'alias-list', 'indexes'] },
  'alias-annotations': { purpose: '选择原件 → 核对标签和标准字段 → 提交映射候选', next: ['semantics', 'alias-list', 'conflicts'] },
  'alias-list': { purpose: '按标准字段查看同义名及治理状态', next: ['alias-annotations', 'semantics', 'conflicts'] },
  conflicts: { purpose: '查看竞争证据 → 解决或忽略冲突 → 跟进重新评估', next: ['admissions', 'semantics', 'audits'] },
  indexes: { purpose: '选择索引 → 核对投影与验收 → 执行受控治理', next: ['semantics', 'examples', 'audits'] },
  evaluations: { purpose: '读取指定评估报告 → 核对指标及版本', next: ['operations', 'effectiveness', 'model-effectiveness'] },
  effectiveness: { purpose: '区分调用事实、审核事实和独立配对收益', next: ['evaluations', 'gold', 'frozen-gold'] },
  'model-effectiveness': { purpose: '按时间和任务查看模型调用、失败与效果证据', next: ['effectiveness', 'evaluations', 'audits'] },
  gold: { purpose: '核对当前原件 → 独立标注 → 裁决并冻结', next: ['frozen-gold', 'effectiveness'] },
  'frozen-gold': { purpose: '按模板组查看冻结数据、字段与原件', next: ['gold', 'effectiveness', 'evaluations'] },
  operations: { purpose: '查看任务 → 核对可信版本 → 显式提交治理决定', next: ['evaluations', 'model-effectiveness', 'audits'] },
  audits: { purpose: '按资源、动作与技术关联标识追踪操作事实', next: ['admissions', 'conflicts', 'operations'] },
}

export function visiblePages(groups, goldAllowed) {
  return groups.flatMap(group => group.items
    .filter(item => goldAllowed || !['gold', 'frozen-gold'].includes(item.key))
    .map(item => ({ ...item, group: group.key, groupLabel: group.label, ...workspacePages[item.key] })))
}

export function searchPages(pages, query) {
  const terms = String(query || '').trim().toLocaleLowerCase().split(/\s+/).filter(Boolean)
  return pages.filter(page => terms.every(term =>
    `${page.label} ${page.groupLabel} ${page.key} ${page.purpose}`.toLocaleLowerCase().includes(term)))
}

export function restoredView(hash, stored, allowedKeys) {
  const requested = hash.replace(/^#/, '').split('?')[0]
  if (requested) return allowedKeys.has(requested) ? requested : 'dashboard'
  return allowedKeys.has(stored) ? stored : 'dashboard'
}

const step = (key, label, page, description, anchor = '') => ({ key, label, page, description, anchor })
export const taskDefinitions = Object.freeze({
  invoice: { label: '处理发票', page: 'extraction', description: '上传原件，核对字段与证据，完成需要人工确认的内容。', steps: [
    step('upload', '选择原件', 'extraction', '选择单张或批量处理，检查待上传文件。', '.upload-surface'),
    step('extract', '提取状态', 'extraction', '查看实际运行状态；已有运行可按编号恢复查询。', '.stage-strip'),
    step('review', '核对证据', 'extraction', '对照原件检查结果；需要审核时明确提交决定。', '#invoice-results'),
    step('result', '结果与后续', 'extraction', '查看服务端保存的结果，按需进入字段标注或记忆准入。', '#invoice-results'),
  ] },
  memory: { label: '审批记忆准入', page: 'admissions', description: '核对审核来源与质量，再决定案例是否可以用于长期检索。', steps: [
    step('select', '选择候选', 'admissions', '通过现有筛选找到待处理候选。', '.list-surface'),
    step('evidence', '来源与质量', 'admissions', '查看当前原件、审核事实和质量诊断。', '.detail-surface'),
    step('decision', '准入决定', 'admissions', '根据当前状态选择批准、隔离、拒绝或重新评估。', '.detail-surface'),
    step('result', '结果与案例', 'admissions', '核对服务端返回状态，按需查看案例和审计。', '.detail-surface'),
  ] },
  catalog: { label: '维护字段与发布', page: 'alias-annotations', description: '从原件字段标注到目录与配套案例的受控发布。', steps: [
    step('labels', '原件标注', 'alias-annotations', '选择原件，为标签指定标准字段，提交映射候选。'),
    step('aliases', '候选审批', 'semantics', '审批字段候选；已有合格候选可直接进入目录准备。'),
    step('prepare', '目录准备', 'semantics', '核对合并来源与快照，显式准备目录和索引。'),
    step('validation', '发布前检查', 'semantics', '核对批准来源、冲突和索引完整性；字段先行不要求案例，Gold 准确性评估保持独立。'),
    step('activate', '切换与结果', 'semantics', '核对已签发的完整组合，显式确认切换并读取结果。'),
  ] },
  index: { label: '维护索引', page: 'indexes', description: '核对索引、投影和验收事实，再执行现有治理操作。', steps: [
    step('select', '选择索引', 'indexes', '选择索引类型和版本，读取当前记录。', '.index-mode'),
    step('health', '投影与健康', 'indexes', '检查权威投影计数、完整性与检索状态。', '.index-facts'),
    step('action', '维护与验收', 'indexes', '按现有前置条件选择投影、重建或验收操作。'),
    step('result', '确认与结果', 'indexes', '核对目标版本与验收引用，显式提交操作并读取结果。'),
  ] },
  gold: { label: '独立 Gold 标注', page: 'gold', description: '在当前原件上独立标注、处理分歧并冻结结果。', steps: [
    step('select', '选择原件', 'gold', '查找待标注原件；历史版本仍按原有边界查看。'),
    step('annotate', '独立标注', 'gold', '核对原件，填写各字段的标注与证据。'),
    step('adjudicate', '比较与裁决', 'gold', '比较已有标注，明确处理字段分歧。'),
    step('freeze', '冻结与查看', 'gold', '核对冻结条件，显式执行冻结；历史记录不自动修订。'),
  ] },
  operation: { label: '执行后台治理', page: 'operations', description: '查找任务，核对当前版本和可执行操作，再明确提交决定。', steps: [
    step('select', '查找任务', 'operations', '选择评估、训练、晋升或交易候选，读取目标。'),
    step('inspect', '核对状态', 'operations', '查看目标状态、可信修订号和操作条件。'),
    step('decision', '明确决定', 'operations', '填写现有操作所需信息，核对确认快照后提交。'),
    step('result', '结果与审计', 'operations', '查看保存结果；已登记不等于后台已完成。'),
  ] },
})
export const routeReferenceKeys = Object.freeze(['runId', 'evaluationRunId', 'batchId', 'documentId', 'admissionId', 'exampleId', 'evidenceId', 'publicationId', 'indexVersion', 'indexType', 'jobId', 'jobType', 'candidateId', 'transactionId'])
export function safeReferences(value = {}) {
  return Object.fromEntries(routeReferenceKeys.filter(key => typeof value[key] === 'string' && /^[A-Za-z0-9_.:-]{1,256}$/.test(value[key])).map(key => [key, value[key]]))
}
export function referencesForPage(page, refs = {}) {
  const keys = {
    evaluations: ['evaluationRunId'],
    extraction: ['runId', 'batchId', 'documentId'], admissions: ['runId', 'exampleId', 'evidenceId', 'admissionId'],
    examples: ['runId', 'exampleId'], 'alias-annotations': ['runId'], semantics: ['publicationId'],
    indexes: ['indexVersion', 'indexType'], gold: ['documentId'], operations: ['jobId', 'jobType', 'candidateId', 'transactionId'],
  }[page] || []
  return Object.fromEntries(Object.entries(safeReferences(refs)).filter(([key]) => keys.includes(key)))
}
export function defaultFlow(page) {
  return Object.entries(taskDefinitions).find(([, task]) => task.page === page)?.[0] || (page === 'semantics' ? 'catalog' : '')
}
export function parseWorkspaceRoute(hash, stored = '') {
  const [requested, query = ''] = String(hash || '').replace(/^#/, '').split('?')
  const page = requested ? (Object.hasOwn(workspacePages, requested) ? requested : 'dashboard') : (Object.hasOwn(workspacePages, stored) ? stored : 'dashboard')
  const params = new URLSearchParams(query)
  const candidate = params.get('flow') || defaultFlow(page)
  const definition = taskDefinitions[candidate]
  const flow = definition && (definition.steps.some(item => item.page === page) || definition.pages?.includes(page)) ? candidate : ''
  const steps = taskDefinitions[flow]?.steps || []
  const selected = steps.find(item => item.key === params.get('step') && item.page === page) || steps.find(item => item.page === page)
  return { page, mode: params.get('mode') === 'expert' || !flow ? 'expert' : 'guided', flow, step: selected?.key || '', refs: safeReferences(Object.fromEntries(params)) }
}
export function workspaceHref(route) {
  const normalized = parseWorkspaceRoute(`#${route.page}`)
  const params = new URLSearchParams()
  const flow = route.flow ?? normalized.flow
  if (route.mode === 'expert') params.set('mode', 'expert')
  if (flow && (taskDefinitions[flow]?.steps.some(item => item.page === normalized.page) || taskDefinitions[flow]?.pages?.includes(normalized.page))) {
    params.set('flow', flow)
    const selected = taskDefinitions[flow].steps.find(item => item.key === route.step && item.page === normalized.page)
    if (selected) params.set('step', selected.key)
  }
  for (const [key, value] of Object.entries(safeReferences(route.refs))) params.set(key, value)
  return `#${normalized.page}${params.size ? `?${params}` : ''}`
}
export function isPlainNavigation(event) {
  return !event.defaultPrevented && event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey
}
