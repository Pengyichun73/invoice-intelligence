import test from 'node:test'
import assert from 'node:assert/strict'
import { createReviewConfirmation, reviewConfirmationIsCurrent } from '../src/views/reviewConfirmation.js'

function input() {
  return { runId: 'run-synthetic', documentId: 'document-synthetic', leaseToken: 'lease-synthetic',
    task: { review_id: 'review-synthetic', revision: 3, status: 'claimed',
      lease_expires_at: '2099-01-01T00:00:00Z', current_invoice: { invoice_number: '001' },
      request: { fields: [{ field_path: 'invoice_number' }], evidence_sources: [] } },
    correction: { fields: [{ field_path: 'invoice_number', action: 'confirm_correct' }] } }
}

test('确认快照包含18字段，未操作字段不默认确认', () => {
  const snapshot = createReviewConfirmation(input())
  assert.equal(snapshot.rows.length, 18)
  assert.equal(snapshot.rows.find(row => row.path === 'invoice_number').action, 'confirm_correct')
  assert.equal(snapshot.rows.find(row => row.path === 'seller_name').action, null)
  assert.equal(snapshot.rows.find(row => row.path === 'seller_name').readOnly, true)
  assert.ok(Object.isFrozen(snapshot.correction.fields[0]))
})

test('修改提交内容、文档、revision或租约后旧快照失效', () => {
  const original = input()
  const snapshot = createReviewConfirmation(original)
  assert.equal(reviewConfirmationIsCurrent(snapshot, original), true)
  for (const change of [
    data => { data.documentId = 'another' },
    data => { data.task.revision++ },
    data => { data.leaseToken = 'another' },
    data => { data.task.lease_expires_at = '2000-01-01T00:00:00Z' },
    data => { data.correction.fields[0].action = 'confirm_incorrect' },
    data => { data.task.status = 'completed' },
  ]) {
    const changed = structuredClone(original)
    change(changed)
    assert.equal(reviewConfirmationIsCurrent(snapshot, changed), false)
  }
  assert.equal(snapshot.correction.fields[0].action, 'confirm_correct')
})
