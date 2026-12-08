import test from 'node:test'
import assert from 'node:assert/strict'
import { aliasBatchAllowed, executeAliasBatch } from '../src/views/aliasBatch.js'
const item = { alias_id: 'a', status: 'pending', revision: 2, canonical_collision: false }

test('仅待审批有效修订可批量，重名可拒绝不可同意，历史冲突引用由后端判断', () => {
  assert.equal(aliasBatchAllowed(item, 'approve'), true)
  assert.equal(aliasBatchAllowed({ ...item, conflict_ids: ['historical'] }, 'approve'), true)
  assert.equal(aliasBatchAllowed({ ...item, canonical_collision: true }, 'approve'), false)
  assert.equal(aliasBatchAllowed({ ...item, canonical_collision: true }, 'reject'), true)
  assert.equal(aliasBatchAllowed({ ...item, status: 'approved' }, 'reject'), false)
  assert.equal(aliasBatchAllowed({ ...item, revision: null }, 'approve'), false)
  assert.equal(aliasBatchAllowed(item, 'disable'), false)
})
test('逐条保留revision，确定性拒绝独立记录，不回滚已保存决定', async () => {
  const calls = []
  const results = await executeAliasBatch([item, { ...item, alias_id: 'b' }, { ...item, alias_id: 'c' }], 'approve', 'reason',
    async (...args) => { calls.push(args); if (args[0] === 'b') throw { status: 409, message: 'stale' }; return { trace_id: 'trace' } })
  assert.deepEqual(results.map(row => row.status), ['saved', 'failed', 'saved'])
  assert.deepEqual(calls[0], ['a', 'approve', 'reason', 2])
})
test('超时与503停止后续发送，不自动重试，未知结果保留', async () => {
  for (const error of [{ code: 'request_timeout', status: 0 }, { status: 503 }]) {
    let calls = 0
    const results = await executeAliasBatch([item, { ...item, alias_id: 'b' }], 'reject', 'reason',
      async () => { calls++; throw error })
    assert.equal(calls, 1)
    assert.deepEqual(results.map(row => row.status), ['unconfirmed', 'not_sent'])
  }
})
test('页面离开或权限失效停止后续操作', async () => {
  let active = true
  let calls = 0
  const results = await executeAliasBatch([item, { ...item, alias_id: 'b' }], 'reject', 'reason',
    async () => { calls++; active = false; return {} }, () => {}, () => active)
  assert.equal(calls, 1)
  assert.equal(results[1].status, 'not_sent')
})
