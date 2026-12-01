import { toRaw } from 'vue'

export function copyGoldFields(fields) {
  return structuredClone(toRaw(fields))
}

export function prefillGoldDraft(annotation, fields, overwrite = false) {
  for (const [path, draft] of Object.entries(annotation)) {
    const source = fields?.[path]
    if (!source || (!overwrite && Object.values(draft).some((value) => value !== ''))) continue
    Object.assign(draft, {
      state: source.state || '', value: source.value == null ? '' : String(source.value),
      page_number: source.page_number == null ? '' : String(source.page_number),
      bounding_box: Array.isArray(source.bounding_box) ? source.bounding_box.join(',') : '',
      observed_text: source.observed_text || '',
    })
  }
}

export function goldDraftDifferences(annotation, fields) {
  const original = Object.fromEntries(Object.keys(annotation).map((path) => [path, {
    state: '', value: '', page_number: '', bounding_box: '', observed_text: '',
  }]))
  prefillGoldDraft(original, fields)
  return Object.keys(annotation).filter((path) =>
    Object.keys(original[path]).some((key) => annotation[path][key] !== original[path][key]),
  ).map((path) => ({ path, before: original[path], after: { ...annotation[path] } }))
}
