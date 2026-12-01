/* 合成来源浏览器验证，禁止写入正式治理数据。 */
const { chromium } = require(process.argv[2]);
const fs = require('node:fs');
const assert = require('node:assert/strict');

(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message.slice(0, 200)));
    await page.goto('http://127.0.0.1:15173/');
    await page.waitForLoadState('networkidle');
    const login = page.getByRole('button', { name: /登录/ });
    if (await login.count()) await login.first().click();
    await page.waitForSelector('#username');
    await page.locator('#username').fill('admin');
    await page.locator('#password').fill(fs.readFileSync('secrets/acceptance_admin_password.txt', 'utf8').trim());
    await page.locator('#kc-login').click();
    await page.waitForURL('http://127.0.0.1:15173/**');
    await page.waitForLoadState('networkidle');
    const observation = (id, eligible = true) => ({ evidence_id: id, observed_label: '发票号',
      page_number: 1, bounding_box: [10, 10, 100, 30], revision_eligible: eligible,
      revision_value_references: eligible ? [`${id}-value`] : [],
      qualification_status: eligible ? 'needs_source_revision' : 'blocked',
      review_ocr_boxes: [{ reference_id: `${id}-label`, text: '发票号', bounding_box: [10, 10, 100, 30] },
        { reference_id: `${id}-blocked-value`, text: 'SYNTHETIC-001', bounding_box: [110, 50, 200, 70] },
        { reference_id: `${id}-value`, text: 'SYNTHETIC-001', bounding_box: [110, 10, 200, 30] }] });
    const summary = { status: 'needs_source_revision', reason_codes: [], document_checksum: 'a'.repeat(64),
      source_snapshot_checksum: 'b'.repeat(64), run_id: 'synthetic-run', evidence: null,
      observations: [observation('one'), observation('two'), observation('blocked', false)],
      publication_status: { state: 'approved_not_published', active_catalog_version: 'synthetic-active',
        pending_aliases: [{ candidate_id: 'synthetic-alias', alias_text: '合成标签', revision: 2,
          catalog_version: 'synthetic-draft' }] },
      revision_options: { evidence_ids: ['one', 'two'], label_required: true } };
    const detail = { admission_id: 'synthetic-admission', example_id: 'synthetic-case', field_path: 'invoice_number',
      status: 'approved', revision: 2, is_reviewed: true, is_valid: true, run_id: 'synthetic-run',
      document_id: 'synthetic-document', document_type: 'InvoiceExtraction', label_type: 'confirmed_correct',
      reviewed_value: 'SYNTHETIC-001', assessments: [], decisions: [], open_conflicts: [],
      source_evidence_summary: summary };
    let writes = 0;
    let revalidations = 0;
    await page.route('**/api/v1/**', async route => {
      const request = route.request();
      if (request.method() !== 'GET') {
        if (request.url().endsWith('/source-revalidations')) {
          revalidations++;
          assert.equal(request.postDataJSON().expected_revision, 2);
          assert.equal(request.postDataJSON().source_snapshot_checksum, 'b'.repeat(64));
          assert.equal(request.postDataJSON().tenant_id, undefined);
          return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
            ...summary, status: 'blocked', reason_codes: ['source.target_binding_missing'],
            revalidation_reference: { object_id: 'synthetic-revalidation', checksum: 'c'.repeat(64) },
          }) });
        }
        writes++;
        assert.equal(request.postDataJSON().source_snapshot_checksum, 'b'.repeat(64));
        if (writes === 1) return route.fulfill({ status: 409, contentType: 'application/json', body: '{}' });
        return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
          ...summary, status: 'eligible', evidence_id: 'two',
          evidence: { ...observation('two'), source_qualification: 'human_source_revision' },
          revision_reference: { object_id: 'synthetic-revision' },
        }) });
      }
      const body = request.url().includes('/admissions/') ? detail
        : { items: [detail], next_cursor: null };
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });
    await page.evaluate(async () => {
      const { createApp, h } = await import('/node_modules/.vite/deps/vue.js');
      const View = (await import('/src/views/MemoryAdmissions.vue')).default;
      const mount = document.createElement('div');
      mount.id = 'source-revision-test';
      document.body.replaceChildren(mount);
      createApp({ render: () => h(View) }).mount(mount);
    });
    try { await page.locator('.record-row article').click({ timeout: 10000 }); }
    catch (error) {
      console.log(JSON.stringify({ errors, surface: await page.locator('#source-revision-test').innerText() }));
      throw error;
    }
    assert.match(await page.locator('#source-revision-test').innerText(), /字段别名已批准，但尚未进入有效目录/);
    assert.match(await page.locator('#source-revision-test').innerText(), /synthetic-draft/);
    await page.getByRole('button', { name: '来源证据修订', exact: true }).click();
    const form = page.locator('form').filter({ has: page.getByRole('button', { name: '保存来源证据修订' }) });
    const selects = form.locator('select');
    assert.equal(await selects.nth(0).locator('option').count(), 3);
    await selects.nth(0).selectOption('one');
    assert.equal(await selects.nth(2).locator('option').count(), 2);
    await selects.nth(1).selectOption('one-label');
    await selects.nth(2).selectOption('one-value');
    await selects.nth(0).selectOption('two');
    assert.equal(await selects.nth(1).inputValue(), '');
    assert.equal(await selects.nth(2).inputValue(), '');
    await selects.nth(1).selectOption('two-label');
    await selects.nth(2).selectOption('two-value');
    await form.locator('textarea').fill('核对合成来源关联');
    await form.getByRole('button', { name: '保存来源证据修订' }).click();
    await form.locator('.alert.error').waitFor();
    assert.equal(await form.locator('textarea').inputValue(), '核对合成来源关联');
    assert.equal(await selects.nth(2).inputValue(), 'two-value');
    assert.equal(writes, 1);
    await form.getByRole('button', { name: '保存来源证据修订' }).click();
    await page.getByRole('heading', { name: '来源证据状态：可生成模式' }).waitFor();
    assert.equal(await page.getByRole('button', { name: '来源证据修订', exact: true }).count(), 0);
    assert.equal(writes, 2);
    await page.getByRole('button', { name: '重新校验来源资格', exact: true }).click();
    await page.getByRole('heading', { name: '来源证据状态：来源阻断' }).waitFor();
    assert.match(await page.locator('#source-revision-test').innerText(), /synthetic-revalidation/);
    assert.equal(revalidations, 1);
    await page.screenshot({ path: '.data/run/source-revision-browser.png', fullPage: true });
    console.log(JSON.stringify({ result: 'passed', syntheticWrites: writes, revalidations, productionWrites: 0 }));
  } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
