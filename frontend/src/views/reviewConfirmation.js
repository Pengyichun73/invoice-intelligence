import { INVOICE_FIELDS } from '../api/client.js'

function freeze(value) {
  if (value && typeof value === 'object') {
    Object.values(value).forEach(freeze)
    Object.freeze(value)
  }
  return value
}

export function createReviewConfirmation({ runId, documentId, task, leaseToken, correction, pageQuality = [] }) {
  if (!runId || !documentId || !task?.review_id || !leaseToken) {
    throw new Error('审核身份或租约缺失，请重新领取任务')
  }
  const copy = JSON.parse(JSON.stringify(correction))
  const invoice = copy.corrected_invoice || task.current_invoice
  const requested = new Set((task.request?.fields || []).map((field) => field.field_path))
  const rows = Object.entries(INVOICE_FIELDS).map(([path, label]) => {
    const decision = copy.fields.find((field) => field.field_path === path)
    return { path, label, before: task.current_invoice?.[path] ?? null,
      value: invoice?.[path] ?? null, readOnly: !requested.has(path),
      action: decision?.action || null, reason: decision?.reason || null,
      status: !requested.has(path) ? '当前结果（只读）' : decision?.action === 'confirm_correct'
        ? '明确确认正确' : decision?.action === 'correct' ? '人工修正'
          : decision?.action === 'confirm_incorrect' ? '明确确认错误' : '尚未确认' }
  })
  return freeze({ runId, documentId, reviewId: task.review_id, revision: task.revision,
    leaseToken, expiresAt: task.lease_expires_at, correction: copy, rows,
    evidence: JSON.parse(JSON.stringify(task.request?.evidence_sources || [])),
    pageQuality: JSON.parse(JSON.stringify(pageQuality)) })
}

export function reviewConfirmationIsCurrent(snapshot, { runId, documentId, task, leaseToken, correction }, now = Date.now()) {
  return Boolean(snapshot && snapshot.runId === runId && snapshot.documentId === documentId
    && snapshot.reviewId === task?.review_id && snapshot.revision === task?.revision
    && snapshot.leaseToken === leaseToken && task?.status === 'claimed'
    && new Date(task.lease_expires_at).getTime() > now
    && JSON.stringify(snapshot.correction) === JSON.stringify(correction))
}
