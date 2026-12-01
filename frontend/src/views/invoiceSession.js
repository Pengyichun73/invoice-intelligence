/** @typedef {{ review_id: string, revision: number, status: string, lease_expires_at?: string }} ReviewTaskSnapshot */

export function reviewLeaseUsable(task, token, now = Date.now()) {
  return Boolean(task?.status === 'claimed' && token && Date.parse(task.lease_expires_at) > now)
}

export function reviewTaskChanged(previous, next) {
  return Boolean(previous && (!next || previous.review_id !== next.review_id || previous.revision !== next.revision))
}

export function invoiceFieldRows(invoice, fields) {
  return Object.entries(fields).map(([path, name]) => ({
    path, name, value: invoice?.[path] ?? null,
    present: invoice?.[path] !== null && invoice?.[path] !== undefined && invoice?.[path] !== '',
  }))
}

export function verifiedBoxStyle(box, dimensions, actual) {
  if (!Array.isArray(box) || box.length !== 4 || !box.every(Number.isFinite)
    || !dimensions?.width || !dimensions?.height
    || dimensions.width !== actual?.width || dimensions.height !== actual?.height
    || box[0] < 0 || box[1] < 0 || box[2] > dimensions.width || box[3] > dimensions.height
    || box[2] <= box[0] || box[3] <= box[1]) return null
  return { left: `${100 * box[0] / dimensions.width}%`, top: `${100 * box[1] / dimensions.height}%`,
    width: `${100 * (box[2] - box[0]) / dimensions.width}%`, height: `${100 * (box[3] - box[1]) / dimensions.height}%` }
}

export function containedBoxStyle(box, natural, viewport) {
  if (!Array.isArray(box) || box.length !== 4 || !box.every(Number.isFinite)
    || !natural?.width || !natural?.height || !viewport?.width || !viewport?.height
    || box[0] < 0 || box[1] < 0 || box[2] <= box[0] || box[3] <= box[1]
    || box[2] > natural.width || box[3] > natural.height) return null
  const scale = Math.min(viewport.width / natural.width, viewport.height / natural.height)
  const contentWidth = natural.width * scale
  const contentHeight = natural.height * scale
  const offsetX = (viewport.width - contentWidth) / 2
  const offsetY = (viewport.height - contentHeight) / 2
  return {
    left: `${offsetX + box[0] * scale}px`, top: `${offsetY + box[1] * scale}px`,
    width: `${(box[2] - box[0]) * scale}px`, height: `${(box[3] - box[1]) * scale}px`,
  }
}

export function mapBoxToSource(box, dimensions, region) {
  if (!region || !Number.isInteger(region.page_number) || region.page_number < 1
    || ![region.left, region.top, region.right, region.bottom].every(Number.isFinite)
    || region.left < 0 || region.top < 0 || region.right > 1 || region.bottom > 1
    || region.right <= region.left || region.bottom <= region.top
    || !verifiedBoxStyle(box, dimensions, dimensions)) return null
  return { left: region.left + box[0] / dimensions.width * (region.right - region.left),
    top: region.top + box[1] / dimensions.height * (region.bottom - region.top),
    right: region.left + box[2] / dimensions.width * (region.right - region.left),
    bottom: region.top + box[3] / dimensions.height * (region.bottom - region.top) }
}
