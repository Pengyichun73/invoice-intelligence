/* 使用合成 Gold 验证页面；所有真实 API 写请求均拒绝。 */
const { chromium } = require(process.argv[2]);
const fs = require('node:fs');
const assert = require('node:assert/strict');
const kind = process.argv[3] === 'memory' ? 'memory' : 'catalog';

(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors = [];
    let realWrites = 0;
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/api/v1/**', route => {
      if (route.request().method() !== 'GET') realWrites++;
      return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
    });
    await page.goto('http://127.0.0.1:15173/');
    await page.waitForLoadState('networkidle');
    await page.evaluate(async kind => {
      const { createApp, h } = await import('/node_modules/.vite/deps/vue.js');
      const { default: Component } = await import('/src/components/CatalogAccuracyValidation.vue');
      const { governanceApi: api } = await import('/src/api/governance.js');
      const { INVOICE_FIELDS } = await import('/src/api/client.js');
      const memory = kind === 'memory';
      const version = memory ? 'case-synthetic' : 'semantics-5.0.0-merged-f9f79086baaf51d2';
      const reference = { object_id: 'synthetic-preview', checksum: 'a'.repeat(64) };
      const acceptance = { object_id: 'synthetic-acceptance', checksum: 'b'.repeat(64) };
      let session = { status: 'idle' };
      window.catalogCheck = { starts: 0, issues: 0, acceptance: null };
      api[memory ? 'memoryAccuracyValidation' : 'catalogAccuracyValidation'] = async () => session;
      api.goldSources = async () => ({ items: [{ document_id: 'synthetic-gold', template_group: 'Synthetic invoice', created_at: '2026-10-13T00:00:00Z' }], next_offset: null });
      api.frozenGoldDetail = async () => ({ fields: Object.fromEntries(Object.keys(INVOICE_FIELDS).map(path => [path, { value: path === 'buyer_name' ? 'Sample Buyer' : null }])) });
      api.goldSource = async () => ({ page_count: 1 });
      api.goldPage = async () => {
        const canvas = document.createElement('canvas'); canvas.width = 600; canvas.height = 320;
        const context = canvas.getContext('2d'); context.fillStyle = '#fff'; context.fillRect(0, 0, 600, 320);
        context.fillStyle = '#222'; context.font = '28px Arial'; context.fillText('SYNTHETIC GOLD INVOICE', 30, 70);
        context.fillText('Buyer: Sample Buyer', 30, 150); context.strokeRect(20, 110, 550, 90);
        return new Promise(resolve => canvas.toBlob(resolve));
      };
      api[memory ? 'previewMemoryAccuracy' : 'previewCatalogAccuracy'] = async (_, body) => session = { status: 'ready', preview_reference: reference,
        binding: { index_version: memory ? version : 'catalog-only', semantic_index_version: memory ? 'active-semantic' : version, catalog_version: 'synthetic-catalog' },
        gold: { document_id: body.gold_document_id, document_checksum: 'c'.repeat(64), gold_checksum: 'd'.repeat(64), schema_version: '5.0.0' },
        targets: body.targets, checks: [{ code: 'targets_gold_supported', passed: true }] };
      api[memory ? 'startMemoryAccuracy' : 'startCatalogAccuracy'] = async () => { window.catalogCheck.starts++; return session = { ...session, status: 'ready_to_issue', run_id: 'run_synthetic' }; };
      api[memory ? 'issueMemoryAccuracy' : 'issueCatalogAccuracy'] = async () => { window.catalogCheck.issues++; session = { ...session, status: 'issued', acceptance_reference: acceptance }; return acceptance; };
      document.querySelector('#app').replaceChildren();
      const root = document.createElement('main'); root.style.cssText = 'max-width:1100px;margin:auto;padding:16px;box-sizing:border-box';
      document.querySelector('#app').append(root);
      createApp({ render: () => h(Component, { kind, indexVersion: version, onAcceptance: value => { window.catalogCheck.acceptance = value; } }) }).mount(root);
    }, kind);
    const section = page.getByRole('region', { name: kind === 'memory' ? '正式案例记忆准确性验收' : '正式目录准确性验收' });
    await section.getByRole('combobox').selectOption('synthetic-gold');
    assert.equal(await section.getByRole('checkbox').filter({ hasText: '' }).count(), 19);
    assert.equal(await section.locator('input:checked').count(), 0);
    await section.getByRole('checkbox', { name: '购方名称', exact: true }).check();
    await section.getByText('查看冻结 Gold 与原件', { exact: true }).click();
    await page.waitForFunction(() => document.querySelector('img[alt="所选冻结 Gold 原件"]')?.naturalWidth > 0);
    await section.getByRole('button', { name: '预检', exact: true }).click();
    await section.getByRole('button', { name: '确认启动验收', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: kind === 'memory' ? '确认启动正式案例验收' : '确认启动正式目录验收' });
    await dialog.waitFor();
    assert.equal(await dialog.locator('textarea').evaluate(el => el === document.activeElement), true);
    assert.ok((await dialog.innerText()).includes(kind === 'memory' ? 'case-synthetic' : 'semantics-5.0.0-merged-f9f79086baaf51d2'));
    await dialog.getByRole('textbox').fill('合成页面验收，不执行真实模型');
    fs.mkdirSync(`.data/run/${kind}-accuracy`, { recursive: true });
    await page.screenshot({ path: `.data/run/${kind}-accuracy/desktop.png`, fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.screenshot({ path: `.data/run/${kind}-accuracy/mobile.png`, fullPage: true });
    await dialog.getByRole('button', { name: '确认费用并启动一次 Run', exact: true }).click();
    await section.getByRole('button', { name: '签发验收记录', exact: true }).click();
    await page.waitForFunction(() => window.catalogCheck.acceptance?.object_id === 'synthetic-acceptance');
    const result = await page.evaluate(() => window.catalogCheck);
    assert.equal(result.starts, 1); assert.equal(result.issues, 1);
    assert.equal(realWrites, 0); assert.deepEqual(errors, []);
    console.log(JSON.stringify({ desktop: 'passed', mobile: 'passed', preview: 'rendered', focus: 'passed', ...result, realWrites }));
  } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
