const reasons = {
  admission_not_approved: '准入批准后提交',
  not_confirmed_correct: '仅人工确认正确的数据生成候选',
  date_field_excluded: '日期字段不生成别名候选',
  empty_value_excluded: '未识别、NULL 或空值不生成候选',
  unrecognized_value_excluded: '保存证据标记未识别或不可读，不生成候选',
  label_binding_not_unique: '缺少对应的已保存标签，或标签关联不唯一',
  label_observation_missing: '人工值已确认，但没有保存可追溯的 OCR 标签观察',
  value_box_missing: '已找到标签，但没有唯一值框',
  binding_decision_missing: '标签和值框存在，但没有保存字段归属决定',
  multiple_source_claims: '存在多个有效标签和值框组合，需人工消歧',
  role_conflict: '标签和值框存在主体角色冲突，需人工核对',
  reviewed_value_or_binding_mismatch: '人工值与保存来源或字段归属不一致',
  already_in_catalog: '当前来源目录已有该别名',
  already_canonical_label: '已是标准字段标签，无需创建别名候选',
  existing_governance_candidate: '已有别名治理候选，无需重复提交',
  alias_locked: '该别名已拒绝或锁定，未重新提交',
  label_context_missing: '模糊标签缺少角色或完整上下文，未提交',
  saved_source_missing: '保存来源暂不可用，候选尚未提交',
  candidate_submission_failed: '准入已保存，别名候选提交失败，可重新校验来源补试',
  outcome_unavailable: '候选结果暂不可读，请刷新核对',
  not_recorded: '未记录自动候选提交；可重新校验来源补试',
}

export function admissionAliasMessage(result) {
  if (!result) return ''
  if (result.status === 'submitted') {
    return result.candidate_status === 'approved'
      ? '已为现有批准别名追加来源支持'
      : '对应字段别名已提交待审批候选'
  }
  return reasons[result.reason_code] || '候选提交结果尚未确认'
}
