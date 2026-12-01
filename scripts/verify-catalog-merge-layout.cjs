/* 合成目录验证布局与操作链路；所有治理调用均替换为 Mock。 */
const { chromium } = require(process.argv[2]);
const assert = require('node:assert/strict');
const fs = require('node:fs');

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
    page.on('dialog', dialog => dialog.accept());
    await page.goto('http://127.0.0.1:15173/');
    await page.waitForLoadState('networkidle');
    await page.evaluate(async () => {
      const { createApp, h } = await import('/node_modules/.vite/deps/vue.js');
      const { default: Component } = await import('/src/views/FieldSemantics.vue');
      const { governanceApi: api } = await import('/src/api/governance.js');
      api.fieldSemantics = async () => ({ definitions: [], alias_candidates: [], next_cursor: null });
      const versions = ['active', 'pending', 'included', ...Array.from({ length: 43 }, (_, i) => `historical-${i}`)];
      api.catalogVersions = async () => versions.map(status => ({
        catalog_version: `tenant-${status}-${'abcdef'.repeat(8)}`,
        publication_status: status.startsWith('historical') ? 'historical' : status,
        is_valid: true, is_active: status === 'active', approved_alias_count: status === 'active' ? 42 : 2,
        included_alias_count: status === 'pending' ? 0 : 2, pending_alias_count: status === 'pending' ? 2 : 0,
        active_index_version: `semantics-5.0.0-merged-${'abcdef'.repeat(6)}`,
        source_alias_ids: [], created_at: '2026-10-14T00:00:00Z',
      }));
      const source = index => ({
        alias_id: `alias-${index}`, alias_text: '采购方式', normalized_alias: '采购方式',
        document_type: 'InvoiceExtraction', canonical_field_path: 'invoice_collection_type_desc',
        is_negative: false, catalog_version: `tenant-source-${index}-${'abcdef'.repeat(8)}`,
        decision_id: `decision-${index}-${'abcdef'.repeat(8)}`,
        source_run_id: `run-synthetic-${index}`, source_document_id: `document-${index}`,
        source_evidence_id: `evidence-${index}`, context_anchors: [{
          anchor_id: `anchor-${index}`, text: '合成区域', normalized_text: '合成区域',
          relation: index ? 'same_block' : 'same_line', max_distance: index ? null : 45, is_negative: false,
        }],
      });
      window.__layoutConflict = true;
      api.previewCatalogMerge = async () => ({
        digest: 'synthetic-digest', projected_alias_count: 44,
        conflicts: window.__layoutConflict ? ['context_anchor_conflict'] : [],
        sources: Array.from({ length: 60 }, (_, i) => source(i)), effective_sources: [source(0), source(1)],
      });
      api.mergeCatalogs = async body => {
        window.__mergeBody = body;
        return { catalog_version: 'tenant-synthetic-draft' };
      };
      document.body.replaceChildren();
      const root = document.createElement('main');
      root.style.cssText = 'max-width:1180px;margin:auto;padding:16px;';
      document.body.append(root);
      createApp({ render: () => h(Component, { onNavigate: target => { window.__catalogNavigation = target; } }) }).mount(root);
    });
    const filter = page.locator('.catalog-selection-toolbar select');
    await page.locator('.catalog-version-row').waitFor();
    assert.equal(await page.locator('.catalog-version-row').count(), 1);
    await filter.selectOption('all');
    assert.equal(await page.locator('.catalog-version-row').count(), 46);
    assert.equal(await page.locator('.catalog-version-list').evaluate(node => node.clientHeight <= 360), true);
    await page.getByRole('searchbox', { name: '搜索目录' }).fill('included');
    assert.equal(await page.locator('.catalog-version-row').count(), 1);
    assert.match(await page.locator('.catalog-selected-details summary').innerText(), /2/);
    await page.getByRole('button', { name: '清除目录搜索' }).click();
    await filter.selectOption('pending');
    await page.getByRole('button', { name: '预览合并' }).click();
    await page.getByText('暂不能创建草稿', { exact: true }).waitFor();
    assert.equal(await page.locator('.catalog-context-source').count(), 2);
    assert.equal(await page.locator('.catalog-reference-details[open]').count(), 0);
    assert.equal(await page.locator('.catalog-source-details[open]').count(), 0);
    await page.locator('.catalog-reason textarea').fill('合成发布原因');
    assert.equal(await page.getByRole('button', { name: '创建待发布草稿' }).isDisabled(), true);
    await page.locator('.catalog-reference-details summary').first().click();
    await page.getByRole('button', { name: '查看来源证据' }).first().click();
    assert.deepEqual(await page.evaluate(() => window.__catalogNavigation), { key: 'admissions', runId: 'run-synthetic-0' });
    fs.mkdirSync('.data/run/catalog-merge-layout', { recursive: true });
    await page.screenshot({ path: '.data/run/catalog-merge-layout/desktop.png', fullPage: true });
    for (const width of [1024, 768, 390]) {
      await page.setViewportSize({ width, height: 844 });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, `width ${width}`);
    }
    await page.screenshot({ path: '.data/run/catalog-merge-layout/mobile.png', fullPage: true });
    const pending = page.locator('.catalog-version-row input');
    await pending.uncheck();
    assert.equal(await page.locator('.catalog-preview-results').count(), 0);
    await pending.check();
    await page.evaluate(() => { window.__layoutConflict = false; });
    await page.getByRole('button', { name: '预览合并' }).click();
    await page.getByText('预检通过', { exact: true }).waitFor();
    assert.equal(await page.locator('.catalog-reason textarea').inputValue(), '合成发布原因');
    await page.getByRole('button', { name: '创建待发布草稿' }).click();
    await page.getByText('待发布目录已创建', { exact: true }).waitFor();
    const body = await page.evaluate(() => window.__mergeBody);
    assert.equal(body.expected_digest, 'synthetic-digest');
    assert.equal(body.reason, '合成发布原因');
    assert.equal(body.source_versions.length, 2);
    await page.getByRole('button', { name: '索引治理', exact: true }).click();
    assert.equal(await page.evaluate(() => window.__catalogNavigation), 'indexes');
    assert.equal(errors.length, 0);
    assert.equal(realWrites, 0);
    console.log(JSON.stringify({ searchKeepsSelection: true, boundedList: true, foldedReferences: true,
      conflictBlocksDraft: true, selectionInvalidatesPreview: true, reasonRetained: true,
      draftNavigation: true, viewports: [1440, 1024, 768, 390], realWrites }));
  } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
