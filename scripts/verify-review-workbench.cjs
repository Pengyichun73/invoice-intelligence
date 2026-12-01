/* 仅使用合成任务和图片；所有业务API被隔离。 */
const { chromium } = require(process.argv[2]);
const assert = require('node:assert/strict');

(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    let writes = 0;
    await page.route('**/api/v1/**', route => {
      if (route.request().method() !== 'GET') writes++;
      return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
    });
    await page.goto('http://127.0.0.1:15173/');
    await page.waitForLoadState('networkidle');
    await page.evaluate(async () => {
      const { createApp } = await import('/node_modules/.vite/deps/vue.js');
      const { invoiceApi } = await import('/src/api/invoice.js');
      const { INVOICE_FIELDS } = await import('/src/api/client.js');
      const { default: Workbench } = await import('/src/views/ExtractionWorkbench.vue');
      const canvas = document.createElement('canvas');
      canvas.width = 1000; canvas.height = 1400;
      const context = canvas.getContext('2d');
      context.fillStyle = 'white'; context.fillRect(0, 0, 1000, 1400);
      context.fillStyle = '#222'; context.font = '32px sans-serif';
      context.fillText('SYNTHETIC INVOICE', 80, 100);
      context.fillText('Currency', 80, 280); context.fillText('CNY', 400, 280);
      context.fillText('Accounting date', 80, 400); context.fillText('2026-10-17', 400, 400);
      const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
      const binding = {
        evidence_id: 'synthetic-currency', page_number: 1, image_reference: 'synthetic-page',
        observed_label: '币种', normalized_label: '币种', candidate_field_paths: ['currency'],
        bounding_box: [80, 245, 250, 285], current_value_box: [400, 245, 510, 285],
        current_value_text: 'CNY', association_verified: true,
        binding_decision: { status: 'accepted', selected_canonical_field_path: 'currency',
          top1_score: .9, score_margin: .3, reason_codes: ['field_binding.accepted'] },
        review_ocr_boxes: [{ reference_id: 'currency-value', text: 'CNY', bounding_box: [400, 245, 510, 285] }],
      };
      const task = { review_id: 'synthetic-review', run_id: 'synthetic-run', status: 'pending_review',
        revision: 1, page_quality: [{ page_number: 1, width: 1000, height: 1400 }],
        current_evidence_reviews: [{ field_path: 'currency', outcome: 'selected',
          applied: false, application_reason: 'shadow_only' }],
        current_invoice: Object.fromEntries(Object.keys(INVOICE_FIELDS).map(path => [path, path === 'currency' ? null : 'SYNTHETIC'])),
        request: { fields: Object.keys(INVOICE_FIELDS).map(field_path => ({ field_path,
          current_value: field_path === 'currency' ? null : 'SYNTHETIC',
          reasons: ['请核对保存的来源'], triggered_rules: ['current_field_association'] })),
          field_bindings: [binding], evidence_sources: [] } };
      window.syntheticTask = task;
      invoiceApi.health = async () => ({});
      invoiceApi.recentRuns = async () => ({ items: [] });
      invoiceApi.run = async () => ({ run_id: 'synthetic-run', document_id: 'synthetic-document', status: 'pending_review' });
      invoiceApi.review = async () => task;
      invoiceApi.documentPreview = async () => blob;
      invoiceApi.claimReview = async () => ({ task: { ...task, status: 'claimed', revision: 2,
        lease_expires_at: '2099-01-01T00:00:00Z' }, lease_token: 'a'.repeat(64) });
      sessionStorage.removeItem('invoice-intelligence-pending-extract');
      sessionStorage.setItem('invoice-intelligence-recent-run-id', 'synthetic-run');
      document.getElementById('app').style.display = 'none';
      const mount = document.createElement('main'); mount.className = 'page-container';
      document.body.append(mount);
      window.syntheticWorkbench = createApp(Workbench); window.syntheticWorkbench.mount(mount);
    });
    await page.locator('.original-preview-image').waitFor();
    await page.getByRole('button', { name: '领取审核任务', exact: true }).click();
    const firstField = page.locator('.review-zone > article.review-item').first();
    await firstField.scrollIntoViewIfNeeded();
    const firstBounds = await firstField.boundingBox();
    const imageBounds = await page.locator('.original-preview').boundingBox();
    assert.ok(imageBounds.y < firstBounds.y + firstBounds.height && imageBounds.y + imageBounds.height > firstBounds.y,
      '首个人工审核项必须与原件预览同时可见');
    const field = page.locator('.review-zone > article.review-item').filter({ has: page.locator('header strong', { hasText: /^币种$/ }) });
    await field.getByText('复核建议仅供观察', { exact: true }).waitFor();
    await field.getByRole('button', { name: '定位当前字段值框', exact: true }).click();
    await page.waitForFunction(() => document.querySelector('.original-preview [style*="absolute"]'));
    await page.evaluate(() => window.scrollTo(0, 1500));
    await page.waitForFunction(() => Math.abs(document.querySelector('.original-preview').getBoundingClientRect().top - 84) < 2);
    await page.screenshot({ path: '.data/run/review-workbench-desktop.png' });
    await field.getByRole('button', { name: '选择标签与值框', exact: true }).click();
    const editor = page.locator('.review-binding-observations[open] .binding');
    await editor.locator('select').selectOption('currency');
    const boxes = editor.locator('.ocr-context details').filter({ hasText: '当前范围 OCR 框' });
    await boxes.locator('summary').click();
    await boxes.getByRole('radio').check();
    assert.equal(await boxes.getByRole('radio').isChecked(), true);
    await editor.getByRole('button', { name: '填入人工修正草稿', exact: true }).click();
    assert.equal(await field.locator('.review-controls > select').inputValue(), 'correct');
    assert.equal(await field.getByLabel('修正值', { exact: true }).inputValue(), 'CNY');
    assert.equal(await boxes.getByRole('radio').isChecked(), true);
    assert.ok((await field.getByLabel('修正值', { exact: true }).boundingBox()).width > 200);
    await page.setViewportSize({ width: 1100, height: 900 });
    await page.waitForFunction(() => {
      const image = document.querySelector('.original-preview-image');
      const box = document.querySelector('.original-preview [style*="absolute"]');
      return box && Math.abs(parseFloat(box.style.width) - image.clientWidth * .11) < 2;
    });
    await page.setViewportSize({ width: 390, height: 844 });
    await field.locator('.review-controls > select').focus();
    await field.getByLabel('修正值', { exact: true }).scrollIntoViewIfNeeded();
    assert.ok((await field.getByLabel('修正值', { exact: true }).boundingBox()).width > 200);
    await page.screenshot({ path: '.data/run/review-workbench-mobile.png' });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false);
    assert.equal(await boxes.getByRole('radio').isChecked(), true);
    await page.evaluate(async () => {
      window.syntheticWorkbench.unmount();
      const { createApp, h } = await import('/node_modules/.vite/deps/vue.js');
      const { default: BatchReview } = await import('/src/components/BatchReviewDialog.vue');
      const mount = document.createElement('main'); mount.className = 'page-container';
      document.body.append(mount);
      window.syntheticBatch = createApp({ render: () => h(BatchReview, {
        open: true, embedded: true, runId: 'synthetic-run', taskSnapshot: window.syntheticTask,
      }) });
      window.syntheticBatch.mount(mount);
    });
    const batchEntry = page.locator('.review-binding-entry');
    await page.locator('.review-field-evidence').getByText('复核建议仅供观察', { exact: true }).waitFor();
    await batchEntry.click();
    await page.locator('.batch-binding-review[open] .batch-binding-row[open] select').waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false);
    assert.equal(writes, 0);
    assert.deepEqual(errors, []);
    console.log('合成任务：单张原图跟随、字段入口、选框定位、响应式映射、输入保留、移动端零溢出、零业务写入通过');
  } finally { await browser.close(); }
})().catch(error => { console.error(error.stack); process.exitCode = 1; });
