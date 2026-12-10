import { INVOICE_FIELDS, formatFieldValue, formatScore, localizedText } from '../api/client.js'
import { bindingDisplayLabel } from './extractionReview.js'

export function reviewBindingsForField(bindings, path) {
  return (bindings || []).filter(binding => binding.binding_decision?.status !== 'ignored' && (
    binding.binding_decision?.selected_canonical_field_path === path
    || binding.candidate_field_paths?.includes(path)
    || binding.association_candidates?.some(candidate => candidate.field_path === path)
  )).sort((a, b) => bindingPriority(b, path) - bindingPriority(a, path))
}

function bindingPriority(binding, path) {
  return (binding.binding_decision?.selected_canonical_field_path === path ? 8 : 0)
    + (binding.candidate_field_paths?.[0] === path ? 4 : 0)
    + (binding.current_value_box ? 2 : 0) + (binding.bounding_box ? 1 : 0)
}

export function fieldLocation(bindings, path) {
  const candidates = reviewBindingsForField(bindings, path).filter(binding =>
    binding.current_value_box && binding.bounding_box && !binding.role_conflicts?.length
    && (binding.binding_decision?.selected_canonical_field_path === path
      || binding.candidate_field_paths?.[0] === path))
  const unique = new Map(candidates.map(binding => [
    JSON.stringify([binding.page_number, binding.image_reference, binding.current_value_box]), binding,
  ]))
  if (unique.size !== 1) return null
  const binding = [...unique.values()][0]
  return { page_number: binding.page_number, bounding_box: binding.current_value_box }
}

export function reviewFieldLocation(bindings, evidence, path) {
  const location = fieldLocation(bindings, path)
  if (location) return location
  const boxes = evidence.filter(item => item.field_path === path && item.bounding_box && item.page_number)
  if (!boxes.length || boxes.some(item => item.page_number !== boxes[0].page_number
    || JSON.stringify(item.bounding_box) !== JSON.stringify(boxes[0].bounding_box))) return null
  return { page_number: boxes[0].page_number, bounding_box: boxes[0].bounding_box }
}

const REASON_LABELS = {
  field_binding_unresolved: '字段归属或值框尚未核实',
  missing_field_binding: '缺少字段级视觉证据',
  binding_not_unique: '字段绑定不是唯一候选',
  value_box_missing: '缺少可定位的值框',
  label_observation_missing: '缺少可追溯的 OCR 标签',
  source_not_selected: '尚未选择来源证据',
  structure_unverified: '标签和值框的结构关系未验证',
  score_insufficient: '关联评分不足',
  competing_binding: '存在字段或值框竞争',
  role_conflict: '主体角色存在冲突',
  reviewed_value_or_binding_mismatch: '审核值与来源绑定不一致',
  layout_evidence_missing: '没有形成可验证的布局关联证据',
  field_assignment_ambiguous: '同一标签对应多个字段候选',
  selected_association_unverified: '选中的标签和值框关系未验证',
  value_position_unresolved: '值框位置无法唯一确定',
  summary_row_not_unique: '汇总行不唯一',
  repeated_header_boundary: '重复表头形成了新的表格边界',
  multiple_source_claims: '存在多个有效来源主张',
  date_field_excluded: '日期字段按规则不生成别名候选',
  empty_value_excluded: '空值不生成别名候选',
  unrecognized_value_excluded: '未识别值不生成别名候选',
  already_canonical_label: '原始字段名不生成同义候选',
  already_in_catalog: '候选已在活动目录中',
  existing_governance_candidate: '候选已存在于治理列表',
  schema_validation: '字段 Schema 校验未通过',
  source_scope_mismatch: '标签和值框的来源范围不一致',
  scope_mismatch: '来源身份或范围不一致',
  region_mismatch: '来源页码或区域与保存关联不一致',
  source_revision_scope_mismatch: '来源修订与当前证据范围不一致',
  automatic_binding_snapshot_mismatch: '来源绑定与保存快照不一致',
  selected_ocr_reference_invalid: '所选值框引用无效',
  selected_label_reference_invalid: '所选标签引用无效',
  source_conflict: 'OCR 与视觉识别的取值不一致',
  source_whitespace_difference: '当前表达仅空白位置不同，尚未通过等价核验',
  source_hyphen_spacing_difference: '编号连字符两侧排版空白不同，原冲突仍待确认',
  missing_value_unconfirmed: '当前为空，是否缺失或不适用尚未确认',
  value_unreadable_unconfirmed: '当前视觉报告不清，不能判定为正常缺失',
  amount_total_unverified: '金额、税额与价税合计的勾稽校验未通过',
  role_conflicting: '主体角色存在冲突',
  shared_value_box: '当前值框被其他字段占用',
  multiple_value_claims: '存在多个有效来源主张',
  association_unverified: '标签和值框的结构关系未验证',
  party_assignment_unverified: '当前来源的主体角色尚未核实',
  role_support_missing: '当前来源缺少主体角色证据',
  required_alias_context_missing: '标签缺少必要的上下文证据',
  date_label_exact_match_required: '日期标签未匹配准确字段名或批准别名',
  collection_purchase_conflict: '标签与收票方式的语义存在冲突',
  negative_alias_match: '标签命中了排除别名',
  negative_context_anchor: '标签命中了排除上下文',
  score_below_acceptance: '标签评分不足',
  margin_below_acceptance: '候选分差不足',
  model_score_below_acceptance: '标签评分不足',
  model_margin_below_acceptance: '候选分差不足',
  rerank_score_below_threshold: '标签重排评分不足',
  ambiguous_candidates: '字段候选尚未区分',
  party_role_conflicting: '主体角色存在冲突',
  value_box_competition: '当前值框存在字段竞争',
  duplicate_field_label: '同一字段存在多个来源标签',
  group_header_competition: '分组表头存在竞争',
  summary_competition: '汇总来源存在竞争',
  amount_group_current_evidence: '金额组当前证据尚未完整核实',
}

function reasonText(reason) {
  const code = String(reason || '').split(':').at(-1).split('.').at(-1)
  return REASON_LABELS[code] || localizedText(reason || '请核对原件')
}

export function primaryBlocker(field) {
  if (field?.primary_blocker) return reasonText(field.primary_blocker)
  const reasons = field?.reasons || field?.reason_codes || []
  if (!reasons.length) return field?.status === 'passed' ? '无' : '请核对原件'
  return reasonText(reasons[0])
}

export function presentationStatus(field) {
  if (field?.display_status) return field.display_status
  if (field?.status === 'passed' || field?.outcome === 'passed') return 'passed'
  const text = [...(field?.reasons || []), ...(field?.reason_codes || [])].join(' ').toLowerCase()
  if (/(conflict|competing|role_|multiple_source|真实冲突|竞争)/.test(text)) return 'conflicting'
  if (/(missing|unresolved|binding|structure|值框|关联|source_not_selected)/.test(text)) return 'review_required'
  return field?.status || 'review_required'
}

export function nextAction(field) {
  if (field?.next_action) return field.next_action
  const status = presentationStatus(field)
  if (status === 'passed') return '无需操作'
  if (status === 'conflicting') return '查看冲突证据并确认唯一来源'
  if (status === 'review_required') return '审核字段值，必要时选择标签和值框'
  return '查看保存证据'
}

export function fieldPresentation(field, context = null) {
  const result = {
    status: presentationStatus(field),
    blocker: primaryBlocker(field),
    next: nextAction(field),
    score: formatScore(field?.binding_decision?.top1_score),
    margin: formatScore(field?.binding_decision?.score_margin),
    value: formatFieldValue(field?.field_path, field?.current_value),
  }
  if (field?.display_status === 'passed' || field?.status === 'passed') return result
  if (field?.primary_blocker) {
    if (field.blocking_stage === 'semantic_score' && context) {
      const binding = reviewBindingsForField(context.bindings, field.field_path)[0]
      if (binding) {
        result.score = formatScore(binding.binding_decision?.top1_score)
        result.margin = formatScore(binding.binding_decision?.score_margin)
        result.blocker = `“${bindingDisplayLabel(binding, field.field_path)}”${result.blocker}（评分${result.score}，分差${result.margin}）`
      }
    }
    if (field.blocking_stage === 'amount_dependency') {
      const names = (field.dependency_fields || []).map(path => INVOICE_FIELDS[path] || path).join('、')
      if (names) {
        result.blocker = `金额组需联合核对；${names}还有待处理原因`
        result.next = field.next_action || `先核对${names}的缺失或冲突，再确认三项金额；无需重复选择已核实的框`
      }
    }
    return result
  }
  if (!context) return result
  const rules = field?.triggered_rules || []
  const path = field?.field_path
  const binding = reviewBindingsForField(context.bindings, path)[0]
  const evidence = (context.evidence || []).filter(item => item.field_path === path)
  const hasConflict = evidence.some(item => item.comparison_outcome === 'conflicting')
  if (!hasConflict && rules.length && rules.every(rule => rule === 'amount_group_current_evidence')) {
    const blocked = (context.fields || []).filter(item => item.field_path !== path
      && item.field_path?.startsWith('invoice_total_')
      && item.triggered_rules?.some(rule => rule !== 'amount_group_current_evidence'))
    const names = blocked.map(item => INVOICE_FIELDS[item.field_path] || item.field_path).join('、')
    result.blocker = `金额组需联合核对；${names ? `${names}尚未核实` : '当前证据尚不完整'}`
    result.next = names ? `先核对${names}，再确认本字段；无需重复选择已核实的框` : '核对三个金额字段及合计关系后确认'
    result.status = 'review_required'
    return result
  }
  if (hasConflict) {
    const values = evidence.flatMap(item => item.candidate_values || [])
    const currencyKey = value => String(value).normalize('NFKC').trim().replace(/\s+/g, ' ').toLowerCase().replace(/\s*([()])\s*/g, '$1')
    const formattingOnly = path === 'currency' && values.length > 1 && values.every(value => currencyKey(value) === currencyKey(values[0]))
    result.blocker = formattingOnly ? '币种文字一致，仅括号或空白写法不同' : 'OCR 与视觉识别的取值不一致'
    result.next = formattingOnly ? '此任务保留原冲突记录；核对原图后确认正确，无需重选框' : '展开比对证据，对照原图确认正确值；需要修正时选择“人工修正”'
    result.status = formattingOnly ? 'review_required' : 'conflicting'
    return result
  }
  const reasons = binding?.binding_decision?.reason_codes || []
  if (binding && reasons.some(code => ['field_binding.score_below_acceptance', 'field_binding.margin_below_acceptance'].includes(code))) {
    result.score = formatScore(binding.binding_decision.top1_score)
    result.margin = formatScore(binding.binding_decision.score_margin)
    const failures = [reasons.includes('field_binding.score_below_acceptance') ? '标签评分不足' : '',
      reasons.includes('field_binding.margin_below_acceptance') ? '候选分差不足' : ''].filter(Boolean).join('、')
    result.blocker = `“${bindingDisplayLabel(binding, path)}”${failures}（评分${result.score}，分差${result.margin}）${binding.current_value_box ? '，已找到候选值框' : ''}`
    result.next = '核对字段值并选择审核决定；要补充来源，点击“选择标签与值框”'
  } else if (binding?.association_verified && binding?.binding_decision?.status === 'accepted') {
    result.blocker = '当前标签和值框已核实，仍有其他证据门禁未通过'
    result.next = '展开阻断原因并核对原图；无需重复选择已核实的框'
  } else {
    result.next = binding ? '核对字段值；要补充来源，点击“选择标签与值框”' : '核对原图后选择审核决定；未保存标签关联，可独立审核文字值'
  }
  return result
}

export function compactText(value, maxLength = 120) {
  const text = value === null || value === undefined || value === '' ? '未记录' : String(value)
  return text.length > maxLength ? `${text.slice(0, maxLength)}…` : text
}

export function textReviewPresentation(reviews, path) {
  const review = (reviews || []).find(item => item.field_path === path)
  if (!review) return null
  if (review.coverage_status === 'budget_excluded') return { label: '预算未覆盖', detail: '本字段未进入文本复核，竞争候选未能整组纳入预算；不是模型否定。请核对原图，必要时点击“选择标签与值框”。' }
  if (review.reference_error) return { label: '模型建议未采用', detail: '本字段的返回引用未通过核验，已保留原值和来源；其他字段独立处理。' }
  if (review.coverage_status === 'text_too_long') return { label: '未参与候选选择', detail: '完整文字超过复核边界，摘要不能替代原始证据。' }
  if (review.coverage_status === 'source_unavailable') {
    const sourceReasons = {
      role_conflict: '标签涉及购方、销方等不同角色，尚不能确定归属。',
      raw_ocr_missing: '没有可核验的保存 OCR 证据，不能仅凭模型值通过。',
      no_unique_ocr_source: '标签找到了，但尚未核实唯一对应的原始值框。',
      label_association_missing: '没有找到本字段可核验的标签与值框关联。',
      remote_data_restricted: '本字段按数据保护规则仅发送脱敏摘要，不由远程模型选择原始值。',
    }
    return { label: '来源关联待核对', detail: sourceReasons[review.source_status] || '已有字段摘要，但没有唯一可用的标签和值框关联；请打开来源证据核对。' }
  }
  if (review.outcome === 'consistent') return { label: '汇总复核意见一致', detail: '此意见不替代来源核验或最终校验，也不改变审核状态。' }
  if (review.applied) return {
    label: review.relation === 'semantic' ? '语义等价已核验' : review.relation === 'format' ? '格式等价' : '模型建议已核验',
    detail: '来源关联与表达已核验；字段是否通过仍由最终校验决定。',
  }
  if (review.application_reason === 'shadow_only') return { label: '复核建议仅供观察', detail: '未改变字段值、来源关联或审核状态。' }
  if (review.outcome === 'conflict') return { label: '复核提示取值冲突', detail: '模型未能排除不同取值，请对照原图；最终结论仍由来源校验决定。' }
  if (review.outcome === 'insufficient') return { label: '缺少来源证据', detail: '模型无法从现有候选确定唯一来源，请核对标签和值框。' }
  const reasons = {
    structure_unverified: '标签与值框的关系尚未核实。',
    binding_score_insufficient: '标签评分或候选分差未通过，模型建议不能代替评分门禁。',
    shared_box: '所选值框已有其他通过校验的字段关联，请核对实际归属。', role_conflict: '购方、销方等角色存在冲突。',
    source_conflict: '当前值或来源存在不一致。', candidate_unavailable: '建议引用的候选不可用。',
    format_rule_incompatible: '格式建议不能无损转换，已保留原值。',
  }
  return { label: '模型建议未采用', detail: reasons[review.application_reason] || '尚未通过完整来源校验，请核对原图。' }
}
