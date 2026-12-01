/* 使用合成候选和隔离请求验证批量治理，真实API写入0。 */
const { chromium } = require(process.argv[2]);
const assert = require('node:assert/strict');
(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors = [];
    const calls = [];
    const base = { alias_id: 'a', alias_text: '合成标签A', canonical_field_path: 'invoice_number', revision: 2,
      status: 'pending', canonical_collision: false, context_anchors: [], conflict_ids: [], application_count: 1,
      updated_at: '2026-10-14T00:00:00Z', policy_version: 'synthetic', support: { source_count: 1,
        distinct_documents: 1, distinct_reviewers: 1 } };
    const candidates = [base, { ...base, alias_id: 'b', alias_text: '合成标签B' },
      { ...base, alias_id: 'c', alias_text: '合成标签C', canonical_collision: true }];
    const definition = { canonical_field_path: 'invoice_number', display_name: '发票号', description: '合成字段',
      schema_version: '5.0.0', catalog_version: 'synthetic-catalog', value_type: 'string',
      aliases: [], negative_aliases: [], context_anchors: [], is_valid: true };
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/api/v1/**', async route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      let body = {};
      if (request.method() !== 'GET') {
        calls.push({ path, body: request.postDataJSON() });
        if (path.endsWith('/b/approve')) return route.fulfill({ status: 409, contentType: 'application/json', body: JSON.stringify({ message: 'stale revision' }) });
        const id = path.split('/').at(-2);
        const item = candidates.find(row => row.alias_id === id);
        if (item) item.status = path.endsWith('/approve') ? 'approved' : 'rejected';
        body = { trace_id: 'synthetic-trace' };
      } else if (path === '/api/v1/field-semantics') body = { definitions: [definition], alias_candidates: candidates.filter(row => row.status === 'pending'), next_cursor: null };
      else if (path.includes('/catalog')) body = [];
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });
    await page.goto('http://127.0.0.1:15173/');
    await page.evaluate(async () => {
      const { createApp, h } = await import('/node_modules/.vite/deps/vue.js');
      const { default: Component } = await import('/src/views/FieldSemantics.vue');
      document.body.replaceChildren();
      const root = document.createElement('main');
      root.style.cssText = 'max-width:1300px;margin:auto;padding:16px';
      document.body.append(root);
      createApp({ render: () => h(Component) }).mount(root);
    });
    await page.locator('.alias-candidate-row').first().waitFor();
    assert.equal(await page.locator('.field-definition[open]').count(), 0);
    await page.getByLabel('本页待审批全选').check();
    await page.getByRole('button', { name: '批量同意 2', exact: true }).click();
    const dialog = page.getByRole('dialog');
    assert.equal(await dialog.locator('.batch-confirm-items li').count(), 2);
    await dialog.locator('textarea').fill('合成审批依据');
    await dialog.getByRole('button', { name: '确认并逐条提交' }).click();
    await page.waitForFunction(() => document.querySelector('.alias-batch-results')?.innerText.includes('失败'));
    assert.equal(calls.length, 2);
    assert.ok(calls.every(call => call.body.expected_revision === 2));
    assert.ok(calls.every(call => !call.path.includes('/c/approve')));
    await page.getByLabel('本页待审批全选').check();
    await page.getByRole('button', { name: '批量拒绝', exact: true }).click();
    await dialog.locator('textarea').fill('合成拒绝依据');
    await dialog.getByRole('button', { name: '确认并逐条提交' }).click();
    await page.waitForFunction(() => !document.querySelector('[role=dialog]'));
    assert.equal(calls.length, 4);
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 1000 });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      await page.screenshot({ path: `.data/run/alias-batch-${width}.png`, fullPage: true });
    }
    assert.deepEqual(errors, []);
    console.log('批量全选、确认清单、跳过重名批准、部分失败及独立拒绝、revision、桌面手机通过；Mock写入4，真实写入0');
  } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
