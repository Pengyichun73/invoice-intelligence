import test from 'node:test'
import assert from 'node:assert/strict'
import { getBlob } from '../src/api/client.js'

test('图片正文读取结束后才结束请求计数，失败和取消均归零且保留安全Trace', async context => {
  const saved = { fetch: globalThis.fetch, window: globalThis.window, CustomEvent: globalThis.CustomEvent }
  context.after(() => {
    globalThis.fetch = saved.fetch
    if (saved.window === undefined) delete globalThis.window; else globalThis.window = saved.window
    if (saved.CustomEvent === undefined) delete globalThis.CustomEvent; else globalThis.CustomEvent = saved.CustomEvent
  })
  const activity = []
  globalThis.window = { dispatchEvent: event => activity.push(event.detail.active) }
  globalThis.CustomEvent = class { constructor(type, options) { this.type = type; this.detail = options.detail } }
  let finish
  globalThis.fetch = async () => ({ ok: true, blob: () => new Promise(resolve => { finish = resolve }) })
  const request = getBlob('/preview')
  await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(activity, [1])
  finish(new Blob(['mock'], { type: 'image/png' }))
  assert.equal((await request).type, 'image/png')
  assert.deepEqual(activity, [1, 0])
  globalThis.fetch = async () => new Response(JSON.stringify({ message: 'private content' }), { status: 403, headers: { 'X-Trace-ID': 'trace-safe' } })
  await assert.rejects(getBlob('/preview'), error => error.status === 403 && error.traceId === 'trace-safe' && !error.message.includes('private content'))
  assert.equal(activity.at(-1), 0)
  const abort = new AbortController()
  globalThis.fetch = async (_, options) => { assert.equal(options.signal.aborted, true); throw Error('abort') }
  abort.abort()
  await assert.rejects(getBlob('/preview', abort.signal))
  assert.equal(activity.at(-1), 0)
})
