import test from 'node:test'
import assert from 'node:assert/strict'
import { governanceApi } from '../src/api/governance.js'
import { createCandidateLookup } from '../src/views/candidateLookup.js'

test('候选读取使用编码的GET路径，不携带写入幂等键或请求体', async context => {
  const original = globalThis.fetch
  context.after(() => { globalThis.fetch = original })
  const calls = []
  globalThis.fetch = async (path, options) => {
    calls.push({ path, options })
    return new Response(JSON.stringify({ revision: 4 }), { headers: { 'Content-Type': 'application/json' } })
  }
  await governanceApi.promotionCandidate('candidate/1')
  await governanceApi.transactionCandidate('transaction/1')
  assert.deepEqual(calls.map(item => item.path), ['/api/v1/model-promotion/candidate%2F1', '/api/v1/transactions/candidates/transaction%2F1'])
  for (const { options } of calls) {
    assert.equal(options.method || 'GET', 'GET')
    assert.equal(options.body, undefined)
    assert.equal(new Headers(options.headers).has('Idempotency-Key'), false)
  }
})

test('连续查询隔离迟到结果，离开取消读取，失败保留目标并可显式重试', async () => {
  const model = { busy: false, reading: false, item: null, error: '' }
  const requests = []
  const lookup = createCandidateLookup({ model,
    read(id, options) { return new Promise((resolve, reject) => requests.push({ id, signal: options.signal, resolve, reject })) },
    apply(item) { model.item = item }, onError(error) { model.error = error.message },
  })
  const first = lookup.load('first')
  const second = lookup.load('second')
  assert.equal(requests[0].signal.aborted, true)
  requests[1].resolve({ candidate_id: 'second', revision: 3 })
  await second
  requests[0].resolve({ candidate_id: 'first', revision: 1 })
  await first
  assert.equal(model.item.candidate_id, 'second')
  const denied = lookup.load('denied')
  assert.equal(model.item, null)
  requests[2].reject(new Error('无权读取或目标不存在'))
  await denied
  assert.match(model.error, /目标不存在/)
  assert.equal(model.reading, false)
  const retry = lookup.load('denied')
  requests[3].resolve({ candidate_id: 'denied', revision: 4 })
  await retry
  assert.equal(model.error, '')
  assert.equal(model.item.revision, 4)
  const leaving = lookup.load('late')
  lookup.cancel()
  requests[4].resolve({ candidate_id: 'late', revision: 1 })
  await leaving
  assert.equal(model.item, null)
  assert.equal(model.reading, false)
  model.busy = true
  await lookup.load('no-read-during-write')
  assert.equal(requests.length, 5)
})
