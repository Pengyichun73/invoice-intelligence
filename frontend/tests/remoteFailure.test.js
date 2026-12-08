import test from 'node:test'
import assert from 'node:assert/strict'
import { remoteFailureHint } from '../src/views/remoteFailure.js'

test('远端失败显示恢复边界，不宣称根因或自动重新发送', () => {
  const hint = remoteFailureHint({ status: 'failed', failure_message: '[vision.qwen.unavailable]' })
  assert.doesNotMatch(hint, /最多3次|旧 Run 预算不重置|不会自动重新提取/)
  assert.match(hint, /不代表推理已恢复/)
  assert.equal(remoteFailureHint({ status: 'completed', failure_message: '[vision.qwen.unavailable]' }), '')
  assert.equal(remoteFailureHint({ status: 'failed', failure_message: 'other' }), '')
})

for (const [legacy, canonical, expected] of [
  ['schema_retry_exhausted', 'vision.response.contract_invalid', /结构化契约/],
  ['payload_policy', 'vision.input.payload_policy', /输入策略/],
  ['access_denied', 'vision.remote.access_denied', /拒绝访问/],
  ['request_rejected', 'vision.remote.request_rejected', /拒绝请求/],
  ['request_budget_exhausted', 'vision.remote.request_budget_exhausted', /预算已耗尽/],
  ['unavailable', 'vision.remote.unavailable', /请求未完成/],
  ['remote_error', 'vision.remote.error', /请求未完成/],
  ['circuit_open', 'vision.remote.circuit_open', /请求未完成/],
]) {
  test(`${canonical} 与历史码类别一致且不授予恢复资格`, () => {
    const hint = remoteFailureHint({ status: 'failed', failure_message: `[${canonical}]` })
    assert.match(hint, expected)
    if (['unavailable', 'remote_error', 'circuit_open'].includes(legacy)) {
      assert.doesNotMatch(hint, /最多3次|旧 Run 预算不重置|不会自动重新提取/)
    } else {
      assert.match(hint, /不会自动/)
      assert.match(hint, /预算/)
    }
    assert.ok(hint.includes(`规范化类别：${canonical}。`))
    assert.doesNotMatch(hint, /历史错误码|脱敏诊断/)
    for (const provider of ['qwen', 'openai']) {
      const code = `vision.${provider}.${legacy}`
      const run = Object.freeze({ status: 'failed', failure_message: `[${code}]` })
      const historicalHint = remoteFailureHint(run)
      assert.equal(historicalHint, `历史错误码：${code}。${hint}`)
      assert.equal(run.failure_message, `[${code}]`)
    }
    assert.equal(remoteFailureHint({ status: 'completed', failure_message: canonical }), '')
  })
}

test('未知错误码不按前缀推断，契约失败优先于暂时失败', () => {
  assert.equal(remoteFailureHint({
    status: 'failed', failure_message: '[vision.unknown.unavailable]',
  }), '')
  assert.match(remoteFailureHint({
    status: 'failed',
    failure_message: '[vision.remote.unavailable] [vision.response.contract_invalid]',
  }), /结构化契约/)
})

test('混合历史码保留原码并去重规范化类别，不显示未知码', () => {
  const hint = remoteFailureHint({
    status: 'failed',
    failure_message: '[vision.qwen.remote_error] [vision.openai.remote_error] '
      + '[vision.remote.error] [vision.qwen.remote_error] [vision.unknown.unavailable]',
  })
  assert.ok(hint.includes('历史错误码：vision.qwen.remote_error、vision.openai.remote_error。'))
  assert.ok(hint.includes('规范化类别：vision.remote.error。'))
  assert.doesNotMatch(hint, /vision\.unknown/)
})

test('契约及请求拒绝提示使用响应校验诊断', () => {
  for (const code of ['vision.response.contract_invalid', 'vision.remote.request_rejected']) {
    const hint = remoteFailureHint({ status: 'failed', failure_message: `[${code}]` })
    assert.match(hint, /响应校验诊断/)
    assert.doesNotMatch(hint, /脱敏诊断/)
  }
})
