// 原生WebCrypto：仅从固定Access团队读取公钥，不信任客户端邮箱或自带JWKS。
let cache = { issuer: '', expires: 0, keys: [] }
function bytes(value) {
  if (!/^[A-Za-z0-9_-]+$/.test(value)) throw new Error('Invalid JWT encoding')
  return Uint8Array.from(atob(value.replace(/-/g, '+').replace(/_/g, '/')), value => value.charCodeAt(0))
}
async function loadKeys(issuer, fetchKeys, force = false) {
  if (!force && cache.issuer === issuer && cache.expires > Date.now()) return cache.keys
  const response = await fetchKeys(`${issuer}/cdn-cgi/access/certs`, { signal: AbortSignal.timeout(10000), redirect: 'error' })
  if (!response.ok) throw new Error('Access keys unavailable')
  const value = await response.json()
  if (!Array.isArray(value.keys) || value.keys.length > 32) throw new Error('Invalid Access key set')
  cache = { issuer, expires: Date.now() + 300000, keys: value.keys }
  return cache.keys
}
export async function verifyAccess(headers, env, fetchKeys = fetch, report = () => {}) {
  let stage = 'configuration'
  const reject = reason => { report(reason); return false }
  try {
    const token = headers.get('cf-access-jwt-assertion')
    if (!token) return reject('assertion_missing')
    if (token.length > 16384 || !env.ACCESS_AUDIENCE) return reject('assertion_invalid')
    const issuer = new URL(env.ACCESS_ISSUER)
    if (issuer.protocol !== 'https:' || !/^[a-z0-9-]+\.cloudflareaccess\.com$/.test(issuer.hostname) || issuer.pathname !== '/' || issuer.search || issuer.hash || issuer.port || issuer.username || issuer.password) return false
    stage = 'encoding'
    const parts = token.split('.')
    if (parts.length !== 3) return false
    const decode = part => JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes(part)))
    const head = decode(parts[0]), claims = decode(parts[1]), now = Date.now() / 1000
    if (head.alg !== 'RS256' || typeof head.kid !== 'string' || head.jku || head.jwk || head.crit
      || claims.iss !== issuer.origin || ![claims.aud].flat().includes(env.ACCESS_AUDIENCE)
      || !Number.isFinite(claims.exp) || claims.exp <= now
      || (claims.nbf !== undefined && (!Number.isFinite(claims.nbf) || claims.nbf > now + 30))) return false
    const choose = keys => keys.find(key => key.kid === head.kid && key.kty === 'RSA' && (!key.alg || key.alg === 'RS256') && (!key.use || key.use === 'sig'))
    stage = 'public_keys'
    let key = choose(await loadKeys(issuer.origin, fetchKeys))
    if (!key) key = choose(await loadKeys(issuer.origin, fetchKeys, true))
    if (!key) return false
    stage = 'signature'
    const imported = await crypto.subtle.importKey('jwk', key, { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['verify'])
    return await crypto.subtle.verify('RSASSA-PKCS1-v1_5', imported, bytes(parts[2]), new TextEncoder().encode(`${parts[0]}.${parts[1]}`))
  } catch { return reject(stage + '_unavailable') }
}
