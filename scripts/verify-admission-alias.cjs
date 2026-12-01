/* 合成案例验证候选提示及审批跳转，不访问真实业务数据。 */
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
      const { createApp, h } = await import('/node_modules/.vite/deps/vue.js');
      const { default: Component } = await import('/src/views/MemoryAdmissions.vue');
      const { governanceApi: api } = await import('/src/api/governance.js');
      const item = {
        admission_id: 'admission-synthetic', example_id: 'example-synthetic',
        status: 'approved', field_path: 'invoice_number', label_type: 'confirmed_correct',
        document_id: 'document-synthetic', run_id: 'run-synthetic',
        document_type: 'InvoiceExtraction', reviewed_value: 'SYNTHETIC-123', revision: 2,
        updated_at: '2026-10-14T00:00:00Z', evidence_reference: {}, assessments: [],
        decisions: [], open_conflicts: [], source_reviewer_id: 'reviewer-synthetic',
        alias_candidate_submission: { status: 'submitted', candidate_id: 'candidate-synthetic', candidate_status: 'pending' },
      };
      api.admissions = async () => ({ items: [item], next_cursor: null });
      api.admission = async () => item;
      document.body.replaceChildren();
      const root = document.createElement('main');
      document.body.append(root);
      createApp({ render: () => h(Component, { onNavigate: key => { window.__aliasNavigation = key; } }) }).mount(root);
    });
    await page.locator('.record-row article').click();
    await page.getByText('别名候选：对应字段别名已提交待审批候选', { exact: true }).waitFor();
    await page.getByRole('button', { name: '查看同义字段审批' }).click();
    assert.equal(await page.evaluate(() => window.__aliasNavigation), 'semantics');
    fs.mkdirSync('.data/run/admission-alias', { recursive: true });
    await page.screenshot({ path: '.data/run/admission-alias/desktop.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: '.data/run/admission-alias/mobile.png', fullPage: true });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.equal(errors.length, 0);
    assert.equal(writes, 0);
    console.log(JSON.stringify({ candidateDisplay: 'passed', governanceNavigation: 'passed', desktop: 'passed', mobile: 'passed', realWrites: writes }));
  } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
