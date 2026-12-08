import test from 'node:test'
import assert from 'node:assert/strict'
import { conflictActionAllowed, conflictDecisionBody, conflictDecisionError, conflictNextAction } from '../src/views/conflictEvidence.js'

const item = { status: 'open', evidence_summary: { evidence_available: true, snapshot_checksum: 'snapshot', selectable_field_paths: ['buyer_name'] } }

test('已关闭冲突提示独立来源复核，不再重复要求解决冲突', () => {
  for (const status of ['resolved', 'dismissed']) {
    const row = { status, evidence_summary: { evidence_available: false, next_action: '通用阻断' } }
    assert.match(conflictNextAction(row), /不能重复提交/)
    assert.match(conflictNextAction(row), /查看来源证据/)
    assert.doesNotMatch(conflictNextAction(row), /通用阻断/)
    assert.equal(conflictActionAllowed(row, 'resolve'), false)
  }
  assert.equal(conflictNextAction(item), '')
  assert.match(conflictNextAction({ status: 'open' }), /保存证据缺失/)
  assert.match(conflictNextAction({ ...item, evidence_summary: { ...item.evidence_summary, selectable_field_paths: [] } }), /不能解决冲突/)
})

test('决定超时提示结果未确认，先核对状态而非直接重复提交', () => {
  const message = conflictDecisionError({ code: 'request_timeout', recovery: '稍后重试' })
  assert.match(message, /尚未确认/)
  assert.match(message, /保留填写内容/)
  assert.match(message, /刷新冲突列表/)
  assert.doesNotMatch(message, /稍后重试/)
  assert.equal(conflictDecisionError({ recovery: '刷新', message: '已变化' }), '已变化。刷新')
})

test('旧响应、缺证据、已处理和缺快照均不能直接治理', () => {
  for (const row of [{ status: 'open' }, { ...item, status: 'resolved' }, { ...item, evidence_summary: { evidence_available: false } }]) {
    assert.equal(conflictActionAllowed(row, 'resolve'), false)
    assert.equal(conflictActionAllowed(row, 'dismiss'), false)
  }
})

test('多个角色上下文不能任选一个全局字段，但完整证据可说明误报', () => {
  const multiple = { ...item, evidence_summary: { ...item.evidence_summary, selectable_field_paths: [] } }
  assert.equal(conflictActionAllowed(multiple, 'resolve'), false)
  assert.equal(conflictActionAllowed(multiple, 'dismiss'), true)
})

test('决定绑定当前快照，不接受没有证据支持的字段', () => {
  assert.throws(() => conflictDecisionBody(item, 'resolve', 'seller_name', 'reason', ''), /没有完整来源/)
  const result = conflictDecisionBody(item, 'resolve', 'buyer_name', ' reason ', '')
  assert.equal(result.source_snapshot_checksum, 'snapshot')
  assert.equal(result.selected_canonical_field_path, 'buyer_name')
  assert.equal(result.reason, 'reason')
})
