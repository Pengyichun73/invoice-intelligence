import test from 'node:test'
import assert from 'node:assert/strict'
import { revisionDraft, revisionSubmission, selectRevisionObservation, setRevisionNull, selectedRevisionBox, selectRevisionBox, useRevisionBoxValue, revisionBoxValue } from '../src/views/reviewRevisions.js'
import { ApiError, errorFeedback } from '../src/api/client.js'

const task = { task_id: 'revision', fields: ['invoice_number'], revision: 1,
  status: 'pending_review', baseline: { invoice: { invoice_number: '001' } } }

test('重新审核草稿隔离 Run 和任务，刷新保留输入且不默认提交旧框', () => {
  const draft = revisionDraft('one', task)
  assert.equal(draft.invoice_number.value, '001')
  assert.equal(draft.invoice_number.evidenceId, '')
  draft.invoice_number.value = '002'
  assert.equal(revisionDraft('one', task).invoice_number.value, '002')
  assert.equal(revisionDraft('two', task).invoice_number.value, '001')
  assert.equal(revisionDraft('one', { ...task, task_id: 'new' }).invoice_number.value, '001')
  assert.throws(() => revisionSubmission(task, draft), /逐项核对/)
})

test('显式 NULL 清理关联，非空字段必须成对提交真实引用', () => {
  const item = { value: '001', checked: true, isNull: false, evidenceId: 'label', ocrReference: '' }
  assert.throws(() => revisionSubmission(task, { invoice_number: item }), /同时选择/)
  item.isNull = true
  setRevisionNull(item)
  assert.equal(item.evidenceId, '')
  assert.equal(item.checked, false)
  item.checked = true
  assert.deepEqual(revisionSubmission(task, { invoice_number: item }).fields,
    [{ field_path: 'invoice_number', value: null, evidence_id: null, ocr_reference: null }])
  selectRevisionObservation(item, 'new')
  assert.equal(item.ocrReference, '')
  assert.equal(item.checked, false)
})

test('未明确缺失的空输入和已提交任务不能提交', () => {
  const draft = { invoice_number: { checked: true, value: '', isNull: false } }
  assert.throws(() => revisionSubmission(task, draft), /明确选择/)
  assert.throws(() => revisionSubmission({ ...task, status: 'submitted' }, draft), /待提交/)
})

test('选择框不静默改值，显式采用后清除确认，缺失引用不改输入', () => {
  const item = { value: 'old', checked: true, ocrReference: 'box', isNull: false }
  const binding = { review_ocr_boxes: [{ reference_id: 'box', text: 'new' }] }
  assert.equal(selectedRevisionBox(item, binding).text, 'new')
  assert.equal(item.value, 'old')
  useRevisionBoxValue(item, binding)
  assert.equal(item.value, 'new')
  assert.equal(item.checked, false)
  useRevisionBoxValue(item, { review_ocr_boxes: [] })
  assert.equal(item.value, 'new')
})

test('关联校验失败展示直接原因，不再仅显示请求字段校验失败', () => {
  const payload = { code: 'unprocessable_entity', message: 'Selected OCR reference does not match the reviewed value' }
  const error = new ApiError(422, payload.code, '请求字段校验失败', payload, {}, 'trace')
  assert.match(errorFeedback(error).message, /值框文字与本次审核值不一致/)
})

test('同框值片段仅采用当前字段、真实标签前缀、相同框和范围的候选', () => {
  const item = { value: 'old', ocrReference: 'box', checked: true, isNull: false }
  const box = { reference_id: 'box', text: '票据备注：SYNTHETIC.pdf', source_scope: 'scope', bounding_box: [10, 10, 100, 30] }
  const binding = { observed_label: '票据备注', normalized_label: '票据备注', bounding_box: box.bounding_box,
    review_ocr_boxes: [box], association_candidates: [{ field_path: 'invoice_remark', relation: 'inline',
      source_scope: box.source_scope, value_box: box.bounding_box, value_text: 'SYNTHETIC.pdf' }] }
  assert.equal(revisionBoxValue(item, binding, 'invoice_remark'), 'SYNTHETIC.pdf')
  assert.equal(revisionBoxValue(item, binding, 'invoice_number'), box.text)
  assert.equal(revisionBoxValue(item, { ...binding, observed_label: '其他', normalized_label: '其他' }, 'invoice_remark'), box.text)
  useRevisionBoxValue(item, binding, 'invoice_remark')
  assert.equal(item.value, 'SYNTHETIC.pdf')
  assert.equal(item.checked, false)
  item.value = 'SYNTHETIC.pdf; synthetic note'
  selectRevisionObservation(item, '')
  item.checked = true
  const body = revisionSubmission({ ...task, fields: ['invoice_remark'] }, { invoice_remark: item })
  assert.equal(body.fields[0].value, 'SYNTHETIC.pdf; synthetic note')
  assert.equal(body.fields[0].evidence_id, null)
  assert.equal(body.fields[0].ocr_reference, null)
})

test('取消框关联同时清除观察引用，保留输入并要求重新确认', () => {
  const item = { value: 'synthetic note', evidenceId: 'label', ocrReference: 'box', checked: true }
  selectRevisionBox(item, undefined)
  assert.equal(item.value, 'synthetic note')
  assert.equal(item.evidenceId, '')
  assert.equal(item.ocrReference, '')
  assert.equal(item.checked, false)
})
