const drafts = new Map()

export function revisionDraft(runId, task) {
  const key = `${runId}:${task.task_id}`
  if (!drafts.has(key)) drafts.set(key, Object.fromEntries(task.fields.map((path) => {
    const value = task.baseline?.invoice?.[path]
    return [path, { value: value == null ? '' : String(value), isNull: value == null,
      checked: false, evidenceId: '', ocrReference: '' }]
  })))
  return drafts.get(key)
}

export function revisionSubmission(task, draft) {
  if (!task?.fields?.length || task.status !== 'pending_review') throw new Error('当前没有待提交的更正任务')
  return { revision: task.revision, fields: task.fields.map((path) => {
    const item = draft[path]
    if (!item?.checked) throw new Error('请逐项核对并确认选定字段')
    if (!item.isNull && item.value === '') throw new Error('请明确选择原图未提供或填写值')
    if (!item.isNull && Boolean(item.evidenceId) !== Boolean(item.ocrReference)) throw new Error('请同时选择标签观察和值框，或清除关联选择')
    return { field_path: path, value: item.isNull ? null : item.value,
      evidence_id: item.isNull ? null : item.evidenceId || null,
      ocr_reference: item.isNull ? null : item.ocrReference || null }
  }) }
}

export function setRevisionNull(item) {
  item.checked = false
  item.evidenceId = ''
  item.ocrReference = ''
}

export function selectRevisionObservation(item, evidenceId) {
  item.evidenceId = evidenceId
  item.ocrReference = ''
  item.checked = false
}

export function selectedRevisionBox(item, binding) {
  return binding?.review_ocr_boxes?.find((box) => box.reference_id === item?.ocrReference) || null
}

export function selectRevisionBox(item, value) {
  if (!value?.startsWith('ocr:')) {
    selectRevisionObservation(item, '')
    return
  }
  item.ocrReference = value.slice(4)
  item.checked = false
}

export function useRevisionBoxValue(item, binding, fieldPath) {
  const box = selectedRevisionBox(item, binding)
  if (!box || typeof box.text !== 'string' || !box.text.trim()) return
  item.value = revisionBoxValue(item, binding, fieldPath)
  item.isNull = false
  item.checked = false
}

export function revisionBoxValue(item, binding, fieldPath) {
  const box = selectedRevisionBox(item, binding)
  if (!box) return ''
  const parts = box.text.match(/^([^:：]+)[:：]([\s\S]*)$/)
  const compact = (text) => String(text || '').normalize('NFKC').replace(/[\s:：]/g, '').toLowerCase()
  const sameBox = (a, b) => Array.isArray(a) && Array.isArray(b) && a.length === 4 && a.every((n, i) => n === b[i])
  if (parts && sameBox(binding.bounding_box, box.bounding_box) &&
      [binding.observed_label, binding.normalized_label].some((label) => compact(label) === compact(parts[1]))) {
    const values = new Set((binding.association_candidates || []).filter((candidate) =>
      candidate.field_path === fieldPath && candidate.relation === 'inline' &&
      candidate.source_scope === box.source_scope && sameBox(candidate.value_box, box.bounding_box) &&
      candidate.value_text === parts[2].trim()).map((candidate) => candidate.value_text))
    if (values.size === 1) return [...values][0]
  }
  return box.text
}

export const revisionStatus = (task) => ({ pending_review: '更正待提交', submitted: '更正处理中',
  completed: task.submission?.gate?.route === 'accepted' ? '更正已生效 · 待重新准入' : '更正已保存 · 仍有校验待处理',
}[task.status] || task.status)
