import assert from 'node:assert/strict'
import test from 'node:test'
import { auxiliaryDifferences } from '../src/views/ocrAuxiliary.js'

test('历史一致标记不能吞掉当前异值，也不能覆盖视觉主值', () => {
  const primary = 'INV-000001'
  const comparisons = [{ canonical_field_path: 'invoice_number', outcome: 'corroborated',
    vision_candidates: [primary], ocr_candidates: ['INV-000002'] }]
  const before = JSON.stringify(comparisons)
  const notes = auxiliaryDifferences('invoice_number', primary, { comparisons })
  assert.equal(notes.length, 1)
  assert.equal(notes[0].value, 'INV-000002')
  assert.equal(notes[0].page, null)
  assert.equal(primary, 'INV-000001')
  assert.equal(JSON.stringify(comparisons), before)
})

test('逐字段来源、页面、负例归属与PDF标签不混用', () => {
  const observations = [
    { field_path: 'invoice_number', candidate_values: ['INV-2'], page_number: 2,
      provider_name: 'paddlex_ocr_http', binding_status: 'accepted' },
    { field_path: 'invoice_number', candidate_values: ['ignored'], binding_status: 'ignored' },
    { field_path: 'po_number', candidate_values: ['not-this-field'] },
  ]
  const notes = auxiliaryDifferences('invoice_number', 'INV-1', { observations,
    evidence: [{ field_path: 'invoice_number', source_type: 'ocr', provider_name: 'pdf_text_layer',
      candidate_values: ['PDF-2'], page_number: 1, comparison_outcome: 'unresolved' }] })
  assert.deepEqual(notes.map(item => item.value), ['INV-2', 'PDF-2'])
  assert.equal(notes[0].page, 2)
  assert.equal(notes[1].source, 'PDF文本辅助')
  assert.equal(notes[1].unresolved, true)
})

test('完全相同与NULL语义不误报，NULL-05、前导零和符号保留差异', () => {
  const evidence = candidate => [{ field_path: 'is_seal', source_type: 'ocr', candidate_values: [candidate] }]
  assert.deepEqual(auxiliaryDifferences('is_seal', null, { evidence: evidence(' NULL ') }), [])
  assert.deepEqual(auxiliaryDifferences('is_seal', 'DN', { evidence: evidence('DN') }), [])
  assert.equal(auxiliaryDifferences('is_seal', null, { evidence: evidence('NULL-05') }).length, 1)
  for (const [primary, other] of [['001', '1'], ['001-02', '00102'], ['Ab', 'ab']]) {
    assert.equal(auxiliaryDifferences('is_seal', primary, { evidence: evidence(other) }).length, 1)
  }
})

test('格式不同仍提醒原文，来源摘要与明细不重复，缺失当前值不自动填充', () => {
  const sources = { comparisons: [{ canonical_field_path: 'invoice_total_amount', outcome: 'corroborated',
    ocr_candidates: ['100.00'] }], observations: [{ field_path: 'invoice_total_amount',
    candidate_values: ['100.00'], page_number: 1 }] }
  assert.equal(auxiliaryDifferences('invoice_total_amount', '100', sources).length, 1)
  assert.equal(auxiliaryDifferences('invoice_total_amount', null, sources)[0].value, '100.00')
})
