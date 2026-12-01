/* 合成冲突和案例验证；阻止真实治理写入。 */
const { chromium } = require(process.argv[2]);
const assert = require('node:assert/strict');
(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    let writes = 0;
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    let listRequests = 0;
    await page.route('**/api/v1/**', async route => {
      if (route.request().method() !== 'GET') writes++;
      const path = new URL(route.request().url()).pathname;
      const fixtures = await page.evaluate(() => window.__conflictFixtures || null);
      let body = {};
      if (fixtures) {
        if (path.endsWith('/field-semantics/conflicts')) body = fixtures.conflicts;
        else if (path.endsWith('/field-semantics/catalogs')) body = [{ is_active: true, is_valid: true, catalog_version: 'catalog', active_index_version: 'synthetic-index' }];
        else if (path.endsWith('/field-semantics/indexes/synthetic-index')) body = { is_active: false, is_valid: false, catalog_version: 'catalog' };
        else if (path.endsWith('/memory/admissions')) {
          if (++listRequests === 1) await new Promise(resolve => setTimeout(resolve, 250));
          body = { items: [fixtures.item], next_cursor: null };
        } else if (path.includes('/memory/admissions/') || path.endsWith('/memory/examples/example-synthetic')) body = fixtures.item;
      }
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });
    await page.goto('http://127.0.0.1:15173/');
    await page.evaluate(async () => {
      const { createApp, h, ref } = await import('/node_modules/.vite/deps/vue.js');
      const { default: Conflict } = await import('/src/views/ConflictGovernance.vue');
      const { default: Admission } = await import('/src/views/MemoryAdmissions.vue');
      const { governanceApi: api } = await import('/src/api/governance');
      const source = { candidate_id: 'candidate', example_id: 'example-synthetic', run_id: 'run-synthetic',
        document_id: 'document-synthetic', evidence_id: 'evidence', page_number: 1,
        semantic_path: '价税合计', canonical_field_path: 'invoice_total_tax_price',
        original_ocr_label: '价税合计', observed_label: '价税合计', value_summary: '合成值',
        source_scope: 'synthetic-scope', label_box: [1, 1, 10, 10], value_box: [20, 1, 40, 10],
        binding_status: 'accepted', top1_score: .9, score_margin: .3, role_support: [],
        role_conflicts: [], structure_verified: true, qualification_status: 'eligible',
        reason_codes: [], candidate_scores: [['invoice_total_tax_price', .9], ['unknown_field_identifier_'.repeat(8), .89999999999]] };
      const conflicts = { items: [{ conflict_id: 'synthetic-conflict', conflict_type: 'field_alias_competing_binding',
        field_path: '合计', status: 'resolved', schema_version: '5.0.0', document_type: 'invoice',
        candidate_field_paths: ['invoice_total_amount', 'invoice_total_tax_price'], reason_codes: [],
        example_ids: ['example-synthetic'], field_alias_candidate_ids: [], evidence_references: [],
        evidence_summary: { sources: [source, { ...source, candidate_id: 'second' }], evidence_available: true } }], next_cursor: null };
      api.conflicts = async () => conflicts;
      const item = { admission_id: 'admission-synthetic', example_id: 'example-synthetic',
        status: 'approved', field_path: 'invoice_total_tax_price', label_type: 'confirmed_correct',
        document_id: 'document-synthetic', run_id: 'run-synthetic', document_type: 'InvoiceExtraction',
        reviewed_value: '100.00', revision: 2, updated_at: '2026-10-14T00:00:00Z', evidence_reference: {},
        assessments: [], decisions: [], open_conflicts: [], source_reviewer_id: 'reviewer',
        source_evidence_summary: { status: 'blocked', reason_codes: [], observations: [{ evidence_id: 'evidence',
          observed_label: '未税金额', original_ocr_label: '未税金额：', current_value_text: 'SYNTHETIC-100',
          page_number: 1, bounding_box: [1, 1, 10, 10], current_value_box: [20, 1, 40, 10],
          candidate_field_paths: ['invoice_total_tax_price'], association_candidates: [], reason_codes: [] }] } };
      api.example = async () => item;
      let requests = 0;
      api.admissions = async () => {
        requests++;
        if (requests === 1) await new Promise(resolve => setTimeout(resolve, 250));
        return { items: [item], next_cursor: null };
      };
      api.admission = async () => item;
      window.__conflictFixtures = { conflicts, item };
      document.body.replaceChildren();
      const root = document.createElement('main');
      root.style.cssText = 'max-width:1300px;margin:auto;padding:16px';
      document.body.append(root);
      const target = ref(null);
      createApp({ render: () => target.value ? h(Admission, { sourceExampleId: target.value.exampleId,
        sourceRunId: target.value.runId, sourceEvidenceId: target.value.evidenceId }) : h(Conflict, { onNavigate: value => { target.value = value; } }) }).mount(root);
    });
    await page.locator('.source-action').first().waitFor({ timeout: 5000 }).catch(async error => {
      console.error(JSON.stringify({ errors, text: (await page.locator('body').innerText()).slice(0, 600) }));
      throw error;
    });
    assert.equal(await page.locator('.source-diagnostics[open]').count(), 0);
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 1000 });
      await page.locator('.source-diagnostics').first().evaluate(node => { node.open = true; });
      assert.equal(await page.locator('.candidate-score-list').first().evaluate(node => node.scrollWidth <= node.clientWidth + 1), true);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      await page.screenshot({ path: `.data/run/conflict-compact-${width}.png`, fullPage: true });
    }
    await page.getByRole('button', { name: '查看来源证据', exact: true }).first().click();
    await page.locator('.detail-surface h2').filter({ hasText: 'invoice_total_tax_price' }).waitFor();
    assert.equal(await page.locator('.detail-surface h2').innerText(), 'invoice_total_tax_price');
    assert.equal(await page.locator('.detail-surface').isVisible(), true);
    await page.locator('.focused-source[data-source-evidence-id=evidence]').waitFor();
    assert.match(await page.locator('.focused-source').innerText(), /未税金额/);
    await page.getByRole('button', { name: '刷新', exact: true }).click();
    await page.locator('.focused-source[data-source-evidence-id=evidence]').waitFor();
    assert.deepEqual(errors, []);
    assert.equal(writes, 0);
    console.log('冲突证据默认折叠、桌面手机无溢出、迟到初始列表不清空定向案例、零手动查询通过；真实写入0');
  } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
