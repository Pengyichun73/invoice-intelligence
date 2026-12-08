import assert from 'node:assert/strict'
import test from 'node:test'
import { createDecisionRecovery, canAcknowledgeRecovery } from '../src/views/decisionRecovery.js'
import { invoiceApi } from '../src/api/invoice.js'

function storage() {
  const values = new Map()
  return { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key), values }
}
const record = { kind: 'admission', id: 'admission-a', revision: 2, action: 'approve' }
const receipt = id => ({ admission: { admission_id: id, revision: 3 }, decision: { decision_id: 'decision-a', revision: 3 } })

test('断连前持久化最小引用，刷新恢复并阻止重发，不保存业务内容', async () => {
  const disk = storage()
  const journal = createDecisionRecovery({ storage: disk, scope: 'identity-a' })
  let sends = 0
  await assert.rejects(journal.run([{ ...record, reason: 'private', leaseToken: 'secret' }], async () => {
    sends++
    assert.equal(JSON.parse([...disk.values.values()][0]).items.length, 1)
    throw Object.assign(new Error('disconnected'), { status: 0 })
  }))
  const restored = createDecisionRecovery({ storage: disk, scope: 'identity-a' })
  assert.equal(restored.list('admission').length, 1)
  await assert.rejects(restored.run([record], async () => { sends++ }), /待确认/)
  assert.equal(sends, 1)
  const raw = [...disk.values.values()][0]
  assert.ok(!raw.includes('private') && !raw.includes('secret') && !raw.includes('reason'))
})

test('提交后丢响应保留未知，revision变化不自动结算；明确读取后才可解除', async () => {
  const journal = createDecisionRecovery({ storage: storage(), scope: 'a' })
  let facts = 0
  await assert.rejects(journal.run([record], async () => { facts++; throw Object.assign(new Error(), { status: 503 }) }))
  assert.equal(canAcknowledgeRecovery(record, { revision: 2, status: 'pending' }), false)
  assert.equal(canAcknowledgeRecovery(record, { revision: 1, status: 'approved' }), false)
  assert.equal(canAcknowledgeRecovery(record, { revision: 3, status: 'rejected' }), true)
  assert.equal(journal.list().length, 1)
  journal.acknowledge(record, { revision: 3, status: 'rejected' })
  assert.equal(journal.list().length, 0)
  assert.equal(facts, 1)
})

test('409等明确拒绝清理当前请求；成功回执清理；不会自动重试', async () => {
  const journal = createDecisionRecovery({ storage: storage(), scope: 'a' })
  await assert.rejects(journal.run([record], async () => { throw Object.assign(new Error(), { status: 409 }) }))
  assert.deepEqual(journal.list(), [])
  assert.deepEqual(await journal.run([record], async () => receipt(record.id)), receipt(record.id))
  assert.deepEqual(journal.list(), [])
})

test('批量部分成功、409、未知、缺少回执独立处理；已知项可以重新确认后提交', async () => {
  const journal = createDecisionRecovery({ storage: storage(), scope: 'a' })
  const records = ['a', 'b', 'c', 'd'].map(id => ({ ...record, id }))
  await journal.run(records, async () => ({ items: [
    { admission_id: 'a', succeeded: true, result: receipt('a') },
    { admission_id: 'b', succeeded: false, error_type: 'ResourceConflictError' },
    { admission_id: 'c', succeeded: false, error_type: 'PersistenceUnavailableError' },
  ] }), { batch: true })
  assert.deepEqual(journal.list().map(item => item.id), ['c', 'd'])
})

test('身份变化清理上下文，旧请求迟到不得删除新身份记录', async () => {
  const disk = storage()
  const journal = createDecisionRecovery({ storage: disk, scope: 'a' })
  let finish
  const request = journal.run([record], () => new Promise(resolve => { finish = resolve }))
  journal.setScope('b')
  const next = journal.run([record], async () => { throw Object.assign(new Error(), { status: 503 }) })
  await assert.rejects(next)
  finish(receipt(record.id))
  await request
  assert.equal(journal.list().length, 1)
  assert.equal(createDecisionRecovery({ storage: disk, scope: 'a' }).list().length, 0)
})

test('存储不可用或损坏时拒绝写入，不能悄悄丢失刷新保护', async () => {
  let sends = 0
  const disk = storage()
  disk.setItem = () => { throw new Error('quota') }
  const journal = createDecisionRecovery({ storage: disk, scope: 'a' })
  await assert.rejects(journal.run([record], async () => { sends++ }), /保存/)
  assert.equal(sends, 0)
  const broken = { getItem: () => '{bad', setItem() {}, removeItem() {} }
  await assert.rejects(createDecisionRecovery({ storage: broken, scope: 'a' }).run([record], async () => { sends++ }))
  assert.equal(sends, 0)
})

test('审核未提交与submitted仍保持未知；新revision须人工核对；完成不代表本人的提交成功', () => {
  const item = { kind: 'review', id: 'review-a', runId: 'run-a', revision: 2 }
  const snapshot = (status, revision) => ({ run: { run_id: 'run-a', status: 'pending_review' }, task: { review_id: 'review-a', status, revision } })
  assert.equal(canAcknowledgeRecovery(item, snapshot('claimed', 2)), false)
  assert.equal(canAcknowledgeRecovery(item, snapshot('submitted', 3)), false)
  assert.equal(canAcknowledgeRecovery(item, snapshot('claimed', 4)), true)
  assert.equal(canAcknowledgeRecovery(item, { run: { run_id: 'other', status: 'completed' } }), false)
  assert.equal(canAcknowledgeRecovery(item, { run: { run_id: 'run-a', status: 'completed' } }), true)
})

test('认证恢复之前不能用临时本地身份清除已保存记录', async () => {
  const disk = storage()
  const original = createDecisionRecovery({ storage: disk, scope: 'authenticated' })
  await assert.rejects(original.run([record], async () => { throw Object.assign(new Error(), { status: 0 }) }))
  const restored = createDecisionRecovery({ storage: disk, scope: null })
  assert.equal(restored.list().length, 0)
  restored.setScope('authenticated')
  assert.equal(restored.list().length, 1)
})

test('认证暂时失效只停用分区，同身份重新认证后仍需核对；旧回执不得清理记录', async () => {
  const disk = storage()
  const journal = createDecisionRecovery({ storage: disk, scope: 'authenticated' })
  let finish
  const request = journal.run([record], () => new Promise(resolve => { finish = resolve }))
  journal.pause()
  assert.deepEqual(journal.list(), [])
  finish(receipt(record.id))
  await request
  journal.setScope('authenticated')
  assert.equal(journal.list().length, 1)
})

test('成功响应头之后JSON读取中断仍保留保护，不能吞成null清理', async context => {
  const original = globalThis.fetch
  context.after(() => { globalThis.fetch = original })
  globalThis.fetch = async () => ({ ok: true, status: 200, headers: new Headers(),
    json: async () => { throw new TypeError('body interrupted') } })
  const journal = createDecisionRecovery({ storage: storage(), scope: 'a' })
  const pending = { kind: 'review', id: 'review-a', runId: 'run-a', revision: 2 }
  await assert.rejects(journal.run([pending], () => invoiceApi.submitClaimedReview('review-a', {})))
  assert.equal(journal.list().length, 1)
})

test('缺失、损坏及错误目标回执不能解除单项或批量未知保护', async () => {
  for (const response of [null, {}, receipt('another')]) {
    const journal = createDecisionRecovery({ storage: storage(), scope: 'a' })
    await assert.rejects(journal.run([record], async () => response))
    assert.equal(journal.list().length, 1)
  }
  const journal = createDecisionRecovery({ storage: storage(), scope: 'a' })
  await journal.run([record], async () => ({ items: [{ admission_id: record.id,
    succeeded: true, result: {} }] }), { batch: true })
  assert.equal(journal.list().length, 1)
})
