import test from 'node:test'
import assert from 'node:assert/strict'
import { createBatchSynchronizer } from '../src/views/batchSynchronization.js'
import { invoiceFieldRows, mapBoxToSource, reviewLeaseUsable, reviewTaskChanged, verifiedBoxStyle } from '../src/views/invoiceSession.js'
import { INVOICE_FIELDS } from '../src/api/client.js'

function fixture() {
  const state = { batchId: 'batch-a', generation: 1, selectedRunId: 'run-a' }
  const changes = []
  const errors = []
  let reads = 0
  const api = {
    batch: async () => { reads++; return { items: [{ item_id: 'item-a', run_id: 'run-a', document_id: 'doc-a' }] } },
    run: async () => ({ status: 'pending_review', document_id: 'doc-a' }),
    review: async () => ({ review_id: 'review-a', revision: 2 }),
    result: async () => ({}),
  }
  const sync = createBatchSynchronizer({ api, context: () => state, cachedRun: () => null,
    hasResult: () => false, onBatch: () => {}, onItem: (_item, data) => changes.push(data), onError: (error, item) => errors.push({ error, item }) })
  return { api, state, changes, errors, sync, reads: () => reads }
}

test('轮询不重叠且每轮重新读取最新审核任务', async () => {
  const f = fixture()
  let release
  f.api.batch = () => new Promise(resolve => { release = resolve })
  const first = f.sync.refresh()
  assert.equal(f.sync.refresh(), first)
  release({ items: [{ item_id: 'item-a', run_id: 'run-a', document_id: 'doc-a' }] })
  await first
  assert.equal(f.changes[0].task.revision, 2)
  f.api.batch = async () => ({ items: [{ item_id: 'item-a', run_id: 'run-a', document_id: 'doc-a' }] })
  f.api.review = async () => ({ review_id: 'review-a', revision: 3 })
  await f.sync.refresh()
  assert.equal(f.changes[1].task.revision, 3)
})

test('切换批次或停用后迟到响应不覆盖上下文', async () => {
  const f = fixture()
  let release
  f.api.run = () => new Promise(resolve => { release = resolve })
  const request = f.sync.refresh()
  await new Promise(resolve => setImmediate(resolve))
  f.state.generation++
  release({ document_id: 'doc-a', status: 'pending_review' })
  await request
  assert.equal(f.changes.length, 0)
})

test('单票读取失败不吞错误、不阻断其他票，跨文档Run不能进入详情', async () => {
  const f = fixture()
  f.api.batch = async () => ({ items: [
    { item_id: 'item-a', run_id: 'run-a', document_id: 'doc-a' },
    { item_id: 'item-b', run_id: 'run-b', document_id: 'doc-b' },
  ] })
  f.api.run = async id => ({ document_id: id === 'run-a' ? 'wrong-doc' : 'doc-b', status: 'pending_review' })
  await f.sync.refresh()
  assert.equal(f.errors.length, 1)
  assert.equal(f.errors[0].item.item_id, 'item-a')
  assert.equal(f.changes.length, 1)
})

test('状态完成后读取新结果，普通刷新不重提发票', async () => {
  const f = fixture()
  f.api.run = async () => ({ status: 'completed', document_id: 'doc-a' })
  f.api.result = async () => ({ result: { invoice: { invoice_number: '0001' } } })
  await f.sync.refresh()
  assert.equal(f.changes[0].result.result.invoice.invoice_number, '0001')
  assert.equal(f.changes[0].task, undefined)
})

test('相同审核任务可保留草稿，revision变化及到期均不能直接提交', () => {
  const task = { review_id: 'r', revision: 1, status: 'claimed', lease_expires_at: '2026-10-13T04:00:00Z' }
  assert.equal(reviewTaskChanged(task, { ...task }), false)
  assert.equal(reviewTaskChanged(task, { ...task, revision: 2 }), true)
  assert.equal(reviewTaskChanged(task, null), true)
  assert.equal(reviewLeaseUsable(task, 'token', Date.parse('2026-10-13T03:59:59Z')), true)
  assert.equal(reviewLeaseUsable(task, 'token', Date.parse(task.lease_expires_at)), false)
  assert.equal(reviewLeaseUsable(task, null, 0), false)
})

test('原件映射校验真实范围、缩放和坐标，缺映射不伪造框', () => {
  const dimensions = { width: 1000, height: 500 }
  const region = { page_number: 2, left: 0.5, top: 0, right: 1, bottom: 1 }
  assert.deepEqual(mapBoxToSource([100, 50, 300, 150], dimensions, region), { left: 0.55, top: 0.1, right: 0.65, bottom: 0.3 })
  assert.deepEqual(mapBoxToSource([200, 100, 600, 300], { width: 2000, height: 1000 }, region), mapBoxToSource([100, 50, 300, 150], dimensions, region))
  for (const box of [[-1, 0, 10, 10], [10, 0, 5, 10], [0, 0, 1001, 10], [0, 0, NaN, 10]]) assert.equal(mapBoxToSource(box, dimensions, region), null)
  assert.equal(mapBoxToSource([1, 1, 10, 10], dimensions, null), null)
  assert.equal(verifiedBoxStyle([1, 1, 10, 10], dimensions, { width: 500, height: 250 }), null)
})

test('共享结果保留18字段、空值和编号前导零', () => {
  const rows = invoiceFieldRows({ invoice_number: '00001', is_seal: null }, INVOICE_FIELDS)
  assert.equal(rows.length, 18)
  assert.equal(rows.find(row => row.path === 'invoice_number').value, '00001')
  assert.equal(rows.find(row => row.path === 'is_seal').present, false)
})
