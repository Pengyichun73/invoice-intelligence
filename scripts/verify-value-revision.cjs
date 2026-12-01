/* 仅合成 API 响应；不登录、不接触正式审核或准入数据。 */
const { chromium } = require(process.argv[2]);
const assert = require('node:assert/strict');
const fs = require('node:fs');

(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message.slice(0, 200)));
    const observation = (id, label) => ({ evidence_id: id, observed_label: '名称',
      semantic_context: { display_label: label, components: [] }, revision_eligible: false,
      qualification_status: 'blocked', reason_codes: [], observation_kind: 'search_candidate',
      review_ocr_boxes: [{ reference_id: `${id}-value`, text: 'SYNTHETIC-002', bounding_box: [1, 1, 20, 20] }] });
    const summary = { status: 'blocked', reason_codes: [], document_checksum: 'a'.repeat(64),
      source_snapshot_checksum: 'b'.repeat(64), run_id: 'synthetic-run', evidence: null,
      observations: [observation('buyer', '购方（客户）／名称'), observation('seller', '销货方（供应商）／名称')] };
    const detail = { admission_id: 'synthetic-admission', example_id: 'synthetic-case', field_path: 'invoice_collection_type_desc',
      status: 'approved', revision: 2, is_reviewed: true, is_valid: true, run_id: 'synthetic-run',
      document_id: 'synthetic-document', document_type: 'InvoiceExtraction', label_type: 'confirmed_correct',
      model_value: 'SYNTHETIC-001', reviewed_value: 'SYNTHETIC-001', assessments: [], decisions: [], open_conflicts: [],
      source_evidence_summary: summary };
    let writes = 0;
    await page.route('**/api/v1/**', async route => {
      const request = route.request();
      if (request.method() !== 'GET') {
        assert.ok(request.url().endsWith('/value-revisions'));
        writes++;
        const body = request.postDataJSON();
        assert.equal(body.expected_revision, 2);
        assert.equal(body.source_snapshot_checksum, 'b'.repeat(64));
        assert.equal(body.corrected_value, 'SYNTHETIC-002');
        assert.equal(body.ocr_reference, null);
        assert.equal(body.tenant_id, undefined);
        if (writes === 1) return route.fulfill({ status: 409, contentType: 'application/json',
          body: JSON.stringify({ message: 'Source evidence snapshot changed' }) });
        return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
          ...summary, value_revision_reference: { object_id: 'synthetic-revision', status: 'pending_re_admission', example_ids: ['synthetic-new-case'] },
        }) });
      }
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(
        request.url().includes('/admissions/') ? detail : { items: [detail], next_cursor: null },
      ) });
    });
    await page.route('http://127.0.0.1:15173/', route => route.fulfill({ contentType: 'text/html', body: `
      <html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head><body><div id="test"></div>
      <script type="module">import { createApp } from '/node_modules/.vite/deps/vue.js';
      import View from '/src/views/MemoryAdmissions.vue'; import '/src/theme.css';
      createApp(View).mount('#test');</script></body></html>` }));
    await page.goto('http://127.0.0.1:15173/');
    await page.waitForLoadState('networkidle');
    if (!(await page.locator('.record-row article').count())) {
      console.log(JSON.stringify({ errors, syntheticSurface: (await page.locator('body').innerText()).slice(0, 1000) }));
    }
    await page.locator('.record-row article').click();
    assert.match(await page.locator('#test').innerText(), /购方（客户）／名称/);
    assert.match(await page.locator('#test').innerText(), /销货方（供应商）／名称/);
    await page.getByRole('button', { name: '独立值更正', exact: true }).click();
    const form = page.locator('form').filter({ has: page.getByRole('button', { name: '保存独立值更正', exact: true }) });
    await form.getByLabel('更正后的值').fill('SYNTHETIC-002');
    await form.getByLabel('来源观察（可选）').selectOption('buyer');
    await form.getByLabel('OCR 值框（可选）').selectOption('buyer-value');
    await form.getByLabel('来源观察（可选）').selectOption('seller');
    assert.equal(await form.getByLabel('OCR 值框（可选）').inputValue(), '');
    await form.getByLabel('更正原因').fill('核对合成原件');
    await form.getByRole('button', { name: '保存独立值更正', exact: true }).click();
    await form.locator('.alert.error').waitFor();
    assert.equal(await form.getByLabel('更正后的值').inputValue(), 'SYNTHETIC-002');
    assert.equal(await form.getByLabel('更正原因').inputValue(), '核对合成原件');
    await form.getByRole('button', { name: '保存独立值更正', exact: true }).click();
    await page.getByRole('button', { name: /查看更正案例/ }).waitFor();
    assert.equal(await page.locator('.value-comparison').innerText().then(text => text.includes('SYNTHETIC-002')), false);
    fs.mkdirSync('.data/run/value-revision-ui', { recursive: true });
    await page.screenshot({ path: '.data/run/value-revision-ui/desktop.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: '.data/run/value-revision-ui/mobile.png', fullPage: true });
    assert.equal(errors.length, 0);
    console.log(JSON.stringify({ syntheticWrites: writes, realWrites: 0, pageErrors: errors.length }));
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
