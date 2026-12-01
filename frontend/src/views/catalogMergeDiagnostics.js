export function catalogConflictLabel(code) {
  return {
    context_anchor_conflict: '同一别名的上下文约束不一致',
    label_mapping_conflict: '同一标签存在不同字段或正负向映射',
    schema_field_missing: '来源字段不在当前 Schema 中',
    existing_rules_removed: '现有有效规则将被移除，须先核对审批修订',
    formal_release_inconsistent: '活动目录、索引与正式发布组合未核验一致',
  }[code] || code
}

export function contextConflictGroups(preview) {
  if (!preview?.conflicts?.includes('context_anchor_conflict')) return []
  const groups = new Map()
  for (const source of preview.effective_sources || []) {
    const key = JSON.stringify([source.document_type, source.canonical_field_path,
      source.normalized_alias, source.is_negative])
    if (!groups.has(key)) groups.set(key, [])
    groups.get(key).push(source)
  }
  return [...groups.values()].filter(sources => new Set(sources.map(source => JSON.stringify(
    source.context_anchors.map(anchor => [anchor.normalized_text, anchor.relation,
      anchor.text, anchor.max_distance, anchor.is_negative]).sort((a, b) =>
      JSON.stringify(a).localeCompare(JSON.stringify(b))),
  ))).size > 1).map(sources => ({
    key: sources[0].alias_id, label: sources[0].alias_text,
    fieldPath: sources[0].canonical_field_path, sources,
  }))
}

export function anchorRelationLabel(relation) {
  return { preceding: '前方', following: '后方', same_line: '同行',
    same_block: '同一区块', document_section: '文档区域' }[relation] || relation
}
