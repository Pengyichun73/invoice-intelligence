export const nodeLabels = Object.freeze({
  prepare_document: '准备原件', extract_invoice: '字段提取', retrieve_correction_context: '检索审核上下文',
  validate_extraction: '校验字段', request_human_review: '等待人工审核', apply_human_correction: '应用人工修正',
  persist_result: '保存结果', save_correction_memory: '登记审核记忆',
})

export function failedNode(run) {
  if (run?.status !== 'failed') return null
  const name = /^([a-z_]+) failed:/.exec(run.failure_message || '')?.[1]
  return Object.hasOwn(nodeLabels, name) ? nodeLabels[name] : null
}

export function attemptLabel(event) {
  if (['circuit_open', 'queue_full', 'queue_timeout'].includes(event.outcome)) return '本地阻断，未发送'
  if (event.outcome === 'success' && ['local_codex', 'qwen'].includes(event.provider)) return '已收到模型接口响应'
  if (event.outcome === 'success') return '应用调用成功'
  return `应用尝试：${event.outcome || '未记录'}，发送状态未知`
}

export function eventWindow(run, now = Date.now()) {
  const updated = Date.parse(run.updated_at)
  const finished = ['completed', 'failed', 'pending_review'].includes(run.status)
  // 留出终态写入后刷新模型事件的时间；窗口上限来自现有效果查询契约。
  const end = finished && Number.isFinite(updated) ? Math.min(now, updated + 86_400_000) : now
  const start = Date.parse(run.created_at)
  const earliest = end - 90 * 86_400_000
  return { since: new Date(Number.isFinite(start) ? Math.max(earliest, Math.min(start - 1000, end - 1000)) : earliest).toISOString(), until: new Date(end).toISOString() }
}
