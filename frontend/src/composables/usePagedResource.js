import { reactive } from 'vue'

export function usePagedResource(loader, { latestOnly = false } = {}) {
  const state = reactive({ items: [], payload: null, loading: false, error: '', cursor: null, nextCursor: null, history: [] })
  let loadQueue = Promise.resolve()
  let activeController = null
  let navigating = false

  function cancel() {
    activeController?.abort()
    activeController = null
    if (latestOnly) state.loading = false
  }

  function load({ reset = false } = {}) {
    if (latestOnly) {
      cancel()
      const controller = new AbortController()
      activeController = controller
      return performLoad({ reset, controller })
    }
    const request = loadQueue.catch(() => {}).then(() => performLoad({ reset }))
    loadQueue = request
    return request
  }

  async function performLoad({ reset, controller = null }) {
    if (reset) {
      state.cursor = null
      state.history = []
    }
    state.loading = true
    state.error = ''
    try {
      const payload = await loader(state.cursor, { signal: controller?.signal })
      if (controller && (controller.signal.aborted || activeController !== controller)) return
      state.payload = payload
      state.items = payload?.items || []
      state.nextCursor = payload?.next_cursor || null
    } catch (error) {
      if (controller && (controller.signal.aborted || activeController !== controller)) return
      state.error = error?.message || '读取失败'
      throw error
    } finally {
      if (!controller || activeController === controller) {
        state.loading = false
        if (controller) activeController = null
      }
    }
  }

  async function next() {
    if (!state.nextCursor || state.loading || navigating) return
    await navigatePage(state.nextCursor, [...state.history, state.cursor])
  }

  async function previous() {
    if (!state.history.length || state.loading || navigating) return
    await navigatePage(state.history.at(-1) ?? null, state.history.slice(0, -1))
  }

  async function navigatePage(cursor, history) {
    navigating = true
    const previous = { cursor: state.cursor, history: [...state.history] }
    state.cursor = cursor
    state.history = history
    try { await load() }
    catch {
      state.cursor = previous.cursor
      state.history = previous.history
      // 错误由 ResourceState 展示；事件处理器不产生未处理的 Promise rejection。
    } finally { navigating = false }
  }

  return { state, load, next, previous, cancel }
}
