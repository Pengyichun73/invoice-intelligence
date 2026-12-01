const labels = {
  cancelTraining: '登记取消训练', retryTraining: '登记训练重试',
  approvePromotion: '批准模型晋升', rejectPromotion: '拒绝晋升候选',
  rollbackPromotion: '回滚模型候选', reviewTransaction: '提交交易复核',
}

export function governanceDecision(kind, model) {
  const item = model.item
  if (!labels[kind] || !item) throw new Error('请先读取目标记录')
  const revision = item.revision
  if (!Number.isInteger(revision) || revision < 1) throw new Error('未读取有效修订号，请重新查询')
  let body = {}
  if (kind === 'cancelTraining') {
    const reason = model.reason.trim()
    if (!reason || reason.length > 512) throw new Error('请填写不超过 512 字的取消原因')
    body = { reason }
  }
  if (kind === 'approvePromotion') body = { expected_revision: revision, target_status: model.targetStatus }
  if (kind === 'rejectPromotion') {
    const reason = model.reason.trim()
    if (!/^[A-Za-z0-9_.:-]{1,128}$/.test(reason)) throw new Error('拒绝原因须为 1–128 位英文原因码，可包含数字、点、下划线、冒号和连字符')
    body = { expected_revision: revision, reason }
  }
  if (kind === 'rollbackPromotion') {
    const target = model.targetCandidateId.trim()
    if (!target || target.length > 128) throw new Error('请填写不超过 128 字的回滚目标候选 ID')
    body = { expected_revision: revision, target_candidate_id: target }
  }
  if (kind === 'reviewTransaction') body = { expected_revision: revision, decision: model.decision }
  return Object.freeze({
    kind, title: labels[kind], revision,
    id: kind.endsWith('Training') ? item.job_id : kind === 'reviewTransaction' ? item.candidate_transaction_id : item.candidate_id,
    body: Object.freeze(body),
    danger: ['cancelTraining', 'rejectPromotion', 'rollbackPromotion'].includes(kind),
  })
}
