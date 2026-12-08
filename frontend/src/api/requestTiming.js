// 仅保留浏览器内最近40个已完成API请求的分段计时，不记录URL、参数、身份或业务值。
const completed = []
const families = new Set(['health', 'documents', 'runs', 'reviews', 'invoice-batches',
  'memory', 'field-semantics', 'evaluations', 'model-effectiveness', 'harness',
  'training', 'model-promotion', 'transactions', 'accounting'])
const methods = new Set(['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'])
let sequence = 0
let epoch = 0

export function clearRequestTimings() {
  epoch++
  for (const names of completed.splice(0)) {
    for (const name of names) {
      try { globalThis.performance?.clearMeasures(name) } catch { /* 诊断不可影响业务。 */ }
    }
  }
}

export function beginRequestTiming(path, method) {
  const noop = { mark() {}, finish() {} }
  if (typeof window === 'undefined' || typeof globalThis.performance?.measure !== 'function') return noop
  const clock = globalThis.performance
  const now = () => {
    try {
      const value = clock.now()
      return Number.isFinite(value) ? value : null
    } catch { return null }
  }
  const start = now()
  if (start === null) return noop
  const generation = epoch
  const id = ++sequence
  const group = /^\/api\/v1\/([a-z-]+)(?:\/|\?|$)/.exec(path)?.[1]
  const family = families.has(group) ? group : 'other'
  const verb = methods.has(method) ? method : 'OTHER'
  const points = { start }
  let finished = false
  return {
    mark(stage) {
      if (!finished && ['auth', 'headers', 'body'].includes(stage)) {
        const value = now()
        if (value !== null) points[stage] = value
      }
    },
    finish(status, outcome) {
      if (finished || generation !== epoch) return
      finished = true
      const end = now()
      if (end === null) return
      const names = []
      const detail = {
        status: Number.isInteger(status) && status >= 100 && status <= 599 ? status : null,
        outcome: ['ok', 'http_error', 'timeout', 'cancelled', 'error'].includes(outcome) ? outcome : 'error',
      }
      for (const [stage, start, stop] of [
        ['auth_wait', points.start, points.auth],
        ['response_headers', points.auth, points.headers],
        ['response_body', points.headers, points.body],
        ['total', points.start, end],
      ]) {
        if (!Number.isFinite(start) || !Number.isFinite(stop) || stop < start) continue
        const name = `invoice-api:${id}:${verb}:${family}:${stage}`
        try {
          clock.measure(name, { start, end: stop, detail })
          names.push(name)
        } catch { /* 不支持User Timing扩展时降级，不影响原请求。 */ }
      }
      completed.push(names)
      while (completed.length > 40) {
        for (const name of completed.shift()) {
          try { clock.clearMeasures(name) } catch { /* 不影响后续请求。 */ }
        }
      }
    },
  }
}
