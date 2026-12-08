const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const root = path.resolve(__dirname, '../..')
const dist = process.env.FRONTEND_TEST_DIST || path.join(root, 'frontend/dist')
const output = process.env.FRONTEND_TEST_OUTPUT || path.join(root, 'artifacts/governance-sync')
const preview = '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="800" viewBox="0 0 600 800"><rect width="600" height="800" fill="#f7f6f8"/><text x="40" y="65" font-size="22" fill="#29282f">ISOLATED PREVIEW</text><rect x="60" y="160" width="180" height="80" fill="none" stroke="#85818f"/><path d="M40 320h520M40 420h520M40 520h520" stroke="#d7d5df"/></svg>'

async function main() {
  await fs.mkdir(output, { recursive: true })
  const browser = await chromium.launch({ headless: true, executablePath: process.env.BROWSER_EXECUTABLE })
  const errors = [], writes = [], scenarios = [], pageReads = []
  let releaseGroups, releaseDetail
  const groupGate = new Promise(resolve => { releaseGroups = resolve })
  const detailGate = new Promise(resolve => { releaseDetail = resolve })
  let groupFailure = false, detailFailure = true, slowFirstDetail = false, releaseStale
  const staleGate = new Promise(resolve => { releaseStale = resolve })
  const templateGroup = 'isolated-template-group'
  const records = ['doc-layout-first', 'doc-layout-second'].map((document_id, index) => ({ document_id, run_id: `run-layout-${index + 1}`, created_at: '2026-12-01T00:00:00Z', annotation_count: 2 }))
  let page
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, colorScheme: 'dark', reducedMotion: 'reduce' })
    page = await context.newPage()
    page.on('pageerror', error => errors.push(error.message))
    await context.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.hostname !== 'governance-sync.test') return route.abort()
      if (url.pathname.startsWith('/api/')) {
        if (route.request().method() !== 'GET') { writes.push(url.pathname); return route.abort() }
        if (url.pathname === '/api/v1/health') return route.fulfill({ json: { status: 'ok' } })
        if (url.pathname === '/api/v1/field-semantics') return route.fulfill({ json: { definitions: [], alias_candidates: [], next_cursor: null } })
        if (url.pathname === '/api/v1/field-semantics/catalog-publications/overview') return route.fulfill({ json: {
          release_status: 'consistent', active_catalog_version: 'isolated-catalog-' + 'a'.repeat(80),
          active_index_version: 'isolated-index-' + 'b'.repeat(80), release_reference: { object_id: 'isolated-reference-' + 'c'.repeat(80) },
        } })
        if (['/api/v1/field-semantics/catalogs', '/api/v1/field-semantics/catalog-publications'].includes(url.pathname)) return route.fulfill({ json: [] })
        if (url.pathname === '/api/v1/memory/gold/frozen/groups') {
          await groupGate
          return groupFailure ? route.fulfill({ status: 503, json: { code: 'service_unavailable' } }) : route.fulfill({ json: [{ template_group: templateGroup, count: 2 }] })
        }
        if (url.pathname === '/api/v1/memory/gold/sources') return route.fulfill({ json: { items: records, next_offset: null } })
        const frozen = url.pathname.match(/^\/api\/v1\/memory\/gold\/(doc-layout-(?:first|second))\/frozen$/)
        if (frozen) {
          await detailGate
          if (slowFirstDetail && frozen[1] === 'doc-layout-first') await staleGate
          if (detailFailure) return route.fulfill({ status: 503, json: { code: 'service_unavailable' } })
          return route.fulfill({ json: {
            document_id: frozen[1], template_group: templateGroup, frozen_at: '2026-12-01T00:00:00Z', annotation_count: 2,
            versions: { schema_version: '5.0.0', catalog_version: 'isolated-catalog' },
            fields: { invoice_number: { state: 'present', value: '0001', page_number: 2, bounding_box: [0.1, 0.2, 0.4, 0.3], observed_text: 'isolated-label' } },
          } })
        }
        if (/\/doc-layout-(first|second)\/source$/.test(url.pathname)) return route.fulfill({ json: { page_count: 2 } })
        if (/\/doc-layout-(first|second)\/pages\/[12]$/.test(url.pathname)) {
          pageReads.push(url.pathname)
          return route.fulfill({ contentType: 'image/svg+xml', body: preview })
        }
        return route.fulfill({ status: 503, json: { code: 'service_unavailable' } })
      }
      const filename = url.pathname.startsWith('/assets/') ? path.join(dist, url.pathname.slice(1)) : path.join(dist, 'index.html')
      if (!path.resolve(filename).startsWith(path.resolve(dist) + path.sep)) return route.abort()
      try { return route.fulfill({ body: await fs.readFile(filename), contentType: filename.endsWith('.js') ? 'text/javascript' : filename.endsWith('.css') ? 'text/css' : 'text/html' }) }
      catch { return route.fulfill({ status: 404 }) }
    })
    await page.goto('https://governance-sync.test/#frozen-gold?mode=expert', { waitUntil: 'domcontentloaded' })
    const workspace = page.locator('[data-workspace-page="frozen-gold"]')
    await workspace.getByRole('heading', { name: '冻结数据', exact: true }).waitFor()
    await page.locator('.frozen-groups .resource-state').getByText('正在读取数据…', { exact: true }).waitFor()
    assert.equal(await workspace.getByText('暂无冻结数据', { exact: true }).count(), 0)
    scenarios.push('initial-group-loading')
    releaseGroups()
    await page.locator('.frozen-record').first().waitFor()
    await page.locator('.frozen-record').first().click()
    await page.locator('.frozen-detail .resource-state').getByText('正在读取数据…', { exact: true }).waitFor()
    releaseDetail()
    await page.locator('.frozen-detail .resource-state.error').waitFor()
    assert.equal(await page.locator('.frozen-record[aria-pressed="true"]').count(), 1)
    scenarios.push('detail-loading-and-failure')
    detailFailure = false
    await page.locator('.frozen-detail').getByRole('button', { name: '重新读取', exact: true }).click()
    await page.locator('.frozen-image img').waitFor()
    await page.locator('.frozen-field').filter({ hasText: '0001' }).click()
    await page.waitForFunction(() => document.querySelector('.frozen-image img')?.getAttribute('alt') === '原件第 2 页')
    await page.waitForFunction(() => document.querySelector('.frozen-image img')?.complete)
    assert.equal(await page.locator('.frozen-field[aria-pressed="true"]').count(), 1)
    assert.equal(await page.locator('.frozen-image i').evaluate(element => element.style.top), '20%')
    assert.ok(pageReads.some(value => value.endsWith('/pages/2')))
    scenarios.push('retry-and-field-location')
    for (const theme of ['dark', 'light']) {
      if (await page.locator('html').getAttribute('data-theme') !== theme) await page.getByRole('button', { name: theme === 'dark' ? '切换深色主题' : '切换浅色主题', exact: true }).click()
      for (const width of [1440, 768, 375]) {
        await page.setViewportSize({ width, height: 1000 })
        const geometry = await page.evaluate(() => {
          const detail = document.querySelector('.frozen-detail').getBoundingClientRect()
          const records = document.querySelector('.frozen-records').getBoundingClientRect()
          const image = document.querySelector('.frozen-preview').getBoundingClientRect()
          const fields = document.querySelector('.frozen-fields').getBoundingClientRect()
          return { overflow: document.documentElement.scrollWidth > innerWidth + 1, detailBelow: detail.top >= records.bottom, imageWidth: image.width, fieldsWidth: fields.width, stacked: fields.top >= image.bottom }
        })
        assert.equal(geometry.overflow, false)
        assert.equal(geometry.detailBelow, true)
        if (width === 1440) assert.ok(Math.abs(geometry.imageWidth - geometry.fieldsWidth) < 2)
        else assert.equal(geometry.stacked, true)
        await page.evaluate(async () => {
          document.activeElement?.blur()
          scrollTo({ top: 0, left: 0, behavior: 'instant' })
          await document.fonts.ready
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
        })
        assert.equal(await page.locator('.frozen-record').first().evaluate(element => getComputedStyle(element).textAlign), 'left')
        assert.equal(await page.locator('.frozen-record').first().evaluate(element => getComputedStyle(element).justifyContent), 'stretch')
        assert.equal(await page.evaluate(() => scrollY), 0)
        await page.screenshot({ path: path.join(output, `frozen-synced-${theme}-${width}.png`), fullPage: true, animations: 'disabled' })
        scenarios.push(`populated-${theme}-${width}`)
      }
    }
    await page.setViewportSize({ width: 1440, height: 1000 })
    groupFailure = true
    await page.getByRole('button', { name: '刷新冻结数据', exact: true }).click()
    await page.locator('.frozen-read-error').waitFor()
    assert.equal(await page.locator('.frozen-record').count(), 2)
    assert.equal(await page.locator('.frozen-field[aria-pressed="true"]').count(), 1)
    groupFailure = false
    await page.locator('.frozen-read-error').getByRole('button', { name: '重新读取', exact: true }).click()
    await page.locator('.frozen-read-error').waitFor({ state: 'detached' })
    scenarios.push('refresh-failure-retains-context')
    slowFirstDetail = true
    await page.locator('.frozen-record').first().click()
    await page.locator('.frozen-detail .resource-state').getByText('正在读取数据…', { exact: true }).waitFor()
    await page.locator('.frozen-record').nth(1).click()
    await page.locator('.frozen-meta').getByText('run-layout-2', { exact: true }).waitFor()
    releaseStale()
    await page.waitForTimeout(80)
    assert.ok((await page.locator('.frozen-meta').innerText()).includes('run-layout-2'))
    scenarios.push('late-detail-does-not-replace-selection')
    await page.goto('https://governance-sync.test/#semantics?mode=expert')
    await page.locator('.release-summary dl > div').last().waitFor()
    for (const theme of ['dark', 'light']) {
      if (await page.locator('html').getAttribute('data-theme') !== theme) await page.getByRole('button', { name: theme === 'dark' ? '切换深色主题' : '切换浅色主题', exact: true }).click()
      for (const width of [1440, 768, 375]) {
        await page.setViewportSize({ width, height: 1000 })
        const binding = await page.locator('.release-summary dl > div').evaluateAll(elements => elements.map(element => ({ top: element.getBoundingClientRect().top, bottom: element.getBoundingClientRect().bottom })))
        assert.equal(binding.length, 3)
        if (width === 375) assert.ok(binding[1].top >= binding[0].bottom)
        else assert.ok(Math.abs(binding[0].top - binding[2].top) < 2)
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false)
        await page.evaluate(() => scrollTo({ top: 0, left: 0, behavior: 'instant' }))
        await page.screenshot({ path: path.join(output, `semantics-binding-${theme}-${width}.png`), fullPage: true })
        scenarios.push(`binding-${theme}-${width}`)
      }
    }
    assert.deepEqual(errors, [])
    assert.deepEqual(writes, [])
    const report = { scenarios, errors, writes, servicesStarted: false, realBackendUsed: false }
    await fs.writeFile(path.join(output, 'governance-sync-report.json'), JSON.stringify(report, null, 2))
    console.log(JSON.stringify(report))
  } catch (error) {
    if (page) await page.screenshot({ path: path.join(output, 'governance-sync-failure.png'), fullPage: true })
    throw error
  } finally { await browser.close() }
}
main().catch(error => { console.error(error); process.exitCode = 1 })
