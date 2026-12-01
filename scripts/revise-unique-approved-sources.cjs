/* 真实OIDC认证；Token仅通过stdin交给受控Application Service。 */
const { chromium } = require(process.argv[2]);
const fs = require('node:fs');
const { spawn } = require('node:child_process');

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
    const token = await page.evaluate(async () => {
      const { accessToken } = await import('/src/auth/session.js');
      return await accessToken();
    });
    if (!token) throw new Error('Authenticated session required');
    await new Promise((resolve, reject) => {
      const child = spawn('docker', ['exec', '-i', 'invoice-intelligence-api-1', 'python',
        '/tmp/revise-unique-approved-sources.py', ...(process.argv.includes('--verify') ? ['--verify'] : [])],
      { stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true });
      child.stdout.pipe(process.stdout);
      child.stderr.pipe(process.stderr);
      child.on('error', reject);
      child.on('exit', code => code === 0 ? resolve() : reject(new Error('Source operation failed')));
      child.stdin.end(`${token}\n`);
    });
  } finally { await browser.close(); }
})().catch(error => { console.error(error.name); process.exitCode = 1; });
