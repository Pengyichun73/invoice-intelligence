import { nextTick, onBeforeUnmount, onDeactivated, watch } from 'vue'

const scopes = []
const inertClaims = new Map()
let originalOverflow = ''
const selector = 'button, a[href], input:not([type="hidden"]), select, textarea, iframe, [tabindex]'

export function modalControls(root) {
  return [...root.querySelectorAll(selector)].filter(element =>
    !element.matches(':disabled') && element.tabIndex >= 0 && !element.closest('[inert]') && element.getClientRects().length > 0)
}

export function activateModalFocus(root, { initialFocus, fallbackFocus, isBusy = () => false, onClose = () => {} } = {}) {
  const opener = document.activeElement
  const changed = []
  for (let branch = root; branch?.parentElement; branch = branch.parentElement) {
    for (const sibling of branch.parentElement.children) {
      if (sibling === branch || !(sibling instanceof HTMLElement) || sibling.matches('script, style, .nav-scrim')) continue
      const claim = inertClaims.get(sibling) || { count: 0, original: sibling.inert }
      claim.count++
      inertClaims.set(sibling, claim)
      changed.push(sibling)
      sibling.inert = true
    }
    if (branch.parentElement === document.body) break
  }
  if (!scopes.length) {
    originalOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
  }
  const scope = { root }
  scopes.push(scope)
  const top = () => scopes.at(-1) === scope
  let revealFrame
  function reveal(target) {
    if (!target || target === root || !root.contains(target)) return
    const bounds = target.getBoundingClientRect(), container = root.getBoundingClientRect()
    if (bounds.top < container.top + 8 || bounds.height > container.height - 16) {
      root.scrollTop += bounds.top - container.top - 8
    } else if (bounds.bottom > container.bottom - 8) {
      root.scrollTop += bounds.bottom - container.bottom + 8
    }
  }
  function scheduleReveal() {
    cancelAnimationFrame(revealFrame)
    revealFrame = requestAnimationFrame(() => { if (top()) reveal(document.activeElement) })
  }
  const observer = new ResizeObserver(scheduleReveal)
  observer.observe(root)
  const focusInside = () => {
    const preferred = initialFocus?.()
    const target = preferred && !preferred.disabled && preferred.getClientRects().length ? preferred : modalControls(root)[0] || root
    target.focus({ preventScroll: true })
    reveal(target)
    scheduleReveal()
  }
  if (!root.hasAttribute('tabindex')) root.setAttribute('tabindex', '-1')
  function keydown(event) {
    if (!top()) return
    if (event.key === 'Escape') {
      event.preventDefault()
      event.stopPropagation()
      if (!isBusy()) onClose()
      return
    }
    if (event.key !== 'Tab') return
    const controls = modalControls(root)
    if (!controls.length) { event.preventDefault(); root.focus(); return }
    const current = controls.indexOf(document.activeElement)
    if (current < 0 || (!event.shiftKey && current === controls.length - 1) || (event.shiftKey && current === 0)) {
      event.preventDefault()
      ;(event.shiftKey ? controls.at(-1) : controls[0]).focus()
    }
  }
  function contain(event) {
    if (!top()) return
    if (!root.contains(event.target)) { focusInside(); return }
    observer.disconnect()
    observer.observe(root)
    if (event.target instanceof HTMLElement) observer.observe(event.target)
    reveal(event.target)
    // 浏览器默认焦点滚动可能在 focusin 之后发生，下一帧再确认可见范围。
    scheduleReveal()
  }
  document.addEventListener('keydown', keydown, true)
  document.addEventListener('focusin', contain)
  focusInside()
  let released = false
  return () => {
    if (released) return
    released = true
    document.removeEventListener('keydown', keydown, true)
    document.removeEventListener('focusin', contain)
    observer.disconnect()
    cancelAnimationFrame(revealFrame)
    scopes.splice(scopes.indexOf(scope), 1)
    for (const element of changed) {
      const claim = inertClaims.get(element)
      if (--claim.count === 0) { element.inert = claim.original; inertClaims.delete(element) }
    }
    if (!scopes.length) document.body.style.overflow = originalOverflow
    const target = opener?.isConnected && opener !== document.body ? opener : fallbackFocus?.()
    if (target?.isConnected && !target.closest('[inert]')) target.focus({ preventScroll: true })
    else scopes.at(-1)?.root.focus({ preventScroll: true })
  }
}

export function useModalFocus({ element, isOpen, ...options }) {
  let release = null
  let generation = 0
  function stop() { generation++; release?.(); release = null }
  watch(isOpen, async open => {
    stop()
    if (!open) return
    const current = generation
    await nextTick()
    if (current === generation && isOpen() && element.value) release = activateModalFocus(element.value, options)
  }, { immediate: true })
  onDeactivated(stop)
  onBeforeUnmount(stop)
}
