import { API_ROUTES } from './api-routes.mjs'

export const MAX_REQUEST_BYTES = 26 * 1024 * 1024
// 对齐当前Keycloak 26.4认证Cookie，保持Access Cookie及其他业务Cookie隔离。
export const isIdentityCookie = value => /^(?:AUTH_SESSION_ID(?:_LEGACY)?|KC_AUTH_SESSION_HASH|KC_RESTART|KEYCLOAK_SESSION(?:_LEGACY)?|KEYCLOAK_IDENTITY(?:_LEGACY)?|KEYCLOAK_REMEMBER_ME)=/.test(value)
const compile = path => new RegExp('^' + path.split('/').map(segment => segment === '{id}'
  ? '[^/]{1,160}' : segment.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('/') + '$')
const apiRules = API_ROUTES.map(([method, path]) => ({ method, pattern: compile(path) }))
const realm = '/realms/invoice-acceptance'
const identityRules = [
  ['GET', `${realm}/.well-known/openid-configuration`],
  ['GET', `${realm}/protocol/openid-connect/auth`],
  ['GET', `${realm}/protocol/openid-connect/certs`],
  ['POST', `${realm}/protocol/openid-connect/token`],
  ...['GET', 'POST'].flatMap(method => [
    `${realm}/protocol/openid-connect/logout`, `${realm}/protocol/openid-connect/userinfo`,
    ...['authenticate', 'restart', 'required-action', 'reset-credentials', 'action-token'].map(action => `${realm}/login-actions/${action}`),
  ].map(path => [method, path])),
].map(([method, path]) => ({ method, pattern: compile(path) }))

export function classify(method, rawPath) {
  if (typeof rawPath !== 'string' || !rawPath.startsWith('/') || /%2f|%5c|%3f|%23/i.test(rawPath)) return null
  let path
  try { path = decodeURIComponent(rawPath) } catch { return null }
  if (/[%\\\u0000-\u0020\u007f;#?]/.test(path) || path.includes('//') || path.split('/').some(value => value === '.' || value === '..')) return null
  if (path.startsWith('/backend/api/')) path = path.slice('/backend'.length)
  const effectiveMethod = method === 'HEAD' ? 'GET' : method
  if (apiRules.some(rule => rule.method === effectiveMethod && rule.pattern.test(path))) return { kind: 'api', path }
  if (identityRules.some(rule => rule.method === effectiveMethod && rule.pattern.test(path))) return { kind: 'identity', path }
  if (['GET', 'HEAD'].includes(method) && /^\/resources\/[A-Za-z0-9_.-]+\/(?:login|common)\/[A-Za-z0-9_./-]+$/.test(path)) return { kind: 'resource', path }
  if (['GET', 'HEAD'].includes(method) && (['/', '/index.html', '/invoice-intelligence.png', '/favicon.ico'].includes(path)
      || /^\/assets\/[A-Za-z0-9_.-]+$/.test(path))) return { kind: 'frontend', path }
  return null
}

export function proxyHeaders(incoming, kind) {
  const result = new Headers()
  const allowed = ['accept', 'accept-language']
  if (kind === 'api') allowed.push('authorization', 'content-type', 'idempotency-key', 'range', 'if-range', 'if-none-match', 'if-modified-since')
  if (kind === 'identity') allowed.push('content-type', 'authorization')
  for (const name of allowed) {
    const value = incoming.get(name)
    if (value !== null) result.set(name, value)
  }
  if (kind === 'identity') {
    const cookies = (incoming.get('cookie') || '').split(';').map(value => value.trim())
      .filter(isIdentityCookie)
    if (cookies.length) result.set('cookie', cookies.join('; '))
  }
  return result
}
