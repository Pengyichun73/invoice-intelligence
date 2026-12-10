import assert from 'node:assert/strict'
import test from 'node:test'
import {
  actionableReviewFields,
  reviewDocumentNotices,
  fieldValueStatus,
  bindingDisplayLabel,
  bindingDiagnosticSummary,
  selectableOcrBoxes,
  semanticContextReasons,
  associationEvidenceStatus,
  buildReviewSubmission,
  buildReviewSubmissionEnvelope,
  focusReviewTarget,
  reviewInputMetadata,
  ReviewSubmissionError,
  reviewValueCandidates,
  applyReviewValueCandidate,
  selectedReviewAssociation,
} from '../src/views/extractionReview.js'
import { containedBoxStyle } from '../src/views/invoiceSession.js'

test('已选值框可填入修正草稿，保留前导零和来源引用且不隐式改动原证据', () => {
  const binding = { page_number: 1, association_candidates: [
    { field_path: 'batch_code', value_text: '001-TEST', value_box: [10, 20, 50, 40] },
  ], review_ocr_boxes: [{ reference_id: 'value', text: '001-TEST', bounding_box: [10, 20, 50, 40] }] }
  const before = JSON.stringify(binding)
  for (const selected of [0, 'ocr:value']) {
    const draft = selectedReviewAssociation(binding, 'batch_code', selected)
    assert.equal(draft.value, '001-TEST')
    assert.equal(draft.fieldPath, 'batch_code')
  }
  assert.equal(selectedReviewAssociation(binding, 'invoice_number', 0), null)
  assert.equal(selectedReviewAssociation(binding, 'batch_code', 'ocr:missing'), null)
  assert.equal(selectedReviewAssociation(binding, '__not_invoice_field__', 0), null)
  assert.equal(JSON.stringify(binding), before)
})

test('包含留白的原图预览按实际内容区域定位 OCR 框', () => {
  const style = containedBoxStyle([100, 200, 300, 400], { width: 1000, height: 2000 }, { width: 500, height: 500 })
  assert.deepEqual(style, { left: '150px', top: '50px', width: '50px', height: '50px' })
})

test('来源诊断区分评分不足、缺值框和冲突，且不改变审核输入', () => {
  const binding = { binding_decision: { top1_score: 0.875, reason_codes: ['field_binding.value_type_unavailable'] } }
  const before = JSON.stringify(binding)
  assert.equal(bindingDiagnosticSummary(binding).code, 'value_link_missing')
  assert.equal(bindingDiagnosticSummary({ observed_label: '序号' }).code, 'value_link_missing')
  assert.equal(bindingDiagnosticSummary({ binding_decision: { status: 'ignored', reason_codes: ['field_binding.explicit_non_target_sequence'] } }).code, 'explicit_non_target_sequence')
  assert.equal(JSON.stringify(binding), before)
  assert.equal(bindingDiagnosticSummary({ ...binding, diagnostics: { main_reason: 'source_competition' } }).code, 'source_competition')
  assert.equal(bindingDiagnosticSummary({ binding_decision: { reason_codes: ['field_binding.score_below_acceptance'] } }).code, 'score_insufficient')
  assert.equal(bindingDiagnosticSummary({ association_verified: true, current_value_box: [1, 1, 5, 5], binding_decision: { status: 'accepted' } }).code, 'association_verified')
})

test('候选值按字段引用筛选，分别保留原始标签、同值异框和来源', () => {
  const field = { field_path: 'invoice_remark', candidate_values: ['A', 'B'] }
  const bindings = ['发票备注', '备注'].map((observed_label, index) => ({
    observed_label, evidence_id: `label-${index}`, page_number: 1,
    association_candidates: [
      { field_path: 'invoice_remark', value_text: 'A', value_box: [index, 1, 10, 10], source_scope: 'region-1' },
      { field_path: 'po_number', value_text: 'PO-1' },
    ],
  }))
  const before = JSON.stringify(bindings)
  const candidates = reviewValueCandidates(field, [
    { field_path: 'invoice_remark', source_type: 'vision', source_id: 'vision-1', candidate_values: ['B'], page_number: 2 },
    { field_path: 'invoice_number', candidate_values: ['wrong'] },
  ], bindings)
  assert.deepEqual(candidates.map((item) => item.value), ['A', 'A', 'B'])
  assert.deepEqual(candidates.slice(0, 2).map((item) => item.label), ['发票备注', '备注'])
  assert.notDeepEqual(candidates[0].box, candidates[1].box)
  assert.equal(candidates[2].page, 2)
  assert.ok(candidates.every((item) => !item.verified))
  assert.equal(JSON.stringify(bindings), before)
  assert.deepEqual(reviewValueCandidates({ field_path: 'invoice_remark' }), [])
})

test('填入候选只改变修正值和空值开关，不生成审核或框关联，仍可手改', () => {
  const values = {}
  const nulls = { invoice_remark: true }
  const decisions = { actions: {}, bindingSelections: {}, bindingAssociations: {} }
  applyReviewValueCandidate('invoice_remark', 'NULL', values, nulls)
  assert.equal(values.invoice_remark, 'NULL')
  assert.equal(nulls.invoice_remark, false)
  assert.deepEqual(decisions, { actions: {}, bindingSelections: {}, bindingAssociations: {} })
  values.invoice_remark = '手工修正'
  assert.equal(values.invoice_remark, '手工修正')
})

test('文字候选不转为数字、null或JSON对象，编号保留前导零', () => {
  for (const value of ['123', '00123', 'null', 'NULL', '{"note":1}']) {
    const payload = buildReviewSubmission({
      currentInvoice: { invoice_remark: 'old' },
      reviewFields: [{ field_path: 'invoice_remark', current_value: 'old' }],
      reviewBindings: [], reviewActions: { invoice_remark: 'correct' },
      reviewValues: { invoice_remark: value }, reviewReasons: { invoice_remark: '核对原件' },
      bindingSelections: {}, bindingReasons: {},
    })
    assert.equal(payload.corrected_invoice.invoice_remark, value)
    assert.deepEqual(payload.field_bindings, [])
  }
})

test('重复提交提示合并展示，不丢失不同原因或修改原审核记录', () => {
  const notice = { field_path: null, triggered_rules: ['human_correction_payload'], reasons: ['same'] }
  const request = { fields: [notice, { ...notice }, { ...notice, reasons: ['other'] }, { field_path: 'is_seal' }] }
  const before = JSON.stringify(request)
  const notices = reviewDocumentNotices(request)
  assert.equal(notices.length, 2)
  assert.equal(notices[0].occurrences, 2)
  assert.equal(notices[1].occurrences, 1)
  assert.equal(JSON.stringify(request), before)
})

test('结构化路径只渲染后端组合，不根据附近标题猜测角色', () => {
  for (const text of ['购方信息', '销货方信息', '其他区域']) {
    const binding = { observed_label: '名称', structure_anchors: [{ text, verified: true }] }
    assert.equal(bindingDisplayLabel(binding), '名称')
    const semantic_context = { display_label: `${text}／名称` }
    assert.equal(bindingDisplayLabel({ ...binding, semantic_context }), `${text}／名称`)
    assert.equal(binding.observed_label, '名称')
  }
})

test('历史双角色路径不展示为确定字段，不用原始名称猜测18字段', () => {
  const binding = { observed_label: '名称', role_support: ['seller_name'], semantic_context: {
    display_label: '销货方（供应商）／购方（客户）／名称',
    components: [
      { text: '销货方（供应商）', kind: 'region_title', verified: true },
      { text: '购方（客户）', kind: 'region_title', verified: true },
    ],
  } }
  assert.equal(bindingDisplayLabel(binding), '名称（区域归属存在竞争）')
  assert.equal(bindingDisplayLabel({ observed_label: '(小写)' }), '(小写)')
})

test('小写必须有已验证金额父标签，孤立小写不补造含义', () => {
  assert.equal(bindingDisplayLabel({ observed_label: '（小写）' }), '（小写）')
  assert.equal(bindingDisplayLabel({ observed_label: '(小写)', structure_anchors: [
    { text: '价税合计', kind: 'label', verified: true },
  ] }), '(小写)')
  assert.equal(bindingDisplayLabel({ observed_label: '(小写)',
    semantic_context: { display_label: '价税合计／小写' } }), '价税合计／小写')
})

test('任意表头完整路径保持原始OCR标签，不固定字段名', () => {
  const binding = { observed_label: '费用', semantic_context: {
    display_label: '结算／本币／费用／总计',
  } }
  assert.equal(bindingDisplayLabel(binding), '结算／本币／费用／总计')
  assert.equal(binding.observed_label, '费用')
})

test('结构缺口展示明确原因，不展示内部原因码', () => {
  assert.deepEqual(semanticContextReasons({ semantic_context: { reason_codes: [
    'semantic_context.qualifier_parent_unverified', 'unexpected.code',
  ] } }), ['限定词的所属标签未确定', '结构关系尚未确定'])
})

test('OCR搜索只搜索保存框，旧记录为空', () => {
  assert.deepEqual(selectableOcrBoxes({}), [])
  const binding = { review_ocr_boxes: [{ reference_id: 'r', text: 'Synthetic' }] }
  assert.equal(selectableOcrBoxes(binding, 'Synthetic').length, 1)
  assert.equal(selectableOcrBoxes(binding, 'Missing').length, 0)
})

test('补选保存OCR框只提交引用，不提交伪造坐标或同时提交索引', () => {
  const binding = { evidence_id: 'binding-raw', observed_label: '金额',
    review_ocr_boxes: [{ reference_id: 'saved-ref', text: '1200' }] }
  const input = { ...base, reviewBindings: [binding],
    bindingSelections: { 'binding-raw': 'invoice_total_amount' },
    bindingReasons: { 'binding-raw': '核对原件' },
    bindingAssociations: { 'binding-raw': 'ocr:saved-ref' } }
  const result = buildReviewSubmission(input)
  assert.equal(result.field_bindings[0].selected_ocr_reference, 'saved-ref')
  assert.equal(result.field_bindings[0].selected_association_index, undefined)
  assert.equal(result.field_bindings[0].bounding_box, undefined)
  assert.throws(() => buildReviewSubmission({ ...input,
    bindingAssociations: { 'binding-raw': 'ocr:unknown' } }), ReviewSubmissionError)
})

test('全局技术提示不扩展18字段，仅保留服务端待审字段', () => {
  const requestedField = { field_path: 'invoice_number', current_value: 'T001' }
  const notice = { field_path: null,
    triggered_rules: ['provider_anomaly.field_pattern.matching_unavailable'] }
  assert.deepEqual(actionableReviewFields({ fields: [notice, requestedField] }), [requestedField])
  const fields = actionableReviewFields({ fields: [notice] })
  assert.deepEqual(fields, [])
  assert.throws(() => buildReviewSubmission({ ...base, reviewFields: fields }),
    /没有可提交的字段/)
})

test('值审核可独立提交，未操作的标签和框位不产生决定', () => {
  const input = { ...base,
    reviewFields: [{ field_path: 'invoice_number', current_value: '00123' }],
    reviewActions: { invoice_number: 'confirm_correct' },
    reviewBindings: [{ evidence_id: 'optional-label' }],
  }
  const result = buildReviewSubmission(input)
  assert.equal(result.fields.length, 1)
  assert.deepEqual(result.field_bindings, [])
  assert.throws(() => buildReviewSubmission({ ...input,
    bindingSelections: { 'optional-label': 'invoice_number' } }), ReviewSubmissionError)
})

test('标签归属可独立提交，不要求框位或生成业务值决定', () => {
  const result = buildReviewSubmission({ ...base,
    reviewFields: [],
    reviewBindings: [{ evidence_id: 'label-only' }],
    bindingSelections: { 'label-only': 'invoice_number' },
    bindingReasons: { 'label-only': '核对标签归属' },
  })
  assert.deepEqual(result.fields, [])
  assert.equal(result.field_bindings[0].selected_canonical_field_path, 'invoice_number')
  assert.equal(result.field_bindings[0].selected_ocr_reference, undefined)
  assert.equal(result.field_bindings[0].selected_association_index, undefined)
})

test('其他全局错误不得自动转为可解除的字段核对', () => {
  assert.deepEqual(actionableReviewFields({ fields: [{ field_path: null,
    triggered_rules: ['provider_anomaly.document_invalid'] }] }), [])
})

test('关联候选状态独立于普通比对，缺失或冲突元数据不得显示已核实', () => {
  assert.equal(associationEvidenceStatus({ source_id: 'ocr-1' }), null)
  assert.equal(associationEvidenceStatus({ source_id: 'association:1' }), '待核实关联候选')
  assert.equal(associationEvidenceStatus({
    source_id: 'association:1', reason_codes: ['current_association_verified'],
  }), '待核实关联候选')
  assert.equal(associationEvidenceStatus({
    source_id: 'association:1',
    reason_codes: ['current_association_candidate', 'current_association_verified'],
  }), '当前关联已核实')
  assert.equal(associationEvidenceStatus({
    source_id: 'association:1',
    reason_codes: ['current_association_verified', 'current_association_unverified'],
  }), '待核实关联候选')
})

const base = {
  currentInvoice: { voucher_number: 'V-1', is_seal: false },
  reviewFields: [{ field_path: 'voucher_number', current_value: 'V-1' }],
  reviewBindings: [],
  reviewActions: { voucher_number: 'confirm_correct' },
  reviewValues: {},
  reviewReasons: {},
  bindingSelections: {},
  bindingReasons: {},
  reviewNulls: {},
}

test('空值确认与OCR框关联独立，提交前拒绝空值选框及无变化修正', () => {
  const input = { ...base,
    currentInvoice: { bookkeeping_datetime: null },
    reviewFields: [{ field_path: 'bookkeeping_datetime', current_value: null }],
    reviewActions: { bookkeeping_datetime: 'confirm_correct' },
    reviewBindings: [{ evidence_id: 'date-label', review_ocr_boxes: [{ reference_id: 'box-1' }] }],
    bindingSelections: { 'date-label': 'bookkeeping_datetime' },
    bindingReasons: { 'date-label': '确认标签' },
  }
  assert.equal(buildReviewSubmission(input).fields[0].action, 'confirm_correct')
  assert.throws(() => buildReviewSubmission({ ...input,
    bindingAssociations: { 'date-label': 'ocr:box-1' },
  }), /审核值为空/)
  assert.throws(() => buildReviewSubmission({ ...input,
    reviewActions: { bookkeeping_datetime: 'correct' },
    reviewNulls: { bookkeeping_datetime: true },
    reviewReasons: { bookkeeping_datetime: '原件为空' },
  }), /当前值已经为空/)
})

test('框关联核对最终修正值，取消框保留值审核和标签归属', () => {
  const input = { ...base,
    currentInvoice: { invoice_collection_type_desc: 'old' },
    reviewFields: [{ field_path: 'invoice_collection_type_desc', current_value: 'old' }],
    reviewActions: { invoice_collection_type_desc: 'correct' },
    reviewValues: { invoice_collection_type_desc: 'new' },
    reviewReasons: { invoice_collection_type_desc: '核对原件' },
    reviewBindings: [{ evidence_id: 'label',
      review_ocr_boxes: [{ reference_id: 'box', text: 'old' }],
      association_candidates: [{ field_path: 'invoice_collection_type_desc', value_text: 'old' }],
    }],
    bindingSelections: { label: 'invoice_collection_type_desc' },
    bindingReasons: { label: '确认标签' },
  }
  for (const selection of ['ocr:box', 0]) {
    assert.throws(() => buildReviewSubmission({ ...input,
      bindingAssociations: { label: selection },
    }), /与最终审核值不一致/)
  }
  const payload = buildReviewSubmission(input)
  assert.equal(payload.corrected_invoice.invoice_collection_type_desc, 'new')
  assert.equal(payload.field_bindings[0].selected_canonical_field_path, 'invoice_collection_type_desc')
  assert.equal(payload.field_bindings[0].selected_association_index, undefined)
  assert.equal(payload.field_bindings[0].selected_ocr_reference, undefined)
  assert.equal(buildReviewSubmission({ ...input, reviewBindings: [],
    bindingSelections: {}, bindingReasons: {},
  }).field_bindings.length, 0)
})

test('空值不得提交候选索引，值确认本身不需要框', () => {
  const input = { ...base, currentInvoice: { is_seal: null },
    reviewFields: [{ field_path: 'is_seal', current_value: null }],
    reviewActions: { is_seal: 'confirm_correct' },
    reviewBindings: [{ evidence_id: 'label', association_candidates: [{ field_path: 'is_seal', value_text: 'NULL' }] }],
    bindingSelections: { label: 'is_seal' }, bindingReasons: { label: '确认标签' },
  }
  assert.throws(() => buildReviewSubmission({ ...input, bindingAssociations: { label: 0 } }), /审核值为空/)
  assert.equal(buildReviewSubmission(input).fields[0].action, 'confirm_correct')
})

test('null不等于已确认缺失，状态必须引用明确审核证据', () => {
  const field = { path: 'is_seal', value: null, present: false }
  assert.equal(fieldValueStatus(field), 'empty_unconfirmed')
  const evidence = [{ field_path: 'is_seal', source: 'human_correction', validation_signals: ['human_confirmed'] }]
  assert.equal(fieldValueStatus(field, evidence), 'confirmed_empty')
  assert.equal(fieldValueStatus({ ...field, path: 'buyer_name' }, evidence), 'empty_unconfirmed')
  assert.equal(fieldValueStatus({ ...field, value: 'NULL', present: true }), 'completed')
})

test('构造明确确认正确的最小审核请求', () => {
  assert.deepEqual(buildReviewSubmission(base), {
    document_type: null,
    fields: [{ field_path: 'voucher_number', action: 'confirm_correct', reason: null }],
    field_bindings: [],
  })
})

test('正式审核提交 envelope 只包含版本、租约和 correction', () => {
  const correction = buildReviewSubmission(base)
  assert.deepEqual(buildReviewSubmissionEnvelope({
    expectedRevision: 3,
    leaseToken: 'a'.repeat(64),
    correction,
  }), {
    expected_revision: 3,
    lease_token: 'a'.repeat(64),
    correction,
  })
})

test('人工修正仅更新指定字段并保留完整 InvoiceExtraction', () => {
  const payload = buildReviewSubmission({
    ...base,
    reviewActions: { voucher_number: 'correct' },
    reviewValues: { voucher_number: 'V-2' },
    reviewReasons: { voucher_number: '核对原图' },
  })
  assert.deepEqual(payload.corrected_invoice, { voucher_number: 'V-2', is_seal: false })
  assert.equal(base.currentInvoice.voucher_number, 'V-1')
})

test('字段绑定缺少选择或原因时返回可见校验错误', () => {
  assert.throws(
    () => buildReviewSubmission({
      ...base,
      reviewBindings: [{ evidence_id: 'evidence-1' }],
      bindingSelections: { 'evidence-1': '' },
      bindingReasons: { 'evidence-1': '标签归属尚未选择' },
    }),
    (error) => error instanceof ReviewSubmissionError
      && error.target === 'binding:evidence-1'
      && error.message.includes('字段绑定'),
  )
})

test('空审核任务不得发送到后端', () => {
  assert.throws(
    () => buildReviewSubmission({ ...base, reviewFields: [] }),
    /没有可提交的字段或字段绑定决定/,
  )
})

test('仅显式点选关联框时提交索引，忽略标签时不提交', () => {
  const input = {
    ...base,
    reviewBindings: [{ evidence_id: 'evidence-1', association_candidates: [{ field_path: 'voucher_number' }] }],
    bindingSelections: { 'evidence-1': 'voucher_number' },
    bindingReasons: { 'evidence-1': '核对当前候选框' },
  }
  assert.equal(buildReviewSubmission(input).field_bindings[0].selected_association_index, undefined)
  assert.equal(buildReviewSubmission({
    ...input, bindingAssociations: { 'evidence-1': 0 },
  }).field_bindings[0].selected_association_index, 0)
  assert.equal(buildReviewSubmission({
    ...input, bindingSelections: { 'evidence-1': '__not_invoice_field__' },
    bindingAssociations: { 'evidence-1': 0 },
  }).field_bindings[0].selected_association_index, undefined)
})

test('拒绝旧字段索引、越界索引和非整数索引', () => {
  for (const index of [0, 2, -1, '1']) {
    assert.throws(() => buildReviewSubmission({
      ...base,
      reviewBindings: [{
        evidence_id: 'evidence-1',
        association_candidates: [{ field_path: 'invoice_number' }, { field_path: 'voucher_number' }],
      }],
      bindingSelections: { 'evidence-1': 'voucher_number' },
      bindingReasons: { 'evidence-1': '核对当前候选框' },
      bindingAssociations: { 'evidence-1': index },
    }), /请重新点选/)
  }
})

test('日期与日期时间按固定 Schema 规范化', () => {
  const datePayload = buildReviewSubmission({
    ...base,
    currentInvoice: { ...base.currentInvoice, invoice_date: '2026-09-01' },
    reviewFields: [{ field_path: 'invoice_date', current_value: '2026-09-01' }],
    reviewActions: { invoice_date: 'correct' },
    reviewValues: { invoice_date: '2026-09-23' },
    reviewReasons: { invoice_date: '核对原图' },
  })
  assert.equal(datePayload.corrected_invoice.invoice_date, '2026-09-23')

  const datetimePayload = buildReviewSubmission({
    ...base,
    currentInvoice: { ...base.currentInvoice, bookkeeping_datetime: '2026-09-01T08:00:00' },
    reviewFields: [{ field_path: 'bookkeeping_datetime', current_value: '2026-09-01T08:00:00' }],
    reviewActions: { bookkeeping_datetime: 'correct' },
    reviewValues: { bookkeeping_datetime: '2026-09-23T14:05' },
    reviewReasons: { bookkeeping_datetime: '核对原图' },
  })
  assert.equal(datetimePayload.corrected_invoice.bookkeeping_datetime, '2026-09-23')
})

test('入账日期只保留年月日，不补零时', () => {
  const payload = buildReviewSubmission({
    ...base,
    currentInvoice: { ...base.currentInvoice, bookkeeping_datetime: '2026-09-01T08:00:00' },
    reviewFields: [{ field_path: 'bookkeeping_datetime', current_value: '2026-09-01T08:00:00' }],
    reviewActions: { bookkeeping_datetime: 'correct' },
    reviewValues: { bookkeeping_datetime: '2026-09-23' },
    reviewReasons: { bookkeeping_datetime: '仅提供入账日期' },
  })
  assert.equal(payload.corrected_invoice.bookkeeping_datetime, '2026-09-23')
})

test('拒绝非法日历日期及无法识别的尾部文本', () => {
  for (const value of ['2026-02-29', '2026-02-30', '2026-01-01 unknown']) {
    assert.throws(
      () => buildReviewSubmission({
        ...base,
        currentInvoice: { ...base.currentInvoice, bookkeeping_datetime: '2026-09-01T08:00:00' },
        reviewFields: [{ field_path: 'bookkeeping_datetime', current_value: '2026-09-01T08:00:00' }],
        reviewActions: { bookkeeping_datetime: 'correct' },
        reviewValues: { bookkeeping_datetime: value },
        reviewReasons: { bookkeeping_datetime: '核对原图' },
      }),
      (error) => error instanceof ReviewSubmissionError
        && error.target === 'field:bookkeeping_datetime',
    )
  }
})

test('接受闰年日期', () => {
  const leap = buildReviewSubmission({
    ...base,
    currentInvoice: { ...base.currentInvoice, invoice_date: '2028-02-01' },
    reviewFields: [{ field_path: 'invoice_date', current_value: '2028-02-01' }],
    reviewActions: { invoice_date: 'correct' },
    reviewValues: { invoice_date: '2028-02-29' },
    reviewReasons: { invoice_date: '核对原图' },
  })
  assert.equal(leap.corrected_invoice.invoice_date, '2028-02-29')
  const dated = buildReviewSubmission({
    ...base,
    currentInvoice: { ...base.currentInvoice, invoice_date: '2028-02-01' },
    reviewFields: [{ field_path: 'invoice_date', current_value: '2028-02-01' }],
    reviewActions: { invoice_date: 'correct' },
    reviewValues: { invoice_date: '2028-02-29T08:00' },
    reviewReasons: { invoice_date: '核对原图' },
  })
  assert.equal(dated.corrected_invoice.invoice_date, '2028-02-29')
})

test('日期字段可显式修正为 null', () => {
  const payload = buildReviewSubmission({
    ...base,
    currentInvoice: { ...base.currentInvoice, bookkeeping_datetime: '2026-09-01T08:00:00' },
    reviewFields: [{ field_path: 'bookkeeping_datetime', current_value: '2026-09-01T08:00:00' }],
    reviewActions: { bookkeeping_datetime: 'correct' },
    reviewValues: { bookkeeping_datetime: '' },
    reviewReasons: { bookkeeping_datetime: '原图无此字段' },
    reviewNulls: { bookkeeping_datetime: true },
  })
  assert.equal(payload.corrected_invoice.bookkeeping_datetime, null)
})

test('固定字段返回对应原生输入类型', () => {
  assert.deepEqual(reviewInputMetadata('bookkeeping_datetime'), {
    type: 'date',
    hint: '请选择日期',
  })
  assert.equal(reviewInputMetadata('invoice_date').type, 'date')
  assert.equal(reviewInputMetadata('voucher_number').type, 'text')
})

test('首个错误目标会滚动并聚焦输入控件', () => {
  let scrolled = false
  let focused = false
  const element = {
    scrollIntoView(options) { scrolled = options.block === 'center' },
    querySelector() { return { focus() { focused = true } } },
  }
  assert.equal(focusReviewTarget('field:bookkeeping_datetime', () => element), true)
  assert.equal(scrolled, true)
  assert.equal(focused, true)
})
