import { ref } from 'vue'

const KEY = ['invoice', 'pending', 'decisions', 'v1'].join('.')
const rejectedStatuses = new Set([400, 401, 403, 404, 409, 422, 429])
const rejectedTypes = new Set(['BadRequestError', 'UnprocessableEntityError', 'ResourceNotFoundError',
  'ResourceConflictError', 'ForbiddenError', 'UnauthorizedError', 'RateLimitExceededError', 'IdempotencyConflictError'])
export const decisionRecoveryVersion = ref(0)
const keyOf = item => `${item.kind}:${item.id}`
export function confirmedDecisionReceipt(item, response) {
  if (item.kind === 'review') return response?.task?.review_id === item.id
    && response?.run?.run_id === item.runId && response.task.revision > item.revision
  return response?.admission?.admission_id === item.id && response.admission.revision > item.revision
    && typeof response?.decision?.decision_id === 'string'
    && response.decision.revision === response.admission.revision
}
function reference(value) { return typeof value === 'string' && /^[A-Za-z0-9_.:-]{1,256}$/.test(value) }
function clean(item) {
  if (!['review', 'admission'].includes(item?.kind) || !reference(item.id)
    || !Number.isSafeInteger(item.revision) || item.revision < 1
    || (item.kind === 'review' && !reference(item.runId))) throw new Error('待确认引用无效，未发送请求')
  return { kind: item.kind, id: item.id, revision: item.revision,
    ...(item.kind === 'review' ? { runId: item.runId } : {}),
    ...(typeof item.action === 'string' && ['approve', 'reject', 'quarantine', 'reassess'].includes(item.action) ? { action: item.action } : {}) }
}

// 变化仅允许用户核对后重新准备操作，绝不证明原请求成功。
export function canAcknowledgeRecovery(item, latest) {
  if (!latest) return false
  if (item.kind === 'admission') return latest.revision > item.revision && typeof latest.status === 'string'
  if (latest.run?.run_id !== item.runId) return false
  if (['completed', 'failed'].includes(latest.run.status)) return true
  return latest.run.status === 'pending_review' && latest.task
    && ['pending_review', 'expired', 'claimed'].includes(latest.task.status)
    && (latest.task.review_id !== item.id || latest.task.revision > item.revision)
}

export function createDecisionRecovery({ storage, scope, changed = () => {} }) {
  let items = [], epoch = 0, broken = false
  function read() {
    broken = false
    if (!scope) { items = []; changed(); return }
    try {
      const raw = storage?.getItem(KEY)
      const saved = raw ? JSON.parse(raw) : null
      if (saved && (!Array.isArray(saved.items) || saved.items.length > 256 || typeof saved.scope !== 'string')) throw new Error()
      items = saved?.scope === scope ? saved.items.map(clean) : []
      if (saved && saved.scope !== scope) storage.removeItem(KEY)
    } catch { items = []; broken = true }
    changed()
  }
  function persist(next) {
    if (!scope || !storage || broken) throw new Error('无法安全保存待确认记录，未发送请求；请恢复会话存储后重新读取')
    try { storage.setItem(KEY, JSON.stringify({ scope, items: next })) }
    catch { throw new Error('无法保存待确认记录，未发送新的请求；请恢复会话存储') }
    items = next
    changed()
  }
  read()
  function remove(records) {
    const keys = new Set(records.map(keyOf))
    persist(items.filter(item => !keys.has(keyOf(item))))
  }
  return {
    list: (kind) => items.filter(item => !kind || item.kind === kind).map(item => ({ ...item })),
    setScope(next) { epoch++; scope = next; read() },
    pause() { epoch++; scope = null; items = []; changed() },
    clear() { epoch++; items = []; try { storage?.removeItem(KEY) } catch { broken = true }; changed() },
    acknowledge(item, latest) {
      if (!items.some(current => keyOf(current) === keyOf(item) && current.revision === item.revision)) throw new Error('待确认上下文已变化，请重新读取')
      if (!canAcknowledgeRecovery(item, latest)) throw new Error('结果仍待确认，请继续读取；不会重复提交')
      remove([item])
    },
    async run(records, send, { batch = false } = {}) {
      const safe = records.map(clean)
      if (!safe.length || new Set(safe.map(keyOf)).size !== safe.length || items.length + safe.length > 256) throw new Error('待确认记录数量或引用无效，未发送请求')
      if (safe.some(next => items.some(item => keyOf(item) === keyOf(next)))) throw new Error('该操作仍待确认，请先读取原记录并核对')
      persist([...items, ...safe])
      const generation = epoch
      let response
      try { response = await send() }
      catch (error) {
        if (generation === epoch && rejectedStatuses.has(error.status)) {
          try { remove(safe) } catch { /* 无法落盘时继续保留保护。 */ }
        }
        throw error
      }
      if (!batch && !safe.every(item => confirmedDecisionReceipt(item, response))) {
        throw Object.assign(new Error('服务端回执缺失或目标不符，结果待确认；请读取原记录，不要重发'), { status: 0, code: 'response_unconfirmed' })
      }
      if (generation === epoch) {
        const settled = batch ? safe.filter(item => {
          const matches = response?.items?.filter(row => row.admission_id === item.id) || []
          return matches.length === 1 && ((matches[0].succeeded === true && confirmedDecisionReceipt(item, matches[0].result))
            || (matches[0].succeeded === false && rejectedTypes.has(matches[0].error_type)))
        }) : safe
        try { remove(settled) } catch { /* 回执仍有效，但刷新保护只能在存储恢复后解除。 */ }
      }
      return response
    },
  }
}

let storage
try { storage = globalThis.sessionStorage } catch { /* 写入时明确拒绝，不静默退回仅内存。 */ }
export const decisionRecovery = createDecisionRecovery({ storage,
  scope: import.meta.env?.VITE_OIDC_AUTHORITY ? null : `local:${globalThis.location?.origin || 'isolated'}`,
  changed: () => { decisionRecoveryVersion.value++ },
})
export function pendingDecisions(kind) { void decisionRecoveryVersion.value; return decisionRecovery.list(kind) }
export function pendingReview(runId) { return pendingDecisions('review').find(item => item.runId === runId) }

export async function configureDecisionRecovery(user, required) {
  if (!required) return
  let scope = null
  try {
    // 只做会话分区，不赋予权限；所有业务请求仍由原后端验证签名、租户和Actor。
    const payload = user?.access_token?.split('.')[1]
    const claims = payload ? JSON.parse(new TextDecoder().decode(Uint8Array.from(
      atob(payload.replace(/-/g, '+').replace(/_/g, '/')), value => value.charCodeAt(0)))) : null
    if (['iss', 'sub', 'tenant_id'].every(key => typeof claims?.[key] === 'string' && claims[key])) {
      const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(JSON.stringify([claims.iss, claims.sub, claims.tenant_id])))
      scope = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
    }
  } catch { /* 缺身份分区时拒绝治理写入，而不是跨账号复用。 */ }
  decisionRecovery.setScope(scope)
}
