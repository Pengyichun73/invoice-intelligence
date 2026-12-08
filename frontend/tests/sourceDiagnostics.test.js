import test from 'node:test'
import assert from 'node:assert/strict'
import { sourceReason, sourceAction, sourceObservationKind, sourceStageLabel } from '../src/views/sourceDiagnostics.js'

test('隔离来源预检不显示为可生成模式，只有正式资格通过才显示', () => {
  assert.equal(sourceStageLabel({ status: 'precheck_passed', admission_gate: { stage: 'pre_admission' }, source_precheck: { passed: true } }), '来源已验证，待人工准入')
  assert.equal(sourceStageLabel({ status: 'blocked', admission_gate: { stage: 'pre_admission' }, source_precheck: { passed: false } }), '来源阻断')
  assert.equal(sourceStageLabel({ status: 'eligible', admission_gate: { stage: 'formal' } }), '可生成模式')
})

test('搜索观察与未追溯旧冲突不冒充有效来源或已证实冲突', () => {
  assert.match(sourceObservationKind('search_candidate'), /未绑定来源/)
  assert.match(sourceObservationKind('value_claim'), /完整校验/)
  assert.match(sourceReason('reviewed_source.source_conflict_unresolved'), /尚不能确认或排除/)
})

test('来源汇总原因与具体下一步分开展示，不把准入当作投影资格', () => {
  assert.match(sourceReason('source.pattern_unverified'), /汇总/)
  assert.match(sourceReason('source.multiple_value_claims'), /不能自动选择/)
  assert.match(sourceAction('review_label_governance'), /标签治理/)
  assert.match(sourceReason('reviewed_source.alias_context_missing'), /上下文约束.*治理修订/)
  assert.match(sourceAction('resolve_source_conflict'), /保留真实冲突/)
  assert.equal(sourceReason('untrusted text'), '来源检查未通过，请查看技术原因')
})
