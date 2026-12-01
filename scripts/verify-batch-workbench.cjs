/* 合成票据页面验收；所有发票写请求均拦截，禁止修改真实业务事实。 */
const { chromium } = require(process.argv[2]);
const fs = require('node:fs');
const assert = require('node:assert/strict');

(async () => {
  const { INVOICE_FIELDS } = await import('../frontend/src/api/client.js');
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const context = await browser.newContext({ viewport: { width: 1560, height: 1100 } });
    const asset = await context.newPage();
    await asset.setViewportSize({ width: 1000, height: 700 });
    await asset.setContent('<html><body style="margin:0;padding:60px;font:22px Arial;color:#172b30;background:white;box-sizing:border-box"><h1 style="font-size:34px">SYNTHETIC INVOICE</h1><p>Invoice No: 00001234</p><hr><table style="width:100%;border-collapse:collapse" border="1" cellpadding="22"><tr><td>Collection method</td><td>EMAIL</td></tr><tr><td>Buyer</td><td>Sample Buyer Company</td></tr><tr><td>Seller</td><td>Sample Seller Company</td></tr><tr><td>Total</td><td>100.00</td></tr></table></body></html>');
    const png = await asset.screenshot();
    await asset.close();
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message.slice(0, 180)));
    await page.goto('http://127.0.0.1:15173/');
    const login = page.getByRole('button', { name: /登录/ });
    if (await login.count()) await login.first().click();
    await page.waitForSelector('#username');
    await page.locator('#username').fill('admin');
    await page.locator('#password').fill(fs.readFileSync('secrets/acceptance_admin_password.txt', 'utf8').trim());
    await page.locator('#kc-login').click();
    await page.waitForURL('http://127.0.0.1:15173/**');
    const invoice = Object.fromEntries(Object.keys(INVOICE_FIELDS).map(path => [path, null]));
    Object.assign(invoice, { invoice_number: '00001234', invoice_collection_type_desc: 'EMAIL', invoice_total_tax_price: '100.00' });
    const binding = { evidence_id: 'synthetic-evidence', observed_label: '采集方式', normalized_label: '采集方式',
      page_number: 1, bounding_box: [60, 180, 300, 230], current_value_text: 'EMAIL', current_value_box: [500, 180, 700, 230],
      association_verified: true, current_value_unique: true, local_region_verified: true,
      candidate_field_paths: ['invoice_collection_type_desc'], association_candidates: [],
      binding_decision: { status: 'accepted', selected_canonical_field_path: 'invoice_collection_type_desc', top1_score: .97, top2_score: .5, score_margin: .47, reason_codes: [] } };
    const task = { review_id: 'synthetic-review-1', revision: 2, status: 'pending_review', can_resume: true,
      current_invoice: invoice, request: { fields: [{ field_path: 'invoice_collection_type_desc', current_value: 'EMAIL', reasons: Array.from({ length: 8 }, (_, index) => `需要人工核对 ${index + 1}：${'隔离测试原因说明。'.repeat(12)}`) }], field_bindings: [binding], evidence_sources: Array.from({ length: 12 }, (_, index) => ({ field_path: 'invoice_collection_type_desc', source_id: `synthetic-source-${index}`, page_number: 1, bounding_box: [500, 180, 700, 230], candidate_values: [`synthetic-candidate-${index}`] })) } };
    const batch = { batch_id: 'synthetic-batch', revision: 3, status: 'pending_review', files: [
      { file_id: 'synthetic-file', ordinal: 1, filename: 'synthetic.pdf', status: 'proposed', page_count: 2, revision: 2,
        groups: [{ regions: [{ page_number: 1, left: 0, top: 0, right: 1, bottom: 1 }] }] }],
      items: [1, 2, 3].map(index => ({ item_id: `synthetic-item-${index}`, ordinal: index, file_id: 'synthetic-file', document_id: `synthetic-doc-${index}`, run_id: `synthetic-run-${index}`, regions: [{ page_number: 1, left: 0, top: 0, right: 1, bottom: 1 }], derived_pages: [{ width: 1000, height: 700 }] })) };
    let mutations = 0;
    const failedBatch = { batch_id: 'synthetic-failed', revision: 4, status: 'failed', items: [], files: [1, 2, 3, 4, 5].map(index => ({
      file_id: `synthetic-failed-${index}`, document_id: `synthetic-failed-doc-${index}`, ordinal: index,
      filename: `synthetic-${index}.png`, status: index === 1 ? 'failed' : 'queued', revision: 1,
      page_count: null, groups: [], error_code: index === 1 ? 'ValidationError' : null,
    })) };
    let recoveryWrites = 0;
    let boundaryWrites = 0;
    const previewRequests = new Map();
    let requestedLease = null;
    const runs = new Map([1, 2, 3].map(index => [`synthetic-run-${index}`, { run_id: `synthetic-run-${index}`, document_id: `synthetic-doc-${index}`, status: index === 1 ? 'pending_review' : 'completed' }]));
    await page.route('**/api/v1/**', async route => {
      const request = route.request();
      const url = new URL(request.url());
      const path = url.pathname;
      const json = value => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(value) });
      if (path.includes('/synthetic') && /\/pages\/\d+$|\/preview$/.test(path)) {
        previewRequests.set(path, (previewRequests.get(path) || 0) + 1);
        return route.fulfill({ status: 200, contentType: 'image/png', body: png });
      }
      if (path === '/api/v1/invoice-batches' && request.method() === 'GET') return json([batch, failedBatch].map(item => ({ ...item, created_at: new Date().toISOString() })));
      if (path === '/api/v1/invoice-batches/synthetic-failed') return json(failedBatch);
      if (path === '/api/v1/invoice-batches/synthetic-failed/manual-boundaries') {
        assert.equal(request.postDataJSON().expected_revision, 4);
        recoveryWrites++;
        failedBatch.status = 'needs_boundary_review'; failedBatch.revision++;
        failedBatch.files.forEach((file, index) => { file.status = 'needs_review'; file.page_count = index === 0 ? 2 : 1; file.revision++; });
        return json(failedBatch);
      }
      if (path === '/api/v1/invoice-batches/synthetic-failed/files/synthetic-failed-1/confirm') {
        boundaryWrites++;
        const body = request.postDataJSON();
        assert.equal(body.expected_revision, 2);
        assert.equal(body.groups.length, 2);
        assert.equal(body.groups[0].regions.length, 2);
        assert.deepEqual(body.groups[0].regions.map(region => region.page_number), [1, 2]);
        assert.deepEqual(Object.keys(body.groups[0].regions[0]).sort(), ['bottom', 'left', 'page_number', 'right', 'top']);
        if (boundaryWrites === 1) return route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ detail: 'service_unavailable' }) });
        Object.assign(failedBatch.files[0], { status: 'proposed', revision: 3, groups: body.groups });
        failedBatch.revision++;
        return json(failedBatch);
      }
      if (path === '/api/v1/invoice-batches/synthetic-batch') return json(batch);
      if (path.match(/^\/api\/v1\/runs\/synthetic-run-\d$/)) return json(runs.get(path.split('/').at(-1)));
      if (path.match(/^\/api\/v1\/runs\/synthetic-run-\d\/result$/)) return json({ run_id: path.split('/')[4], result: { invoice, field_binding_evidence: [binding], field_evidence: [] } });
      if (path === '/api/v1/reviews/synthetic-run-1') return json(task);
      if (path === '/api/v1/reviews/synthetic-review-1/claim') {
        mutations++; requestedLease = request.postDataJSON().lease_seconds;
        Object.assign(task, { status: 'claimed', revision: 3, lease_expires_at: new Date(Date.now() + 3600000).toISOString() });
        return json({ task, lease_token: 'a'.repeat(64) });
      }
      if (path === '/api/v1/reviews/synthetic-review-1/submit') {
        mutations++;
        const correction = request.postDataJSON().correction;
        assert.equal(correction.fields.length, 1);
        assert.equal(correction.field_bindings.length, 0);
        task.status = 'submitted';
        runs.get('synthetic-run-1').status = 'completed';
        return json({ task, run: runs.get('synthetic-run-1') });
      }
      if (path === '/api/v1/memory/admissions' && url.searchParams.get('run_id')?.startsWith('synthetic')) return json({ items: [], next_cursor: null });
      if (request.method() !== 'GET') { errors.push('unexpected_write'); return route.abort(); }
      return route.continue();
    });
    await page.getByRole('button', { name: '发票提取', exact: true }).click();
    await page.getByRole('button', { name: '多张发票', exact: true }).click();
    await page.locator('.recent-ids button').filter({ hasText: 'synthetic-failed' }).click();
    await page.getByRole('button', { name: '转人工边界确认', exact: true }).click();
    await page.getByRole('button', { name: '确认票据边界', exact: true }).first().waitFor();
    assert.equal(await page.getByRole('button', { name: '确认票据边界', exact: true }).count(), 5);
    assert.equal(recoveryWrites, 1);
    assert.equal(failedBatch.files[0].error_code, 'ValidationError');
    assert.equal(await page.getByRole('button', { name: '提交提取', exact: true }).isDisabled(), true);
    const boundaryDialog = page.getByRole('dialog', { name: '发票边界核对', exact: true });
    const drawBoundary = async (left, top, right, bottom) => {
      await boundaryDialog.locator('.batch-page-canvas img').waitFor();
      await page.waitForFunction(() => document.querySelector('.batch-page-canvas img')?.naturalWidth > 0);
      const box = await boundaryDialog.locator('.batch-page-canvas').boundingBox();
      await page.mouse.move(box.x + box.width * left, box.y + box.height * top);
      await page.mouse.down();
      await page.mouse.move(box.x + box.width * right, box.y + box.height * bottom, { steps: 6 });
      await page.mouse.up();
    };
    await page.getByRole('button', { name: '确认票据边界', exact: true }).nth(0).click();
    await drawBoundary(.05, .05, .45, .95);
    await drawBoundary(.55, .05, .95, .95);
    assert.equal(await boundaryDialog.locator('.boundary-ticket-record').count(), 2);
    assert.equal(await boundaryDialog.locator('.batch-region').nth(1).innerText(), '文件1 · 票据2 · 框2');
    await boundaryDialog.getByRole('button', { name: '关闭并保留草稿', exact: true }).click();
    await page.getByRole('button', { name: '确认票据边界', exact: true }).nth(1).click();
    assert.equal(await boundaryDialog.locator('.boundary-region-record').count(), 0);
    await drawBoundary(.1, .1, .9, .9);
    assert.equal(await boundaryDialog.locator('.boundary-region-record').count(), 1);
    await boundaryDialog.getByRole('button', { name: '关闭并保留草稿', exact: true }).click();
    await page.getByRole('button', { name: '确认票据边界', exact: true }).nth(0).click();
    assert.equal(await boundaryDialog.locator('.boundary-region-record').count(), 2);
    await boundaryDialog.getByRole('button', { name: '第 2 页', exact: true }).click();
    await boundaryDialog.getByRole('button', { name: '追加同一票据', exact: true }).click();
    await drawBoundary(.05, .05, .95, .95);
    assert.equal(await boundaryDialog.locator('.boundary-ticket-record').count(), 2);
    assert.equal(await boundaryDialog.locator('.boundary-region-record').count(), 3);
    await boundaryDialog.getByRole('button', { name: '确认当前文件边界', exact: true }).click();
    await boundaryDialog.locator('.alert.error').waitFor();
    assert.equal(await boundaryDialog.locator('.boundary-region-record').count(), 3);
    await page.screenshot({ path: '.data/run/batch-boundary-editor-desktop-20261013.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.screenshot({ path: '.data/run/batch-boundary-editor-mobile-20261013.png', fullPage: true });
    await page.setViewportSize({ width: 1560, height: 1100 });
    await boundaryDialog.getByRole('button', { name: '确认当前文件边界', exact: true }).click();
    await boundaryDialog.waitFor({ state: 'hidden' });
    assert.equal(failedBatch.files[1].groups.length, 0);
    await page.getByRole('button', { name: '确认票据边界', exact: true }).nth(0).click();
    assert.equal(await boundaryDialog.locator('.boundary-region-record').count(), 1);
    await boundaryDialog.getByRole('button', { name: '关闭并保留草稿', exact: true }).click();
    await page.locator('.recent-ids button').filter({ hasText: 'synthetic-batch' }).click();
    await page.locator('.batch-ticket').first().waitFor();
    await page.locator('.child-page-canvas img').waitFor();
    const childPreviewPath = '/api/v1/invoice-batches/synthetic-batch/items/synthetic-item-1/pages/1';
    const initialPreviewUrl = await page.locator('.child-page-canvas img').getAttribute('src');
    for (let cycle = 0; cycle < 2; cycle++) {
      await page.waitForResponse(response => new URL(response.url()).pathname === '/api/v1/invoice-batches/synthetic-batch' && response.request().method() === 'GET');
    }
    assert.equal(previewRequests.get(childPreviewPath), 1);
    assert.equal(await page.locator('.child-page-canvas img').getAttribute('src'), initialPreviewUrl);
    assert.equal(await page.getByText('正在读取原图...', { exact: true }).count(), 0);
    assert.equal(await page.locator('#batch-fields-panel .invoice-field').count(), 18);
    const review = page.locator('.batch-review-inline:visible');
    assert.equal(await review.evaluate(node => !!node.closest('.ticket-data')), true);
    await page.locator('.ticket-body').evaluate(node => window.scrollTo(0, node.getBoundingClientRect().top + window.scrollY + 240));
    const pinnedPreview = await page.locator('.ticket-preview').boundingBox();
    assert.ok(Math.abs(pinnedPreview.y - 124) < 2);
    assert.ok(pinnedPreview.y + pinnedPreview.height <= 1100);
    await review.getByRole('button', { name: '领取审核', exact: true }).click();
    assert.equal(requestedLease, 3600);
    const fieldEvidence = review.locator('.review-evidence-details');
    assert.equal(await fieldEvidence.getAttribute('open'), null);
    assert.equal(await review.locator('thead th').count(), 4);
    assert.ok((await review.locator('tbody tr').boundingBox()).height < 200);
    await fieldEvidence.locator('summary').click();
    assert.equal(await fieldEvidence.locator('.review-evidence-source').count(), 12);
    assert.equal(await fieldEvidence.locator('.review-reasons li').count(), 8);
    assert.equal(await fieldEvidence.locator('.review-evidence-content').evaluate(element => element.clientHeight <= 280 && element.scrollHeight > element.clientHeight), true);
    await fieldEvidence.getByRole('button', { name: '定位证据框', exact: true }).first().click();
    await page.locator('.child-evidence-box').waitFor();
    await fieldEvidence.locator('summary').click();
    await review.getByRole('combobox', { name: '采集方式 审核决定', exact: true }).selectOption('correct');
    await review.locator('tbody input[placeholder="修正或否定时必填"]').fill('synthetic correction');
    await review.locator('tbody input:not([type="checkbox"]):not([placeholder])').fill('FAX');
    await page.locator('.batch-ticket').nth(1).click();
    await page.locator('.batch-ticket').first().click();
    assert.equal(previewRequests.get(childPreviewPath), 1);
    assert.equal(await review.getByRole('combobox', { name: '采集方式 审核决定', exact: true }).inputValue(), 'correct');
    assert.equal(await review.locator('tbody input:not([type="checkbox"]):not([placeholder])').inputValue(), 'FAX');
    await page.getByRole('tab', { name: '证据', exact: true }).click();
    await page.getByRole('button', { name: '定位当前值框', exact: true }).click();
    await page.locator('.child-evidence-box').waitFor();
    await page.getByRole('tab', { name: '字段', exact: true }).click();
    await page.screenshot({ path: '.data/run/batch-workbench-desktop-20261013.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.getByRole('button', { name: '返回发票列表', exact: true }).click();
    await page.locator('.batch-ticket').first().click();
    assert.equal(await page.locator('.batch-ticket-list').isVisible(), false);
    assert.equal(await page.locator('.batch-ticket-detail').isVisible(), true);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.equal(await review.locator('.batch-review-table').evaluate(element => element.scrollWidth <= element.clientWidth + 1), true);
    assert.equal(await review.locator('.review-controls').evaluate(element => getComputedStyle(element).gridTemplateColumns.split(' ').length), 1);
    assert.equal(await page.locator('.ticket-preview').evaluate(node => getComputedStyle(node).position), 'static');
    await page.screenshot({ path: '.data/run/batch-workbench-mobile-20261013.png', fullPage: true });
    await page.getByRole('button', { name: '提交该票审核', exact: true }).click();
    await page.getByRole('button', { name: '确认提交', exact: true }).click();
    await page.waitForFunction(() => !document.querySelector('.batch-review-inline:not([style*="display: none"]) button.primary-btn:not(:disabled)'));
    assert.equal(mutations, 2);
    await page.getByRole('button', { name: '单张发票', exact: true }).click();
    await page.locator('.upload-surface input[type=file]').setInputFiles({ name: 'synthetic.png', mimeType: 'image/png', buffer: png });
    await page.locator('.original-preview-image').waitFor();
    await page.setViewportSize({ width: 1560, height: 1100 });
    await page.locator('.workbench-grid > section').nth(1).evaluate(node => { node.style.minHeight = '3000px'; });
    await page.locator('.original-preview').evaluate(node => window.scrollTo(0, node.getBoundingClientRect().top + window.scrollY + 200));
    const singlePreview = await page.locator('.original-preview').boundingBox();
    assert.ok(Math.abs(singlePreview.y - 124) < 2, JSON.stringify(singlePreview));
    assert.ok(singlePreview.y + singlePreview.height <= 1100);
    await page.screenshot({ path: '.data/run/single-review-sticky-desktop.png' });
    await page.setViewportSize({ width: 390, height: 844 });
    assert.equal(await page.locator('.original-preview').evaluate(node => getComputedStyle(node).position), 'static');
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({ desktop: true, mobile: true, fields: 18, compact_review: true, evidence_collapsed: true, bounded_evidence: true, evidence_location: true, draft_retained: true, unique_box: true, manual_recovery: true, independent_boundaries: true, sequential_regions: true, cross_page_append: true, failed_save_retained: true, preview_requested_once: true, mock_writes: mutations + recoveryWrites + boundaryWrites, real_invoice_writes: 0 }));
    await context.close();
  } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
