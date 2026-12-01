/** 边界草稿只复制业务坐标，不能对Vue Proxy使用structuredClone。 */
export function boundaryDraftKey(batchId, fileId) {
  return JSON.stringify([batchId, fileId])
}

export function createBoundaryDraft(file) {
  let sequence = 0
  const groups = (file.groups || []).map(group => ({ regions: group.regions.map(region => ({
    page_number: region.page_number, left: region.left, top: region.top,
    right: region.right, bottom: region.bottom, sequence: ++sequence,
  })) }))
  return {
    revision: file.revision,
    dirty: false,
    nextSequence: sequence + 1,
    groups,
  }
}

export function appendBoundaryRegion(draft, region, groupIndex = null) {
  if (!draft || !Number.isInteger(region.page_number) || region.page_number < 1
    || !['left', 'top', 'right', 'bottom'].every(key => Number.isFinite(region[key]))
    || region.left < 0 || region.top < 0 || region.right > 1 || region.bottom > 1
    || region.right - region.left < 0.02 || region.bottom - region.top < 0.02) return false
  if (groupIndex === null) {
    if (draft.groups.length >= 5) return false
    groupIndex = draft.groups.length
    draft.groups.push({ regions: [] })
  } else if (!Number.isInteger(groupIndex) || !draft.groups[groupIndex]) return false
  const sequence = draft.nextSequence
  draft.groups[groupIndex].regions.push({ ...region, sequence })
  draft.nextSequence = sequence + 1
  draft.dirty = true
  return true
}

export function removeBoundaryRegion(draft, groupIndex, regionIndex) {
  if (!draft?.groups[groupIndex]?.regions[regionIndex]) return
  draft.groups[groupIndex].regions.splice(regionIndex, 1)
  if (!draft.groups[groupIndex].regions.length) draft.groups.splice(groupIndex, 1)
  draft.dirty = true
}

export function serializeBoundaryGroups(draft) {
  return (draft?.groups || []).filter(group => group.regions.length).map(group => ({
    regions: group.regions.map(({ page_number, left, top, right, bottom }) => ({
      page_number, left, top, right, bottom,
    })),
  }))
}

export function boundaryDraftErrors(draft, pageCount) {
  const groups = serializeBoundaryGroups(draft)
  if (!groups.length) return ['请框选至少一张票据。']
  if (groups.length > 5) return ['单文件最多五张票据，请删除多余的票据组。']
  if (!Number.isInteger(pageCount) || pageCount < 1) return ['原件页数未确认。']
  const regions = groups.flatMap(group => group.regions)
  if (regions.some(region => region.page_number > pageCount)) return ['框选引用了原件以外的页码。']
  if (new Set(regions.map(region => region.page_number)).size !== pageCount) return ['请确认原件每一页的票据区域。']
  for (let index = 0; index < regions.length; index++) {
    const first = regions[index]
    for (const second of regions.slice(index + 1)) {
      if (first.page_number !== second.page_number) continue
      const width = Math.max(0, Math.min(first.right, second.right) - Math.max(first.left, second.left))
      const height = Math.max(0, Math.min(first.bottom, second.bottom) - Math.max(first.top, second.top))
      if (width * height > 0.001) return ['当前页的框选区域重叠，请核对或删除重复框。']
    }
  }
  return []
}
