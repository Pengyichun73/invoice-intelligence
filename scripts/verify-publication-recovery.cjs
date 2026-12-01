/* 合成发布状态验证恢复入口，不发送真实治理写请求。 */
const { chromium } = require(process.argv[2]);
const assert = require('node:assert/strict');
const fs = require('node:fs');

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
    await page.waitForLoadState('networkidle');
    await page.evaluate(async () => {
      const { createApp, h, reactive } = await import('/node_modules/.vite/deps/vue.js');
      const { default: Component } = await import('/src/components/CatalogPublicationProgress.vue');
      window.events = [];
      window.state = reactive({
        current: { publication_id: 'a'.repeat(64), status: 'case_index_pending',
          snapshot: { preview: { added: [], retained: [] } }, overview: {},
          stages: { case_prepare: { index_version: 'synthetic-case' } },
          case_projection_counts: { indexed: 0, pending: 1, processing: 0, failed: 2, invalidated: 0 },
          new_request_required: false },
        recoveryPreview: { expected_digest: 'b'.repeat(64), after_projection_id: null,
          items: [
            { projection_id: 'one', field_path: 'attribute_1', eligible: true, example_id: 'synthetic-one', attempt_count: 1 },
            { projection_id: 'two', field_path: 'invoice_number', eligible: false, example_id: 'synthetic-two',
              attempt_count: 1, reason_codes: ['source.pattern_unverified'] },
          ] },
      });
      document.body.replaceChildren();
      const root = document.createElement('main');
      document.body.append(root);
      createApp({ render: () => h(Component, { ...window.state,
        onNewRequest: () => window.events.push('new'),
        onRecoverCases: data => window.events.push(data),
      }) }).mount(root);
    });
    await page.getByRole('button', { name: '按最新规则新建发布' }).click();
    assert.equal(await page.evaluate(() => window.events[0]), 'new');
    await page.getByRole('button', { name: '重新排队合格案例' }).click();
    await page.getByRole('dialog').locator('textarea').fill('合成恢复验证');
    await page.getByRole('button', { name: '确认重新排队', exact: true }).click();
    await page.getByRole('dialog').waitFor({ state: 'hidden' });
    assert.equal(await page.evaluate(() => window.events[1].expected_digest), 'b'.repeat(64));
    fs.mkdirSync('.data/run/publication-recovery', { recursive: true });
    await page.screenshot({ path: '.data/run/publication-recovery/desktop.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: '.data/run/publication-recovery/mobile.png', fullPage: true });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.evaluate(() => { window.state.current.new_request_required = true; });
    assert.equal(await page.getByRole('button', { name: '执行一批案例投影' }).isDisabled(), true);
    assert.equal(await page.getByRole('button', { name: '查看失败并重新核验' }).isDisabled(), true);
    assert.equal(errors.length, 0);
    assert.equal(writes, 0);
    console.log(JSON.stringify({ desktop: 'passed', mobile: 'passed', recoveryConfirmation: 'passed',
      oldSnapshotBlocked: true, realWrites: writes }));
  } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
