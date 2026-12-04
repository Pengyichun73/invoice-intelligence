// 只监听本机回环；固定API／Keycloak上游，拒绝任意目标及未知业务路径。
import http from 'node:http'
import { timingSafeEqual, createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'
import { classify, MAX_REQUEST_BYTES, proxyHeaders, isIdentityCookie } from './routes.mjs'

function sameSecret(value, expected) {
  if (typeof value !== 'string' || value.length > 512) return false
  const a = Buffer.from(value), b = Buffer.from(expected)
  return a.length === b.length && timingSafeEqual(a, b)
}

export function createOriginServer({ secret, publicOrigin, fingerprint }) {
  if (typeof secret !== 'string' || secret.length < 32 || !/^https:\/\/[a-z0-9.-]+$/.test(publicOrigin)) throw new Error('Invalid private origin configuration')
  const host = new URL(publicOrigin).hostname
  return http.createServer({ maxHeaderSize: 16384, headersTimeout: 15000, requestTimeout: 190000 }, async (incoming, response) => {
    const end = (status, message) => {
      if (response.headersSent) return response.destroy()
      response.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'private, no-store' })
      response.end(JSON.stringify({ message }))
    }
    if (incoming.method === 'GET' && incoming.url === '/__invoice_origin/ready') {
      response.writeHead(200, { 'content-type': 'application/json', 'cache-control': 'no-store' })
      return response.end(JSON.stringify({ service: 'invoice-invited-origin-v1', fingerprint }))
    }
    if (!sameSecret(incoming.headers['x-invoice-origin-key'], secret)) return end(403, '需要受信回源身份')
    const rawPath = incoming.url.split('?', 1)[0]
    const route = classify(incoming.method, rawPath)
    if (!route || route.kind === 'frontend' || incoming.headers.upgrade) return end(404, '路径或方法不公开')
    const length = incoming.headers['content-length']
    if (length && (!/^\d+$/.test(length) || Number(length) > MAX_REQUEST_BYTES)) return end(413, '请求过大')
    const chunks = []
    let bytes = 0
    try {
      for await (const chunk of incoming.iterator({ destroyOnReturn: false })) {
        bytes += chunk.length
        if (bytes > MAX_REQUEST_BYTES) {
          response.once('finish', () => incoming.destroy())
          return end(413, '请求过大')
        }
        chunks.push(chunk)
      }
    } catch { return end(400, '请求未完整接收') }
    const headers = Object.fromEntries(proxyHeaders(new Headers(incoming.headers), route.kind))
    headers.host = host
    headers['x-forwarded-host'] = host
    headers['x-forwarded-proto'] = 'https'
    headers['x-forwarded-port'] = '443'
    if (route.kind === 'identity' && incoming.headers.origin) {
      if (incoming.headers.origin !== publicOrigin) return end(403, '认证来源不匹配')
      headers.origin = publicOrigin
    }
    if (bytes) headers['content-length'] = String(bytes)
    const query = incoming.url.includes('?') ? incoming.url.slice(incoming.url.indexOf('?')) : ''
    const upstream = http.request({
      host: '127.0.0.1', port: route.kind === 'api' ? 8200 : 18080,
      path: encodeURI(route.path) + query, method: incoming.method, headers, timeout: 190000,
    }, result => {
      const outgoing = { ...result.headers, 'cache-control': 'private, no-store' }
      delete outgoing['set-cookie']
      if (route.kind === 'identity') {
        outgoing['set-cookie'] = (result.headers['set-cookie'] || []).filter(isIdentityCookie)
        if (route.path.endsWith('/auth') || route.path.includes('/login-actions/')) {
          // 排错只记Cookie名称／存在性，不记值、用户名、查询参数、密码或认证头。
          console.info(JSON.stringify({
            event: 'invoice_oidc_proxy', time: new Date().toISOString(), method: incoming.method,
            path: route.path, status: result.statusCode,
            auth_session_present: /(?:^|;\s*)AUTH_SESSION_ID=/.test(headers.cookie || ''),
            restart_present: /(?:^|;\s*)KC_RESTART=/.test(headers.cookie || ''),
            edge_auth_session: incoming.headers['x-invoice-oidc-edge-session'] === 'present',
            edge_restart: incoming.headers['x-invoice-oidc-edge-restart'] === 'present',
            response_cookie_names: outgoing['set-cookie'].map(value => value.slice(0, value.indexOf('='))),
          }))
        }
      }
      response.writeHead(result.statusCode, outgoing)
      result.on('error', () => response.destroy())
      result.pipe(response)
    })
    response.on('close', () => upstream.destroy())
    upstream.on('timeout', () => upstream.destroy())
    upstream.on('error', () => end(503, '本机后端暂不可用'))
    upstream.end(bytes ? Buffer.concat(chunks) : undefined)
  })
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const config = JSON.parse(readFileSync(process.argv[2], 'utf8'))
  const secret = readFileSync(config.originKeyFile, 'utf8').trim()
  const sources = ['origin.mjs', 'routes.mjs', 'api-routes.mjs'].map(name => readFileSync(new URL(name, import.meta.url), 'utf8')).join('\n')
  const fingerprint = createHash('sha256').update(JSON.stringify({ publicOrigin: config.publicOrigin, originPort: config.originPort, secret, sources })).digest('hex')
  if (config.originPort !== 18860) throw new Error('Unexpected project origin port')
  createOriginServer({ secret, publicOrigin: config.publicOrigin, fingerprint }).listen(config.originPort, '127.0.0.1')
}
