import assert from 'node:assert/strict'
import test from 'node:test'
import { ApiError, apiRequest, errorFeedback, write } from '../src/api/client.js'
import { governanceApi } from '../src/api/governance.js'

test('单索引激活配对门禁显示发布路径，保留技术关联且未知正文仍隐藏', () => {
  const pair = new ApiError(409, 'conflict', '请求处理失败',
    { message: 'Paired publication required for published index changes' }, {}, 'pair-trace')
  assert.match(errorFeedback(pair).message, /不能单独切换/)
  assert.match(errorFeedback(pair).message, /发布进度/)
  assert.match(errorFeedback(pair).message, /pair-trace/)
  const runtime = new ApiError(409, 'conflict', '请求处理失败',
    { message: 'Accuracy publication runtime changed' })
  assert.match(errorFeedback(runtime).message, /固定版本/)
  const unknown = new ApiError(409, 'conflict', '请求处理失败',
    { message: 'private upstream value' })
  assert.doesNotMatch(errorFeedback(unknown).message, /private upstream/)
})

test('目录读取使用独立15秒预算，不改变普通GET或重发请求', async (context) => {
  const originalFetch = globalThis.fetch
  const originalSetTimeout = globalThis.setTimeout
  context.after(() => { globalThis.fetch = originalFetch; globalThis.setTimeout = originalSetTimeout })
  const budgets = []
  const paths = []
  globalThis.setTimeout = (callback, delay, ...args) => {
    budgets.push(delay)
    return originalSetTimeout(callback, delay, ...args)
  }
  globalThis.fetch = async path => { paths.push(String(path)); return response(200, {}) }
  await governanceApi.catalogVersions()
  await governanceApi.catalogPublicationOverview()
  await governanceApi.catalogPublications()
  await governanceApi.catalogPublication('saved')
  await apiRequest('/ordinary-catalog-budget')
  assert.deepEqual(budgets, [15000, 15000, 15000, 15000, 5000])
  assert.equal(paths.length, 5)
})

test('发布快照完整核验允许180秒等待，保持单次发送及创建幂等身份', async (context) => {
  const originalFetch = globalThis.fetch
  const originalSetTimeout = globalThis.setTimeout
  context.after(() => { globalThis.fetch = originalFetch; globalThis.setTimeout = originalSetTimeout })
  const budgets = []
  const requests = []
  globalThis.setTimeout = (callback, delay, ...args) => {
    budgets.push(delay)
    return originalSetTimeout(callback, delay, ...args)
  }
  globalThis.fetch = async (path, options) => {
    requests.push({ path: String(path), options })
    return response(200, {})
  }
  await governanceApi.previewCatalogPublication(['source'])
  await governanceApi.previewLatestCatalogPublication()
  await governanceApi.createCatalogPublication({ source_versions: ['source'] }, 'fixed-request')
  await apiRequest('/ordinary-snapshot-budget')
  assert.deepEqual(budgets, [180000, 180000, 180000, 5000])
  assert.equal(requests.length, 4)
  assert.equal(requests[0].path, '/api/v1/field-semantics/catalog-publications/preview')
  assert.equal(requests[1].path, '/api/v1/field-semantics/catalog-publications/preview-latest')
  assert.equal(requests[2].path, '/api/v1/field-semantics/catalog-publications')
  assert.equal(new Headers(requests[2].options.headers).get('Idempotency-Key'), 'fixed-request')
})

test('案例索引首屏只请求轻量摘要一次', async (context) => {
  const originalFetch = globalThis.fetch
  context.after(() => { globalThis.fetch = originalFetch })
  const paths = []
  globalThis.fetch = async path => { paths.push(String(path)); return response(200, {}) }
  await governanceApi.index('case-summary', { summaryOnly: true })
  assert.equal(paths.length, 1)
  assert.match(paths[0], /case-summary\?summary_only=true$/)
})

test('发布长操作不设等待计时器，普通请求预算保留', async context => {
  const originalFetch = globalThis.fetch
  const originalSetTimeout = globalThis.setTimeout
  context.after(() => { globalThis.fetch = originalFetch; globalThis.setTimeout = originalSetTimeout })
  const budgets = []
  const paths = []
  globalThis.setTimeout = (callback, delay, ...args) => {
    budgets.push(delay)
    return originalSetTimeout(callback, delay, ...args)
  }
  globalThis.fetch = async path => { paths.push(String(path)); return response(200, {}) }
  await governanceApi.issueCatalogPublication('saved', { kind: 'catalog' })
  await governanceApi.attachPublicationAcceptance('saved', { acceptance_reference: {} })
  await governanceApi.preparePublicationCases('saved')
  await governanceApi.confirmPublicationCost('saved', { kind: 'memory' })
  await governanceApi.activateCatalogPublication('saved')
  await governanceApi.recoverCatalogPublication('saved')
  await apiRequest('/ordinary-issue-budget')
  assert.deepEqual(budgets, [5000])
  assert.equal(paths.length, 7)
})

test('案例索引完整核验独立等待预算，普通列表不变且不重发', async (context) => {
  const originalFetch = globalThis.fetch
  const originalSetTimeout = globalThis.setTimeout
  context.after(() => { globalThis.fetch = originalFetch; globalThis.setTimeout = originalSetTimeout })
  const budgets = []
  const paths = []
  globalThis.setTimeout = (callback, delay, ...args) => {
    budgets.push(delay)
    return originalSetTimeout(callback, delay, ...args)
  }
  globalThis.fetch = async (path) => { paths.push(path); return response(200, {}) }
  await governanceApi.index('case-budget')
  await governanceApi.activateIndex('case-budget', { object_id: 'acceptance', checksum: 'a'.repeat(64) })
  await governanceApi.indexes()
  assert.deepEqual(budgets, [120000, 180000, 5000])
  assert.equal(paths.length, 3)
})

test('来源修订业务拒绝显示确定原因，不将所有400误报为接口参数错误', () => {
  const error = new ApiError(400, 'bad_request', '请求参数不符合接口要求',
    { message: 'Selected OCR value box is not part of the saved evidence' }, {}, 'trace-source')
  const feedback = errorFeedback(error)
  assert.match(feedback.message, /所选值框未在当前保存证据中找到/)
  assert.match(feedback.message, /trace-source/)
  const mismatch = new ApiError(400, 'bad_request', '参数错误',
    { message: 'Selected OCR value does not match the reviewed value' })
  assert.match(errorFeedback(mismatch).message, /独立值更正/)
})

test('准入决定单条30秒、批量120秒预算，每次只发送一次', async (context) => {
  const originalFetch = globalThis.fetch
  const originalSetTimeout = globalThis.setTimeout
  context.after(() => { globalThis.fetch = originalFetch; globalThis.setTimeout = originalSetTimeout })
  const budgets = []
  const paths = []
  globalThis.setTimeout = (callback, delay, ...args) => {
    budgets.push(delay)
    return originalSetTimeout(callback, delay, ...args)
  }
  globalThis.fetch = async (path) => { paths.push(path); return response(200, {}) }
  await governanceApi.decideAdmission('admission-budget', 'reassess', '核对证据', 2)
  await governanceApi.decideAdmissions('reassess', '核对证据', [
    { admission_id: 'admission-batch-budget', expected_revision: 2 },
  ])
  assert.deepEqual(budgets, [30_000, 120_000])
  assert.deepEqual(paths, ['/api/v1/memory/admissions/admission-budget/reassess',
    '/api/v1/memory/admissions/batch/reassess'])
})

test('冲突决定使用独立30秒预算，普通请求仍为5秒且不自动重发', async (context) => {
  const originalFetch = globalThis.fetch
  const originalSetTimeout = globalThis.setTimeout
  context.after(() => { globalThis.fetch = originalFetch; globalThis.setTimeout = originalSetTimeout })
  const budgets = []
  const paths = []
  globalThis.setTimeout = (callback, delay, ...args) => {
    budgets.push(delay)
    return originalSetTimeout(callback, delay, ...args)
  }
  globalThis.fetch = async (path) => { paths.push(path); return response(200, {}) }
  await governanceApi.decideConflict('conflict-budget', 'dismiss', { reason: 'context' })
  await apiRequest('/ordinary-budget')
  assert.deepEqual(budgets, [30_000, 5_000])
  assert.deepEqual(paths, ['/api/v1/field-semantics/conflicts/conflict-budget/dismiss', '/ordinary-budget'])
})

test('来源结构阻断不误报过期，未知原因不泄露正文', () => {
  const error = new ApiError(409, 'conflict', '数据已发生变化', {
    message: 'Source evidence validation blocked: reviewed_source.structure_unverified',
  })
  assert.match(errorFeedback(error).message, /结构关联/)
  assert.doesNotMatch(errorFeedback(error).message, /过期|数据已发生变化/)
  const unknown = new ApiError(409, 'conflict', '数据已发生变化', {
    message: 'Source evidence validation blocked: private-content',
  })
  assert.doesNotMatch(errorFeedback(unknown).message, /private-content/)
  const stale = new ApiError(409, 'conflict', '数据已发生变化', {
    message: 'Source evidence snapshot changed',
  })
  assert.match(errorFeedback(stale).message, /数据已发生变化/)
})

function response(status, payload, traceId = null) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers(traceId ? { 'x-trace-id': traceId } : {}),
    async json() { return payload },
  }
}

test('未知后端错误只暴露白名单文案与技术关联标识', async (context) => {
  const originalFetch = globalThis.fetch
  context.after(() => { globalThis.fetch = originalFetch })
  globalThis.fetch = async () => response(500, { message: '敏感发票值与远程响应体' }, 'trace-safe')

  await assert.rejects(
    () => apiRequest('/api/v1/private'),
    (error) => error.message === '服务内部错误，请使用 trace 信息排查'
      && error.traceId === 'trace-safe'
      && error.payload === null
      && !error.message.includes('敏感发票值'),
  )
})

test('并发请求在成功和失败后都将活动计数恢复为零', async (context) => {
  const originalFetch = globalThis.fetch
  const originalWindow = globalThis.window
  const originalCustomEvent = globalThis.CustomEvent
  context.after(() => {
    globalThis.fetch = originalFetch
    globalThis.window = originalWindow
    globalThis.CustomEvent = originalCustomEvent
  })
  class TestCustomEvent extends Event { constructor(type, options) { super(type); this.detail = options.detail } }
  globalThis.CustomEvent = TestCustomEvent
  globalThis.window = new EventTarget()
  const activity = []
  window.addEventListener('invoice:request-activity', (event) => activity.push(event.detail.active))
  const releases = []
  globalThis.fetch = () => new Promise((resolve) => { releases.push(resolve) })

  const first = apiRequest('/one')
  const second = apiRequest('/two')
  releases.forEach((release) => release(response(200, {})))
  await Promise.all([first, second])

  assert.deepEqual(activity, [1, 2, 1, 0])
})

test('结果不确定的相同写请求复用 Idempotency-Key，成功后轮换', async (context) => {
  const originalFetch = globalThis.fetch
  context.after(() => { globalThis.fetch = originalFetch })
  const keys = []
  let failures = 2
  globalThis.fetch = async (_path, options) => {
    keys.push(options.headers['Idempotency-Key'])
    if (failures > 0) {
      failures -= 1
      throw new TypeError('network down')
    }
    return response(200, { ok: true })
  }

  await assert.rejects(() => write('/api/v1/action', { body: { reason: '同一语义' } }))
  await assert.rejects(() => write('/api/v1/action', { body: { reason: '同一语义' } }))
  await write('/api/v1/action', { body: { reason: '同一语义' } })
  await write('/api/v1/action', { body: { reason: '同一语义' } })

  assert.equal(keys[0], keys[1])
  assert.equal(keys[1], keys[2])
  assert.notEqual(keys[2], keys[3])
})

test('普通请求超过 5 秒后中止并收敛活动计数', async (context) => {
  const originalFetch = globalThis.fetch
  const originalWindow = globalThis.window
  const originalCustomEvent = globalThis.CustomEvent
  context.after(() => {
    globalThis.fetch = originalFetch
    globalThis.window = originalWindow
    globalThis.CustomEvent = originalCustomEvent
  })
  class TestCustomEvent extends Event { constructor(type, options) { super(type); this.detail = options.detail } }
  globalThis.CustomEvent = TestCustomEvent
  globalThis.window = new EventTarget()
  const activity = []
  window.addEventListener('invoice:request-activity', (event) => activity.push(event.detail.active))
  globalThis.fetch = (_path, options) => new Promise((resolve, reject) => {
    options.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true })
  })

  await assert.rejects(
    () => apiRequest('/slow', { timeoutMs: 10 }),
    (error) => error.code === 'request_timeout' && error.message === '请求超时，请稍后重试',
  )
  assert.deepEqual(activity, [1, 0])
})

test('写请求可单独使用发票提取的 30 秒超时配置', async (context) => {
  const originalFetch = globalThis.fetch
  context.after(() => { globalThis.fetch = originalFetch })
  let receivedTimeoutSignal = false
  globalThis.fetch = (_path, options) => {
    receivedTimeoutSignal = options.signal instanceof AbortSignal
    return Promise.resolve(response(200, { ok: true }))
  }

  await write('/api/v1/documents/document-1/extract', { timeoutMs: 30000 })
  assert.equal(receivedTimeoutSignal, true)
})
