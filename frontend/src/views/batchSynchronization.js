/** 批次请求只更新同一代上下文；同一轮刷新不可重叠。 */
export function createBatchSynchronizer({ api, context, cachedRun, hasResult, onBatch, onItem, onError }) {
  let pending = null
  async function execute(force) {
    const snapshot = context()
    if (!snapshot?.batchId) return
    const initial = { ...snapshot }
    const current = () => { const next = context(); return next?.batchId === initial.batchId && next?.generation === initial.generation }
    try {
      const batch = await api.batch(initial.batchId)
      if (!current()) return
      onBatch(batch)
      for (const item of batch.items || []) {
        if (!item.run_id || !current()) continue
        try {
          const previous = cachedRun(item.run_id)
          const selected = context()?.selectedRunId === item.run_id
          const run = !force && !selected && ['completed', 'failed'].includes(previous?.status)
            ? previous : await api.run(item.run_id)
          if (!current()) return
          if (run.document_id !== item.document_id) throw new Error('票据与运行文档不一致，请刷新批次。')
          const changed = previous && previous.status !== run.status
          let result
          let task
          if (run.status === 'completed' && (force || changed || !hasResult(item.run_id))) result = await api.result(item.run_id)
          if (!current()) return
          if (run.status === 'pending_review') task = await api.review(item.run_id)
          if (!current()) return
          onItem(item, { run, result, task, changed })
        } catch (error) { if (current()) onError(error, item) }
      }
    } catch (error) { if (current()) onError(error) }
  }
  return { refresh(force = false) {
    if (pending) return pending
    pending = execute(force).finally(() => { pending = null })
    return pending
  } }
}
