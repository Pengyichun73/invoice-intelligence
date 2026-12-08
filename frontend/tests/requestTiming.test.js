import assert from 'node:assert/strict'
import test from 'node:test'
import { beginRequestTiming, clearRequestTimings } from '../src/api/requestTiming.js'

function withClock(action) {
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
  const originalPerformance = Object.getOwnPropertyDescriptor(globalThis, 'performance')
  const entries = new Map()
  let time = 0
  const clock = { now: () => ++time,
    measure: (name, options) => entries.set(name, options),
    clearMeasures: name => entries.delete(name) }
  Object.defineProperty(globalThis, 'window', { value: {}, configurable: true })
  Object.defineProperty(globalThis, 'performance', { value: clock, configurable: true })
  try { clearRequestTimings(); action(entries, clock) }
  finally {
    clearRequestTimings()
    if (originalWindow) Object.defineProperty(globalThis, 'window', originalWindow)
    else delete globalThis.window
    Object.defineProperty(globalThis, 'performance', originalPerformance)
  }
}

test('分段计时不含资源ID、query、token或任意HTTP方法', () => withClock(entries => {
  const timer = beginRequestTiming('/api/v1/runs/private-run?token=private-token', 'SECRET_METHOD')
  timer.mark('auth'); timer.mark('headers'); timer.mark('body'); timer.finish(200, 'ok')
  assert.equal(entries.size, 4)
  assert.match([...entries.keys()][0], /:OTHER:runs:auth_wait$/)
  assert.doesNotMatch(JSON.stringify([...entries]), /private-run|private-token|SECRET_METHOD/)
  assert.ok([...entries.values()].every(entry => entry.end >= entry.start))
}))

test('40请求边界只移除本模块条目，重复finish不增加记录', () => withClock(entries => {
  entries.set('another-library', {})
  for (let i = 0; i < 41; i++) {
    const timer = beginRequestTiming('/api/v1/memory/examples', 'GET')
    timer.mark('auth'); timer.mark('headers'); timer.mark('body')
    timer.finish(200, 'ok'); timer.finish(200, 'ok')
  }
  assert.equal(entries.size, 161)
  clearRequestTimings()
  assert.deepEqual([...entries.keys()], ['another-library'])
}))

test('清理上下文后旧在途请求不能补回，新请求正常记录', () => withClock(entries => {
  const old = beginRequestTiming('/api/v1/documents/private', 'POST')
  old.mark('auth'); clearRequestTimings(); old.finish(503, 'timeout')
  assert.equal(entries.size, 0)
  const current = beginRequestTiming('/arbitrary/private', 'POST')
  current.finish(null, 'timeout')
  assert.equal(entries.size, 1)
  assert.match([...entries.keys()][0], /:other:total$/)
  assert.deepEqual([...entries.values()][0].detail, { status: null, outcome: 'timeout' })
}))

test('浏览器计时不支持或实现抛错时不影响业务调用方', () => withClock((entries, clock) => {
  clock.measure = () => { throw new Error('unsupported') }
  assert.doesNotThrow(() => beginRequestTiming('/api/v1/health', 'GET').finish(200, 'ok'))
  clock.now = () => { throw new Error('unavailable') }
  assert.doesNotThrow(() => beginRequestTiming('/api/v1/health', 'GET').finish(200, 'ok'))
  assert.equal(entries.size, 0)
}))
