/* 合成别名布局验收，拦截全部真实API写入。 */
const { chromium } = require(process.argv[2]);
const assert = require('node:assert/strict');
(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors = [];
    let writes = 0;
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/api/v1/**', route => {
      if (route.request().method() !== 'GET') writes++;
      return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
    });
    await page.goto('http://127.0.0.1:15173/');
    await page.evaluate(async () => {
      const { createApp, h } = await import('/node_modules/.vite/deps/vue.js');
      const { default: Component } = await import('/src/views/FieldAliasList.vue');
      const { governanceApi: api } = await import('/src/api/governance.js');
      const anchor = { anchor_id: 'synthetic-anchor', text: '购方', normalized_text: '购方', relation: 'above', max_distance: null, is_negative: false };
      const base = { alias_id: 'synthetic-old', schema_version: '5.0.0', document_type: 'invoice',
        canonical_field_path: 'buyer_name', alias_text: '名称', normalized_alias: '名称', context_anchors: [anchor],
        status: 'approved', revision: 1, application_count: 2, updated_at: '2026-10-13T00:00:00Z',
        support: { source_count: 2, distinct_documents: 2 } };
      api.fieldSemantics = async () => ({ definitions: [{ ...base, display_name: '购方名称', aliases: [], negative_aliases: [] }],
        alias_candidates: [base, { ...base, alias_id: 'synthetic-new', status: 'pending', updated_at: '2026-10-14T00:00:00Z' },
          { ...base, alias_id: 'synthetic-other-context', context_anchors: [{ ...anchor, max_distance: 45 }] }], next_cursor: null });
      document.body.replaceChildren();
      const root = document.createElement('main');
      root.style.cssText = 'max-width:1300px;margin:auto;padding:16px';
      document.body.append(root);
      createApp({ render: () => h(Component) }).mount(root);
    });
    await page.locator('.alias-row').first().waitFor();
    assert.equal(await page.locator('.alias-row').count(), 2);
    assert.equal(await page.locator('.alias-history[open]').count(), 0);
    await page.locator('.alias-history summary').first().click();
    assert.equal(await page.locator('.alias-history').first().locator('article').count(), 2);
    await page.getByTitle('锁定此原始记录').click();
    assert.equal(await page.getByRole('dialog').count(), 1);
    await page.getByRole('button', { name: '取消', exact: true }).click();
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 1000 });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      await page.screenshot({ path: `.data/run/alias-grouping-${width}.png`, fullPage: true });
    }
    assert.deepEqual(errors, []);
    assert.equal(writes, 0);
    console.log('同约束分组、不同约束独立、展开原记录、治理确认入口及桌面手机布局通过；真实写入0');
  } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
