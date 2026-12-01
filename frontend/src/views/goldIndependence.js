export async function loadGoldReferenceDrafts({ independent, loadRun, loadHuman, current = () => true }) {
  if (!current()) return
  if (!independent) await loadRun()
  if (current()) await loadHuman(!independent)
}

export async function loadCurrentGoldSource({ load, current, apply }) {
  const detail = await load()
  if (!current()) return false
  apply(detail)
  return true
}

export function goldReferenceContext(detail, documentId, checksum, allowedFields) {
  if (!detail || !documentId || !checksum || detail.document_id !== documentId || detail.document_checksum !== checksum) return null
  const fields = Object.entries(detail.fields || {}).filter(([path, item]) =>
    allowedFields.includes(path) && ['confirmed', 'conflict', 'missing', 'ai_only'].includes(item?.status))
    .map(([path, item]) => ({ path, status: item.status }))
  return { human: fields.filter(item => item.status === 'confirmed'),
    ai: fields.filter(item => item.status === 'ai_only'),
    disputed: fields.filter(item => item.status === 'conflict'),
    missing: fields.filter(item => item.status === 'missing') }
}
