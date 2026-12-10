import test from 'node:test'
import assert from 'node:assert/strict'
import { defaultFlow, parseWorkspaceRoute, restoredView, safeReferences, searchPages, taskDefinitions, visiblePages, workspaceHref, workspacePages } from '../src/workspace.js'
import { applyTheme, initialTheme, THEME_STORAGE_KEY } from '../src/theme.js'
import { filterFieldRows } from '../src/views/fieldResults.js'
import { governanceDecision } from '../src/views/governanceDecision.js'
import { attemptLabel, eventWindow, failedNode } from '../src/views/runProgress.js'

test('处理记录区分本地阻断、已收到响应和发送情况未知，并读取旧 Run 对应窗口', () => {
  assert.match(attemptLabel({ outcome: 'circuit_open' }), /未发送/)
  assert.match(attemptLabel({ outcome: 'success', provider: 'local_codex' }), /已收到/)
  assert.match(attemptLabel({ outcome: 'transient_error' }), /未知/)
  assert.equal(failedNode({status: 'failed', failure_message: 'extract_invoice failed: ValueError'}), '字段提取')
  assert.equal(failedNode({status: 'failed', failure_message: 'other'}), null)
  const window = eventWindow({status:'completed', created_at:'2026-01-01T00:00:00Z', updated_at:'2026-01-02T00:00:00Z'}, Date.parse('2026-12-09'))
  assert.equal(window.until, '2026-01-03T00:00:00.000Z')
})

test('非法 Hash 不使用旧偏好，合法 Hash 优先，空 Hash 才恢复偏好', () => {
  const keys = new Set(['dashboard', 'extraction'])
  assert.equal(restoredView('#unknown', 'extraction', keys), 'dashboard')
  assert.equal(restoredView('#dashboard', 'extraction', keys), 'dashboard')
  assert.equal(restoredView('', 'extraction', keys), 'extraction')
})

test('工作台URL保留旧Hash并只编码获准的流程步骤及任务引用', () => {
  assert.equal(parseWorkspaceRoute('#indexes').page, 'indexes')
  assert.equal(parseWorkspaceRoute('#indexes?flow=index&step=health&indexVersion=v2').step, 'health')
  assert.equal(parseWorkspaceRoute('#indexes?flow=operation&step=decision&runId=r1').flow, '')
  assert.equal(parseWorkspaceRoute('#indexes?mode=expert&flow=index&step=action').mode, 'expert')
  assert.deepEqual(parseWorkspaceRoute('#admissions?flow=memory&step=decision&admissionId=a1').refs, { admissionId: 'a1' })
  assert.deepEqual(safeReferences({ runId: 'run_1', idempotencyKey: 'secret', correction: 'sensitive', admissionId: 'bad value' }), { runId: 'run_1' })
  assert.equal(workspaceHref({ page: 'indexes', flow: 'index', step: 'health', refs: { indexVersion: 'case-v2' } }), '#indexes?flow=index&step=health&indexVersion=case-v2')
})

test('六类向导展示完整交叉页面步骤，逐页面开放由服务端状态决定', () => {
  assert.equal(Object.keys(taskDefinitions).length, 6)
  assert.deepEqual(taskDefinitions.catalog.steps.slice(-2).map(item => item.page), ['semantics', 'semantics'])
  assert.deepEqual(taskDefinitions.operation.steps.map(item => item.key), ['select', 'inspect', 'decision', 'result'])
  assert.equal(defaultFlow('dashboard'), '')
})

test('评估详情链接保留评估编号，待审列表可以直接访问', () => {
  const href = workspaceHref({ page: 'evaluations', refs: { evaluationRunId: 'eval-123' } })
  assert.deepEqual(parseWorkspaceRoute(href).refs, { evaluationRunId: 'eval-123' })
  assert.equal(parseWorkspaceRoute('#review-queue').page, 'review-queue')
})

test('检索只包含获准页面，流程元数据覆盖全部17个页面', () => {
  assert.equal(Object.keys(workspacePages).length, 17)
  const groups = [{ key: 'operations', label: '运行治理', items: [
    { key: 'gold', label: 'Gold 裁决' }, { key: 'frozen-gold', label: '冻结数据' },
    { key: 'indexes', label: '索引治理' },
  ] }]
  const restricted = visiblePages(groups, false)
  assert.deepEqual(restricted.map(item => item.key), ['indexes'])
  assert.equal(searchPages(restricted, 'gold').length, 0)
  assert.equal(searchPages(restricted, '索引 验收')[0].key, 'indexes')
  assert.equal(visiblePages(groups, true).length, 3)
})

test('主题偏好优先于系统且存储被禁用时仍可切换', () => {
  const storage = { getItem: () => 'light', setItem: () => { throw Error('disabled') } }
  assert.equal(initialTheme(storage, true), 'light')
  assert.equal(initialTheme({ getItem: () => 'invalid' }, true), 'dark')
  assert.equal(initialTheme({ getItem: () => { throw Error('disabled') } }), 'light')
  const root = { dataset: {}, style: {} }
  assert.equal(applyTheme('dark', root, storage), 'dark')
  assert.equal(root.dataset.theme, 'dark')
  assert.equal(root.style.colorScheme, 'dark')
  let saved
  applyTheme('light', root, { setItem: (key, value) => { saved = [key, value] } })
  assert.deepEqual(saved, [THEME_STORAGE_KEY, 'light'])
})

test('字段筛选保留零值和false，只筛选字段名且不改业务值', () => {
  const rows = [
    { path: 'amount', name: '金额', value: 0 },
    { path: 'empty', name: '空字段', value: null },
    { path: 'flag', name: '标记', value: false },
  ]
  assert.deepEqual(filterFieldRows(rows, '', true), [rows[1]])
  assert.deepEqual(filterFieldRows(rows, ' AMOUNT '), [rows[0]])
  assert.deepEqual(filterFieldRows(rows, '金额'), [rows[0]])
  assert.equal(rows[0].value, 0)
})

test('治理确认快照使用服务端revision且后续改表单不改变待提交目标', () => {
  const model = { item: { candidate_id: 'candidate-1', revision: 7 }, expectedRevision: 999, targetStatus: 'shadow' }
  const decision = governanceDecision('approvePromotion', model)
  model.item.revision = 8
  model.targetStatus = 'active'
  assert.equal(decision.id, 'candidate-1')
  assert.deepEqual(decision.body, { expected_revision: 7, target_status: 'shadow' })
  assert.equal(Object.isFrozen(decision.body), true)
  assert.throws(() => governanceDecision('approvePromotion', { item: { revision: null } }), /修订号/)
})

test('治理原因遵循既有契约，交易复核不携带客户端身份', () => {
  assert.throws(() => governanceDecision('cancelTraining', { item: { revision: 1 }, reason: ' ' }), /取消原因/)
  assert.throws(() => governanceDecision('rejectPromotion', { item: { revision: 1 }, reason: '中文原因' }), /英文原因码/)
  const decision = governanceDecision('reviewTransaction', { item: { candidate_transaction_id: 'tx-1', revision: 4 }, decision: 'confirmed', tenant_id: 'fake', reviewer_id: 'fake' })
  assert.deepEqual(decision.body, { expected_revision: 4, decision: 'confirmed' })
})
