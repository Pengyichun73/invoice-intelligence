/* 只读浏览器验收：筛选与响应契约、桌面／手机工具栏，不提交治理操作。 */
const { chromium } = require(process.argv[2]);
const fs = require('node:fs');
const assert = require('node:assert/strict');

(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    await page.goto('http://127.0.0.1:15173/');
    const login = page.getByRole('button', { name: /登录/ });
    if (await login.count()) await login.first().click();
    await page.waitForSelector('#username');
    await page.locator('#username').fill('admin');
    await page.locator('#password').fill(fs.readFileSync('secrets/acceptance_admin_password.txt', 'utf8').trim());
    await page.locator('#kc-login').click();
    await page.waitForURL('http://127.0.0.1:15173/**');
    await page.getByRole('button', { name: '可信记忆', exact: true }).click();
    await page.getByRole('button', { name: '记忆准入', exact: true }).click();
    console.log('opened_admissions');
    const admissionSelect = page.locator('.toolbar select').nth(0);
    const sourceSelect = page.locator('.toolbar select').nth(1);
    await sourceSelect.waitFor();
    console.log('source_selector_visible');
    const options = await sourceSelect.locator('option').allTextContents();
    assert.equal(options.length, 5);
    await admissionSelect.selectOption('approved');
    const responsePromise = page.waitForResponse(response => {
      const url = new URL(response.url());
      return url.pathname === '/api/v1/memory/admissions'
        && url.searchParams.get('source_evidence_status') === 'eligible';
    }, { timeout: 180000 });
    const requestStarted = Date.now();
    await sourceSelect.focus();
    await sourceSelect.press('Home');
    await sourceSelect.press('ArrowDown');
    await sourceSelect.press('Tab');
    assert.equal(await sourceSelect.inputValue(), 'eligible');
    console.log('source_filter_requested');
    const response = await responsePromise;
    assert.equal(response.status(), 200);
    const payload = await response.json();
    assert.equal(await sourceSelect.inputValue(), 'eligible');
    assert(payload.items.length > 0);
    assert(payload.items.every(item => item.source_evidence_status === 'eligible' && item.status === 'approved'));
    await page.locator('.toolbar').screenshot({ path: 'docs/source-status-filter-desktop.png' });
    await page.setViewportSize({ width: 390, height: 844 });
    const box = await sourceSelect.boundingBox();
    assert(box && box.x >= 0 && box.x + box.width <= 391);
    await page.locator('.toolbar').screenshot({ path: 'docs/source-status-filter-mobile.png' });
    console.log(JSON.stringify({ source_options: options, matched_count: payload.items.length,
      has_next: Boolean(payload.next_cursor), elapsed_ms: Date.now() - requestStarted,
      desktop_mobile: 'passed' }));
  } finally { await browser.close(); }
})().catch(error => { console.error(error.name); process.exitCode = 1; });
