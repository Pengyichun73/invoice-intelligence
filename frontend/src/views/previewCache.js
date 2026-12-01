/** 页面内缓存受控预览，Object URL仅在清除缓存时释放。 */
export function previewCacheKey(batchId, kind, resourceId, documentId, page) {
  return JSON.stringify([batchId, kind, resourceId, documentId, page])
}

export function createPreviewCache({ createUrl = blob => URL.createObjectURL(blob), revokeUrl = url => URL.revokeObjectURL(url) } = {}) {
  const entries = new Map()
  const pending = new Map()
  let generation = 0
  return {
    peek: key => entries.get(key),
    get(key, load) {
      if (entries.has(key)) return Promise.resolve(entries.get(key))
      if (pending.has(key)) return pending.get(key)
      const current = generation
      const request = Promise.resolve().then(load).then(blob => {
        if (current !== generation) return null
        const entry = { url: createUrl(blob), width: 0, height: 0 }
        entries.set(key, entry)
        return entry
      }).finally(() => { if (pending.get(key) === request) pending.delete(key) })
      pending.set(key, request)
      return request
    },
    clear() {
      generation++
      for (const entry of entries.values()) revokeUrl(entry.url)
      entries.clear()
      pending.clear()
    },
  }
}
