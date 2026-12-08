// 只展示保存的辅助候选，不改主值、不在浏览器重新裁决业务等价或字段归属。
function text(value) {
  if (value === null || value === undefined) return null
  if (typeof value !== 'string' && typeof value !== 'number' && typeof value !== 'boolean') return null
  return String(value).trim()
}
function sameDisplay(left, right) {
  const a = text(left), b = text(right)
  if (a === b) return true
  return (a === null || a?.toLowerCase() === 'null') && (b === null || b?.toLowerCase() === 'null')
}
export function auxiliaryDifferences(fieldPath, primaryValue, { comparisons = [], observations = [], evidence = [] } = {}) {
  const rows = new Map()
  function add(value, source, page, unresolved = false) {
    const candidate = text(value)
    if (!candidate || sameDisplay(primaryValue, value)) return
    const row = { value: candidate, source, page: Number.isInteger(page) && page > 0 ? page : null, unresolved }
    const key = JSON.stringify([row.value, row.source, row.page, row.unresolved])
    rows.set(key, row)
  }
  const items = observations.filter(item => item.field_path === fieldPath
    && (!item.binding_status || item.binding_status === 'accepted'))
  const sources = evidence.filter(item => item.field_path === fieldPath && item.source_type === 'ocr')
  const comparison = comparisons.find(item => item.canonical_field_path === fieldPath)
  const unresolved = ['unresolved', 'ocr_only'].includes(comparison?.outcome)
  for (const item of items) {
    for (const value of item.candidate_values || []) {
      add(value, item.provider_name === 'pdf_text_layer' ? 'PDF文本辅助' : 'OCR辅助', item.page_number, unresolved)
    }
  }
  for (const item of sources) {
    for (const value of item.candidate_values || []) {
      add(value, item.provider_name === 'pdf_text_layer' ? 'PDF文本辅助' : 'OCR辅助', item.page_number,
        item.comparison_outcome === 'unresolved' || unresolved)
    }
  }
  // 比较摘要可能没有页号／Provider；只在没有同值来源明细时补充，不编造定位。
  for (const value of comparison?.ocr_candidates || []) {
    if (![...rows.values()].some(row => row.value === text(value))) add(value, 'OCR／文本辅助', null, unresolved)
  }
  return [...rows.values()]
}
