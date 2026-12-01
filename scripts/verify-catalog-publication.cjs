/* 合成目录验证发布关系展示；拦截全部真实API。 */
const { chromium } = require(process.argv[2]);
const assert = require('node:assert/strict');
const fs = require('node:fs');

(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors = [];
    let writes = 0;
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/api/v1/**', route => {
      if (route.request().method() !== 'GET') writes++;
      return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
    });
    await page.goto('http://127.0.0.1:15173/');
    await page.waitForLoadState('networkidle');
    await page.evaluate(async () => {
      const { createApp, h } = await import('/node_modules/.vite/deps/vue.js');
      const { default: Component } = await import('/src/views/FieldSemantics.vue');
      const { governanceApi: api } = await import('/src/api/governance.js');
      api.fieldSemantics = async () => ({ definitions: [], alias_candidates: [], next_cursor: null });
      api.catalogVersions = async () => ['active', 'included', 'historical', 'pending'].map(status => ({
        catalog_version: `tenant-${status}-${'abcdef'.repeat(12)}`,
        publication_status: status, is_valid: true, is_active: status === 'active',
        approved_alias_count: 2, included_alias_count: status === 'pending' ? 0 : 2,
        pending_alias_count: status === 'pending' ? 2 : 0,
        active_index_version: 'semantics-current', source_alias_ids: [], created_at: '2026-10-14T00:00:00Z',
      }));
      document.body.replaceChildren();
      const root = document.createElement('main');
      document.body.append(root);
      createApp({ render: () => h(Component) }).mount(root);
    });
    await page.getByText('semantics-current', { exact: true }).waitFor();
    assert.equal(await page.locator('.catalog-version-row').count(), 1);
    assert.equal(await page.locator('.catalog-version-row input:checked').count(), 1);
    const filter = page.locator('select').filter({ has: page.locator('option[value="included"]') });
    await filter.selectOption('included');
    assert.match(await page.locator('.catalog-version-row').innerText(), /已纳入活动目录/);
    assert.equal(await page.locator('.catalog-version-row input:checked').count(), 0);
    await filter.selectOption('all');
    assert.equal(await page.locator('.catalog-version-row').count(), 4);
    assert.equal(await page.locator('.catalog-version-row input:checked').count(), 2);
    fs.mkdirSync('.data/run/catalog-publication', { recursive: true });
    await page.screenshot({ path: '.data/run/catalog-publication/desktop.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: '.data/run/catalog-publication/mobile.png', fullPage: true });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.evaluate(async () => {
      const { governanceApi: api } = await import('/src/api/governance.js');
      const list = api.catalogVersions;
      api.catalogVersions = async () => (await list()).filter(x => x.publication_status !== 'pending');
    });
    await filter.selectOption('pending');
    await page.getByTitle('刷新目录版本').click();
    await page.getByText('没有新增待发布来源，无需重复构建字段索引。', { exact: true }).waitFor();
    assert.equal(await page.getByRole('button', { name: '预览合并' }).isDisabled(), true);
    assert.equal(errors.length, 0);
    assert.equal(writes, 0);
    console.log(JSON.stringify({ desktop: 'passed', mobile: 'passed', defaultPendingOnly: true,
      coveredUnchecked: true, noChangesDisablesPreview: true, realWrites: writes }));
  } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
