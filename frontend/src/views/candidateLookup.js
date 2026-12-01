export function createCandidateLookup({ read, model, apply, onError }) {
  let generation = 0
  let controller = null
  async function load(id) {
    if (!id || model.busy) return
    const current = ++generation
    controller?.abort()
    const request = new AbortController()
    controller = request
    model.reading = true
    model.error = ''
    model.item = null
    try {
      const item = await read(id, { signal: request.signal })
      if (current !== generation || request.signal.aborted) return
      apply(item)
    } catch (error) {
      if (current === generation && !request.signal.aborted) onError(error)
    } finally {
      if (current === generation) { model.reading = false; controller = null }
    }
  }
  function cancel() {
    generation++
    controller?.abort()
    controller = null
    model.reading = false
  }
  return { load, cancel }
}
