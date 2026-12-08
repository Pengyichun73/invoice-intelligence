import assert from 'node:assert/strict'
import test from 'node:test'
import { defaultGovernancePublication } from '../src/views/catalogPublication.js'

test('治理发布默认不要求Gold，冷启动允许仅字段，有活动案例时保留组合', () => {
  assert.deepEqual(defaultGovernancePublication(null), { validation_mode: 'governance', release_scope: 'field_only' })
  assert.deepEqual(defaultGovernancePublication({ released_binding: { index_version: 'cases' } }), { validation_mode: 'governance', release_scope: 'paired' })
})
import { casePreparationRunning, catalogPublicationLabel, createCaseProgressPoller, createPublicationResubmission, defaultCatalogSelection, filterCatalogVersions, issuePublicationWithRecovery, prepareCasesWithRecovery, projectionRecoveryReason, publicationBudgetLabel, publicationFreshSubmission, publicationManualAcceptanceAllowed } from '../src/views/catalogPublication.js'

test('案例进度顺序读取，临时失败继续读取且不发送准备请求', async () => {
  const scheduled = new Map()
  let sequence = 0
  let reads = 0
  let warnings = 0
  const states = []
  const poller = createCaseProgressPoller({ catalogPublication: async id => {
    reads++
    if (reads === 1) throw new Error('read timeout')
    return { publication_id: id, status: 'case_index_pending' }
  } }, state => states.push(state), () => warnings++, {
    schedule: (callback, delay) => { assert.equal(delay, 10000); scheduled.set(++sequence, callback); return sequence },
    cancel: id => scheduled.delete(id),
  })
  async function tick() {
    const [id, callback] = scheduled.entries().next().value
    scheduled.delete(id)
    await callback()
  }
  poller.start('p')
  await tick()
  assert.equal(warnings, 1)
  assert.equal(scheduled.size, 1)
  await tick()
  assert.equal(reads, 2)
  assert.equal(states[0].publication_id, 'p')
  poller.stop()
  assert.equal(scheduled.size, 0)
  assert.equal(casePreparationRunning({ status: 'in_progress_or_unknown', reason_code: 'case_prepare_v2_inspect_saved_state' }), true)
  assert.equal(casePreparationRunning({ status: 'case_index_pending' }), false)
})

test('切换发布或离开页面后忽略旧进度请求，不继续轮询', async () => {
  let callback
  let resolve
  const states = []
  const poller = createCaseProgressPoller({ catalogPublication: () => new Promise(done => { resolve = done }) },
    state => states.push(state), () => assert.fail('旧读取不应再显示错误'), {
      schedule: cb => { callback = cb; return 1 }, cancel: () => {},
    })
  poller.start('old')
  const pending = callback()
  poller.stop()
  resolve({ publication_id: 'old' })
  await pending
  assert.deepEqual(states, [])
})

test('案例准备超时只读恢复完成或执行中事实，不重发也不误报成功', async () => {
  for (const saved of [
    { publication_id: 'p', stages: { case_prepare: { index_version: 'cases' } } },
    { publication_id: 'p', status: 'in_progress_or_unknown', reason_code: 'case_prepare_v2_inspect_saved_state' },
    { publication_id: 'p', status: 'catalog_issued', stages: {} },
    { publication_id: 'other', stages: { case_prepare: {} } },
    null,
  ]) {
    let writes = 0
    let reads = 0
    const api = {
      preparePublicationCases: async () => { writes++; throw Object.assign(new Error('timeout'), { code: 'request_timeout' }) },
      catalogPublication: async () => { reads++; if (!saved) throw new Error('read timeout'); return saved },
    }
    if (saved?.publication_id === 'p' && (saved.stages?.case_prepare || saved.status === 'in_progress_or_unknown')) {
      assert.equal(await prepareCasesWithRecovery('p', api), saved)
    } else {
      await assert.rejects(prepareCasesWithRecovery('p', api), /勿重复提交/)
    }
    assert.equal(writes, 1)
    assert.equal(reads, 1)
  }
})

test('案例准备业务失败不当作超时恢复', async () => {
  let reads = 0
  await assert.rejects(prepareCasesWithRecovery('p', {
    preparePublicationCases: async () => { throw new Error('conflict') },
    catalogPublication: async () => { reads++ },
  }), /conflict/)
  assert.equal(reads, 0)
})

test('准备连接中断仅核对服务端进度，不重发或误判为失败', async () => {
  for (const code of ['network_unavailable', 'http_502', 'http_504']) {
    let writes = 0
    const saved = { publication_id: 'p', status: 'in_progress_or_unknown', reason_code: 'case_prepare_v2_inspect_saved_state' }
    assert.equal(await prepareCasesWithRecovery('p', {
      preparePublicationCases: async () => { writes++; throw Object.assign(new Error('transport'), { code }) },
      catalogPublication: async () => saved,
    }), saved)
    assert.equal(writes, 1)
  }
})

test('手工关联仅用于尚未进入发布内验收的高级路径，不与自动签发并列', () => {
  const current = { stages: { prepare: {} } }
  assert.equal(publicationManualAcceptanceAllowed(current), true)
  for (const stage of ['validation', 'memory_validation', 'acceptance']) {
    assert.equal(publicationManualAcceptanceAllowed({ stages: { ...current.stages, [stage]: {} } }), false)
  }
  assert.equal(publicationManualAcceptanceAllowed({ ...current, new_request_required: true }), false)
  assert.equal(publicationManualAcceptanceAllowed(null), false)
})

test('签发超时只读确认已保存事实，不重复提交；组合签发须已关联', async () => {
  for (const kind of ['catalog', 'memory']) {
    let writes = 0
    let reads = 0
    const saved = { publication_id: 'saved', stages: { [`${kind}_issue`]: {},
      ...(kind === 'memory' ? { acceptance: {} } : {}) } }
    const api = {
      issueCatalogPublication: async () => { writes++; throw Object.assign(new Error('timeout'), { code: 'request_timeout' }) },
      catalogPublication: async id => { reads++; assert.equal(id, 'saved'); return saved },
    }
    assert.equal(await issuePublicationWithRecovery('saved', { kind }, api), saved)
    assert.equal(writes, 1)
    assert.equal(reads, 1)
    delete saved.stages.acceptance
    delete saved.stages[`${kind}_issue`]
    await assert.rejects(issuePublicationWithRecovery('saved', { kind }, api), /尚未确认/)
    assert.equal(writes, 2)
  }
})

test('业务拒绝不读状态冒充成功，读取失败保留原超时', async () => {
  const refused = Object.assign(new Error('denied'), { code: 'forbidden' })
  const api = { issueCatalogPublication: async () => { throw refused },
    catalogPublication: async () => { throw new Error('must not read') } }
  await assert.rejects(issuePublicationWithRecovery('saved', {}, api), error => error === refused)
  const timeout = Object.assign(new Error('timeout'), { code: 'request_timeout' })
  api.issueCatalogPublication = async () => { throw timeout }
  await assert.rejects(issuePublicationWithRecovery('saved', {}, api), error => error === timeout)
})

const version = (status, id = status) => ({ catalog_version: id, publication_status: status,
  is_valid: true, is_active: status === 'active', approved_alias_count: 2 })

test('仅默认选择活动目录和待发布来源，已覆盖及历史不重复选择', () => {
  const versions = ['active', 'included', 'historical', 'pending', 'partial', 'empty'].map(s => version(s))
  assert.deepEqual(defaultCatalogSelection(versions), ['active', 'pending', 'partial'])
  assert.deepEqual(filterCatalogVersions(versions, 'pending').map(x => x.catalog_version), ['pending', 'partial'])
  assert.equal(filterCatalogVersions(versions, 'all').length, versions.length)
  assert.deepEqual(filterCatalogVersions(versions, 'historical').map(x => x.catalog_version), ['historical'])
})

test('旧响应不推断已覆盖或待发布，失效或空目录不默认选择', () => {
  const old = { catalog_version: 'old', is_active: false, is_valid: true, approved_alias_count: 2 }
  assert.equal(catalogPublicationLabel(old), '发布关系待核对')
  assert.deepEqual(defaultCatalogSelection([old, { ...version('pending'), is_valid: false },
    { ...version('partial'), approved_alias_count: 0 }]), [])
  assert.deepEqual(filterCatalogVersions([old], 'pending'), [old])
  assert.equal(catalogPublicationLabel(version('included')), '已纳入活动目录')
})

test('失败恢复原因明确指出来源和固定快照，不将重排视为通过', () => {
  assert.match(projectionRecoveryReason('source.fixed_snapshot_changed'), /新请求/)
  assert.match(projectionRecoveryReason('source.pattern_unverified'), /来源关联/)
  assert.match(projectionRecoveryReason('projection.retry_budget_exhausted'), /上限/)
  assert.match(projectionRecoveryReason('unknown'), /未确认/)
})

function failedPublication(kind = 'memory') {
  return { publication_id: 'publication', status: kind === 'memory' ? 'memory_validation' : 'validation',
    new_request_required: false, request_limits: { publication_total_requests: 24 },
    cumulative_budget: { reserved: 16, remaining: 8, limit: 24 },
    stages: { [kind === 'memory' ? 'memory_cost' : 'cost']: { run_id: 'old' } },
    [kind === 'memory' ? 'memory_validation' : 'validation']: { status: 'failed', run_id: 'old',
      attempt_number: 12, fresh_submission_allowed: true,
      preview_reference: { object_id: 'preview', checksum: 'a'.repeat(64) } } }
}

test('目录和组合验收均以服务端重提资格和剩余预算开放入口', () => {
  for (const kind of ['catalog', 'memory']) {
    assert.equal(publicationFreshSubmission(failedPublication(kind)).kind, kind)
  }
  const mutations = [
    p => { p.new_request_required = true },
    p => { p.cumulative_budget.remaining = 0 },
    p => { p.cumulative_budget = null },
    p => { p.request_limits = null },
    p => { p.status = 'in_progress_or_unknown' },
    p => { p.memory_validation.status = 'running' },
    p => { p.memory_validation.fresh_submission_allowed = false },
    p => { delete p.memory_validation.fresh_submission_allowed },
    p => { p.memory_validation.preview_reference.checksum = 'invalid' },
    p => { delete p.stages.memory_cost },
    p => { p.stages.memory_issue = {} },
    p => { p.stages.acceptance = {} },
  ]
  for (const mutate of mutations) {
    const current = failedPublication()
    mutate(current)
    assert.equal(publicationFreshSubmission(current), null)
  }
})

test('独立重提等待结果时复用提交身份，前序Run或快照变化才建立新身份', () => {
  let count = 0
  const prepare = createPublicationResubmission(() => (++count).toString(16).padStart(32, '0'))
  const current = failedPublication()
  const before = structuredClone(current)
  const first = prepare(current, '已核对权限')
  assert.equal(first, prepare(current, ' 已核对权限 '))
  assert.equal(count, 1)
  assert.equal(first.fresh_execution, true)
  assert.deepEqual(first.preview_reference, current.memory_validation.preview_reference)
  assert.deepEqual(current, before)
  assert.throws(() => prepare(current, '更改原因'), /上次提交尚未确认/)
  current.memory_validation.run_id = 'new-run'
  current.memory_validation.preview_reference.checksum = 'b'.repeat(64)
  assert.notEqual(prepare(current, '再次核对权限').resubmission_id, first.resubmission_id)
  current.new_request_required = true
  assert.throws(() => prepare(current, '再次核对权限'), /不具备/)
})

test('人工独立验收不受次数或原累计额度阻断，旧服务响应仍按原规则处理', () => {
  const current = failedPublication()
  current.manual_resubmission_unlimited = true
  current.cumulative_budget = { reserved: 100, remaining: 0, limit: 24 }
  current.memory_validation.attempt_number = 34
  assert.equal(publicationFreshSubmission(current).kind, 'memory')
  assert.match(publicationBudgetLabel(current), /100.*不限次数.*不受累计发送额度限制/)
  assert.doesNotMatch(publicationBudgetLabel(current), /剩余|\/ 24/)
  const prepare = createPublicationResubmission(() => 'f'.repeat(32))
  assert.equal(prepare(current, '再次独立验收').fresh_execution, true)
  delete current.manual_resubmission_unlimited
  assert.equal(publicationFreshSubmission(current), null)
  assert.match(publicationBudgetLabel(current), /100 \/ 24.*剩余 0/)
})
