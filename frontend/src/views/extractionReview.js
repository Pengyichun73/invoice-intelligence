export class ReviewSubmissionError extends Error {
  constructor(message, target = null) {
    super(message)
    this.name = 'ReviewSubmissionError'
    this.target = target
  }
}

export function actionableReviewFields(request) {
  return (request?.fields || []).filter((field) => field.field_path)
}

export function reviewDocumentNotices(request) {
  const grouped = new Map()
  for (const field of request?.fields || []) {
    if (field.field_path) continue
    const key = JSON.stringify([field.triggered_rules || [], field.reasons || []])
    const prior = grouped.get(key)
    if (prior) prior.occurrences += 1
    else grouped.set(key, { ...field, occurrences: 1 })
  }
  return [...grouped.values()]
}

export function fieldValueStatus(field, evidence = []) {
  if (field.present) return 'completed'
  const confirmed = field.value === null && evidence.some((item) =>
    item.field_path === field.path && item.source === 'human_correction'
      && item.validation_signals?.includes('human_confirmed'),
  )
  return confirmed ? 'confirmed_empty' : 'empty_unconfirmed'
}

export function bindingDiagnosticSummary(binding) {
  const decision = binding.binding_decision || {}
  const reasons = [...new Set([...(decision.reason_codes || []), ...(binding.association_reason_codes || [])])]
  if (decision.status === 'ignored' && reasons.includes('field_binding.explicit_non_target_sequence')) {
    return { code: 'explicit_non_target_sequence', message: '已排除明细序号或行号，不能作为批次号的标签。' }
  }
  const code = binding.diagnostics?.main_reason || (
    binding.role_conflicts?.length ? 'role_conflict'
      : reasons.some((reason) => /conflict|competition/.test(reason)) ? 'source_competition'
        : reasons.includes('field_binding.current_detail_column_without_total') ? 'detail_column_excluded'
          : reasons.some((reason) => ['field_binding.score_below_acceptance', 'field_binding.margin_below_acceptance'].includes(reason)) ? 'score_insufficient'
            : !binding.current_value_box ? 'value_link_missing'
              : !binding.association_verified ? 'structure_unverified'
                : decision.status !== 'accepted' ? 'binding_unresolved' : 'association_verified'
  )
  const messages = {
    role_conflict: '主体角色存在冲突',
    source_competition: '来源或值框存在竞争，需核对证据',
    detail_column_excluded: '明细列不作为整票合计来源',
    score_insufficient: '标签评分或候选分差不足',
    value_link_missing: '尚未关联到有效值框，标签评分见详情',
    structure_unverified: '值框已保存，结构关联尚未确定',
    binding_unresolved: '字段归属尚未通过绑定门禁',
    association_verified: '当前框关联已验证，最终字段门禁独立校验',
  }
  return { code, message: messages[code] || '来源结构尚未确定' }
}

export function bindingSemanticContext(binding, fieldPath = null) {
  if (binding.semantic_context) return binding.semantic_context
  const path = fieldPath || binding.binding_decision?.selected_canonical_field_path
    || binding.selected_canonical_field_path
  const contexts = new Map((binding.association_candidates || [])
    .filter((candidate) => (!path || candidate.field_path === path) && candidate.semantic_context)
    .map((candidate) => [JSON.stringify(candidate.semantic_context), candidate.semantic_context]))
  return contexts.size === 1 ? [...contexts.values()][0] : null
}

export function bindingDisplayLabel(binding, fieldPath = null) {
  const context = bindingSemanticContext(binding, fieldPath)
  const roles = (context?.components || []).filter((item) => item.verified && item.kind === 'region_title')
  if (roles.length > 1 && binding.role_support?.length === 1) {
    return `${binding.observed_label || ''}（区域归属存在竞争）`
  }
  return context?.display_label || binding.observed_label || ''
}

export function semanticContextReasons(binding) {
  const messages = {
    'semantic_context.label_box_missing': '标签框缺失',
    'semantic_context.observation_limit_exceeded': '当前范围文字过多，结构未确定',
    'semantic_context.region_unverified': '区域归属尚未验证',
    'semantic_context.repeated_header_boundary': '存在重复表头，不能跨段关联',
    'semantic_context.group_header_competition': '分组表头存在竞争',
    'semantic_context.qualifier_parent_unverified': '限定词的所属标签未确定',
    'semantic_context.summary_competition': '同一行存在多个汇总标记',
    'semantic_context.row_header_competition': '行头存在竞争',
    'semantic_context.detail_row': '当前关联属于明细行，不能据此确认整表合计',
    'semantic_context.value_reference_missing': '缺少唯一可核验的值框',
    'semantic_context.component_limit_exceeded': '结构组件过多，关系未确定',
  }
  return [...new Set((binding.semantic_context?.reason_codes || [])
    .map((reason) => messages[reason] || '结构关系尚未确定'))]
}

export function selectableOcrBoxes(binding, query = '') {
  return (binding.review_ocr_boxes || []).filter((box) =>
    !query.trim() || box.text.includes(query.trim()),
  )
}

const BINDING_REASONS = Object.freeze({
  'field_binding.compact_label_conflict': '标签可能对应多个标准字段',
  'field_binding.model_ambiguous': '标签含义不明确',
  'field_binding.model_candidate_not_top': '模型建议与综合排序不一致',
  'field_binding.model_retrieval_disagrees': '目录检索与模型建议不一致',
  'field_binding.model_rerank_disagrees': '候选重排与模型建议不一致',
  'field_binding.current_position_or_value_missing': '当前原件缺少可定位的标签或相邻值',
  'field_binding.current_context_missing': '当前原件缺少相邻位置证据',
  'field_binding.model_score_below_acceptance': '匹配得分不足',
  'field_binding.model_margin_below_acceptance': '候选区分度不足',
  'field_binding.negative_alias_match': '命中排除用别名',
  'field_binding.negative_context_anchor': '当前上下文与字段冲突',
  'field_binding.value_type_incompatible': '字段值类型不匹配',
  'field_binding.value_type_unavailable': '无法核对字段值类型',
})

export function fieldBindingFeedback(binding, fieldNames) {
  const decision = binding.binding_decision
  const path = binding.candidate_field_paths?.[0]
  const suggestion = path ? `${fieldNames[path] || path} · ${path}` : '暂无可靠候选'
  const score = Number.isFinite(decision?.top1_score)
    ? `匹配得分 ${decision.top1_score.toFixed(2)}` : '匹配得分未提供'
  const reasons = decision?.reason_codes?.filter((code) => code !== 'field_binding.model_guarded_match')
    .map((code) => BINDING_REASONS[code] || code) || []
  return `${suggestion}；${score}${reasons.length ? `；${reasons.join('、')}` : ''}`
}

export function associationEvidenceStatus(evidence) {
  if (!evidence.source_id?.startsWith('association:')) return null
  const reasons = evidence.reason_codes || []
  return reasons.includes('current_association_candidate')
    && reasons.includes('current_association_verified')
    && !reasons.includes('current_association_unverified')
    ? '当前关联已核实' : '待核实关联候选'
}

export function reviewValueCandidates(field, evidence = [], bindings = []) {
  if (!field?.field_path) return []
  const candidates = []
  const add = (value, metadata) => {
    if (typeof value !== 'string' || !value.trim()) return
    candidates.push({ ...metadata, value, id: `candidate-${candidates.length}` })
  }
  for (const binding of bindings) {
    for (const candidate of binding.association_candidates || []) {
      if (candidate.field_path !== field.field_path) continue
      const verified = binding.association_verified && binding.current_value_unique
        && (binding.selected_canonical_field_path || binding.binding_decision?.selected_canonical_field_path) === field.field_path
        && candidate.value_text === binding.current_value_text
        && JSON.stringify(candidate.value_box) === JSON.stringify(binding.current_value_box)
      add(candidate.value_text, {
        label: bindingDisplayLabel(binding, field.field_path) || '标签未记录',
        source: 'OCR', reference: binding.evidence_id,
        scope: candidate.source_scope, page: binding.page_number,
        box: candidate.value_box, verified: Boolean(verified),
      })
    }
  }
  for (const item of evidence) {
    if (item.field_path !== field.field_path) continue
    for (const value of item.candidate_values || []) {
      add(value, { label: '标签未记录', source: item.source_type,
        reference: item.source_id, page: item.page_number, box: item.bounding_box,
        verified: associationEvidenceStatus(item) === '当前关联已核实' })
    }
  }
  for (const value of field.candidate_values || []) {
    if (candidates.some((candidate) => candidate.value === value)) continue
    add(value, { label: '标签未记录', source: '字段候选', verified: false })
  }
  return candidates
}

export function applyReviewValueCandidate(fieldPath, value, values, nulls) {
  values[fieldPath] = value
  nulls[fieldPath] = false
}

export function selectedReviewAssociation(binding, fieldPath, selection) {
  if (!fieldPath || fieldPath === '__not_invoice_field__' || binding.role_conflicts?.length) return null
  if (Number.isInteger(selection)) {
    const candidate = binding.association_candidates?.[selection]
    if (candidate?.field_path !== fieldPath || !candidate.value_text?.trim()) return null
    return { fieldPath, value: candidate.value_text, page: binding.page_number, box: candidate.value_box }
  }
  if (typeof selection === 'string' && selection.startsWith('ocr:')) {
    const box = binding.review_ocr_boxes?.find(item => item.reference_id === selection.slice(4))
    if (!box?.text?.trim()) return null
    return { fieldPath, value: box.text, page: binding.page_number, box: box.bounding_box }
  }
  return null
}

const REVIEW_INPUTS = Object.freeze({
  bookkeeping_datetime: Object.freeze({ type: 'date', hint: '请选择日期' }),
  invoice_date: Object.freeze({ type: 'date', hint: '请选择日期' }),
})

export function reviewInputMetadata(fieldPath) {
  return REVIEW_INPUTS[fieldPath] || { type: 'text', hint: '请输入修正值' }
}

function parseReviewValue(value) {
  try { return JSON.parse(String(value)) } catch { return String(value) }
}

function isValidDateParts(year, month, day) {
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0)
  const monthDays = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
  return year >= 1 && month >= 1 && month <= 12 && day >= 1 && day <= monthDays[month - 1]
}

function normalizeDate(value, fieldPath) {
  const match = /^(\d{4})-(\d{2})-(\d{2})(?:T\d{1,2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})?)?$/.exec(value)
  if (!match || !isValidDateParts(Number(match[1]), Number(match[2]), Number(match[3]))) {
    throw new ReviewSubmissionError('请输入有效日期，格式为 YYYY-MM-DD', `field:${fieldPath}`)
  }
  return `${match[1]}-${match[2]}-${match[3]}`
}

function normalizeReviewValue(fieldPath, value) {
  const text = String(value).trim()
  if (fieldPath === 'bookkeeping_datetime' || fieldPath === 'invoice_date') {
    return normalizeDate(text, fieldPath)
  }
  const amounts = ['invoice_total_amount', 'invoice_total_tax_amount', 'invoice_total_tax_price']
  return amounts.includes(fieldPath) ? parseReviewValue(value) : String(value)
}

export function focusReviewTarget(target, resolveElement) {
  if (!target || typeof resolveElement !== 'function') return false
  const element = resolveElement(target)
  if (!element) return false
  for (let parent = element.parentElement; parent; parent = parent.parentElement) {
    if (parent.tagName === 'DETAILS') parent.open = true
  }
  element.scrollIntoView?.({ behavior: 'smooth', block: 'center' })
  element.querySelector?.('[aria-invalid="true"], [data-review-control]:not([disabled]), select:not([disabled]), input:not([disabled])')?.focus?.()
  return true
}

function setPath(target, fieldPath, value) {
  const parts = fieldPath.split('.')
  let current = target
  parts.slice(0, -1).forEach((part) => { current = current[part] ||= {} })
  current[parts.at(-1)] = value
}

export function buildReviewSubmission({
  currentInvoice,
  reviewFields,
  reviewBindings,
  reviewActions,
  reviewValues,
  reviewReasons,
  bindingSelections,
  bindingReasons,
  bindingAssociations = {},
  reviewNulls = {},
}) {
  if (!currentInvoice || typeof currentInvoice !== 'object') {
    throw new ReviewSubmissionError('审核上下文没有可修正的 InvoiceExtraction')
  }

  const selectedBindings = reviewBindings.filter((item) =>
    bindingSelections[item.evidence_id] || bindingReasons[item.evidence_id]?.trim()
    || bindingAssociations[item.evidence_id] !== undefined,
  )
  const incompleteBinding = selectedBindings.find(
    (item) => !bindingSelections[item.evidence_id] || !bindingReasons[item.evidence_id]?.trim(),
  )
  if (incompleteBinding) {
    throw new ReviewSubmissionError(
      '每条字段绑定都必须选择标准字段或非目标字段，并填写原因',
      `binding:${incompleteBinding.evidence_id}`,
    )
  }

  const fields = reviewFields.map((field) => {
    const fieldPath = field.field_path
    const action = reviewActions[fieldPath]
    const reason = reviewReasons[fieldPath]?.trim() || null
    if (!['confirm_correct', 'correct', 'confirm_incorrect'].includes(action)) {
      throw new ReviewSubmissionError('请先选择该字段的审核决定', `field:${fieldPath}`)
    }
    if (['correct', 'confirm_incorrect'].includes(action) && !reason) {
      throw new ReviewSubmissionError('修正或否定字段必须填写原因', `field:${fieldPath}`)
    }
    if (action === 'correct' && !reviewNulls[fieldPath] && !String(reviewValues[fieldPath] ?? '').trim()) {
      throw new ReviewSubmissionError('选择人工修正后必须填写新的字段值', `field:${fieldPath}`)
    }
    if (action === 'correct' && reviewNulls[fieldPath] && field.current_value === null) {
      throw new ReviewSubmissionError('当前值已经为空；确认原件无此数据时，请选择“明确确认正确”', `field:${fieldPath}`)
    }
    return {
      field_path: fieldPath,
      action,
      reason,
      ...(action === 'confirm_incorrect' ? { rejected_value: field.current_value } : {}),
    }
  })

  if (!fields.length && !selectedBindings.length) {
    throw new ReviewSubmissionError('当前审核任务没有可提交的字段或字段绑定决定')
  }

  for (const binding of selectedBindings) {
    const path = bindingSelections[binding.evidence_id]
    const index = bindingAssociations[binding.evidence_id]
    if (path === '__not_invoice_field__' || index === undefined) continue
    if (typeof index === 'string' && index.startsWith('ocr:')) {
      if (!binding.review_ocr_boxes?.some((box) => box.reference_id === index.slice(4))) {
        throw new ReviewSubmissionError('OCR 框引用已变化，请重新选择', `binding:${binding.evidence_id}`)
      }
      continue
    }
    const candidate = binding.association_candidates?.[index]
    if (!Number.isInteger(index) || index < 0 || candidate?.field_path !== path) {
      throw new ReviewSubmissionError('关联候选已变化，请重新点选当前字段的 OCR 框', `binding:${binding.evidence_id}`)
    }
  }

  const payload = {
    document_type: null,
    fields,
    field_bindings: selectedBindings.map((item) => ({
      evidence_id: item.evidence_id,
      action: bindingSelections[item.evidence_id] === '__not_invoice_field__' ? 'ignore' : 'map',
      selected_canonical_field_path: bindingSelections[item.evidence_id] === '__not_invoice_field__'
        ? null
        : bindingSelections[item.evidence_id],
      reason: bindingReasons[item.evidence_id].trim(),
      ...(bindingSelections[item.evidence_id] !== '__not_invoice_field__'
        && Number.isInteger(bindingAssociations[item.evidence_id])
        ? { selected_association_index: bindingAssociations[item.evidence_id] }
        : {}),
      ...(bindingSelections[item.evidence_id] !== '__not_invoice_field__'
        && typeof bindingAssociations[item.evidence_id] === 'string'
        && bindingAssociations[item.evidence_id].startsWith('ocr:')
        ? { selected_ocr_reference: bindingAssociations[item.evidence_id].slice(4) } : {}),
    })),
  }
  if (fields.some((item) => item.action === 'correct')) {
    const correctedInvoice = JSON.parse(JSON.stringify(currentInvoice))
    fields.filter((item) => item.action === 'correct').forEach((item) => {
      setPath(
        correctedInvoice,
        item.field_path,
        reviewNulls[item.field_path]
          ? null
          : normalizeReviewValue(item.field_path, reviewValues[item.field_path]),
      )
    })
    payload.corrected_invoice = correctedInvoice
  }
  const reviewedInvoice = payload.corrected_invoice || currentInvoice
  for (const binding of payload.field_bindings) {
    const hasBox = binding.selected_ocr_reference || Number.isInteger(binding.selected_association_index)
    if (!hasBox) continue
    const value = reviewedInvoice[binding.selected_canonical_field_path]
    if (value === null) {
      throw new ReviewSubmissionError('审核值为空，无需选择 OCR 值框；请取消选框，标签归属可单独确认', `binding:${binding.evidence_id}`)
    }
    const evidence = selectedBindings.find((item) => item.evidence_id === binding.evidence_id)
    const text = binding.selected_ocr_reference
      ? evidence.review_ocr_boxes.find((box) => box.reference_id === binding.selected_ocr_reference)?.text
      : evidence.association_candidates[binding.selected_association_index]?.value_text
    const typedFields = new Set(['invoice_date', 'bookkeeping_datetime',
      'invoice_total_amount', 'invoice_total_tax_amount', 'invoice_total_tax_price'])
    if (!typedFields.has(binding.selected_canonical_field_path)
        && typeof value === 'string' && typeof text === 'string' && value !== text) {
      throw new ReviewSubmissionError('所选 OCR 框内文字与最终审核值不一致；请重新选框或取消框关联。选框不会修改业务值', `binding:${binding.evidence_id}`)
    }
  }
  return payload
}

export function buildReviewSubmissionEnvelope({ expectedRevision, leaseToken, correction }) {
  if (!Number.isInteger(expectedRevision) || expectedRevision < 1) {
    throw new ReviewSubmissionError('审核任务版本无效')
  }
  if (typeof leaseToken !== 'string' || leaseToken.length !== 64) {
    throw new ReviewSubmissionError('审核租约无效，请重新领取审核任务')
  }
  if (!correction || typeof correction !== 'object') {
    throw new ReviewSubmissionError('审核决定不能为空')
  }
  return {
    expected_revision: expectedRevision,
    lease_token: leaseToken,
    correction,
  }
}
