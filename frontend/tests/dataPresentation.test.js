import test from 'node:test'
import assert from 'node:assert/strict'
import { compactText, fieldLocation, fieldPresentation, presentationStatus, reviewBindingsForField, textReviewPresentation } from '../src/views/dataPresentation.js'

test('空白差异说明保留待核验状态，不暗示自动通过', () => {
  const result = fieldPresentation({ field_path: 'buyer_name', display_status: 'conflicting',
    primary_blocker: 'source_whitespace_difference', next_action: '展开比对证据核对空白位置' })
  assert.equal(result.status, 'conflicting')
  assert.match(result.blocker, /仅空白位置不同/)
  assert.match(result.next, /核对空白/)
})

test('字段主因保留已验证区域和叶子标签，不丢失销售方表头', () => {
  const binding = { observed_label: '名称', candidate_field_paths: ['seller_name'], semantic_context: {
    display_label: '销售方信息／名称', components: [
      { text: '销售方信息', kind: 'region_title', verified: true },
      { text: '名称', kind: 'label', verified: true },
    ],
  }, binding_decision: { status: 'review_required', top1_score: 0.77, score_margin: 0.2,
    reason_codes: ['field_binding.score_below_acceptance'] } }
  const result = fieldPresentation({ field_path: 'seller_name' }, { bindings: [binding] })
  assert.match(result.blocker, /销售方信息／名称/)
})

test('复核建议、来源门禁和最终通过状态分开显示', () => {
  const base = { field_path: 'currency', outcome: 'selected', applied: false }
  assert.equal(textReviewPresentation([], 'currency'), null)
  assert.equal(textReviewPresentation([base], 'company_name'), null)
  assert.equal(textReviewPresentation([{ ...base, applied: true }], 'currency').label, '模型建议已核验')
  assert.match(textReviewPresentation([{ ...base, applied: true }], 'currency').detail, /最终校验/)
  assert.equal(textReviewPresentation([{ ...base, application_reason: 'shadow_only' }], 'currency').label, '复核建议仅供观察')
  assert.match(textReviewPresentation([{ ...base, application_reason: 'binding_score_insufficient' }], 'currency').detail, /评分/)
  assert.equal(textReviewPresentation([{ ...base, outcome: 'conflict' }], 'currency').label, '复核提示取值冲突')
  assert.equal(textReviewPresentation([{ ...base, outcome: 'insufficient' }], 'currency').label, '缺少来源证据')
})

test('汇总复核独立显示预算、返回引用和只读意见', () => {
  const base = { field_path: 'currency', outcome: 'insufficient', applied: false }
  const show = patch => textReviewPresentation([{ ...base, ...patch }], 'currency')
  assert.equal(show({ coverage_status: 'budget_excluded' }).label, '预算未覆盖')
  assert.equal(show({ coverage_status: 'source_unavailable' }).label, '来源关联待核对')
  assert.equal(show({ reference_error: 'unknown_candidate' }).label, '模型建议未采用')
  assert.match(show({ outcome: 'consistent' }).detail, /不替代来源核验/)
  assert.match(show({ coverage_status: 'text_too_long' }).detail, /摘要不能替代/)
})

test('字段展示优先使用服务端状态并保留主阻断原因', () => {
  const field = {
    field_path: 'buyer_name',
    current_value: '示例公司',
    display_status: 'binding_unresolved',
    primary_blocker: 'value_box_missing',
    next_action: '补齐唯一值框',
    binding_decision: { top1_score: 0.8712, score_margin: 0.3505 },
  }
  assert.equal(presentationStatus(field), 'binding_unresolved')
  assert.deepEqual(fieldPresentation(field), {
    status: 'binding_unresolved',
    blocker: '缺少可定位的值框',
    next: '补齐唯一值框',
    score: '0.871',
    margin: '0.350',
    value: '示例公司',
  })
})

test('展示层将竞争原因归类为真实冲突，不泄露长文本到摘要', () => {
  const field = { field_path: 'invoice_total_amount', reasons: ['field_binding_competing'] }
  assert.equal(presentationStatus(field), 'conflicting')
  assert.equal(compactText('这是一段需要在详情中展开的较长 OCR 文本', 8), '这是一段需要在详…')
})

test('字段摘要使用真实标签评分，不将评分不足描述为未识别', () => {
  const field = { field_path: 'bookkeeping_datetime', triggered_rules: ['current_field_association'] }
  const binding = { observed_label: '入账时间', candidate_field_paths: ['bookkeeping_datetime'],
    current_value_box: [10, 10, 20, 20], binding_decision: { top1_score: .55, score_margin: .006,
      reason_codes: ['field_binding.score_below_acceptance'] } }
  const result = fieldPresentation(field, { bindings: [binding] })
  assert.match(result.blocker, /入账时间.*评分.*已找到候选值框/)
  assert.match(result.next, /点击“选择标签与值框”/)
  assert.equal(result.score, '0.550')
})

test('金额组阻断明确指向尚未通过的金额字段', () => {
  const field = { field_path: 'invoice_total_tax_amount', triggered_rules: ['amount_group_current_evidence'] }
  const fields = [field, { field_path: 'invoice_total_amount', triggered_rules: ['current_field_association'] }]
  const result = fieldPresentation(field, { fields })
  assert.match(result.blocker, /金额组需联合核对.*金额尚未核实/)
  assert.doesNotMatch(result.blocker, /本字段来源已核实/)
  assert.match(result.next, /无需重复选择/)
  assert.doesNotMatch(result.next, /选择标签与值框/)
})

test('真实多源冲突优先于标签评分不足展示', () => {
  const result = fieldPresentation({ field_path: 'currency' }, { evidence: [
    { field_path: 'currency', comparison_outcome: 'conflicting' },
  ] })
  assert.equal(result.status, 'conflicting')
  assert.match(result.blocker, /OCR 与视觉/)
})

test('历史币种排版冲突说明保留待确认，不混同真实币种差异', () => {
  const evidence = ['人民币 (CNY)', '人民币（CNY）'].map(value => ({
    field_path: 'currency', comparison_outcome: 'conflicting', candidate_values: [value],
  }))
  const result = fieldPresentation({ field_path: 'currency' }, { evidence })
  assert.match(result.blocker, /仅括号或空白/)
  assert.equal(result.status, 'review_required')
  assert.match(result.next, /保留原冲突记录/)
  assert.equal(evidence[0].comparison_outcome, 'conflicting')
})

test('自动定位仅使用当前字段唯一的真实框，不选择搜索召回或忽略的明细列', () => {
  const binding = { evidence_id: 'a', page_number: 1, image_reference: 'page-a',
    bounding_box: [1, 1, 5, 5], current_value_box: [10, 1, 15, 5],
    candidate_field_paths: ['currency'], binding_decision: { selected_canonical_field_path: 'currency' } }
  const ignored = { ...binding, evidence_id: 'ignored', binding_decision: { status: 'ignored' } }
  assert.equal(reviewBindingsForField([ignored, binding], 'currency').length, 1)
  assert.deepEqual(fieldLocation([binding], 'currency'), { page_number: 1, bounding_box: [10, 1, 15, 5] })
  assert.equal(fieldLocation([binding, { ...binding, current_value_box: [20, 1, 25, 5] }], 'currency'), null)
  assert.equal(fieldLocation([{ ...binding, role_conflicts: ['seller_name'] }], 'currency'), null)
})

test('语义与格式核验分别展示，不将建议当作审批事实', () => {
  assert.equal(textReviewPresentation([{ field_path: 'currency', applied: true, relation: 'semantic' }], 'currency').label, '语义等价已核验')
  assert.equal(textReviewPresentation([{ field_path: 'currency', applied: true, relation: 'format' }], 'currency').label, '格式等价')
})

test('上下文不覆盖服务端硬失败，操作指向现有来源入口', () => {
  const field = { field_path: 'buyer_name', primary_blocker: 'source.scope_mismatch',
    blocking_stage: 'source_identity', display_status: 'review_required',
    next_action: '点击“选择标签与值框”确认来源' }
  const result = fieldPresentation(field, { evidence: [
    { field_path: 'buyer_name', comparison_outcome: 'conflicting' },
  ] })
  assert.equal(result.blocker, '来源身份或范围不一致')
  assert.equal(result.status, 'review_required')
  assert.equal(result.next, field.next_action)
})

test('服务端金额依赖无需上下文即可明确等待字段', () => {
  const result = fieldPresentation({ field_path: 'invoice_total_tax_amount',
    primary_blocker: 'amount_group_current_evidence', blocking_stage: 'amount_dependency',
    dependency_fields: ['invoice_total_amount'], display_status: 'review_required' })
  assert.match(result.blocker, /金额组需联合核对.*金额还有待处理原因/)
  assert.doesNotMatch(result.blocker, /来源已核实/)
  assert.doesNotMatch(result.blocker, /invoice_total_amount/)
  assert.match(result.next, /无需重复选择/)
})

test('旧金额任务的真实冲突优先于金额组等待', () => {
  const result = fieldPresentation({ field_path: 'invoice_total_tax_amount',
    triggered_rules: ['amount_group_current_evidence'] }, { evidence: [
    { field_path: 'invoice_total_tax_amount', comparison_outcome: 'conflicting' },
  ] })
  assert.equal(result.status, 'conflicting')
  assert.match(result.blocker, /OCR 与视觉/)
})

test('预算排除不被缺证据或引用错误误报为模型否定', () => {
  const result = textReviewPresentation([{ field_path: 'currency', coverage_status: 'budget_excluded',
    outcome: 'insufficient', reference_error: 'unknown_candidate' }], 'currency')
  assert.equal(result.label, '预算未覆盖')
  assert.match(result.detail, /未进入文本复核/)
  assert.match(result.detail, /不是模型否定/)
})

test('服务端语义评分保留真实标签、评分和分差', () => {
  const result = fieldPresentation({ field_path: 'buyer_name',
    primary_blocker: 'field_binding.margin_below_acceptance', blocking_stage: 'semantic_score' },
  { bindings: [{ observed_label: '购方名称', candidate_field_paths: ['buyer_name'],
    binding_decision: { top1_score: .8, score_margin: .01 } }] })
  assert.match(result.blocker, /购方名称.*候选分差不足.*0.800.*0.010/)
})
