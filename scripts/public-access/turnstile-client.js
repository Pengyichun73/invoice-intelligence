// 仅在Worker改写的Keycloak公网认证表单运行，不替换Keycloak登录逻辑。
(() => {
  const nonce = document.currentScript?.nonce
  const root = document.getElementById('invoice-turnstile')
  const form = root?.closest('form')
  if (!form) return
  const status = root.querySelector('[role="status"]')
  const container = root.querySelector('[data-challenge]')
  const retry = root.querySelector('[data-retry]')
  const controls = [...form.querySelectorAll('button[type="submit"], input[type="submit"]')]
  // 将组件放到原提交区之前，保留用户名、密码、错误和本地化表单。
  const buttons = form.querySelector('#kc-form-buttons')
  if (buttons) buttons.before(root)
  let token = ''
  let submitted = false
  let widget
  const enable = value => controls.forEach(button => { button.disabled = !value })
  const reset = (message, canRetry = true) => {
    token = ''
    if (!submitted) enable(false)
    status.textContent = message
    retry.hidden = !canRetry
  }
  enable(false)
  form.addEventListener('submit', event => {
    if (submitted || !token) {
      event.preventDefault()
      event.stopImmediatePropagation()
      if (!submitted) status.textContent = '请先完成人机验证。'
      return
    }
    submitted = true
    token = ''
    retry.hidden = true
    status.textContent = '正在登录，请勿重复提交…'
    form.setAttribute('aria-busy', 'true')
    // 不提前reset widget，否则原生表单提交前hidden字段会被清空。
    // 原Keycloak脚本负责禁用提交按钮并提交已有表单字段。
  }, true)
  const render = () => {
    if (!window.turnstile || submitted) return
    try {
      widget = window.turnstile.render(container, {
        sitekey: root.dataset.sitekey, action: 'login', theme: 'auto', size: 'flexible', retry: 'never',
        callback: value => {
          if (submitted) return
          token = value
          status.textContent = '验证通过，可以登录。'
          retry.hidden = true
          enable(true)
        },
        'expired-callback': () => reset('验证已过期，请重新验证。'),
        'error-callback': () => { reset('验证暂时失败，请重新验证。'); return true },
        'timeout-callback': () => reset('验证超时，请重新验证。'),
      })
    } catch { reset('无法加载验证组件，请刷新页面后重试。') }
  }
  const load = () => {
    const previous = document.getElementById('invoice-turnstile-api')
    if (previous) previous.remove()
    const script = document.createElement('script')
    script.id = 'invoice-turnstile-api'
    script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit'
    script.async = true
    if (nonce) script.nonce = nonce
    script.onload = render
    script.onerror = () => reset('验证组件网络不可用，请重新验证。')
    document.head.append(script)
  }
  retry.addEventListener('click', () => {
    if (submitted) return
    reset('正在重新验证…', false)
    if (window.turnstile && widget !== undefined) window.turnstile.reset(widget)
    else if (window.turnstile) render()
    else load()
  })
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return
    submitted = false
    form.removeAttribute('aria-busy')
    reset('页面已恢复，请重新验证。')
    if (window.turnstile && widget !== undefined) window.turnstile.reset(widget)
  })
  load()
})()
