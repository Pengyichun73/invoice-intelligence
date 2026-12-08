import assert from 'node:assert/strict'
import test from 'node:test'
import { latestDeterministicAssessment } from '../src/views/admissionAssessment.js'

function assessment(id, policy, time, verdict = 'passed') {
  return { assessment_id: id, policy_version: policy, source: 'deterministic',
    assessed_at: time, signals: [{ verdict }] }
}

test('转换记录使用后端当前批准策略，不使用转换策略过滤质量评估', () => {
  const current = assessment('current', 'memory-admission-v1', '2026-10-08T00:00:00Z')
  assert.equal(latestDeterministicAssessment({ policy_version: 'schema-copy-v1',
    approval_policy_version: 'memory-admission-v1', assessments: [current] }), current)
})

test('不匹配策略或仅有模型建议仍视为缺少确定性评估', () => {
  const old = assessment('old', 'old-policy', '2026-10-08T00:00:00Z')
  assert.equal(latestDeterministicAssessment({ approval_policy_version: 'current',
    assessments: [old, { ...old, source: 'model', policy_version: 'current' }] }), undefined)
})

test('无论返回顺序如何，最新失败评估仍阻断，时间相同时按ID选取', () => {
  const old = assessment('a', 'current', '2026-10-08T00:00:00Z')
  const latest = assessment('b', 'current', '2026-10-08T01:00:00Z', 'failed')
  const sameTime = { ...latest, assessment_id: 'c' }
  const selected = latestDeterministicAssessment({ approval_policy_version: 'current',
    assessments: [sameTime, latest, old] })
  assert.equal(selected, sameTime)
  assert.equal(selected.signals[0].verdict, 'failed')
})

test('旧接口兼容原策略，不补造缺失评估', () => {
  const current = assessment('a', 'legacy', '2026-10-08T00:00:00Z')
  assert.equal(latestDeterministicAssessment({ policy_version: 'legacy',
    assessments: [current] }), current)
  assert.equal(latestDeterministicAssessment(null), undefined)
})
