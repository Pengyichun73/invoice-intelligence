export function conflictActionAllowed(item, action) {
  const summary = item?.evidence_summary
  if (item?.status !== 'open' || !summary?.evidence_available || !summary.snapshot_checksum) return false
  return action === 'dismiss' || (action === 'resolve' && summary.selectable_field_paths?.length > 0)
}

export function conflictNextAction(item) {
  if (item?.status === 'resolved') return '冲突已解决，不能重复提交治理决定。案例来源资格独立校验；仍需复核时，请点击“查看来源证据”，在案例详情重新校验或修订来源。'
  if (item?.status === 'dismissed') return '冲突已忽略，不能重复提交治理决定。忽略不代表来源合格；请通过“查看来源证据”核对案例当前资格。'
  if (!item?.evidence_summary?.evidence_available) return item?.evidence_summary?.next_action || '保存证据缺失，不能直接解决或忽略冲突'
  if (!item.evidence_summary.snapshot_checksum) return '来源快照缺失，请刷新列表；仍缺失时需排查服务端，不能直接提交。'
  if (!item.evidence_summary.selectable_field_paths?.length) return '当前没有唯一可选择的标准字段，不能解决冲突；仅在来源证据证明误报时，填写明确原因后忽略冲突。'
  return ''
}

export function conflictDecisionBody(item, action, selectedPath, reason, note) {
  if (!conflictActionAllowed(item, action)) throw new Error('来源证据未通过，不能提交冲突决定')
  if (action === 'resolve' && !item.evidence_summary.selectable_field_paths.includes(selectedPath)) {
    throw new Error('所选字段没有完整来源依据')
  }
  return {
    reason: reason.trim(), expected_status: 'open',
    source_snapshot_checksum: item.evidence_summary.snapshot_checksum,
    selected_canonical_field_path: action === 'resolve' ? selectedPath : null,
    resolution_note: note.trim() || null,
  }
}
export function conflictDecisionError(error) {
  if (error.code === 'request_timeout') {
    return '提交等待超时，决定是否保存尚未确认。已保留填写内容，请先刷新冲突列表核对状态，不要连续重复提交。'
  }
  return error.recovery ? `${error.message}。${error.recovery}` : '操作未完成，请稍后重试。'
}

