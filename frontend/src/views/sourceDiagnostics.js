export function sourceStageLabel(summary) {
  if (summary?.admission_gate?.stage === 'pre_admission' && summary?.source_precheck?.passed) {
    return '来源已验证，待人工准入'
  }
  return ({ eligible: '可生成模式', needs_source_revision: '需要来源复核', blocked: '来源阻断' })[summary?.status] || '未核验'
}

const reasons = {
  'source.pattern_unverified': '模式资格尚未满足（汇总结果）',
  'source.multiple_value_claims': '存在多个独立取值来源，不能自动选择',
  'source.multiple_field_observations': '多条字段观察尚未确定唯一来源',
  'source.target_binding_missing': '保存证据没有选中目标字段，搜索候选不能替代来源关联',
  'reviewed_source.label_not_approved': '来源标签未取得有效批准',
  'reviewed_source.alias_context_missing': '批准别名的上下文约束未满足，需要标签治理修订',
  'reviewed_source.alias_context_invalid': '保存的别名上下文证据无法校验',
  'reviewed_source.binding_scope_or_competition': '字段绑定未确定或存在有效竞争',
  'reviewed_source.explicit_box_review_missing': '缺少人工值框关联确认',
  'reviewed_source.reviewed_value_mismatch': '来源值与审核值不一致',
  'reviewed_source.source_conflict': '保存的识别来源存在冲突',
  'reviewed_source.source_conflict_unresolved': '旧冲突缺少完整取值引用，尚不能确认或排除',
  'reviewed_source.source_scope_unverified': '来源结构范围未验证',
  'reviewed_source.candidate_untraceable': '候选关联不可追溯',
  'reviewed_source.value_reference_missing': '缺少真实值框引用',
  'reviewed_source.label_reference_missing': '缺少真实标签框引用',
  'reviewed_source.inline_relation_invalid': '同框标签与值关系未验证',
  'reviewed_source.shared_value_box': '不同字段共享值框',
  'source.value_box_review_missing': '缺少值框确认',
  'reviewed_source.structure_unverified': '保存 OCR 不能证明唯一标签与值的结构关系',
  'reviewed_source.multiple_value_claims': '存在多个有效取值主张，人工选择不能清除竞争',
  'reviewed_source.role_conflict': '主体角色存在冲突',
  'reviewed_source.role_support_missing': '缺少可追溯的主体角色区域',
  'reviewed_source.final_field_gate_unverified': '自动来源未通过当前最终字段门禁',
  'reviewed_source.automatic_binding_snapshot_mismatch': '当前绑定与原始提取快照不一致',
  'reviewed_source.review_snapshot_missing': '缺少完整且唯一的原审核来源快照',
  'reviewed_source.visual_conflict_or_unreadable': '保存的视觉取值有冲突或不可读',
  'reviewed_source.visual_evidence_missing': '缺少字段级视觉取值证据',
  'reviewed_source.saved_ocr_missing': '缺少受控保存 OCR',
  'source.saved_ocr_missing': '缺少受控保存 OCR',
  'source.label_box_missing': '未保存真实标签框',
  'source.revision_candidate_limit_exceeded': '可靠值候选超出修订处理上限',
  'reviewed_source.source_snapshot_changed': '来源快照已变化，须刷新后重新核对',
  'reviewed_source.source_revision_policy_mismatch': '修订策略或验证目录已变化',
}
const actions = {
  review_label_governance: '核对字段目录及标签上下文，必要时进入标签治理',
  resolve_source_conflict: '核对原图与各来源取值，保留真实冲突',
  inspect_saved_structure: '核对保存框引用、页及结构范围',
  compare_reviewed_value: '对照原图核对审核值与当前来源值',
  confirm_source_reference: '通过独立来源修订确认真实值框关联',
  inspect_saved_evidence: '核对完整保存证据与具体检查结果',
}
export const sourceReason = (code) => reasons[code] || '来源检查未通过，请查看技术原因'
export const sourceAction = (code) => actions[code] || '核对保存证据'
export const sourceObservationKind = (kind) => ({
  search_candidate: '搜索候选，未绑定来源',
  label_only: '仅标签观察',
  value_claim: '目标字段取值主张，仍须完整校验',
  unverified_claim: '未验证取值候选',
})[kind] || '观察类别未记录'
