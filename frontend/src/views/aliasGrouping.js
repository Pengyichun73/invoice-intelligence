function normalizeLabel(value) {
  return String(value || '').normalize('NFKC').toLowerCase()
    .replace(/[\p{P}\p{C}\s]/gu, ' ').trim().replace(/\s+/g, ' ')
}

export function isOwnCanonicalLabel(item, definitions) {
  if (item.is_negative) return false
  const definition = definitions.find(field => field.canonical_field_path === item.canonical_field_path)
  if (!definition) return false
  const label = normalizeLabel(item.alias_text || item.normalized_alias)
  return !!label && [definition.display_name, definition.canonical_field_path,
    definition.canonical_field_path.split('.').at(-1)].some(value => normalizeLabel(value) === label)
}

function constraintKey(item) {
  if (!Array.isArray(item.context_anchors)) return null
  const anchors = item.context_anchors.map(anchor => ({
    text: anchor.text, normalized_text: anchor.normalized_text,
    relation: anchor.relation, max_distance: anchor.max_distance ?? null,
    is_negative: anchor.is_negative,
  }))
  if (anchors.some(anchor => typeof anchor.text !== 'string'
    || typeof anchor.normalized_text !== 'string' || typeof anchor.relation !== 'string'
    || typeof anchor.is_negative !== 'boolean')) return null
  return [...new Set(anchors.map(anchor => JSON.stringify(anchor)))].sort()
}

export function aliasGroupKey(item) {
  const anchors = constraintKey(item)
  if (anchors === null || !item.schema_version || !item.document_type
    || !item.canonical_field_path || !item.normalized_alias) {
    return JSON.stringify(['unverified', !!item.catalogAlias, item.alias_id])
  }
  return JSON.stringify([item.schema_version, item.document_type, item.canonical_field_path,
    item.normalized_alias, item.is_negative ?? false, anchors])
}

export function groupAliasRecords(records) {
  const groups = new Map()
  for (const item of records) {
    const key = aliasGroupKey(item)
    if (!groups.has(key)) groups.set(key, { key, records: [] })
    const group = groups.get(key)
    if (!group.records.some(record => record.alias_id === item.alias_id && !!record.catalogAlias === !!item.catalogAlias)) group.records.push(item)
  }
  return [...groups.values()].map(group => {
    group.records.sort((left, right) => Number(!!left.catalogAlias) - Number(!!right.catalogAlias)
      || (Date.parse(right.updated_at || right.reviewed_at) || 0) - (Date.parse(left.updated_at || left.reviewed_at) || 0)
      || String(left.alias_id).localeCompare(String(right.alias_id)))
    return { ...group, primary: group.records[0], historyCount: group.records.length - 1 }
  })
}

export function aliasDirectoryContains(item, definition) {
  if (constraintKey(item) === null) return false
  return [...(definition.aliases || []), ...(definition.negative_aliases || [])].some(alias =>
    aliasGroupKey({ ...alias, schema_version: definition.schema_version,
      document_type: definition.document_type, canonical_field_path: definition.canonical_field_path }) === aliasGroupKey(item))
}

export function aliasPublicationLabel(item, definition) {
  if (constraintKey(item) === null) return '发布状态待核对'
  if (aliasDirectoryContains(item, definition)) return '已加入当前字段目录'
  return item.status === 'approved' ? '已批准，待加入当前字段目录' : ''
}
