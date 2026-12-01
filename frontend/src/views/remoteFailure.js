const unavailableCodes = new Set([
  'vision.remote.unavailable', 'vision.remote.error', 'vision.remote.circuit_open',
  'vision.qwen.unavailable', 'vision.qwen.remote_error', 'vision.qwen.circuit_open',
  'vision.openai.unavailable', 'vision.openai.remote_error', 'vision.openai.circuit_open',
])
const contractCodes = new Set([
  'vision.response.contract_invalid',
  'vision.qwen.schema_retry_exhausted', 'vision.openai.schema_retry_exhausted',
])
const payloadCodes = new Set([
  'vision.input.payload_policy', 'vision.qwen.payload_policy', 'vision.openai.payload_policy',
])
const accessCodes = new Set([
  'vision.remote.access_denied', 'vision.qwen.access_denied', 'vision.openai.access_denied',
])
const rejectedCodes = new Set([
  'vision.remote.request_rejected', 'vision.qwen.request_rejected', 'vision.openai.request_rejected',
])
const budgetCodes = new Set([
  'vision.remote.request_budget_exhausted',
  'vision.qwen.request_budget_exhausted', 'vision.openai.request_budget_exhausted',
])
const legacyCodes = new Map(['qwen', 'openai'].flatMap(provider => [
  ['schema_retry_exhausted', 'vision.response.contract_invalid'],
  ['payload_policy', 'vision.input.payload_policy'],
  ['access_denied', 'vision.remote.access_denied'],
  ['request_rejected', 'vision.remote.request_rejected'],
  ['request_budget_exhausted', 'vision.remote.request_budget_exhausted'],
  ['unavailable', 'vision.remote.unavailable'],
  ['remote_error', 'vision.remote.error'],
  ['circuit_open', 'vision.remote.circuit_open'],
].map(([legacy, canonical]) => [`vision.${provider}.${legacy}`, canonical])))

export function remoteFailureHint(run) {
  if (run?.status !== 'failed') return ''
  const message = String(run.failure_message || '')
  const codes = new Set(message.match(/\bvision\.[a-z_]+\.[a-z_]+\b/g) || [])
  const hint = failureExplanation(codes)
  if (!hint) return ''
  const knownCodes = [...codes].filter(code => [
    contractCodes, payloadCodes, accessCodes, rejectedCodes, budgetCodes, unavailableCodes,
  ].some(group => group.has(code)))
  const categories = [...new Set(knownCodes.map(code => legacyCodes.get(code) || code))]
  const historical = knownCodes.filter(code => legacyCodes.has(code))
  const history = historical.length ? `历史错误码：${historical.join('、')}。` : ''
  return `${history}规范化类别：${categories.join('、')}。${hint}`
}

function failureExplanation(codes) {
  if ([...codes].some(code => contractCodes.has(code))) {
    return '视觉响应未通过结构化契约校验。请按 Run 和 Trace 核对响应校验诊断；不会自动重试或重新提取，旧 Run 和发送预算保持不变。'
  }
  if ([...codes].some(code => payloadCodes.has(code))) {
    return '图片请求不符合输入策略。请按 Run 和 Trace 核对输入限制；不会自动重试或重新提取，旧 Run 和发送预算保持不变。'
  }
  if ([...codes].some(code => accessCodes.has(code))) {
    return '视觉服务拒绝访问。请核对凭据和权限；不会自动重新提取，旧 Run 和发送预算保持不变。'
  }
  if ([...codes].some(code => rejectedCodes.has(code))) {
    return '视觉服务拒绝请求。请按 Run 和 Trace 核对响应校验诊断；不会自动重新提取，旧 Run 和发送预算保持不变。'
  }
  if ([...codes].some(code => budgetCodes.has(code))) {
    return '视觉请求发送预算已耗尽。不会自动重新提取，旧 Run 和发送预算保持不变。'
  }
  if (![...codes].some(code => unavailableCodes.has(code))) return ''
  return '视觉服务请求未完成。请按 Run 和 Trace 核对连接、超时或熔断日志；入口可达不代表推理已恢复。'
}
