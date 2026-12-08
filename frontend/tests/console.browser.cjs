// 独立浏览器检查：只拦截隔离数据，不启动服务，不连接业务后端。
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const root = path.resolve(__dirname, '../..')
const output = process.env.FRONTEND_TEST_OUTPUT || path.join(root, 'artifacts/frontend-refactor')
const buildRoot = process.env.FRONTEND_TEST_DIST || path.join(root, 'frontend/dist')
const pages = [
  ['dashboard', '发票处理与治理总览'], ['extraction', '发票提取，逐项核对。'],
  ['admissions', '记忆准入队列'], ['examples', '案例库'], ['semantics', '字段目录'],
  ['alias-annotations', '原件字段标注'], ['alias-list', '同义字段列表'], ['conflicts', '字段映射冲突'],
  ['indexes', '索引治理'], ['evaluations', '评估结果'], ['effectiveness', '记忆效果'],
  ['model-effectiveness', '模型效果'], ['gold', 'Gold 裁决'], ['frozen-gold', '冻结数据'],
  ['operations', '后台治理操作'], ['audits', '审计记录'],
]

async function main() {
  await fs.mkdir(output, { recursive: true })
  const browser = await chromium.launch({ headless: true, executablePath: process.env.BROWSER_EXECUTABLE })
  const errors = [], writes = [], results = [], overflows = []
  let goldFixtures = false
  let governanceFixtures = false
  let goldModelReads = 0
  let processingFixture = false
  let runReads = 0
  let currentPage
  try {
    const context = await browser.newContext({ colorScheme: 'light', reducedMotion: 'reduce' })
    const page = await context.newPage()
    currentPage = page
    page.on('pageerror', error => errors.push(error.message))
    await context.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.hostname !== 'console.test') return route.abort()
      if (url.pathname.startsWith('/api/')) {
        if (route.request().method() !== 'GET') {
          writes.push({ path: url.pathname, body: route.request().postDataJSON() })
          return route.fulfill({ json: { job_id: 'training-fixture', status: 'cancel_requested', revision: 8 } })
        }
        if (url.pathname === '/api/v1/health') return route.fulfill({ json: { status: 'ok' } })
        if (governanceFixtures && url.pathname === '/api/v1/memory/examples') return route.fulfill({ json: {
          items: ['confirmed_correct', 'corrected', 'confirmed_incorrect'].map((label_type, index) => ({
            example_id: `example-design-${index}`, label_type, field_path: 'buyer_name', document_type: 'invoice',
            occurrence_count: 1, last_seen_at: '2026-12-01T00:00:00Z', correction_reason: 'isolated fixture',
          })), next_cursor: null,
        } })
        if (governanceFixtures && url.pathname === '/api/v1/memory/examples/example-design-0') return route.fulfill({ json: {
          example_id: 'example-design-0', label_type: 'confirmed_correct', field_path: 'buyer_name',
          document_id: 'doc-design', run_id: 'run-design', reviewer_id: 'fixture', is_valid: false,
          schema_version: '5.0.0', catalog_version: 'fixture', model_version: 'fixture', prompt_version: 'fixture',
          model_value: null, reviewed_value: null,
        } })
        if (governanceFixtures && url.pathname.endsWith('/example-design-0/projections')) return route.fulfill({ json: { items: [], next_cursor: null } })
        if (governanceFixtures && url.pathname === '/api/v1/memory/effectiveness/overview') return route.fulfill({ json: {
          since: '2026-12-01T00:00:00Z', until: '2026-12-01T01:00:00Z',
          benefit_status: 'insufficient_evidence', benefit_blocker_codes: [], stages: [],
          operational: { frozen_gold_case_count: 0, frozen_template_group_count: 0 },
        } })
        if (governanceFixtures && url.pathname === '/api/v1/memory/effectiveness/stages') return route.fulfill({ json: { stages: [] } })
        if (governanceFixtures && url.pathname === '/api/v1/memory/effectiveness/scenarios') return route.fulfill({ json: { benefit_status: 'insufficient_evidence', blocker_codes: [], scenarios: [] } })
        if (url.pathname === '/api/v1/runs/run-fixture') {
          runReads++
          return route.fulfill({ json: { run_id: 'run-fixture', document_id: 'doc-fixture', status: processingFixture ? 'processing' : 'completed', validation_route: 'accepted' } })
        }
        if (url.pathname === '/api/v1/runs/run-fixture/result') return route.fulfill({ json: { result: { invoice: {
          invoice_unique_code: null, company_name: null, invoice_collection_type_desc: null,
          invoice_number: '0001', po_number: null, bookkeeping_datetime: null, buyer_name: null,
          attribute_1: null, seller_name: null, invoice_total_amount: 0, invoice_total_tax_amount: null,
          invoice_total_tax_price: null, invoice_date: null, currency: null, is_seal: null,
          invoice_remark: null, batch_code: null, voucher_number: null,
        }, field_evidence: [], anomalies: [] } } })
        if (url.pathname === '/api/v1/documents/doc-fixture/preview') return route.fulfill({ contentType: 'image/png', body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j1ioAAAAASUVORK5CYII=', 'base64') })
        if (url.pathname === '/api/v1/memory/gold/sources') return route.fulfill({ json: { items: goldFixtures ? [
          { document_id: 'doc-current', run_id: 'gold-model-fixture', gold_status: 'unannotated', annotation_count: 0, created_at: '2026-11-26T00:00:00Z' },
          { document_id: 'doc-legacy', run_id: null, gold_status: 'open', annotation_count: 1, created_at: '2026-11-26T00:00:00Z' },
        ] : [], next_offset: null } })
        if (url.pathname === '/api/v1/runs/gold-model-fixture/result') {
          goldModelReads++
          return route.fulfill({ json: { result: { invoice: { invoice_number: 'synthetic-model-draft' } } } })
        }
        if (/\/gold\/doc-(current|legacy)\/source$/.test(url.pathname)) return route.fulfill({ json: { document_id: url.pathname.split('/')[5], page_count: 1, document_checksum: 'c'.repeat(64) } })
        if (/\/gold\/doc-(current|legacy)\/pages\/1$/.test(url.pathname)) return route.fulfill({ contentType: 'image/png', body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j1ioAAAAASUVORK5CYII=', 'base64') })
        if (url.pathname === '/api/v1/memory/gold/doc-legacy') return route.fulfill({ json: { document_id: 'doc-legacy', status: 'open', annotation_count: 1, template_group: 'fixture', versions: { schema_version: '4.0.0', model_version: 'legacy', prompt_version: 'legacy', catalog_version: 'legacy' } } })
        if (url.pathname === '/api/v1/memory/gold/doc-legacy/comparison') return route.fulfill({ json: { document_checksum: 'c'.repeat(64), annotation_checksums: ['a'.repeat(64)], first_fields: {}, disagreements: [] } })
        if (url.pathname === '/api/v1/training/jobs/training-fixture') return route.fulfill({ json: {
          job_id: 'training-fixture', status: 'running', revision: 7,
          dataset_version: 'fixture', model_version: 'fixture', training_run_id: 'fixture',
        } })
        if (['/api/v1/runs', '/api/v1/invoice-batches', '/api/v1/evaluations/jobs', '/api/v1/memory/gold/frozen/groups'].includes(url.pathname)) return route.fulfill({ json: [] })
        if (['/api/v1/memory/admissions', '/api/v1/memory/examples', '/api/v1/memory/conflicts', '/api/v1/memory/audits'].includes(url.pathname)) return route.fulfill({ json: { items: [], next_cursor: null } })
        return route.fulfill({ status: 503, json: { code: 'service_unavailable', message: 'private-upstream-fixture' } })
      }
      const file = url.pathname.startsWith('/assets/')
        ? path.join(buildRoot, path.basename(url.pathname) === url.pathname.slice(8) ? url.pathname : '__invalid__')
        : path.join(buildRoot, 'index.html')
      try {
        const body = await fs.readFile(file)
        const contentType = file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html'
        return route.fulfill({ body, contentType })
      } catch { return route.fulfill({ status: 404 }) }
    })
    await page.goto('https://console.test/#dashboard')
    await page.getByRole('heading', { name: pages[0][1], exact: true }).waitFor()
    const viewports = [
      { width: 375, height: 1000 }, { width: 768, height: 1000 },
      { width: 1024, height: 1000 }, { width: 1440, height: 1000 },
      { width: 812, height: 375 }, { width: 375, height: 812, textScale: '200%' },
      { width: 1440, height: 1000, textScale: '200%' },
    ]
    for (const viewport of viewports) {
      const { width, height, textScale = '100%' } = viewport
      await page.setViewportSize({ width, height })
      await page.evaluate(scale => { document.documentElement.style.fontSize = scale }, textScale)
      for (const theme of ['light', 'dark']) {
        const current = await page.locator('html').getAttribute('data-theme')
        if (current !== theme) await page.getByRole('button', { name: theme === 'dark' ? '切换深色主题' : '切换浅色主题', exact: true }).click()
        for (const [key, title] of pages) {
          await page.evaluate(key => { window.location.hash = key }, key)
          await page.getByRole('heading', { name: title, exact: true }).waitFor()
          await page.waitForTimeout(60)
          const nativeButtons = await page.evaluate(() => [...document.querySelectorAll('button')]
            .filter(button => button.getClientRects().length && getComputedStyle(button).appearance !== 'none')
            .map(button => button.textContent.trim().slice(0, 40)))
          assert.deepEqual(nativeButtons, [], '按钮不得回退到浏览器原生黑白外观')
          if (key === 'dashboard' && width === 1440) {
            const aligned = await page.evaluate(() => Math.abs(document.querySelector('.priority-panel').getBoundingClientRect().top - document.querySelector('.system-panel').getBoundingClientRect().top) < 1)
            assert.equal(aligned, true, '总览左右卡片应顶部对齐')
          }
          if (key === 'dashboard') {
            assert.equal(await page.evaluate(() => Boolean(document.querySelector('.dashboard-workspace').compareDocumentPosition(document.querySelector('.task-launcher')) & Node.DOCUMENT_POSITION_FOLLOWING)), true, '任务入口应在待办之后，DOM与视觉顺序一致')
          }
          if (key === 'audits') {
            assert.equal(await page.getByLabel('资源 ID', { exact: true }).isVisible(), true, '审计筛选无需展开即可操作')
          }
          if (key === 'frozen-gold' && width === 1440 && textScale === '100%') {
            const frozen = await page.evaluate(() => {
              const groups = document.querySelector('.frozen-groups').getBoundingClientRect()
              const detail = document.querySelector('.frozen-detail').getBoundingClientRect()
              return { fullWidth: detail.width > groups.width * 2, separateRow: detail.top >= groups.bottom }
            })
            assert.deepEqual(frozen, { fullWidth: true, separateRow: true })
          }
          const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1)
          if (key !== 'extraction') {
            const expectedSurface = { radius: key === 'dashboard' ? '12px' : '8px', padding: key === 'dashboard' && width > 600 ? '24px' : '16px' }
            const mismatches = await page.locator(`[data-workspace-page="${key}"] .surface`).evaluateAll((elements, expected) => elements.filter(element => element.getClientRects().length).flatMap(element => {
              const style = getComputedStyle(element)
              return style.borderTopLeftRadius !== expected.radius || style.paddingTop !== expected.padding ? [{ radius: style.borderTopLeftRadius, padding: style.paddingTop }] : []
            }), expectedSurface)
            assert.deepEqual(mismatches, [], `${key}面板应与当前Figma的圆角及响应式内边距一致`)
          }
          if (overflow) {
            const elements = await page.evaluate(() => [...document.querySelectorAll('main *')].filter(el => el.getBoundingClientRect().right > innerWidth + 1 && el.getBoundingClientRect().width > 0).slice(0, 8).map(el => `${el.tagName}.${el.className}`))
            overflows.push({ key, theme, width, height, textScale, elements })
          }
          assert.equal(await page.getByText('private-upstream-fixture', { exact: false }).count(), 0)
          results.push({ key, theme, width, height, textScale })
          if (key === 'dashboard' && textScale === '100%' && (width === 1440 || width === 375)) await page.screenshot({ path: path.join(output, `${key}-${theme}-${width}.png`), fullPage: true })
          if (key !== 'extraction' && theme === 'dark' && width === 1440 && textScale === '100%') await page.screenshot({ path: path.join(output, `optimized-${key}.png`), fullPage: true })
        }
      }
    }
    await fs.writeFile(path.join(output, 'browser-report.json'), JSON.stringify({ scenarios: results.length, overflows, errors }, null, 2))
    await page.evaluate(() => { document.documentElement.style.fontSize = '100%' })
    await page.setViewportSize({ width: 1440, height: 1000 })
    governanceFixtures = true
    await page.goto('https://console.test/#examples?mode=expert')
    await page.reload()
    await page.getByRole('heading', { name: '确认正确', exact: true }).waitFor()
    assert.equal(await page.getByRole('heading', { name: '人工纠正', exact: true }).count(), 1)
    assert.equal(await page.locator('.negative-zone article').count(), 1)
    assert.equal(await page.locator('.example-groups > section').count(), 3)
    await page.getByRole('button', { name: '查看buyer_name案例', exact: true }).first().click()
    await page.waitForFunction(() => Boolean(document.querySelector('.example-groups [aria-pressed="true"]')))
    await page.getByText('run-design', { exact: true }).waitFor()
    for (const width of [375, 768, 1440]) {
      await page.setViewportSize({ width, height: 1000 })
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false, '案例三分区与详情不应溢出')
    }
    const detailLayout = await page.evaluate(() => {
      const list = document.querySelector('.list-surface').getBoundingClientRect()
      const detail = document.querySelector('.detail-surface').getBoundingClientRect()
      return { gap: detail.left - list.right, widerDetail: detail.width > list.width }
    })
    assert.equal(Math.round(detailLayout.gap), 16)
    assert.equal(detailLayout.widerDetail, true)
    await page.screenshot({ path: path.join(output, 'optimized-examples-populated.png'), fullPage: true })
    await page.goto('https://console.test/#effectiveness?mode=expert')
    await page.reload()
    await page.getByRole('heading', { name: '记忆收益', exact: true }).waitFor()
    assert.equal(await page.getByRole('heading', { name: '记忆收益', exact: true }).count(), 1)
    assert.equal(await page.getByRole('heading', { name: '命中、参与和收益分别判断', exact: true }).count(), 1)
    assert.equal(await page.getByText('配对证据不足；当前不能得出改善百分比结论。', { exact: false }).count(), 1)
    await page.screenshot({ path: path.join(output, 'optimized-effectiveness-evidence.png'), fullPage: true })
    governanceFixtures = false
    await page.goto('https://console.test/#audits')
    await page.reload()
    await page.getByRole('heading', { name: '审计记录', exact: true }).waitFor()
    await page.keyboard.press('Control+k')
    const search = page.getByRole('searchbox', { name: '检索功能' })
    await search.fill('索引')
    assert.ok(await page.locator('.function-drawer .workspace-navigation a').count() > 0)
    await page.keyboard.press('Escape')
    await page.locator('.function-drawer').waitFor({ state: 'detached' })
    assert.equal(await page.locator('.function-drawer').count(), 0)
    await page.keyboard.press('Control+k')
    await page.getByRole('searchbox', { name: '检索功能' }).fill('indexes')
    await page.keyboard.press('Enter')
    await page.getByRole('heading', { name: '索引治理', exact: true }).waitFor()
    assert.equal(new URL(page.url()).hash.split('?')[0], '#indexes')
    await page.goBack()
    await page.getByRole('heading', { name: '审计记录', exact: true }).waitFor()
    await page.waitForFunction(() => document.activeElement?.tagName === 'H1')
    await page.evaluate(() => { location.hash = 'operations' })
    await page.getByRole('heading', { name: '后台治理操作', exact: true }).waitFor()
    await page.getByRole('button', { name: '训练任务', exact: true }).click()
    await page.getByPlaceholder('输入训练任务 ID').fill('training-fixture')
    await page.getByRole('button', { name: '查询', exact: true }).click()
    await page.getByPlaceholder('填写取消原因').fill('隔离检查')
    await page.getByRole('button', { name: '取消任务', exact: true }).click()
    const dialog = page.getByRole('dialog', { name: '确认治理操作' })
    await dialog.waitFor()
    assert.equal(writes.length, 0)
    await page.keyboard.press('Escape')
    assert.equal(await dialog.isVisible(), false)
    await page.getByRole('button', { name: '取消任务', exact: true }).click()
    await dialog.getByRole('button', { name: '登记取消训练', exact: true }).click()
    await page.waitForFunction(() => !document.querySelector('dialog[open]'))
    assert.equal(writes.length, 1)
    assert.deepEqual(writes[0].body, { reason: '隔离检查' })
    const savedTheme = await page.locator('html').getAttribute('data-theme')
    await page.reload()
    await page.getByRole('heading', { name: '后台治理操作', exact: true }).waitFor()
    assert.equal(await page.locator('html').getAttribute('data-theme'), savedTheme)
    goldFixtures = true
    await page.evaluate(() => { location.hash = 'gold?mode=expert' })
    await page.getByRole('heading', { name: 'Gold 裁决', exact: true }).waitFor()
    await page.getByRole('button').filter({ hasText: 'gold-model-fixture' }).click()
    const goldVersion = page.getByLabel('schema_version', { exact: true })
    assert.equal(await goldVersion.inputValue(), '5.0.0')
    assert.equal(await goldVersion.getAttribute('readonly'), '')
    assert.equal(await page.getByLabel('参考方式', { exact: true }).inputValue(), 'true')
    assert.equal(goldModelReads, 0, '独立核对不得读取本轮模型结果')
    assert.equal(await page.getByText('本次提取值 · AI 辅助草稿：', { exact: true }).count(), 0)
    await page.getByRole('button').filter({ hasText: 'doc-legacy' }).click()
    await page.waitForFunction(() => [...document.querySelectorAll('input')].some(input => input.value === '4.0.0'))
    assert.equal(await goldVersion.inputValue(), '4.0.0')
    assert.equal(writes.length, 1, '只读旧版不能自动修订或保存')
    await page.evaluate(() => { location.hash = 'extraction' })
    await page.getByRole('heading', { name: '发票提取，逐项核对。', exact: true }).waitFor()
    await page.locator('summary').filter({ hasText: '查询与最近任务' }).click()
    await page.getByPlaceholder('run_...').fill('run-fixture')
    await page.getByRole('button', { name: '查询运行', exact: true }).click()
    await page.waitForFunction(() => document.querySelectorAll('.invoice-field').length === 18)
    assert.equal(await page.locator('.all-fields-overview').evaluate(element => element.open), false)
    await page.locator('.all-fields-overview summary').click()
    assert.ok((await page.locator('.invoice-fields').innerText()).includes('0001'))
    const fieldSearch = page.getByRole('searchbox', { name: '检索结果字段' })
    await fieldSearch.fill('invoice_total_amount')
    assert.equal(await page.locator('.invoice-field').count(), 1)
    assert.equal(await page.locator('.invoice-value').innerText(), '0')
    await fieldSearch.fill('')
    await page.getByRole('checkbox', { name: '仅看空值', exact: true }).check()
    assert.equal(await page.locator('.invoice-field').count(), 16)
    await page.getByRole('checkbox', { name: '仅看空值', exact: true }).uncheck()
    assert.equal(await page.locator('.invoice-field').count(), 18)
    const checkboxBox = await page.getByRole('checkbox', { name: '仅看空值', exact: true }).boundingBox()
    assert.equal(checkboxBox.width, 16)
    assert.equal(checkboxBox.height, 16)
    for (const width of [375, 768, 1440]) {
      await page.setViewportSize({ width, height: 1000 })
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false, `已填字段在${width}px不应溢出`)
      if (width === 1440) {
        await page.evaluate(() => scrollTo({ top: 0, behavior: 'instant' }))
        await page.screenshot({ path: path.join(output, 'extraction-fixture-1440.png'), fullPage: true })
      }
    }
    for (const width of [375, 1440]) {
      await page.setViewportSize({ width, height: 1000 })
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%' })
      await fieldSearch.focus()
      await page.waitForTimeout(80)
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false, '已填结果在200%文字下不应溢出')
      const focusVisible = await page.evaluate(() => {
        const field = document.activeElement.getBoundingClientRect()
        const fixedBottom = [...document.querySelectorAll('.global-header, .section-navigation')].reduce((bottom, el) =>
          ['sticky','fixed'].includes(getComputedStyle(el).position) ? Math.max(bottom,el.getBoundingClientRect().bottom) : bottom, 0)
        return field.top >= fixedBottom - 1
      })
      assert.equal(focusVisible, true, '放大文字后焦点不应被顶部导航遮挡')
    }
    await page.evaluate(() => { document.documentElement.style.fontSize = '100%' })
    processingFixture = true
    await page.getByRole('button', { name: '查询运行', exact: true }).click()
    await page.waitForTimeout(150)
    const readsBeforeLeaving = runReads
    await page.evaluate(() => { location.hash = 'audits' })
    await page.getByRole('heading', { name: '审计记录', exact: true }).waitFor()
    await page.waitForTimeout(1400)
    assert.equal(runReads, readsBeforeLeaving, '离开提取页后不应继续轮询')
    processingFixture = false
    await page.evaluate(() => { location.hash = 'extraction' })
    await page.waitForFunction(() => document.querySelectorAll('.invoice-field').length === 18)
    assert.ok(runReads > readsBeforeLeaving, '返回提取页后应恢复读取')
    assert.equal(errors.length, 0, JSON.stringify(errors))
    await fs.writeFile(path.join(output, 'browser-report.json'), JSON.stringify({ scenarios: results.length, overflows, errors, isolatedWrites: writes.length }, null, 2))
    console.log(JSON.stringify({ scenarios: results.length, overflows, errors, isolatedWrites: writes.length }))
    assert.equal(overflows.length, 0, JSON.stringify(overflows))
  } catch (error) {
    if (currentPage) {
      await currentPage.screenshot({ path: path.join(output, 'browser-failure.png'), fullPage: true })
      console.log(JSON.stringify({ errors, writes, openDialogs: await currentPage.locator('dialog[open]').allTextContents() }))
    }
    throw error
  } finally { await browser.close() }
}
main().catch(error => { console.error(error); process.exitCode = 1 })
