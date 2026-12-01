/* 只读诊断；仅输出状态与引用关系，不输出原值或认证信息。 */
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
    const result = await page.evaluate(async () => {
      const { governanceApi } = await import('/src/api/governance.js');
      const summary = await governanceApi.sourceEvidence('a5d4343ba3838294448993871fedc2cea97fa3eb491ea96e2a1f9ecbc9353190');
      return { status: summary.status, run_id: summary.run_id, field_path: summary.field_path,
        reasons: summary.reason_codes, observations: summary.observations.map(item => ({
          evidence_id: item.evidence_id, revision_eligible: item.revision_eligible,
          reason_codes: item.reason_codes, value_reference_count: item.revision_value_references?.length,
          box_count: item.review_ocr_boxes?.length,
          boxes: item.review_ocr_boxes?.filter(box => item.revision_value_references?.includes(box.reference_id)
            || JSON.stringify(box.bounding_box) === JSON.stringify(item.bounding_box)).map(box => ({ reference_id: box.reference_id,
            is_label: JSON.stringify(box.bounding_box) === JSON.stringify(item.bounding_box),
            selectable: item.revision_value_references?.includes(box.reference_id) })),
        })) };
    });
    console.log(JSON.stringify(result));
    const token = await page.evaluate(async () => {
      const { accessToken } = await import('/src/auth/session.js');
      return await accessToken();
    });
    await new Promise((resolve, reject) => {
      const child = spawn('docker', ['exec', '-i', 'invoice-intelligence-api-1', 'python',
        '/tmp/inspect-source-revision.py',
        ...['--validate', '--profile'].filter(flag => process.argv.includes(flag))],
      { stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true });
      child.stdout.pipe(process.stdout);
      child.stderr.pipe(process.stderr);
      child.on('error', reject);
      child.on('exit', code => code === 0 ? resolve() : reject(new Error('Inspection failed')));
      child.stdin.end(`${token}\n`);
    });
  } finally { await browser.close(); }
})().catch(error => { console.error(error.name); process.exitCode = 1; });
