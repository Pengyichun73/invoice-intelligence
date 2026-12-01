import { onBeforeUnmount, onMounted, watch } from 'vue'

export function useShellMetrics(isVisible) {
  let observer
  let frame
  function measure() {
    cancelAnimationFrame(frame)
    frame = requestAnimationFrame(() => {
      const heights = ['.global-header', '.section-navigation', '.mobile-dock'].map(selector => {
        const element = document.querySelector(selector)
        return element && ['sticky', 'fixed'].includes(getComputedStyle(element).position) ? element.getBoundingClientRect().height : 0
      })
      document.documentElement.style.setProperty('--header-height', `${Math.ceil(heights[0])}px`)
      document.documentElement.style.setProperty('--shell-clearance', `${Math.ceil(heights[0] + heights[1])}px`)
      document.documentElement.style.setProperty('--dock-clearance', `${Math.ceil(heights[2])}px`)
      const focused = document.activeElement
      if (!focused?.matches('input, select, textarea, button, a[href], [role="button"]')
          || !document.querySelector('main')?.contains(focused)
          || focused.closest('[aria-modal="true"], dialog[open]')) return
      const top = heights[0] + heights[1] + 12
      const bottom = window.innerHeight - heights[2] - 12
      const bounds = focused.getBoundingClientRect()
      if (bounds.top >= top && bounds.bottom <= bottom) return
      focused.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' })
      const visible = focused.getBoundingClientRect()
      if (visible.top < top) window.scrollBy({ top: visible.top - top, behavior: 'instant' })
      else if (visible.bottom > bottom) window.scrollBy({ top: visible.bottom - bottom, behavior: 'instant' })
    })
  }
  function connect() {
    observer?.disconnect()
    observer ||= new ResizeObserver(measure)
    observer.observe(document.documentElement)
    for (const selector of ['.global-header', '.section-navigation', '.mobile-dock']) {
      const element = document.querySelector(selector)
      if (element) observer.observe(element)
    }
    measure()
  }
  watch(isVisible, connect, { flush: 'post' })
  onMounted(() => {
    connect()
    window.addEventListener('resize', measure)
    document.addEventListener('focusin', measure)
  })
  onBeforeUnmount(() => {
    observer?.disconnect()
    cancelAnimationFrame(frame)
    window.removeEventListener('resize', measure)
    document.removeEventListener('focusin', measure)
  })
}
