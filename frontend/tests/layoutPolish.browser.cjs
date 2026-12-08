const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const root = path.resolve(__dirname, '../..')
const dist = process.env.FRONTEND_TEST_DIST || path.join(root, 'frontend/dist')
const output = process.env.FRONTEND_TEST_OUTPUT || path.join(root, '.stitch/ui-polish/after')
const baseline = process.env.LAYOUT_BASELINE === '1'

async function main() {
  await fs.mkdir(output, { recursive: true })
  const browser = await chromium.launch({ headless: true, executablePath: process.env.BROWSER_EXECUTABLE })
  const report = { scenarios: [], errors: [], writes: [], passed: false }
  try {
    for (const theme of ['dark', 'light']) {
      const context = await browser.newContext({ viewport: { width: 1440, height: 1080 }, colorScheme: theme, reducedMotion: 'reduce' })
      const page = await context.newPage()
      let fixture = 'populated'
      let readGate = null
      page.on('pageerror', error => report.errors.push(error.name))
      await context.route('**/*', async route => {
        const request = route.request()
        const url = new URL(request.url())
        if (url.hostname !== 'layout-polish.test') return route.abort()
        if (url.pathname.startsWith('/api/')) {
          if (request.method() !== 'GET') { report.writes.push(url.pathname); return route.abort() }
          if (readGate) await readGate
          if (url.pathname === '/api/v1/health') return route.fulfill({ json: { status: 'ok' } })
          if (fixture === 'failed') return route.fulfill({ status: 503, json: { code: 'service_unavailable' } })
          if (url.pathname.endsWith('/ocr/metrics')) return route.fulfill({ json: { unavailable_count: 0, provider_call_count: 0, page_call_count: 0 } })
          const count = url.pathname.includes('/admissions') ? (url.searchParams.get('status') === 'pending' ? 2 : 1)
            : url.pathname.includes('/examples') ? 3 : url.pathname.includes('/conflicts') ? 1 : 2
          return route.fulfill({ json: { items: Array.from({ length: fixture === 'empty' ? 0 : count }, (_, index) => ({ example_id: `layout-synthetic-${index}` })), next_cursor: null } })
        }
        const file = path.resolve(dist, url.pathname.startsWith('/assets/') ? url.pathname.slice(1) : 'index.html')
        if (!file.startsWith(path.resolve(dist) + path.sep)) return route.abort()
        try { return route.fulfill({ body: await fs.readFile(file), contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html' }) }
        catch { return route.fulfill({ status: 404 }) }
      })
      try {
        await page.goto('https://layout-polish.test/#dashboard?mode=expert', { waitUntil: 'networkidle' })
        await page.locator('.priority-list > button').first().waitFor()
        for (const width of [1440, 1024, 768, 390, 320]) {
          await page.setViewportSize({ width, height: 1080 })
          await page.evaluate(async () => { document.activeElement?.blur(); scrollTo(0, 0); await document.fonts.ready })
          const geometry = await page.evaluate(() => {
            const hero = document.querySelector('.task-hero').getBoundingClientRect()
            const metric = document.querySelector('.task-metrics').getBoundingClientRect()
            return { overflow: document.documentElement.scrollWidth > innerWidth + 1, heroBottom: hero.bottom, metricTop: metric.top, metricCount: document.querySelectorAll('.task-metric').length }
          })
          assert.equal(geometry.overflow, false)
          assert.equal(geometry.metricCount, 4)
          assert.ok(geometry.metricTop >= geometry.heroBottom)
          assert.equal(await page.locator('.priority-list > button').count(), 3)
          await page.screenshot({ path: path.join(output, `dashboard-${theme}-${width}.png`), fullPage: true })
          report.scenarios.push({ theme, width, ...geometry })
          if (width === 1440) {
            const snapshot = await page.evaluate(() => {
              const clone = document.documentElement.cloneNode(true)
              clone.querySelectorAll('script,link[rel=modulepreload],link[rel=stylesheet]').forEach(node => node.remove())
              const style = document.createElement('style')
              style.textContent = [...document.styleSheets].map(sheet => { try { return [...sheet.cssRules].map(rule => rule.cssText).join('\n') } catch { return '' } }).join('\n')
              clone.querySelector('head').append(style)
              return '<!doctype html>' + clone.outerHTML
            })
            await fs.writeFile(path.join(output, `dashboard-${theme}.html`), snapshot)
          }
        }
        if (!baseline) {
          await page.setViewportSize({ width: 1440, height: 1000 })
          await page.getByRole('button', { name: '收起侧栏', exact: true }).click()
          assert.equal(await page.locator('.sidebar-collapsed').count(), 1)
          await page.getByRole('button', { name: '展开侧栏', exact: true }).click()
          await page.setViewportSize({ width: 390, height: 844 })
          await page.getByRole('button', { name: '打开工作区导航', exact: true }).click()
          await page.getByRole('dialog', { name: '检索全部功能', exact: true }).waitFor()
          await page.keyboard.press('Escape')
          await page.getByRole('dialog', { name: '检索全部功能', exact: true }).waitFor({ state: 'detached' })
          report.scenarios.push({ theme, name: 'sidebar-and-mobile-navigation' })
          await page.setViewportSize({ width: 1440, height: 1080 })
          fixture = 'empty'
          await page.reload({ waitUntil: 'networkidle' })
          await page.getByText('当前没有待处理事项', { exact: true }).waitFor()
          assert.deepEqual(await page.locator('.task-metric > strong').allTextContents(), ['0', '0', '0', '0'])
          report.scenarios.push({ theme, name: 'empty-state' })
          fixture = 'failed'
          await page.reload({ waitUntil: 'networkidle' })
          await page.getByText('待办状态尚未读取', { exact: true }).waitFor()
          assert.deepEqual(await page.locator('.task-metric > strong').allTextContents(), ['未读取', '未读取', '未读取', '未读取'])
          report.scenarios.push({ theme, name: 'failure-preserves-unknown-counts' })
          fixture = 'populated'
          let releaseReads
          readGate = new Promise(resolve => { releaseReads = resolve })
          await page.reload({ waitUntil: 'domcontentloaded' })
          await page.locator('.dashboard-loading').waitFor()
          await page.screenshot({ path: path.join(output, `dashboard-${theme}-loading.png`), fullPage: true })
          releaseReads()
          readGate = null
          await page.locator('.priority-list > button').first().waitFor()
          report.scenarios.push({ theme, name: 'loading-state-recovers' })
        }
      } finally { await context.close() }
    }
    assert.deepEqual(report.errors, [])
    assert.deepEqual(report.writes, [])
    report.passed = true
  } finally {
    await browser.close()
    await fs.writeFile(path.join(output, 'report.json'), JSON.stringify(report, null, 2))
  }
  console.log(JSON.stringify({ passed: report.passed, scenarios: report.scenarios.length, errors: report.errors, writes: report.writes }))
}
main().catch(error => { console.error(error); process.exitCode = 1 })
