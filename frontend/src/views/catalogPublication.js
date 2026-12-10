export function catalogPublicationStatus(item) {
  return item.publication_status || (item.is_active ? 'active' : 'unknown')
}

export function catalogPublicationLabel(item) {
  return {
    active: '当前活动目录', included: '已纳入活动目录', partial: '部分待发布',
    pending: '待发布来源', historical: '历史版本', empty: '无批准别名',
    invalid: '已失效', unknown: '发布关系待核对',
  }[catalogPublicationStatus(item)] || '发布关系待核对'
}

export function defaultGovernancePublication(overview) {
  return { validation_mode: 'governance', release_scope: overview?.released_binding?.index_version ? 'paired' : 'field_only' }
}

export function defaultCatalogSelection(versions) {
  return versions.filter(item => item.is_valid && item.approved_alias_count > 0
    && ['active', 'partial', 'pending'].includes(catalogPublicationStatus(item)))
    .map(item => item.catalog_version)
}

export function filterCatalogVersions(versions, filter) {
  return versions.filter(item => filter === 'all'
    || (filter === 'history' && ['historical', 'invalid', 'included', 'empty'].includes(catalogPublicationStatus(item)))
    || (filter === 'pending' ? ['partial', 'pending', 'unknown'].includes(catalogPublicationStatus(item))
      : catalogPublicationStatus(item) === filter))
}

export function preserveCatalogSelection(versions, selected) {
  return [...new Set(selected)]
}

export function aliasPublicationLabel(item, versions, overview) {
  if (item.status !== 'approved') return ''
  if (Array.isArray(overview?.alias_publication)) {
    const rule = overview.alias_publication.find(rule => rule.catalog_version === item.promoted_catalog_version
      && rule.field_path === item.canonical_field_path && rule.normalized_alias === item.normalized_alias && !rule.is_negative)
    return rule ? { released: '已纳入正式使用目录', blocked: '已纳入活动目录，正式发布未核验一致', pending: '已批准待发布' }[rule.publication_status] || '发布关系待核对'
      : '已批准，当前有效发布规则未确认'
  }
  const source = versions.find(version => version.catalog_version === item.promoted_catalog_version)
  if (!source) return '已批准，发布关系待核对'
  if (['active', 'included'].includes(catalogPublicationStatus(source))) {
    return overview?.release_status === 'consistent' ? '已纳入正式使用目录' : '已纳入活动目录，正式发布未核验一致'
  }
  if (catalogPublicationStatus(source) === 'partial') return '来源目录部分待发布，需核对具体规则'
  if (!source.is_valid) return '来源目录已失效'
  if (catalogPublicationStatus(source) === 'historical') return '历史目录，当前生效关系待核对'
  return '已批准待发布'
}

export function publicationStageLabel(status) {
  return { snapshot: '快照已固定', index_pending: '索引准备中', index_ready: '索引就绪',
    waiting_cost_confirmation: '等待费用确认', validation: '验收状态待核对',
    waiting_switch: '等待受控切换', completed: '发布已核验',
    catalog_issued: '字段索引已签发', case_index_pending: '配套案例索引准备中',
    case_index_ready: '配套案例索引就绪', memory_validation: '组合验收状态待核对',
    waiting_memory_cost_confirmation: '等待组合验收费用确认',
    snapshot_changed: '输入快照已变化', publication_changed: '发布状态已变化',
    waiting_resume: '组合已核验，等待恢复接收', rolled_back: '已恢复原发布组合',
    in_progress_or_unknown: '执行中或结果未确认' }[status] || '状态待核对'
}

export function publicationStep(current) {
  const { status, release_scope, validation_mode, overview, case_projection_counts: counts } = current
  if (current.new_request_required) return '运行版本已变化，请按最新规则重新预览。'
  if (status === 'completed') return release_scope === 'field_only' ? '字段目录和字段索引已生效。' : '字段与案例组合已生效。'
  if (['waiting_switch', 'rolled_back'].includes(status)) {
    const stage = status === 'rolled_back' ? '已回滚，原发布组合已恢复' : '发布依据已保存，等待切换'
    return `${stage}。${overview?.runtime_available ? '可执行受控切换。' : '等待运维核对切换适配器。'}`
  }
  if (status === 'waiting_resume') return '切换结果已核验，入口仍暂停。请读取事实并恢复接收。'
  if (status === 'catalog_issued') return validation_mode === 'governance' ? '字段投影已就绪，下一步准备案例索引。' : '字段索引验收已签发，下一步准备配套案例索引。'
  if (status === 'case_index_pending' && (counts?.failed || counts?.invalidated)) return '存在失败或失效的案例投影，请核对投影明细。'
  if (status === 'case_index_pending' && counts?.processing) return '案例投影处理中，请读取最新进度。'
  if (['index_ready', 'case_index_ready'].includes(status)) return validation_mode === 'governance' ? '投影已就绪，下一步检查来源与索引。' : '投影已就绪，下一步生成验收预检。'
  return publicationStageLabel(status)
}

export function publicationManualAcceptanceAllowed(current) {
  return Boolean(current?.stages?.prepare && !current.new_request_required
    && !current.stages.validation && !current.stages.memory_validation
    && !current.stages.acceptance)
}

export async function issuePublicationWithRecovery(id, body, api) {
  try {
    return await api.issueCatalogPublication(id, body)
  } catch (error) {
    if (error.code !== 'request_timeout') throw error
    let saved
    try { saved = await api.catalogPublication(id) } catch { throw error }
    const kind = body?.kind || 'catalog'
    if (saved.publication_id === id && saved.stages?.[`${kind}_issue`]
      && (kind !== 'memory' || saved.stages.acceptance)) return saved
    error.message = '签发等待超时，服务端结果尚未确认，请读取最新状态后再操作。'
    throw error
  }
}

export async function prepareCasesWithRecovery(id, api) {
  try {
    return await api.preparePublicationCases(id)
  } catch (error) {
    if (!['request_timeout', 'network_unavailable', 'http_502', 'http_504'].includes(error.code)) throw error
    error.message = '配套案例索引准备连接已中断，服务端结果尚未确认，请读取最新状态，勿重复提交。'
    let saved
    try { saved = await api.catalogPublication(id) } catch { throw error }
    if (saved.publication_id === id && (saved.stages?.case_prepare
      || (saved.status === 'in_progress_or_unknown'
        && ['case_prepare_inspect_saved_state', 'case_prepare_v2_inspect_saved_state'].includes(saved.reason_code)))) return saved
    throw error
  }
}

export function casePreparationRunning(current) {
  return current?.status === 'in_progress_or_unknown'
    && ['case_prepare_inspect_saved_state', 'case_prepare_v2_inspect_saved_state'].includes(current.reason_code)
}

export function createCaseProgressPoller(api, onState, onReadError, {
  schedule = setTimeout, cancel = clearTimeout, intervalMs = 10000,
} = {}) {
  let generation = 0
  let timer = null
  function stop() {
    generation++
    if (timer !== null) cancel(timer)
    timer = null
  }
  function start(id) {
    stop()
    const active = generation
    async function read() {
      timer = null
      try {
        const saved = await api.catalogPublication(id)
        if (generation === active && saved?.publication_id === id) onState(saved)
      } catch {
        if (generation === active) onReadError()
      } finally {
        if (generation === active) timer = schedule(read, intervalMs)
      }
    }
    timer = schedule(read, intervalMs)
  }
  return { start, stop }
}

export function projectionRecoveryReason(code) {
  return {
    'projection.retry_budget_exhausted': '尝试次数已达上限，需排查根因后建立新请求',
    'source.fixed_membership_missing': '不属于固定的合格来源清单',
    'source.current_admission_unavailable': '当前案例无效或准入未通过',
    'source.fixed_snapshot_changed': '来源指纹或准入版本已变化，需建立新请求',
    'source.pattern_unverified': '当前来源关联仍未通过核验，请核对案例来源',
    'source.pattern_checksum_changed': '来源模式已变化，不能继续使用原快照',
  }[code] || '来源状态未确认，请查看技术详情'
}

export function publicationFreshSubmission(current) {
  if (!current || current.new_request_required || !current.request_limits
    || !['validation', 'memory_validation'].includes(current.status)) return null
  if (current.manual_resubmission_unlimited !== true &&
    (!Number.isInteger(current.cumulative_budget?.remaining) || current.cumulative_budget.remaining <= 0)) return null
  const kind = current.status === 'memory_validation' ? 'memory' : 'catalog'
  const validation = kind === 'memory' ? current.memory_validation : current.validation
  const reference = validation?.preview_reference
  if (validation?.status !== 'failed' || validation.fresh_submission_allowed !== true
    || !validation.run_id || !reference?.object_id || !/^[a-f0-9]{64}$/.test(reference.checksum)
    || !current.stages?.[kind === 'memory' ? 'memory_cost' : 'cost']
    || current.stages?.[`${kind}_issue`] || current.stages?.acceptance) return null
  return { kind, validation }
}

export function publicationBudgetLabel(current) {
  const budget = current?.cumulative_budget
  if (!budget) return ''
  return current.manual_resubmission_unlimited === true
    ? `累计发送预留 ${budget.reserved}；人工独立验收不限次数，不受累计发送额度限制。`
    : `累计发送预留 ${budget.reserved} / ${budget.limit}，剩余 ${budget.remaining}。重试及恢复共享此额度。`
}

export function createPublicationResubmission(createId = () => crypto.randomUUID().replaceAll('-', '')) {
  const submissions = new Map()
  return (current, reason) => {
    const eligible = publicationFreshSubmission(current)
    if (!eligible || typeof reason !== 'string' || !reason.trim() || reason.trim().length > 2000) {
      throw new Error('当前验收尚不具备独立重提条件，请读取最新状态并填写原因。')
    }
    const { kind, validation } = eligible
    const reference = validation.preview_reference
    const key = JSON.stringify([current.publication_id, kind, validation.run_id, reference])
    const saved = submissions.get(key)
    if (saved) {
      if (saved.reason !== reason.trim()) throw new Error('上次提交尚未确认，请保留原操作原因并读取服务端状态。')
      return saved
    }
    const body = { kind, preview_reference: { ...reference }, reason: reason.trim(),
      resubmission_id: createId(), fresh_execution: true }
    submissions.set(key, body)
    return body
  }
}
