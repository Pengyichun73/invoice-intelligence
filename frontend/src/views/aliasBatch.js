export function aliasBatchAllowed(item, action) {
  return item?.status === 'pending' && Number.isInteger(item.revision) && item.revision > 0
    && (action === 'reject' || (action === 'approve' && !item.canonical_collision))
}

export async function executeAliasBatch(items, action, reason, submit, onResult = () => {}, isActive = () => true) {
  const results = []
  let stopped = false
  for (const item of items) {
    let result
    if (stopped || !isActive()) result = { item, status: 'not_sent', message: '批量处理已停止，未发送此项' }
    else if (!aliasBatchAllowed(item, action)) result = { item, status: 'skipped', message: '当前状态或批准条件不满足' }
    else {
      try {
        const response = await submit(item.alias_id, action, reason, item.revision)
        result = { item, status: 'saved', message: '决定已保存', traceId: response?.trace_id }
      } catch (error) {
        const uncertain = error.code === 'request_timeout' || error.status == null
          || error.status === 0 || error.status >= 500
        result = { item, status: uncertain ? 'unconfirmed' : 'failed',
          message: error.message || '操作未完成', traceId: error.traceId }
        stopped = uncertain || error.status === 401 || error.status === 403
      }
    }
    results.push(result)
    onResult(result)
  }
  return results
}
