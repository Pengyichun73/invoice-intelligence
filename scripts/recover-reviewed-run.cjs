/* 经现有OIDC认证调用受控审核恢复；Token仅通过子进程stdin传递，不输出或保存。 */
const { chromium } = require(process.argv[2]);
const fs = require('node:fs');
const { spawn } = require('node:child_process');
const runId = process.argv[3];
if (!/^run_[a-f0-9]{32}$/.test(runId || '')) throw new Error('Valid run_id required');

(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  try {
    const page = await browser.newPage();
    await page.goto('http://127.0.0.1:15173/');
    const login = page.getByRole('button', { name: /登录/ });
    if (await login.count()) await login.first().click();
    await page.waitForSelector('#username');
    await page.locator('#username').fill('admin');
    await page.locator('#password').fill(fs.readFileSync('secrets/acceptance_admin_password.txt', 'utf8').trim());
    await page.locator('#kc-login').click();
    await page.waitForURL('http://127.0.0.1:15173/**');
    await page.waitForFunction(() => !new URLSearchParams(location.search).has('code'));
    const session = await page.evaluate(async target => {
      const { invoiceApi } = await import('/src/api/invoice.js');
      const { accessToken } = await import('/src/auth/session.js');
      const task = await invoiceApi.review(target);
      return { token: await accessToken(), revision: task.revision };
    }, runId);
    if (!session.token) throw new Error('Authenticated session required');
    await new Promise((resolve, reject) => {
      const child = spawn('docker', ['exec', '-i', 'invoice-intelligence-api-1', 'python',
        '/tmp/revalidate-reviewed-run.py', '--run-id', runId, '--revision', String(session.revision)],
      { stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true });
      child.stdout.pipe(process.stdout);
      child.stderr.pipe(process.stderr);
      child.on('error', reject);
      child.on('exit', code => code === 0 ? resolve() : reject(new Error('Controlled recovery refused')));
      child.stdin.end(`${session.token}\n`);
    });
  } finally { await browser.close(); }
})().catch(error => { console.error(error.name); process.exitCode = 1; });
