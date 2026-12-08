import { classify, MAX_REQUEST_BYTES, proxyHeaders, isIdentityCookie } from './routes.mjs'
import { verifyAccess } from './access.mjs'
import { AUTHENTICATE_PATH, SCRIPT_PATH, turnstileConfigured, verifyLoginChallenge, challengeFailure, injectLoginChallenge } from './turnstile.mjs'
import turnstileClient from './turnstile-client.js'

const failure = (status, message) => new Response(JSON.stringify({ message }), {
  status, headers: { 'content-type': 'application/json', 'cache-control': 'private, no-store', 'x-content-type-options': 'nosniff' },
})

function fixedOrigin(value, suffix) {
  const url = new URL(value)
  if (url.protocol !== 'https:' || url.username || url.password || url.pathname !== '/' || url.search || url.hash || url.port
    || (suffix && !url.hostname.endsWith(suffix))) throw new Error('Invalid fixed origin')
  return url.origin
}

function privateStaticResponse(request, route, upstream) {
  // 只允许带构建哈希的前端资源在浏览器复用；HTML、认证及业务数据不缓存。
  const type = (upstream.headers.get('content-type') || '').split(';', 1)[0].trim().toLowerCase()
  return route.kind === 'frontend' && ['GET', 'HEAD'].includes(request.method)
    && !new URL(request.url).search && upstream.status === 200
    && !upstream.headers.has('set-cookie')
    && /^\/assets\/[A-Za-z0-9_.-]+-[A-Za-z0-9_-]{8,}\.(?:js|css|woff2?|png|jpe?g|webp|svg|ico)$/.test(route.path)
    && ['application/javascript', 'text/javascript', 'text/css', 'font/woff', 'font/woff2',
      'application/font-woff', 'image/png', 'image/jpeg', 'image/webp', 'image/svg+xml',
      'image/x-icon', 'image/vnd.microsoft.icon'].includes(type)
}

export async function handleRequest(request, env, fetcher = fetch, accessContext = undefined) {
  let publicOrigin, sourceOrigin, frontendOrigin
  try {
    publicOrigin = fixedOrigin(env.PUBLIC_ORIGIN)
    sourceOrigin = fixedOrigin(env.ORIGIN_ORIGIN)
    frontendOrigin = fixedOrigin(env.FRONTEND_ORIGIN, '.vercel.app')
    if (!env.ORIGIN_KEY || !env.FRONTEND_KEY || !env.SERVICE_CLIENT_ID || !env.SERVICE_CLIENT_SECRET) throw new Error('Missing binding')
  } catch { return failure(503, '入口尚未完成配置') }
  const url = new URL(request.url)
  if (url.origin !== publicOrigin) return failure(403, '入口不匹配')
  let accessFailure = 'assertion_rejected'
  // 仅使用边缘运行时传入的Access上下文，不从客户端Header或Cookie构造身份。
  // hostname Access可能不向Worker注入源站JWT Header；原生上下文已由平台认证。
  const authenticated = accessContext !== undefined
    ? typeof accessContext?.aud === 'string' && accessContext.aud === env.ACCESS_AUDIENCE
    : await verifyAccess(request.headers, env, fetcher, reason => { accessFailure = reason })
  if (!authenticated) {
    if (accessContext !== undefined) accessFailure = 'access_audience_mismatch'
    const response = new Response(JSON.stringify({ message: '需要有效的受邀访问身份', code: accessFailure }), {
      status: 403, headers: { 'content-type': 'application/json', 'cache-control': 'private, no-store', 'x-content-type-options': 'nosniff' },
    })
    response.headers.set('x-invoice-access-error', accessFailure)
    return response
  }
  if (url.pathname === SCRIPT_PATH && ['GET', 'HEAD'].includes(request.method)) {
    return new Response(request.method === 'HEAD' ? null : turnstileClient, { headers: {
      'content-type': 'application/javascript; charset=utf-8', 'cache-control': 'private, no-store',
      'x-content-type-options': 'nosniff', 'cross-origin-resource-policy': 'same-origin',
    } })
  }
  const route = classify(request.method, url.pathname)
  if (!route) return failure(404, '此路径或方法不公开')
  if (route.kind === 'identity' && request.method === 'POST') {
    if (!env.AUTH_RATE_LIMIT) return failure(503, '认证限速绑定尚未就绪')
    const actor = request.headers.get('cf-connecting-ip')
    if (!actor) return failure(403, '认证请求缺少边缘来源')
    const { success } = await env.AUTH_RATE_LIMIT.limit({ key: 'invoice-auth:' + actor })
    if (!success) return failure(429, '认证请求过于频繁，请稍候重试')
  }
  if (request.headers.has('upgrade')) return failure(400, '项目未开放WebSocket')
  const length = request.headers.get('content-length')
  if (length && (!/^\d+$/.test(length) || Number(length) > MAX_REQUEST_BYTES)) return failure(413, '请求超过原上传入口上限')
  if (route.kind === 'identity' && (route.path.endsWith('/auth') || route.path === AUTHENTICATE_PATH)
    && !turnstileConfigured(env)) return challengeFailure(503, 'configuration_missing')
  let verifiedLoginBody
  if (route.kind === 'identity' && route.path === AUTHENTICATE_PATH && request.method === 'POST') {
    if (request.headers.get('origin') && request.headers.get('origin') !== publicOrigin) return failure(403, '认证来源不匹配')
    // 未验证时绝不向Keycloak提交；验证只发送Token和IP，不发送账号／密码。
    const check = await verifyLoginChallenge(request, env, fetcher)
    if (!check.ok) return challengeFailure(check.status, check.reason)
    verifiedLoginBody = check.body
  }
  const headers = proxyHeaders(request.headers, route.kind)
  const frontend = route.kind === 'frontend'
  const destination = new URL(route.path, frontend ? frontendOrigin : sourceOrigin)
  // SPA登录回调中的code/state仅供浏览器使用，不转发给静态托管方。
  if (!frontend) destination.search = url.search
  if (frontend) headers.set('x-invoice-frontend-key', env.FRONTEND_KEY)
  else {
    headers.set('cf-access-client-id', env.SERVICE_CLIENT_ID)
    headers.set('cf-access-client-secret', env.SERVICE_CLIENT_SECRET)
    headers.set('x-invoice-origin-key', env.ORIGIN_KEY)
    if (route.kind === 'identity') {
      // 由Worker计算，客户端同名头不会进入proxyHeaders白名单。
      headers.set('x-invoice-oidc-edge-session', /(?:^|;\s*)AUTH_SESSION_ID=/.test(request.headers.get('cookie') || '') ? 'present' : 'absent')
      headers.set('x-invoice-oidc-edge-restart', /(?:^|;\s*)KC_RESTART=/.test(request.headers.get('cookie') || '') ? 'present' : 'absent')
      const origin = request.headers.get('origin')
      if (origin && origin !== publicOrigin) return failure(403, '认证来源不匹配')
      if (origin) headers.set('origin', publicOrigin)
    }
  }
  let body
  let bodyTooLarge = false
  if (verifiedLoginBody !== undefined) body = verifiedLoginBody
  else if (!['GET', 'HEAD'].includes(request.method) && request.body) {
    let total = 0
    body = request.body.pipeThrough(new TransformStream({ transform(chunk, controller) {
      total += chunk.byteLength
      if (total > MAX_REQUEST_BYTES) { bodyTooLarge = true; throw new Error('Request too large') }
      controller.enqueue(chunk)
    } }))
  }
  try {
    const upstream = await fetcher(destination, {
      method: request.method, headers, body, redirect: 'manual', signal: AbortSignal.timeout(190000),
      cache: 'no-store',
    })
    const location = upstream.headers.get('location')
    if (location && new URL(location, destination).origin !== publicOrigin) return failure(502, '上游重定向不在项目入口范围内')
    if (upstream.status >= 500 || upstream.headers.get('cf-mitigated') === 'challenge') return failure(503, '本机服务暂不可用，请联系维护者启动项目')
    const outgoing = new Headers(upstream.headers)
    for (const name of ['cf-access-client-id', 'cf-access-client-secret', 'x-invoice-origin-key', 'x-invoice-frontend-key', 'set-cookie']) outgoing.delete(name)
    if (route.kind === 'identity') {
      const receivedCookies = upstream.headers.getSetCookie()
      for (const cookie of receivedCookies) {
        if (isIdentityCookie(cookie)) outgoing.append('set-cookie', cookie)
      }
      if (route.path.endsWith('/auth') || route.path.includes('/login-actions/')) {
        console.info('invoice_oidc_edge', JSON.stringify({
          method: request.method, path: route.path, status: upstream.status,
          incoming_session: headers.get('x-invoice-oidc-edge-session'),
          response_cookie_names: receivedCookies.map(value => value.slice(0, value.indexOf('='))).filter(value => /^[A-Za-z0-9_-]{1,80}$/.test(value)),
          forwarded_cookie_names: outgoing.getSetCookie().map(value => value.slice(0, value.indexOf('='))),
        }))
      }
    }
    const browserStatic = privateStaticResponse(request, route, upstream)
    outgoing.set('cache-control', browserStatic ? 'private, max-age=3600' : 'private, no-store')
    // 浏览器私有缓存与共享边缘缓存分开；Access仍在每次实际网络请求前验证身份。
    outgoing.set('cdn-cache-control', 'no-store')
    outgoing.set('cloudflare-cdn-cache-control', 'no-store')
    if (browserStatic) {
      outgoing.delete('pragma')
      outgoing.delete('expires')
    } else outgoing.set('pragma', 'no-cache')
    outgoing.set('x-content-type-options', 'nosniff')
    outgoing.set('referrer-policy', 'same-origin')
    const response = new Response(upstream.body, { status: upstream.status, headers: outgoing })
    // restart／required-action也可能直接呈现登录表单；注入器自身按固定action筛选。
    return route.kind === 'identity' ? injectLoginChallenge(response, env) : response
  } catch {
    return bodyTooLarge ? failure(413, '请求超过原上传入口上限')
      : failure(503, '本机服务暂不可用，请联系维护者启动项目')
  }
}

export default { fetch(request, env, ctx) { return handleRequest(request, env, fetch, ctx?.access) } }
