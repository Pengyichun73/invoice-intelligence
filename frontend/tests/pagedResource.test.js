import test from 'node:test'
import assert from 'node:assert/strict'
import { usePagedResource } from '../src/composables/usePagedResource.js'

test('翻页失败回到原游标；连点只发送一次，重试仍查询同一目标页', async () => {
  const calls = []
  let fail = true
  const pager = usePagedResource(async cursor => {
    calls.push(cursor)
    if (cursor === 'next' && fail) throw Error('temporary')
    return { items: [cursor || 'first'], next_cursor: cursor ? null : 'next' }
  })
  await pager.load()
  await Promise.all([pager.next(), pager.next()])
  assert.deepEqual(calls, [null, 'next'])
  assert.equal(pager.state.cursor, null)
  assert.deepEqual([...pager.state.history], [])
  assert.equal(pager.state.error, 'temporary')
  fail = false
  await pager.next()
  assert.equal(pager.state.cursor, 'next')
  assert.deepEqual([...pager.state.history], [null])
  await pager.previous()
  assert.equal(pager.state.cursor, null)
})

function deferred() {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

test('新筛选立即发送并取消旧请求，迟到响应不能覆盖新列表', async () => {
  const requests = []
  const pager = usePagedResource((cursor, { signal }) => {
    const request = deferred()
    requests.push({ ...request, signal })
    return request.promise
  }, { latestOnly: true })
  const first = pager.load({ reset: true })
  const second = pager.load({ reset: true })
  assert.equal(requests.length, 2)
  assert.equal(requests[0].signal.aborted, true)
  requests[1].resolve({ items: ['new'], next_cursor: 'new-cursor' })
  await second
  requests[0].resolve({ items: ['old'], next_cursor: 'old-cursor' })
  await first
  assert.deepEqual([...pager.state.items], ['new'])
  assert.equal(pager.state.nextCursor, 'new-cursor')
  assert.equal(pager.state.loading, false)
})

test('取消产生的失败不显示错误，不解除新请求加载状态；离开页面可取消', async () => {
  const requests = []
  const pager = usePagedResource(() => {
    const request = deferred()
    requests.push(request)
    return request.promise
  }, { latestOnly: true })
  const first = pager.load()
  const second = pager.load()
  requests[0].reject(new Error('cancelled'))
  await first
  assert.equal(pager.state.error, '')
  assert.equal(pager.state.loading, true)
  pager.cancel()
  requests[1].resolve({ items: ['late'] })
  await second
  assert.deepEqual([...pager.state.items], [])
  assert.equal(pager.state.loading, false)
})

test('默认模式保留串行加载，未启用页面不改变行为', async () => {
  const requests = []
  const pager = usePagedResource(() => {
    const request = deferred()
    requests.push(request)
    return request.promise
  })
  const first = pager.load()
  const second = pager.load()
  await Promise.resolve()
  await Promise.resolve()
  assert.equal(requests.length, 1)
  requests[0].resolve({ items: ['first'] })
  await first
  await Promise.resolve()
  assert.equal(requests.length, 2)
  requests[1].resolve({ items: ['second'] })
  await second
  assert.deepEqual([...pager.state.items], ['second'])
})
