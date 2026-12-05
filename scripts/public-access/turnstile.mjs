// 公网边缘认证门禁：不接管Keycloak身份，不保存令牌、密码或认证请求正文。
export const LOGIN_ACTION = 'login'
export const SCRIPT_PATH = '/_invoice/security/turnstile.js'
export const AUTHENTICATE_PATH = '/realms/invoice-acceptance/login-actions/authenticate'
const FORM_LIMIT = 64 * 1024
const CHALLENGE_ORIGIN = 'https://challenges.cloudflare.com'

export function turnstileConfigured(env) {
  return typeof env.TURNSTILE_SECRET === 'string' && env.TURNSTILE_SECRET.length >= 20
    && typeof env.TURNSTILE_SITE_KEY === 'string' && /^[A-Za-z0-9_-]{10,128}$/.test(env.TURNSTILE_SITE_KEY)
    && env.TURNSTILE_HOSTNAME === 'invoice.takagihub.online'
}

async function boundedForm(request) {
  const mediaType = (request.headers.get('content-type') || '').split(';')[0].trim().toLowerCase()
  if (mediaType !== 'application/x-www-form-urlencoded') throw new Error('unsupported_form')
  if (!request.body) throw new Error('missing_token')
  const reader = request.body.getReader()
  const chunks = []
  let size = 0
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      size += value.byteLength
      if (size > FORM_LIMIT) { await reader.cancel(); throw new Error('form_too_large') }
      chunks.push(value)
    }
  } finally { reader.releaseLock() }
  const bytes = new Uint8Array(size)
  let offset = 0
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length }
  return new URLSearchParams(new TextDecoder('utf-8', { fatal: true }).decode(bytes))
}

// 返回清除验证码后的原认证表单，密码仍只发往固定Keycloak，不进入Siteverify。
export async function verifyLoginChallenge(request, env, fetcher = fetch) {
  if (!turnstileConfigured(env)) return { ok: false, reason: 'configuration_missing', status: 503 }
  let form
  try { form = await boundedForm(request) } catch (error) {
    const reason = ['unsupported_form', 'missing_token', 'form_too_large'].includes(error.message) ? error.message : 'malformed_form'
    return { ok: false, reason, status: reason === 'form_too_large' ? 413 : 400 }
  }
  const tokens = form.getAll('cf-turnstile-response')
  if (tokens.length !== 1 || !tokens[0] || tokens[0].length > 2048) return { ok: false, reason: 'missing_or_invalid_token', status: 403 }
  const fields = new URLSearchParams({ secret: env.TURNSTILE_SECRET, response: tokens[0] })
  const ip = request.headers.get('cf-connecting-ip')
  if (ip) fields.set('remoteip', ip)
  let result
  try {
    const response = await fetcher(CHALLENGE_ORIGIN + '/turnstile/v0/siteverify', {
      method: 'POST', body: fields, redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(10000),
    })
    if (!response.ok) throw new Error('siteverify_unavailable')
    result = await response.json()
  } catch { return { ok: false, reason: 'siteverify_unavailable', status: 503 } }
  if (result?.success !== true) {
    const codes = Array.isArray(result?.['error-codes']) ? result['error-codes'] : []
    const reason = codes.includes('timeout-or-duplicate') ? 'challenge_expired_or_used'
      : codes.some(code => ['missing-input-secret', 'invalid-input-secret'].includes(code)) ? 'secret_rejected' : 'challenge_rejected'
    return { ok: false, reason, status: reason === 'secret_rejected' ? 503 : 403 }
  }
  if (result.hostname !== env.TURNSTILE_HOSTNAME) return { ok: false, reason: 'hostname_mismatch', status: 403 }
  if (result.action !== LOGIN_ACTION) return { ok: false, reason: 'action_mismatch', status: 403 }
  const timestamp = Date.parse(result.challenge_ts)
  const age = Date.now() - timestamp
  if (!Number.isFinite(timestamp) || age < -30000 || age > 300000) return { ok: false, reason: 'challenge_expired', status: 403 }
  form.delete('cf-turnstile-response')
  return { ok: true, body: form.toString() }
}

export function challengeFailure(status, reason) {
  const trace = crypto.randomUUID().replaceAll('-', '')
  // reason均为服务端固定枚举，不含Cloudflare返回正文、邮箱、用户名或Token。
  console.warn('invoice_turnstile_rejected', JSON.stringify({ reason, trace_id: trace }))
  const temporary = status === 503
  const message = temporary ? '验证服务暂时不可用，请稍后重新登录。' : '人机验证未通过、已过期或已使用，请重新登录并完成验证。'
  const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>登录验证 · Invoice Intelligence</title></head><body><main><h1>暂未提交登录</h1><p>${message}</p><p>追溯号：${trace}</p><a href="/">返回首页重新登录</a></main></body></html>`
  return new Response(html, { status, headers: {
    'content-type': 'text/html; charset=utf-8', 'cache-control': 'private, no-store',
    'x-trace-id': trace, 'x-content-type-options': 'nosniff', 'referrer-policy': 'no-referrer',
    'content-security-policy': "default-src 'none'; base-uri 'none'; frame-ancestors 'self'",
  } })
}

function allowCspSource(policy, directive, source) {
  const parts = policy.split(';').map(value => value.trim()).filter(Boolean)
  const index = parts.findIndex(value => value.split(/\s+/, 1)[0] === directive)
  // 缺少directive时继承default-src，避免新指令意外放宽既有default-src限制。
  const defaultDirective = parts.find(value => value.startsWith('default-src '))
  // Keycloak缺省可能不限制脚本；不能新加script-src使它的原生内联脚本失效。
  if (index < 0 && !defaultDirective) return policy
  const inherited = defaultDirective?.split(/\s+/).slice(1) || []
  const values = (index >= 0 ? parts[index].split(/\s+/).slice(1) : inherited).filter(value => value !== "'none'")
  if (!values.includes(source)) values.push(source)
  const replacement = [directive, ...values].join(' ')
  if (index >= 0) parts[index] = replacement
  else parts.push(replacement)
  return parts.join('; ')
}

export function injectLoginChallenge(response, env) {
  if (!response.headers.get('content-type')?.toLowerCase().includes('text/html')) return response
  if (!turnstileConfigured(env)) return challengeFailure(503, 'configuration_missing')
  const headers = new Headers(response.headers)
  const nonce = crypto.randomUUID().replaceAll('-', '')
  let policy = headers.get('content-security-policy') || "default-src 'self'; frame-ancestors 'self'; object-src 'none'"
  for (const [directive, source] of [['script-src', "'self'"], ['script-src', CHALLENGE_ORIGIN], ['frame-src', CHALLENGE_ORIGIN], ['connect-src', "'self'"]]) {
    policy = allowCspSource(policy, directive, source)
  }
  const scriptPolicy = policy.split(';').map(value => value.trim()).find(value => value.startsWith('script-src '))
    || policy.split(';').map(value => value.trim()).find(value => value.startsWith('default-src ')) || ''
  // 只有既有nonce/hash/strict-dynamic策略才补nonce；普通unsafe-inline策略加入nonce会反而禁用原生内联代码。
  if (/'(?:nonce-|sha256-|sha384-|sha512-|strict-dynamic')/.test(scriptPolicy)) policy = allowCspSource(policy, 'script-src', `'nonce-${nonce}'`)
  // script-src-elem存在时也需保留既有来源并加入组件来源。
  if (/(?:^|;)\s*script-src-elem\s/.test(policy)) {
    policy = allowCspSource(allowCspSource(policy, 'script-src-elem', "'self'"), 'script-src-elem', CHALLENGE_ORIGIN)
    const elementPolicy = policy.split(';').map(value => value.trim()).find(value => value.startsWith('script-src-elem ')) || ''
    if (/'(?:nonce-|sha256-|sha384-|sha512-|strict-dynamic')/.test(elementPolicy)) policy = allowCspSource(policy, 'script-src-elem', `'nonce-${nonce}'`)
  }
  headers.set('content-security-policy', policy)
  for (const key of ['content-length', 'etag', 'content-md5']) headers.delete(key)
  let injected = false
  return new HTMLRewriter().on('form', { element(element) {
    if (injected || element.getAttribute('method')?.toLowerCase() !== 'post') return
    let action
    try { action = new URL(element.getAttribute('action'), env.PUBLIC_ORIGIN) } catch { return }
    if (action.origin !== env.PUBLIC_ORIGIN || action.pathname !== AUTHENTICATE_PATH) return
    injected = true
    element.append(`<div id="invoice-turnstile" data-sitekey="${env.TURNSTILE_SITE_KEY}"><p role="status" aria-live="polite">正在加载人机验证…</p><div data-challenge></div><button type="button" data-retry hidden>重新验证</button><noscript>请启用JavaScript后重新登录。</noscript></div><script src="${SCRIPT_PATH}" nonce="${nonce}" defer></script>`, { html: true })
  } }).transform(new Response(response.body, { status: response.status, headers }))
}
