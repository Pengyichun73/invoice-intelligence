import test from 'node:test'
import assert from 'node:assert/strict'
import { INVOICE_FIELDS } from '../src/api/client.js'
import { governanceApi } from '../src/api/governance.js'
import { accuracyCheckLabel, accuracyCheckResult, accuracyFailureMessage, createCatalogAccuracyValidation } from '../src/views/catalogAccuracyValidation.js'

const reference = { object_id: 'preview-isolated', checksum: 'a'.repeat(64) }
const acceptance = { object_id: 'acceptance-isolated', checksum: 'b'.repeat(64) }
const targets = ['is_seal', 'buyer_name']
function session(status = 'ready', extra = {}) {
  return { status, preview_reference: reference, checks: [{ code: 'gold_frozen', passed: true }],
    binding: { catalog_version: 'catalog-isolated', semantic_index_version: 'index-a' },
    gold: { document_id: 'gold-isolated', document_checksum: 'c'.repeat(64), gold_checksum: 'd'.repeat(64), schema_version: '5.0.0' },
    targets, fields: targets.map(field_path => ({ field_path, display_name: INVOICE_FIELDS[field_path] })),
    run_id: null, acceptance_reference: null, ...extra }
}
function deferred() {
  let resolve, reject
  const promise = new Promise((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}
function harness(overrides = {}, indexKey = 'semantic_index_version') {
  const calls = []
  const emitted = []
  const timers = new Map()
  let timerId = 0
  const api = {
    catalogAccuracyValidation: async (...args) => { calls.push(['read', ...args]); return { status: 'idle' } },
    previewCatalogAccuracy: async (...args) => { calls.push(['preview', ...args]); return session() },
    startCatalogAccuracy: async (...args) => { calls.push(['start', ...args]); return session('running', { run_id: 'run-isolated' }) },
    issueCatalogAccuracy: async (...args) => { calls.push(['issue', ...args]); return acceptance },
    retryCatalogAccuracy: async (...args) => { calls.push(['retry', ...args]); return session('running', { run_id: 'run-isolated' }) },
    ...overrides,
  }
  const controller = createCatalogAccuracyValidation({ api, indexKey,
    onAcceptance: value => emitted.push(value),
    schedule: (callback, delay) => { const id = ++timerId; timers.set(id, { callback, delay }); return id },
    cancel: id => timers.delete(id),
  })
  return { controller, api, calls, emitted, timers }
}

async function ready(h) {
  await h.controller.open('index-a')
  h.controller.select('gold-isolated', targets)
  await h.controller.preview()
}

test('发送预算耗尽后准备独立预检，保留上次Run且不自动启动', async () => {
  const h = harness({ catalogAccuracyValidation: async () => session('failed', {
    run_id: 'old-run', retry_allowed: false, new_attempt_allowed: true,
  }) })
  await h.controller.open('index-a')
  assert.equal(h.controller.canRetry.value, false)
  assert.equal(h.controller.canPreview.value, false)
  assert.equal(h.controller.canNewAttempt.value, true)
  await h.controller.newAttemptPreview()
  assert.deepEqual(h.calls[0][2], { gold_document_id: 'gold-isolated', targets, previous_run_id: 'old-run' })
  assert.equal(h.calls.some(call => call[0] === 'start'), false)
  assert.equal(h.controller.canStart.value, true)
})

test('字段默认未选，明确选择字段与Gold后预检，不自动启动、签发或激活', async () => {
  const h = harness()
  await h.controller.open('index-a')
  assert.equal(h.controller.state.targets.length, 0)
  assert.equal(h.controller.canPreview.value, false)
  h.controller.select('gold-isolated', targets)
  await h.controller.preview()
  assert.deepEqual(h.calls.map(call => call[0]), ['read', 'preview'])
  assert.deepEqual(h.calls[1][2], { gold_document_id: 'gold-isolated', targets })
  assert.equal(h.controller.canStart.value, true)
  assert.equal(h.controller.canIssue.value, false)
  assert.equal(h.emitted.filter(Boolean).length, 0)
})

test('复用阶段证据只准备预检，显示剩余费用提示且未经确认不启动', async () => {
  const recovery = { reuse_baseline: true, previous_run_id: 'old-run' }
  const h = harness({ catalogAccuracyValidation: async () => session('failed', {
    run_id: 'old-run', new_attempt_allowed: true, recovery,
  }), previewCatalogAccuracy: async () => session('ready', { recovery }) })
  await h.controller.open('index-a')
  await h.controller.newAttemptPreview()
  assert.match(h.controller.state.notice, /复用识别证据.*尚未调用模型/)
  assert.match(h.controller.state.notice, /确认费用.*剩余匹配/)
  await h.controller.start()
  assert.equal(h.calls.some(call => call[0] === 'start'), false)
  assert.equal(h.controller.canIssue.value, false)
})

test('失败重试必须确认且锁定原Run，双击仅发送一次', async () => {
  const pending = deferred()
  const failed = session('failed', { run_id: 'run-isolated', retry_allowed: true, retry_token: 'f'.repeat(64) })
  const h = harness({ catalogAccuracyValidation: async () => failed,
    retryCatalogAccuracy: (...args) => { h.calls.push(['retry', ...args]); return pending.promise } })
  await h.controller.open('index-a')
  assert.equal(h.controller.canRetry.value, true)
  await h.controller.retry()
  assert.equal(h.calls.filter(call => call[0] === 'retry').length, 0)
  h.controller.requestRetry()
  h.controller.state.reason = '依赖已恢复'
  const request = h.controller.retry()
  await h.controller.retry()
  assert.equal(h.calls.filter(call => call[0] === 'retry').length, 1)
  assert.equal(h.calls.at(-1)[2].run_id, 'run-isolated')
  assert.equal(h.calls.at(-1)[2].retry_token, failed.retry_token)
  pending.resolve(session('running', { run_id: 'run-isolated' }))
  await request
  assert.equal(h.controller.state.session.run_id, 'run-isolated')
  assert.equal(h.controller.canRetry.value, false)
  h.controller.stop()
})

test('重试超时保留输入且只读取状态，不重复发送', async () => {
  const failed = session('failed', { run_id: 'run-isolated', retry_allowed: true, retry_token: 'f'.repeat(64) })
  const h = harness({ catalogAccuracyValidation: async () => failed,
    retryCatalogAccuracy: async () => { throw new Error('timeout') } })
  await h.controller.open('index-a')
  h.controller.requestRetry()
  h.controller.state.reason = '保留恢复原因'
  await h.controller.retry()
  assert.equal(h.controller.state.uncertain, true)
  assert.equal(h.controller.state.reason, '保留恢复原因')
  assert.equal(h.controller.canRetry.value, false)
  await h.controller.refresh()
  assert.equal(h.controller.state.uncertain, false)
  assert.equal(h.controller.canRetry.value, true)
})

test('已有执行证据或缺失token不开放失败重试', async () => {
  for (const extra of [{ retry_allowed: false, retry_token: 'f'.repeat(64) },
    { retry_allowed: true, retry_token: null }]) {
    const h = harness({ catalogAccuracyValidation: async () => session('failed', { run_id: 'run-isolated', ...extra }) })
    await h.controller.open('index-a')
    assert.equal(h.controller.canRetry.value, false)
    h.controller.requestRetry()
    await h.controller.retry()
    assert.equal(h.calls.filter(call => call[0] === 'retry').length, 0)
  }
})

test('必须明确确认并填写原因才能提交一次收费Run，双击不会重复提交', async () => {
  const pending = deferred()
  const h = harness({ startCatalogAccuracy: (...args) => { h.calls.push(['start', ...args]); return pending.promise } })
  await ready(h)
  h.controller.state.reason = '隔离验收'
  await h.controller.start()
  assert.equal(h.calls.filter(call => call[0] === 'start').length, 0)
  h.controller.requestStart()
  h.controller.state.reason = ' '
  await h.controller.start()
  assert.equal(h.calls.filter(call => call[0] === 'start').length, 0)
  h.controller.state.reason = ' 隔离验收 '
  const run = h.controller.start()
  await h.controller.start()
  assert.equal(h.calls.filter(call => call[0] === 'start').length, 1)
  assert.deepEqual(h.calls.at(-1)[2], { preview_reference: reference, reason: '隔离验收' })
  pending.resolve(session('running', { run_id: 'run-isolated' }))
  await run
  assert.equal(h.controller.state.confirmOpen, false)
  assert.equal(h.controller.canStart.value, false)
  h.controller.stop()
})

test('阻断预检、缺引用、失败检查及错误绑定均不能启动', async () => {
  for (const result of [session('blocked', { preview_reference: null }),
    session('ready', { checks: [{ code: 'gold_frozen', passed: false }] }),
    session('ready', { preview_reference: null }), session('ready', { run_id: 'existing-run' }),
    session('ready', { binding: { semantic_index_version: 'index-b' } })]) {
    const h = harness({ previewCatalogAccuracy: async () => result })
    await ready(h)
    assert.equal(h.controller.canStart.value, false)
    h.controller.requestStart()
    await h.controller.start()
    assert.equal(h.calls.filter(call => call[0] === 'start').length, 0)
  }
})

test('修改Gold或目标清除旧预检与引用，目标去重且排除未知字段', async () => {
  const h = harness()
  await ready(h)
  h.controller.requestStart()
  h.controller.select('gold-other', ['is_seal', 'is_seal', 'unknown', 'toString'])
  assert.equal(h.controller.state.session, null)
  assert.equal(h.controller.state.confirmOpen, false)
  assert.equal(h.controller.canStart.value, false)
  assert.deepEqual(h.controller.state.targets, ['is_seal'])
  assert.equal(h.emitted.at(-1), null)
})

test('预检失败保留Gold、字段与原因，可以显式重试', async () => {
  const h = harness({ previewCatalogAccuracy: async () => { throw new Error('isolated failure') } })
  await h.controller.open('index-a')
  h.controller.select('gold-isolated', targets)
  h.controller.state.reason = '保留原因'
  await h.controller.preview()
  assert.equal(h.controller.state.documentId, 'gold-isolated')
  assert.deepEqual(h.controller.state.targets, targets)
  assert.equal(h.controller.state.reason, '保留原因')
  assert.ok(h.controller.state.error)
  assert.equal(h.controller.canPreview.value, true)
})

test('启动超时保留输入，先恢复服务端会话，不直接再发收费请求', async () => {
  const h = harness({ startCatalogAccuracy: async () => { h.calls.push(['start']); throw { status: 0, message: '超时' } } })
  await ready(h)
  h.controller.state.reason = '保留原因'
  h.controller.requestStart()
  await h.controller.start()
  assert.equal(h.controller.state.uncertain, true)
  assert.equal(h.controller.state.documentId, 'gold-isolated')
  assert.deepEqual(h.controller.state.targets, targets)
  assert.equal(h.controller.state.reason, '保留原因')
  await h.controller.start()
  assert.equal(h.calls.filter(call => call[0] === 'start').length, 1)
  h.api.catalogAccuracyValidation = async () => session('running', { run_id: 'run-saved' })
  await h.controller.refresh()
  assert.equal(h.controller.state.uncertain, false)
  assert.equal(h.controller.state.session.run_id, 'run-saved')
  assert.equal(h.controller.canStart.value, false)
  h.controller.stop()
})

test('启动请求超时自动读取同一快照，绝不再次收费启动', async () => {
  const h = harness({ startCatalogAccuracy: async () => {
    h.calls.push(['start'])
    throw { status: 0, code: 'request_timeout', message: '超时' }
  } })
  await ready(h)
  h.api.catalogAccuracyValidation = async (...args) => {
    h.calls.push(['recover', ...args])
    return session('running', { run_id: 'run-saved' })
  }
  h.controller.state.reason = '保留原因'
  h.controller.requestStart()
  await h.controller.start()
  assert.equal(h.controller.state.uncertain, false)
  assert.equal(h.controller.state.session.run_id, 'run-saved')
  assert.deepEqual(h.calls.at(-1), ['recover', 'index-a', reference])
  assert.equal(h.calls.filter(call => call[0] === 'start').length, 1)
  assert.equal(h.controller.canStart.value, false)
  h.controller.stop()
})

test('预检超时仅读取匹配的保存结果，不重复提交或启动', async () => {
  const h = harness({ previewCatalogAccuracy: async () => {
    h.calls.push(['preview'])
    throw { status: 0, code: 'request_timeout', message: '超时' }
  } })
  await h.controller.open('index-a')
  h.controller.select('gold-isolated', targets)
  h.api.catalogAccuracyValidation = async (...args) => {
    h.calls.push(['recover', ...args])
    return session()
  }
  await h.controller.preview()
  assert.equal(h.controller.state.uncertain, false)
  assert.equal(h.controller.canStart.value, true)
  assert.match(h.controller.state.notice, /未重复预检或启动/)
  assert.deepEqual(h.calls.at(-1), ['recover', 'index-a', null])
  assert.equal(h.calls.filter(call => call[0] === 'preview').length, 1)
  assert.equal(h.calls.some(call => call[0] === 'start'), false)
  h.controller.stop()
})

test('预检超时不采纳其他Gold的旧记录，保留输入并阻止启动', async () => {
  const h = harness({ previewCatalogAccuracy: async () => {
    throw { status: 0, code: 'request_timeout', message: '超时' }
  } })
  await h.controller.open('index-a')
  h.controller.select('gold-isolated', targets)
  h.api.catalogAccuracyValidation = async () => session('ready', {
    gold: { document_id: 'other-gold' },
  })
  await h.controller.preview()
  assert.equal(h.controller.state.documentId, 'gold-isolated')
  assert.deepEqual(h.controller.state.targets, targets)
  assert.equal(h.controller.state.session, null)
  assert.equal(h.controller.state.uncertain, true)
  assert.equal(h.controller.canStart.value, false)
  h.controller.stop()
})

test('重复预检展示既有失败Run，禁止再次启动并解释操作结果', async () => {
  const h = harness({ previewCatalogAccuracy: async () => session('failed', { run_id: 'old-run' }) })
  await ready(h)
  assert.equal(h.controller.state.session.run_id, 'old-run')
  assert.equal(h.controller.canStart.value, false)
  assert.match(h.controller.state.notice, /未启动新 Run/)
  h.controller.stop()
})

test('超时恢复未查到Run时保持未确认，不开放重复启动', async () => {
  const h = harness({ startCatalogAccuracy: async () => {
    throw { status: 0, code: 'request_timeout', message: '超时' }
  } })
  await ready(h)
  h.api.catalogAccuracyValidation = async () => session()
  h.controller.state.reason = '保留原因'
  h.controller.requestStart()
  await h.controller.start()
  assert.equal(h.controller.state.uncertain, true)
  assert.equal(h.controller.canStart.value, false)
  assert.match(h.controller.state.error, /尚未确认/)
  h.controller.stop()
})

test('3秒轮询按响应完成后调度，在途刷新不重叠，并传递预检引用', async () => {
  const h = harness({ catalogAccuracyValidation: async () => session('running', { run_id: 'run-saved' }) })
  await h.controller.open('index-a')
  assert.equal(h.timers.size, 1)
  assert.equal([...h.timers.values()][0].delay, 3000)
  const pending = deferred()
  const reads = []
  h.api.catalogAccuracyValidation = (...args) => { reads.push(args); return pending.promise }
  const tick = [...h.timers.values()][0]
  h.timers.clear()
  tick.callback()
  await h.controller.refresh()
  assert.equal(reads.length, 1)
  assert.deepEqual(reads[0], ['index-a', reference])
  assert.equal(h.timers.size, 0)
  pending.resolve(session('ready_to_issue', { run_id: 'run-saved' }))
  await pending.promise
  await Promise.resolve()
  assert.equal(h.timers.size, 0)
  assert.equal(h.controller.canIssue.value, true)
  assert.equal(h.emitted.filter(Boolean).length, 0)
})

test('离开停止轮询且迟到读取不会回填引用；返回从服务端恢复', async () => {
  const pending = deferred()
  const h = harness({ catalogAccuracyValidation: () => pending.promise })
  const read = h.controller.open('index-a')
  h.controller.stop()
  pending.resolve(session('issued', { run_id: 'run-saved', acceptance_reference: acceptance }))
  await read
  assert.equal(h.controller.state.session, null)
  assert.equal(h.emitted.filter(Boolean).length, 0)
  assert.equal(h.timers.size, 0)
  await h.controller.open('index-a')
  assert.deepEqual(h.emitted.at(-1), acceptance)
  assert.equal(h.controller.state.documentId, 'gold-isolated')
})

test('切版本清理输入、确认、引用与旧Run，旧写响应不能污染新版本', async () => {
  const pending = deferred()
  const h = harness({ startCatalogAccuracy: () => pending.promise })
  await ready(h)
  h.controller.state.reason = '旧原因'
  h.controller.requestStart()
  const run = h.controller.start()
  await h.controller.open('index-b')
  pending.resolve(session('running', { run_id: 'old-run' }))
  await run
  assert.equal(h.controller.state.version, 'index-b')
  assert.equal(h.controller.state.documentId, '')
  assert.equal(h.controller.state.reason, '')
  assert.equal(h.controller.state.targets.length, 0)
  assert.equal(h.controller.state.session.status, 'idle')
  assert.equal(h.controller.state.busy, false)
  assert.equal(h.timers.size, 0)
})

test('仅ready_to_issue显式签发，使用服务端绑定并回填引用，不激活', async () => {
  const h = harness({ catalogAccuracyValidation: async () => session('ready_to_issue', { run_id: 'run-saved' }) })
  await h.controller.open('index-a')
  assert.equal(h.calls.length, 0)
  await h.controller.issue()
  assert.deepEqual(h.calls, [['issue', 'index-a', { run_id: 'run-saved', gold_document_id: 'gold-isolated', targets }]])
  assert.deepEqual(h.emitted.at(-1), acceptance)
  assert.equal(h.controller.state.session.status, 'issued')
  assert.equal(h.controller.canIssue.value, false)
})

test('刷新恢复各服务端状态；人工审核继续只读轮询，终态不自动重试或签发', async () => {
  for (const status of ['idle', 'ready', 'blocked', 'running', 'review_required', 'failed',
    'acceptance_failed', 'ready_to_issue', 'issued', 'active']) {
    const h = harness({ catalogAccuracyValidation: async () => status === 'idle' ? { status } : session(status, {
      run_id: status === 'ready' || status === 'blocked' ? null : 'run-saved',
      acceptance_reference: ['issued', 'active'].includes(status) ? acceptance : null,
    }) })
    await h.controller.open('index-a', status === 'active')
    assert.equal(h.controller.state.session.status, status)
    assert.equal(h.timers.size, ['running', 'review_required'].includes(status) ? 1 : 0)
    assert.equal(h.emitted.filter(Boolean).length, ['issued', 'active'].includes(status) ? 1 : 0)
    assert.equal(h.calls.length, 0)
    h.controller.stop()
  }
})

test('已激活索引禁止启动和签发，缺失新接口明确提示部署并保留输入', async () => {
  const h = harness({ catalogAccuracyValidation: async () => { throw { status: 404 } } })
  await h.controller.open('index-a')
  assert.match(h.controller.state.error, /接口尚未可用/)
  assert.equal(h.controller.canStart.value, false)
  await h.controller.open('index-a', true)
  assert.equal(h.controller.canPreview.value, false)
  assert.equal(h.controller.canIssue.value, false)
})

test('签发失败保留绑定，恢复已签发会话后回填，禁止直接重复写入', async () => {
  const h = harness({ catalogAccuracyValidation: async () => session('ready_to_issue', { run_id: 'run-saved' }),
    issueCatalogAccuracy: async () => { throw { status: 503 } } })
  await h.controller.open('index-a')
  await h.controller.issue()
  assert.equal(h.controller.state.uncertain, true)
  assert.equal(h.controller.canIssue.value, false)
  assert.equal(h.controller.state.session.run_id, 'run-saved')
  h.api.catalogAccuracyValidation = async () => session('issued', { run_id: 'run-saved', acceptance_reference: acceptance })
  await h.controller.refresh()
  assert.deepEqual(h.emitted.at(-1), acceptance)
})

test('离开后的已缓存按钮状态失效，禁止预检、启动或签发', async () => {
  const h = harness()
  await ready(h)
  assert.equal(h.controller.canStart.value, true)
  assert.equal(h.controller.canPreview.value, true)
  h.controller.stop()
  await h.controller.preview()
  h.controller.requestStart()
  await h.controller.start()
  await h.controller.issue()
  assert.equal(h.controller.canStart.value, false)
  assert.equal(h.controller.canPreview.value, false)
  assert.deepEqual(h.calls.map(call => call[0]), ['read', 'preview'])
})

test('迟到签发响应不能回填其他版本的激活参数', async () => {
  const pending = deferred()
  const h = harness({ catalogAccuracyValidation: async version => version === 'index-a'
    ? session('ready_to_issue', { run_id: 'run-saved' }) : { status: 'idle' },
  issueCatalogAccuracy: () => pending.promise })
  await h.controller.open('index-a')
  const issuing = h.controller.issue()
  await h.controller.open('index-b')
  pending.resolve(acceptance)
  await issuing
  assert.equal(h.controller.state.session.status, 'idle')
  assert.equal(h.emitted.filter(Boolean).length, 0)
})

test('OCR和人工审核不能替代自动准确性的失败提示', () => {
  assert.match(accuracyCheckLabel('ocr_ready'), /不调用识别/)
  assert.match(accuracyCheckLabel('saved_ocr_reusable'), /无需 OCR 在线/)
  assert.match(accuracyCheckLabel('ocr_optional'), /可选辅助/)
  assert.match(accuracyCheckResult({ code: 'ocr_optional', passed: true, available: false }), /不可用/)
  assert.match(accuracyCheckResult({ code: 'ocr_optional', passed: true, available: true }), /可用/)
  assert.match(accuracyFailureMessage('ocr_evidence_unavailable'), /未保存可核验的 OCR/)
  assert.match(accuracyFailureMessage('target_not_automatic'), /不能替代自动准确性/)
  assert.doesNotMatch(accuracyFailureMessage('ocr_evidence_unavailable'), /退化/)
})

test('案例会话按案例版本恢复和签发，不以字段版本代替且切版本清空引用', async () => {
  const memorySession = (status = 'ready') => session(status, {
    binding: { index_version: 'index-a', semantic_index_version: 'active-semantic' },
    run_id: status === 'ready' ? null : 'run-memory',
  })
  const h = harness({ previewCatalogAccuracy: async () => memorySession(),
    startCatalogAccuracy: async () => memorySession('ready_to_issue') }, 'index_version')
  await ready(h)
  assert.equal(h.controller.canStart.value, true)
  h.controller.state.reason = '合成案例验收'
  h.controller.requestStart()
  await h.controller.start()
  assert.equal(h.controller.canIssue.value, true)
  await h.controller.issue()
  assert.deepEqual(h.emitted.at(-1), acceptance)
  await h.controller.open('another-case')
  assert.equal(h.emitted.at(-1), null)
  assert.equal(h.controller.canIssue.value, false)
})

test('案例验收 API 独立路径与引用，不能复用字段签发入口', async t => {
  const previous = globalThis.fetch
  t.after(() => { globalThis.fetch = previous })
  const requests = []
  globalThis.fetch = async (url, options) => {
    requests.push({ url, method: options.method })
    return { ok: true, headers: new Headers(), json: async () => session() }
  }
  await governanceApi.previewMemoryAccuracy('case/a', { gold_document_id: 'gold', targets })
  await governanceApi.startMemoryAccuracy('case/a', { preview_reference: reference, reason: '合成' })
  await governanceApi.memoryAccuracyValidation('case/a', reference)
  await governanceApi.issueMemoryAccuracy('case/a', { run_id: 'run', gold_document_id: 'gold', targets })
  const root = '/api/v1/memory/indexes/case%2Fa'
  assert.deepEqual(requests.map(item => item.url), [`${root}/accuracy-validation-previews`,
    `${root}/accuracy-validations`, `${root}/accuracy-validation?preview_object_id=${reference.object_id}&preview_checksum=${reference.checksum}`,
    `${root}/accuracy-acceptance`])
  assert.equal(requests.length, 4)
})

test('固定门禁与失败码显示中文，未知失败内容不进入主要提示', () => {
  assert.equal(accuracyCheckLabel('schema_matches'), '数据结构版本一致')
  assert.match(accuracyFailureMessage('wrong_automatic_field.buyer_name'), /购方名称.*不一致/)
  assert.match(accuracyFailureMessage('enqueue_incomplete'), /已登记.*入队/)
  assert.match(accuracyFailureMessage('snapshot_changed'), /重新预检/)
  assert.doesNotMatch(accuracyFailureMessage('private-content'), /private-content/)
})

test('新API路径编码、body及默认最新恢复查询符合契约，每次写入只发一次', async context => {
  const originalFetch = globalThis.fetch
  context.after(() => { globalThis.fetch = originalFetch })
  const requests = []
  globalThis.fetch = async (url, options) => {
    requests.push({ url, body: options.body ? JSON.parse(options.body) : null, method: options.method })
    return { ok: true, status: 200, headers: new Headers(), json: async () => session() }
  }
  await governanceApi.previewCatalogAccuracy('index/a', { gold_document_id: 'gold-isolated', targets })
  await governanceApi.startCatalogAccuracy('index/a', { preview_reference: reference, reason: '隔离验收' })
  await governanceApi.catalogAccuracyValidation('index/a')
  await governanceApi.catalogAccuracyValidation('index/a', reference)
  await governanceApi.issueCatalogAccuracy('index/a', { run_id: 'run-saved', gold_document_id: 'gold-isolated', targets })
  const root = '/api/v1/field-semantics/indexes/index%2Fa'
  assert.deepEqual(requests.map(request => request.url), [`${root}/accuracy-validation-previews`,
    `${root}/accuracy-validations`, `${root}/accuracy-validation`,
    `${root}/accuracy-validation?preview_object_id=preview-isolated&preview_checksum=${reference.checksum}`,
    `${root}/accuracy-acceptance`])
  assert.deepEqual(requests[0].body, { gold_document_id: 'gold-isolated', targets })
  assert.deepEqual(requests[1].body, { preview_reference: reference, reason: '隔离验收' })
  assert.equal(requests.length, 5)
})
