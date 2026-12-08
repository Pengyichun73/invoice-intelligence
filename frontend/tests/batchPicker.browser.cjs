const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const root = path.resolve(__dirname, '../..')
const dist = path.join(root, '.stitch/batch-picker/dist')
const output = path.join(root, '.stitch/batch-picker')

async function main() {
  const browser = await chromium.launch({ headless: true, executablePath: process.env.BROWSER_EXECUTABLE })
  const report = { scenarios: [], errors: [], writes: [] }
  try {
    for (const theme of ['dark', 'light']) {
      for (const width of [1440, 390, 320]) {
        const context = await browser.newContext({ viewport: { width, height: 1000 }, colorScheme: theme, reducedMotion: 'reduce' })
        const page = await context.newPage()
        page.on('pageerror', error => report.errors.push(error.name))
        await context.route('**/*', async route => {
          const url = new URL(route.request().url())
          if (url.hostname !== 'batch-picker.test') return route.abort()
          if (url.pathname.startsWith('/api/')) {
            if (route.request().method() !== 'GET') { report.writes.push(url.pathname); return route.abort() }
            return route.fulfill({ json: url.pathname === '/api/v1/health' ? { status: 'ok' } : [] })
          }
          const file = path.resolve(dist, url.pathname.startsWith('/assets/') ? url.pathname.slice(1) : 'index.html')
          if (!file.startsWith(dist + path.sep)) return route.abort()
          return route.fulfill({ body: await fs.readFile(file), contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html' })
        })
        try {
          await page.goto('https://batch-picker.test/#extraction?mode=expert', { waitUntil: 'networkidle' })
          await page.getByRole('button', { name: '多张发票', exact: true }).click()
          await page.locator('#batch-files').waitFor()
          const style = await page.locator('#batch-files').evaluate(element => {
            const button = getComputedStyle(element, '::file-selector-button')
            return { background: button.backgroundColor, expected: getComputedStyle(document.documentElement).getPropertyValue('--surface-raised').trim(), height: button.minHeight, radius: button.borderTopLeftRadius, overflow: document.documentElement.scrollWidth > innerWidth + 1 }
          })
          assert.notEqual(style.background, 'rgb(239, 239, 239)')
          assert.equal(style.height, '44px')
          assert.equal(style.radius, '7px')
          assert.equal(style.overflow, false)
          const chooserPromise = page.waitForEvent('filechooser')
          await page.getByText('选择或拖入最多五个文件', { exact: true }).click()
          const chooser = await chooserPromise
          assert.equal(chooser.isMultiple(), true)
          await chooser.setFiles([
            { name: 'synthetic-first.pdf', mimeType: 'application/pdf', buffer: Buffer.from('isolated picker fixture') },
            { name: 'synthetic-second.pdf', mimeType: 'application/pdf', buffer: Buffer.from('isolated picker fixture') },
          ])
          await page.getByText('synthetic-first.pdf、synthetic-second.pdf', { exact: true }).waitFor()
          assert.equal(await page.getByRole('button', { name: '上传并识别边界', exact: true }).isEnabled(), true)
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false)
          await page.screenshot({ path: path.join(output, `picker-${theme}-${width}.png`), fullPage: true })
          report.scenarios.push({ theme, width, styled: true, multipleSelection: true })
        } finally { await context.close() }
      }
    }
    assert.deepEqual(report.errors, [])
    assert.deepEqual(report.writes, [])
  } finally {
    await browser.close()
    await fs.writeFile(path.join(output, 'report.json'), JSON.stringify(report, null, 2))
  }
  console.log(JSON.stringify({ scenarios: report.scenarios.length, errors: report.errors, writes: report.writes }))
}
main().catch(error => { console.error(error); process.exitCode = 1 })
