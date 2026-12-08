import test from 'node:test'
import assert from 'node:assert/strict'
import { valueRevisionDraft, valueRevisionBody } from '../src/views/valueRevision.js'
import { bindingDisplayLabel } from '../src/views/extractionReview.js'

test('仅唯一保存路径补全名称，角色竞争不任选路径', () => {
  const binding = { observed_label: '名称', binding_decision: { selected_canonical_field_path: 'buyer_name' },
    association_candidates: [
      { field_path: 'buyer_name', semantic_context: { display_label: '购方（客户）／名称' } },
      { field_path: 'seller_name', semantic_context: { display_label: '销货方（供应商）／名称' } },
    ] }
  assert.equal(bindingDisplayLabel(binding), '购方（客户）／名称')
  binding.binding_decision.selected_canonical_field_path = null
  assert.equal(bindingDisplayLabel(binding), '名称')
  assert.equal(bindingDisplayLabel(binding, 'seller_name'), '销货方（供应商）／名称')
})

test('值更正绑定打开时快照，编号和用户输入不丢失', () => {
  const detail = { example_id: 'case', revision: 2, reviewed_value: '0001',
    source_evidence_summary: { document_checksum: 'doc', source_snapshot_checksum: 'snapshot' } }
  const draft = valueRevisionDraft(detail)
  detail.revision = 3
  detail.source_evidence_summary.source_snapshot_checksum = 'changed'
  draft.value = '0002'
  draft.reason = ' 核对原件 '
  const body = valueRevisionBody(draft)
  assert.equal(body.expected_revision, 2)
  assert.equal(body.source_snapshot_checksum, 'snapshot')
  assert.equal(body.corrected_value, '0002')
  assert.equal(body.evidence_id, null)
  assert.equal(draft.value, '0002')
})

test('空值和可选框独立；没有框不伪造引用', () => {
  const draft = { expectedRevision: 2, documentChecksum: 'doc', snapshotChecksum: 'source',
    value: 'NULL', isNull: true, evidenceId: 'observation', ocrReference: '', reason: '原件为空' }
  assert.equal(valueRevisionBody(draft).corrected_value, null)
  assert.equal(valueRevisionBody(draft).evidence_id, null)
  draft.isNull = false
  draft.ocrReference = 'saved-box'
  assert.equal(valueRevisionBody(draft).evidence_id, 'observation')
  assert.equal(valueRevisionBody(draft).corrected_value, 'NULL')
  assert.throws(() => valueRevisionBody({ ...draft, reason: ' ' }))
})
