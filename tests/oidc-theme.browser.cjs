const assert = require('node:assert/strict')
const crypto = require('node:crypto')
const fs = require('node:fs/promises')
const path = require('node:path')
const { chromium } = require('playwright')

const base = 'https://invoice-intelligence-psi.vercel.app'
const output = path.resolve(__dirname, '../artifacts/oidc-theme')
const endpoint = `${base}/realms/invoice-acceptance/protocol/openid-connect/auth`

function loginUrl(locale, redirect = `${base}/`) {
  const verifier = crypto.randomBytes(32).toString('base64url')
  const query = new URLSearchParams({
    client_id: 'invoice-intelligence-console',
    redirect_uri: redirect,
    response_type: 'code',
    scope: 'openid profile',
    state: crypto.randomBytes(16).toString('hex'),
    code_challenge: crypto.createHash('sha256').update(verifier).digest('base64url'),
    code_challenge_method: 'S256',
    ui_locales: locale,
  })
  return `${endpoint}?${query}`
}

async function main() {
  await fs.mkdir(output, { recursive: true })
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.env.CHROME_EXECUTABLE || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    proxy: { server: 'http://127.0.0.1:7897', bypass: '127.0.0.1,localhost' },
  })
  const report = { cases: [], errors: [], passed: false }
  try {
    for (const locale of ['zh-Hans', 'en']) {
      for (const [name, width, height] of [
        ['desktop', 1440, 1000], ['tablet', 900, 1000],
        ['mobile', 390, 844], ['small', 320, 740],
      ]) {
        const context = await browser.newContext({ viewport: { width, height }, reducedMotion: 'reduce' })
        const page = await context.newPage()
        page.on('pageerror', error => report.errors.push({ kind: error.name }))
        page.on('response', response => {
          if (response.status() >= 400) report.errors.push({ status: response.status(), path: new URL(response.url()).pathname })
        })
        await context.route('**/*', route => {
          const target = new URL(route.request().url())
          if (target.origin !== base || target.pathname.startsWith('/api/')) return route.abort()
          return route.continue()
        })
        try {
          const response = await page.goto(loginUrl(locale), { waitUntil: 'networkidle', timeout: 30000 })
          assert.equal(response.status(), 200)
          assert.equal(await page.locator('html').getAttribute('lang'), locale)
          assert.equal(await page.locator('#kc-page-title').innerText(), locale === 'en' ? 'Sign in to your workspace' : '登录工作台')
          assert.equal(await page.locator('input[name=username]').getAttribute('autocomplete'), 'username')
          assert.equal(await page.locator('input[name=password]').getAttribute('autocomplete'), 'current-password')
          assert.equal(await page.locator('#kc-form-login').getAttribute('method'), 'post')
          assert.ok((await page.locator('#kc-form-login').getAttribute('action')).startsWith(`${base}/realms/invoice-acceptance/login-actions/authenticate`))
          assert.equal(await page.locator('input[name=credentialId]').count(), 1)
          assert.equal(await page.locator('[data-password-toggle]').count(), 1)
          await page.locator('[data-password-toggle]').click()
          assert.equal(await page.locator('#password').getAttribute('type'), 'text')
          await page.locator('[data-password-toggle]').click()
          assert.equal(await page.locator('#password').getAttribute('type'), 'password')
          await page.locator('#username').focus()
          const layout = await page.evaluate(() => {
            const input = document.querySelector('#username')
            const inputStyle = getComputedStyle(input)
            const focusStyle = getComputedStyle(input.closest('.pf-v5-c-form-control'))
            const card = document.querySelector('main').getBoundingClientRect()
            const intro = document.querySelector('.invoice-intro').getBoundingClientRect()
            const container = document.querySelector('.pf-v5-c-login__container').getBoundingClientRect()
            return {
              background: getComputedStyle(document.body).backgroundColor,
              button: getComputedStyle(document.querySelector('#kc-login')).backgroundColor,
              overflow: document.documentElement.scrollWidth > innerWidth,
              formVisible: card.left >= 0 && card.right <= innerWidth,
              introVisible: intro.width > 0 && intro.height > 0,
              introBottom: intro.bottom,
              containerBottom: container.bottom,
              inputText: inputStyle.color,
              inputOutline: inputStyle.outlineStyle,
              focusOutline: focusStyle.outlineColor,
              focusOutlineStyle: focusStyle.outlineStyle,
            }
          })
          assert.equal(layout.background, 'rgb(7, 12, 16)')
          assert.equal(layout.button, 'rgb(215, 247, 93)')
          assert.equal(layout.overflow, false)
          assert.equal(layout.formVisible, true)
          assert.equal(layout.introVisible, width > 800)
          assert.equal(layout.inputOutline, 'none')
          assert.equal(layout.focusOutline, 'rgb(215, 247, 93)')
          assert.equal(layout.focusOutlineStyle, 'solid')
          await page.screenshot({ path: path.join(output, `login-${locale}-${name}.png`), fullPage: true })
          report.cases.push({ locale, name, width, height, ...layout, passed: true })
        } finally {
          await context.close()
        }
      }
    }
    const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } })
    try {
      const page = await context.newPage()
      await page.goto(loginUrl('zh-Hans'), { waitUntil: 'networkidle', timeout: 30000 })
      await page.locator('#kc-login').click()
      await page.locator('#input-error-username').waitFor({ state: 'visible', timeout: 15000 })
      assert.equal(await page.locator('#username').getAttribute('aria-invalid'), 'true')
      await page.screenshot({ path: path.join(output, 'login-empty-error.png'), fullPage: true })
      report.cases.push({ name: 'empty-credentials-validation', passed: true })
      const response = await page.goto(loginUrl('zh-Hans', 'https://invalid.example/'), { waitUntil: 'networkidle', timeout: 30000 })
      assert.equal(response.status(), 400)
      assert.equal(await page.locator('.invoice-intro').count(), 1)
      assert.ok(await page.locator('#kc-page-title').innerText())
      await page.screenshot({ path: path.join(output, 'login-invalid-redirect.png'), fullPage: true })
      report.cases.push({ name: 'invalid-redirect-rejected-with-branded-error', passed: true })
    } finally {
      await context.close()
    }
    assert.deepEqual(report.errors, [])
    report.passed = true
  } finally {
    await browser.close()
    await fs.writeFile(path.join(output, 'browser-report.json'), JSON.stringify(report, null, 2))
  }
  console.log(JSON.stringify({ passed: report.passed, cases: report.cases.length, errors: report.errors }))
}

main().catch(error => { console.error(error); process.exitCode = 1 })
