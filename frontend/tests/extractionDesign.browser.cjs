const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')

const root = path.resolve(__dirname, '../..')
const buildRoot = path.resolve(process.env.FRONTEND_TEST_DIST || path.join(root, '.stitch/implementation-preview'))
const output = path.resolve(process.env.FRONTEND_TEST_OUTPUT || path.join(root, '.stitch/implementation-checks'))
const fields = [
  'invoice_unique_code', 'company_name', 'invoice_collection_type_desc', 'invoice_number',
  'po_number', 'bookkeeping_datetime', 'buyer_name', 'attribute_1', 'seller_name',
  'invoice_total_amount', 'invoice_total_tax_amount', 'invoice_total_tax_price', 'invoice_date',
  'currency', 'is_seal', 'invoice_remark', 'batch_code', 'voucher_number',
]
const invoice = { ...Object.fromEntries(fields.map(field => [field, null])), invoice_number: 'INV-DEMO-001', invoice_total_amount: 0 }
const binding = {
  evidence_id: 'design-label', observed_label: '发票号', page_number: 1,
  bounding_box: [10, 10, 90, 30], current_value_box: [100, 10, 230, 30],
  candidate_field_paths: ['invoice_number'], role_conflicts: [],
  binding_decision: { status: 'review_required', selected_canonical_field_path: 'invoice_number', requires_review: true },
}

function reviewTask(state, claimed = false) {
  return {
    review_id: 'review-design', run_id: 'run-design', revision: claimed ? 2 : 1,
    request_version: 1, priority: 0, status: state === 'readonly' || claimed ? 'claimed' : 'pending_review',
    assigned_reviewer_id: claimed ? 'synthetic-reviewer' : state === 'readonly' ? 'synthetic-other' : null,
    lease_expires_at: new Date(Date.now() + 3600000).toISOString(), can_resume: false,
    current_invoice: invoice, page_quality: [{ page_number: 1, width: 800, height: 1000 }],
    request: {
      fields: [
        { field_path: 'invoice_number', current_value: invoice.invoice_number, reasons: ['synthetic ambiguity'] },
        { field_path: 'currency', current_value: null, reasons: ['synthetic missing value'] },
      ],
      field_bindings: [binding], evidence_sources: [],
    },
  }
}

async function main() {
  await fs.mkdir(output, { recursive: true })
  const browser = await chromium.launch({ headless: true, executablePath: process.env.BROWSER_EXECUTABLE })
  const errors = [], writes = [], scenarios = []
  try {
    const fixtureContext = await browser.newContext()
    const fixturePage = await fixtureContext.newPage()
    const preview = await fixturePage.evaluate(() => {
      const canvas = document.createElement('canvas')
      canvas.width = 800
      canvas.height = 1000
      const context = canvas.getContext('2d')
      context.fillStyle = '#f3f6f6'
      context.fillRect(0, 0, 800, 1000)
      context.fillStyle = '#25343b'
      context.font = '28px sans-serif'
      context.fillText('INVOICE · SYNTHETIC PREVIEW', 40, 90)
      context.font = '20px sans-serif'
      context.fillText('INV-DEMO-001', 100, 30)
      context.fillText('Example Buyer / Example Seller', 40, 180)
      context.fillText('Amount: 0.00', 40, 300)
      context.fillText('Currency: not reported', 40, 360)
      context.fillText('Synthetic data for layout verification only', 40, 900)
      return canvas.toDataURL('image/png').split(',')[1]
    })
    await fs.writeFile(path.join(output, 'synthetic-invoice.png'), Buffer.from(preview, 'base64'))
    await fixtureContext.close()
    for (const state of ['empty', 'selected', 'recovering', 'processing', 'failed', 'review', 'readonly', 'completed']) {
      for (const theme of ['dark', 'light']) {
        for (const width of [1440, 1024, 390]) {
          const context = await browser.newContext({ viewport: { width, height: 1000 }, reducedMotion: 'reduce' })
          await context.addInitScript(({ theme, state }) => {
            localStorage.setItem('invoice-intelligence-theme', theme)
            if (state === 'recovering') sessionStorage.setItem('invoice-intelligence-pending-extract', JSON.stringify({ documentId: 'doc-design', idempotencyKey: 'synthetic-existing-request' }))
          }, { theme, state })
          const page = await context.newPage()
          page.on('pageerror', error => errors.push(error.message))
          await context.route('**/*', async route => {
            const url = new URL(route.request().url())
            if (url.hostname !== 'extraction-design.test') return route.abort()
            if (url.pathname.startsWith('/api/')) {
              if (route.request().method() !== 'GET') {
                writes.push(url.pathname)
                if (url.pathname === '/api/v1/reviews/review-design/claim') {
                  return route.fulfill({ json: { task: reviewTask(state, true), lease_token: 'd'.repeat(64) } })
                }
                return route.fulfill({ status: 409, json: { code: 'conflict', message: 'Isolated write blocked' } })
              }
              if (url.pathname === '/api/v1/health') return route.fulfill({ json: { status: 'ok' } })
              if (url.pathname === '/api/v1/runs') return route.fulfill({ json: [] })
              if (url.pathname === '/api/v1/runs/run-design') return route.fulfill({ json: {
                run_id: 'run-design', document_id: 'doc-design',
                status: ['review', 'readonly'].includes(state) ? 'pending_review' : state,
                failure_message: state === 'failed' ? '合成失败状态，请重新读取。' : null,
              } })
              if (url.pathname === '/api/v1/reviews/run-design') return route.fulfill({ json: reviewTask(state) })
              if (url.pathname === '/api/v1/runs/run-design/result') return route.fulfill({ json: { result: {
                invoice, field_evidence: [], field_binding_evidence: [binding], anomalies: [],
                page_quality: [{ page_number: 1, width: 800, height: 1000 }],
              } } })
              if (url.pathname === '/api/v1/documents/doc-design/preview') {
                return route.fulfill({ contentType: 'image/png', body: await fs.readFile(path.join(output, 'synthetic-invoice.png')) })
              }
              return route.fulfill({ status: 503, json: { code: 'service_unavailable', message: 'Isolated dependency unavailable' } })
            }
            const file = url.pathname.startsWith('/assets/') ? path.resolve(buildRoot, '.' + url.pathname) : path.join(buildRoot, 'index.html')
            if (!file.startsWith(buildRoot + path.sep)) return route.abort()
            const contentType = file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html'
            try { return route.fulfill({ contentType, body: await fs.readFile(file) }) }
            catch { return route.fulfill({ status: 404 }) }
          })
          const reference = ['empty', 'selected', 'recovering'].includes(state) ? '' : '&runId=run-design'
          await page.goto(`https://extraction-design.test/#extraction?mode=expert${reference}`, { waitUntil: 'networkidle' })
          await page.getByRole('heading', { name: '发票提取，逐项核对。', exact: true }).waitFor()
          if (await page.locator('html').getAttribute('data-theme') !== theme) {
            await page.getByRole('button', { name: theme === 'dark' ? '切换深色主题' : '切换浅色主题', exact: true }).click()
          }
          await page.locator('.stage-cell').first().waitFor()
          const selectedName = '合成发票_'.repeat(20) + '.png'
          if (state === 'selected') {
            await page.locator('input[type="file"]').setInputFiles({ name: selectedName, mimeType: 'image/png', buffer: Buffer.from(preview, 'base64') })
            await page.getByText(selectedName, { exact: true }).waitFor()
          }
          if (['review', 'readonly', 'completed'].includes(state)) await page.locator('.complete-results .invoice-field').first().waitFor()
          if (theme === 'dark' && width !== 1024) {
            await page.evaluate(() => window.scrollTo({ top: 0, left: 0, behavior: 'instant' }))
            await page.waitForFunction(() => window.scrollY === 0)
            await page.screenshot({ path: path.join(output, `${state}-${width}.png`), fullPage: true })
          }
          assert.equal(await page.locator('.stage-cell').count(), 4)
          if (state === 'empty') {
            assert.equal(await page.getByRole('button', { name: '开始提取', exact: true }).isDisabled(), true)
            assert.equal(await page.locator('.stage-cell').filter({ hasText: '未开始' }).count(), 4)
          }
          if (state === 'selected') {
            assert.equal(await page.getByRole('button', { name: '开始提取', exact: true }).isEnabled(), true)
            await page.getByRole('button', { name: '移除文件', exact: true }).click()
            assert.equal(await page.getByRole('button', { name: '开始提取', exact: true }).isDisabled(), true)
            assert.equal(await page.locator('.original-preview-image').count(), 0)
          }
          if (state === 'recovering') {
            assert.equal(await page.locator('.document-actions .secondary-btn').isDisabled(), true)
            assert.equal(await page.getByRole('button', { name: '继续提取请求', exact: true }).isEnabled(), true)
            const pending = await page.evaluate(() => JSON.parse(sessionStorage.getItem('invoice-intelligence-pending-extract')))
            assert.equal(pending.idempotencyKey, 'synthetic-existing-request')
            await page.locator('.document-toolbar').evaluate(element => {
              const transfer = new DataTransfer()
              transfer.items.add(new File(['synthetic'], 'blocked.png', { type: 'image/png' }))
              element.dispatchEvent(new DragEvent('drop', { dataTransfer: transfer, bubbles: true, cancelable: true }))
            })
            assert.equal(await page.getByText('待确认的提取请求', { exact: true }).isVisible(), true)
          }
          await page.locator('.document-history > summary').click()
          assert.equal(await page.getByRole('textbox', { name: '按 run_id 查询', exact: true }).isVisible(), true)
          await page.locator('.document-history > summary').click()
          if (state === 'processing') await page.getByText('正在读取发票内容', { exact: true }).waitFor()
          if (state === 'failed') {
            await page.getByText('本次提取未完成', { exact: true }).waitFor()
            await page.getByRole('button', { name: '重新读取状态', exact: true }).click()
          }
          if (['review', 'readonly', 'completed'].includes(state)) {
            await page.locator('.complete-results .invoice-field').first().waitFor()
            assert.equal(await page.locator('.complete-results .invoice-field').count(), 18)
            assert.match(await page.locator('.complete-results .invoice-field').filter({ hasText: 'invoice_total_amount' }).innerText(), /0/)
            assert.match(await page.locator('.complete-results .invoice-field').filter({ hasText: 'currency' }).innerText(), /空值待确认/)
            await page.getByRole('button', { name: '定位发票号原件证据', exact: true }).click()
            await page.getByRole('button', { name: '清除定位', exact: true }).waitFor()
            await page.getByRole('button', { name: '清除定位', exact: true }).click()
            assert.equal(await page.locator('.invoice-field-active').count(), 0)
          }
          if (['review', 'readonly'].includes(state)) {
            assert.equal(await page.locator('#review-field-invoice_number-action').inputValue(), '')
            assert.equal(await page.getByRole('button', { name: '提交审核', exact: true }).isDisabled(), true)
            if (state === 'review' && width === 1440 && theme === 'dark') {
              await page.getByRole('button', { name: '领取审核任务', exact: true }).click()
              await page.locator('#review-field-invoice_number-action').selectOption('confirm_correct')
              await page.locator('#review-field-currency-action').selectOption('confirm_correct')
              assert.match(await page.locator('.review-decision-count').innerText(), /2 \/ 2/)
              await page.getByRole('button', { name: '提交审核', exact: true }).click()
              await page.getByRole('dialog').waitFor()
              assert.equal(writes.filter(value => value.endsWith('/submit')).length, 0)
              await page.keyboard.press('Escape')
              await page.getByRole('dialog').waitFor({ state: 'hidden' })
            }
          }
          await page.evaluate(() => { document.documentElement.style.scrollBehavior = 'auto'; window.scrollTo(0, 0) })
          await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
          const geometry = await page.evaluate(() => {
            const original = document.querySelector('.original-preview').getBoundingClientRect()
            const target = document.querySelector('.review-surface, .result-surface, .complete-results').getBoundingClientRect()
            const results = document.querySelector('.complete-results')?.getBoundingClientRect()
            const review = document.querySelector('.review-surface')?.getBoundingClientRect()
            const submit = document.querySelector('.review-submit-toolbar')?.getBoundingClientRect()
            const lastField = [...document.querySelectorAll('.review-zone > .review-item')].at(-1)?.getBoundingClientRect()
            const originalRow = getComputedStyle(document.querySelector('.original-preview')).gridRowStart
            const targetRow = getComputedStyle(document.querySelector('.review-surface, .result-surface, .complete-results')).gridRowStart
            const upload = document.querySelector('.upload-surface').getBoundingClientRect()
            const panel = getComputedStyle(document.querySelector('.original-preview'))
            return {
              overflow: document.documentElement.scrollWidth > innerWidth + 1,
              sideBySide: original.right <= target.left + 1 && originalRow === targetRow,
              stacked: original.bottom <= target.top + 1,
              reviewBeforeResults: !review || !results || review.bottom <= results.top + 1,
              submitOutsideFields: !submit || !lastField || submit.top >= lastField.bottom,
              previewPosition: getComputedStyle(document.querySelector('.original-preview')).position,
              previewShare: original.width / (original.width + target.width),
              panelPadding: panel.paddingLeft,
              panelRadius: panel.borderTopLeftRadius,
              uploadHeight: upload.height,
            }
          })
          assert.equal(geometry.overflow, false, `${state}/${theme}/${width}: horizontal overflow`)
          assert.equal(width === 1440 ? geometry.sideBySide : geometry.stacked, true, `${state}/${theme}/${width}: panel layout ${JSON.stringify(geometry)}`)
          assert.equal(geometry.reviewBeforeResults, true)
          assert.equal(geometry.submitOutsideFields, true, '提交操作区不得覆盖字段表单')
          if (width === 1440) {
            assert.ok(Math.abs(geometry.previewShare - 552 / 1128) < 0.005, `原件和审核列应遵循 Figma 比例：${geometry.previewShare}`)
            assert.equal(geometry.panelPadding, '16px')
            assert.equal(geometry.panelRadius, '8px')
            if (!['selected', 'recovering'].includes(state)) assert.ok(geometry.uploadHeight <= 160, `文件栏应保持紧凑：${geometry.uploadHeight}`)
          }
          if (width < 1440) assert.equal(geometry.previewPosition, 'static')
          scenarios.push({ state, theme, width })
          await context.close()
        }
      }
    }
    assert.deepEqual(errors, [])
    assert.deepEqual(writes, ['/api/v1/reviews/review-design/claim'])
    const report = { passed: true, scenarios, pageErrors: errors, interceptedWrites: writes, servicesStarted: false }
    await fs.writeFile(path.join(output, 'report.json'), JSON.stringify(report, null, 2), 'utf8')
    console.log(JSON.stringify({ passed: true, scenarios: scenarios.length, pageErrors: errors.length, interceptedWrites: writes.length, servicesStarted: false }))
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
