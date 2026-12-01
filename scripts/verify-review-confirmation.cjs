/* 浏览器验证使用合成任务，不提交正式审核。 */
const { chromium } = require(process.argv[2]);
const fs = require('node:fs');
const assert = require('node:assert/strict');

(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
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
    let writes = 0;
    let failPreview = true;
    await page.route('**/api/v1/**', async route => {
      if (route.request().method() !== 'GET') {
        writes++;
        return route.abort();
      }
      if (route.request().url().includes('/documents/synthetic/preview')) {
        if (failPreview) return route.fulfill({ status: 503, body: '{}' });
        return route.fulfill({ status: 200, contentType: 'image/png',
          body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aDCsAAAAASUVORK5CYII=', 'base64') });
      }
      return route.continue();
    });
    await page.evaluate(async () => {
      const { createApp, h } = await import('/node_modules/.vite/deps/vue.js');
      const { default: Dialog } = await import('/src/components/ReviewConfirmationDialog.vue');
      const { createReviewConfirmation } = await import('/src/views/reviewConfirmation.js');
      const snapshot = createReviewConfirmation({ runId: 'synthetic', documentId: 'synthetic',
        leaseToken: 'synthetic', task: { review_id: 'synthetic', revision: 1, status: 'claimed',
          current_invoice: { invoice_number: '001' }, lease_expires_at: '2099-01-01T00:00:00Z',
          request: { fields: [{ field_path: 'invoice_number' }], evidence_sources: [] } },
        correction: { fields: [{ field_path: 'invoice_number', action: 'confirm_correct' }], field_bindings: [] } });
      window.confirmationEvents = { cancel: 0, confirm: 0 };
      const mount = document.createElement('div');
      document.body.append(mount);
      window.confirmationApp = createApp({ render: () => h(Dialog, { snapshot, busy: false,
        onCancel: () => window.confirmationEvents.cancel++, onConfirm: () => window.confirmationEvents.confirm++ }) });
      window.confirmationApp.mount(mount);
    });
    const dialog = page.getByRole('dialog');
    await dialog.waitFor();
    assert.equal(await dialog.locator('tbody tr').count(), 18);
    await dialog.getByRole('alert').waitFor();
    assert.equal(await dialog.getByRole('button', { name: '确认提交' }).isDisabled(), true);
    failPreview = false;
    await dialog.getByTitle('重新读取原图').click();
    await page.waitForFunction(() => [...document.querySelectorAll('button')].some(b => b.textContent.includes('确认提交') && !b.disabled));
    await dialog.getByRole('button', { name: '返回修改' }).click();
    assert.equal((await page.evaluate(() => window.confirmationEvents)).cancel, 1);
    assert.equal(writes, 0);
    await dialog.getByRole('button', { name: '确认提交' }).click();
    assert.equal((await page.evaluate(() => window.confirmationEvents)).confirm, 1);
    await page.screenshot({ path: '.data/run/review-confirmation-desktop.png', fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: '.data/run/review-confirmation-mobile.png', fullPage: true });
    const overflow = await dialog.evaluate(node => node.scrollWidth > node.clientWidth);
    assert.equal(overflow, false);
    console.log('admin登录、18字段弹窗、预览失败阻断及重试、取消零写入、确认事件及移动布局通过');
  } finally { await browser.close(); }
})().catch(error => { console.error(error.name + ': ' + error.message); process.exitCode = 1; });
