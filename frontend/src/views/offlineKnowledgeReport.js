import { INVOICE_FIELDS } from '../api/client.js'

const paths = Object.keys(INVOICE_FIELDS)
const metrics = ['scored_fields', 'helpful_fields', 'harmful_fields', 'new_wrong_auto_fields']
const pairNames = ['A_to_B', 'B_to_C']

function checkedCounts(counts, possible) {
  const values = metrics.map(key => counts?.[key])
  const [scored, helpful, harmful, wrong] = values
  if (values.some(value => !Number.isSafeInteger(value) || value < 0) || scored > possible || helpful + harmful > scored || wrong > scored) throw new Error('invalid_counts')
  return values
}

export function readKnowledgeReport(data) {
  if (data?.contract_version !== 'knowledge-abc-v1' || data.evidence_class !== 'local_export_diagnostic'
    || data.reference_authority_verified !== false || data.business_acceptance_passed !== false
    || !Array.isArray(data.cases) || !data.cases.length || data.cases.length > 1000) throw new Error('invalid_report')
  const total = data.cases.length
  const pairs = pairNames.map(key => {
    const diagnostic = checkedCounts(data.diagnostic_pairs?.[key], paths.length * total)
    if (data.declared_isolated_fields === undefined) return { diagnostic }
    const fields = Object.fromEntries(paths.map(path => [path, checkedCounts(data.declared_isolated_fields?.[key]?.[path], total)]))
    const isolated = metrics.map((_, i) => paths.reduce((sum, path) => sum + fields[path][i], 0))
    if (isolated.some((value, i) => value > diagnostic[i])) throw new Error('invalid_subset')
    return { diagnostic, isolated, fields }
  })
  const sources = new Map(), blockers = new Map()
  function count(map, key) { map.set(key, (map.get(key) || 0) + 1) }
  for (const item of data.cases) {
    for (const source of item.source_inventory) count(sources, source.source_kind)
    for (const reason of item.comparison_blockers) count(blockers, reason)
    for (const reason of new Set(Object.values(item.field_reasons))) count(blockers, `field:${reason}`)
    if (item.independence !== 'unseen_template_declared') count(blockers, item.independence)
    if (item.supplier_overlap_declared) count(blockers, 'supplier_overlap')
  }
  return { total, pairs, sources, blockers }
}
