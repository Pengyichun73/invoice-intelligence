import test from 'node:test'
import assert from 'node:assert/strict'
import { admissionAliasMessage } from '../src/views/admissionAlias.js'

test('待审批候选与已批准支持分别显示', () => {
  assert.match(admissionAliasMessage({ status: 'submitted', candidate_status: 'pending' }), /待审批/)
  assert.match(admissionAliasMessage({ status: 'submitted', candidate_status: 'approved' }), /追加来源支持/)
})

test('排除与提交失败保留准入状态的解释', () => {
  assert.match(admissionAliasMessage({ status: 'skipped', reason_code: 'date_field_excluded' }), /日期/)
  assert.match(admissionAliasMessage({ status: 'skipped', reason_code: 'empty_value_excluded' }), /NULL/)
  assert.match(admissionAliasMessage({ status: 'deferred', reason_code: 'candidate_submission_failed' }), /准入已保存/)
  assert.equal(admissionAliasMessage(null), '')
})
