// 挂载实际 Vue 组件，使用隔离页面验证焦点和错误摘要，不启动服务。
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const root = path.resolve(__dirname, '../..')
const { parse, compileScript } = require(path.join(root, 'frontend/node_modules/@vue/compiler-sfc'))
const output = process.env.FRONTEND_TEST_OUTPUT || path.join(root, 'artifacts/frontend-refactor')
const app = `
import { createApp, ref, nextTick } from '/harness/vendor-vue.js';
import ActionDialog from '/harness/components/ActionDialog.vue';
import ReviewErrorSummary from '/harness/components/ReviewErrorSummary.vue';
createApp({ components: { ActionDialog, ReviewErrorSummary }, setup() {
  const first=ref(false), second=ref(false), busy=ref(false), summary=ref(null), errors=ref({});
  window.fixture={ setBusy: value => busy.value=value };
  async function fail() { errors.value={'field:buyer_name':'请确认当前原件','field:seller_name':'请核对审核值'}; await nextTick(); summary.value.focus(); }
  function focusField(target) { document.getElementById(target.slice(6)).focus(); }
  return {first,second,busy,summary,errors,fail,focusField};
}, template: \`<div>
  <button id="first-trigger" @click="first=true">打开治理弹窗</button><button id="fallback">恢复焦点</button>
  <label>购方名称<input id="buyer_name" value="synthetic" /></label><label>销货方名称<input id="seller_name" value="synthetic" /></label>
  <button @click="fail">模拟多项校验失败</button><ReviewErrorSummary v-if="Object.keys(errors).length" ref="summary" :errors="errors" @focus-field="focusField" />
  <ActionDialog :open="first" :busy="busy" title="外层治理" return-focus-selector="#fallback" @close="first=false"><button id="inner-trigger" :disabled="busy" @click="second=true">打开内层确认</button></ActionDialog>
  <ActionDialog :open="second" title="内层治理" @close="second=false" />
</div>\` }).mount('#fixture');`

async function main() {
  await fs.mkdir(output, { recursive: true })
  const browser = await chromium.launch({ headless: true, executablePath: process.env.BROWSER_EXECUTABLE })
  const errors = []
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, reducedMotion: 'reduce' })
  page.on('pageerror', error => errors.push(error.message))
  try {
    await page.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.hostname !== 'ui-fixture.test') return route.abort()
      let code
      if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<html data-theme="light"><head><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/harness/theme.css"><link rel="stylesheet" href="/harness/console.css"></head><body style="overflow:scroll"><button id="outside">页面外操作</button><div id="fixture"></div><script type="module" src="/harness/app.js"></script></body></html>' })
      if (url.pathname === '/harness/app.js') code = app
      else if (url.pathname === '/harness/vendor-vue.js') code = await fs.readFile(path.join(root,'frontend/node_modules/vue/dist/vue.esm-browser.prod.js'),'utf8')
      else if (url.pathname === '/harness/vendor-icons.js') code = 'import {h} from "/harness/vendor-vue.js"; const icon=()=>h("svg",{width:18,height:18,"aria-hidden":true}); export const AlertTriangle=icon,LoaderCircle=icon,X=icon,AlertCircle=icon;'
      else if (url.pathname === '/harness/api/client.js') code = 'export const INVOICE_FIELDS={buyer_name:"购方名称",seller_name:"销货方名称"};'
      else {
        const relative = url.pathname.slice('/harness/'.length)
        const file = path.resolve(root,'frontend/src', relative)
        if (!url.pathname.startsWith('/harness/') || !file.startsWith(path.resolve(root,'frontend/src')+path.sep)) return route.abort()
        try { code = await fs.readFile(file,'utf8') } catch { return route.fulfill({ status:404 }) }
        if (file.endsWith('.vue')) {
          const { descriptor } = parse(code)
          code = compileScript(descriptor,{ id:path.basename(file), inlineTemplate:true }).content
        }
        if (file.endsWith('.css')) return route.fulfill({ contentType:'text/css', body:code })
        code = code.replace(/from ['"]vue['"]/g,'from "/harness/vendor-vue.js"').replace(/from ['"]lucide-vue-next['"]/g,'from "/harness/vendor-icons.js"')
      }
      return route.fulfill({ contentType:'text/javascript', body:code })
    })
    await page.goto('https://ui-fixture.test/')
    const outer = page.getByRole('dialog',{name:'外层治理',exact:true})
    await page.getByRole('button',{name:'打开治理弹窗',exact:true}).click()
    await outer.waitFor()
    const fallbackButton = await page.locator('#inner-trigger').evaluate(el => ({ appearance: getComputedStyle(el).appearance, radius: getComputedStyle(el).borderRadius }))
    assert.deepEqual(fallbackButton, { appearance: 'none', radius: '8px' }, '无样式类的按钮仍应有统一基线')
    const titleColors = await outer.evaluate(el => ({ title: getComputedStyle(el.querySelector('header strong')).color, body: getComputedStyle(el).color }))
    assert.equal(titleColors.title, titleColors.body, '弹窗标题应使用当前主题文本色')
    assert.equal(await page.evaluate(() => document.activeElement.tagName), 'TEXTAREA')
    assert.equal(await page.locator('#fixture').evaluate(el=>el.inert), true)
    assert.equal(await page.locator('#outside').evaluate(el=>el.inert), true)
    await outer.getByRole('button',{name:'取消',exact:true}).focus()
    await page.keyboard.press('Tab')
    assert.equal(await page.evaluate(() => document.activeElement.title), '关闭')
    await outer.getByRole('button',{name:'打开内层确认',exact:true}).click()
    const inner = page.getByRole('dialog',{name:'内层治理',exact:true})
    await inner.waitFor()
    assert.notEqual(await outer.getAttribute('aria-describedby'), await inner.getAttribute('aria-describedby'))
    assert.equal(await page.evaluate(()=>document.activeElement.closest('[role="dialog"]').getAttribute('aria-label')), '内层治理')
    await page.keyboard.press('Escape')
    await inner.waitFor({state:'detached'})
    assert.equal(await page.locator('#fixture').evaluate(el=>el.inert), true)
    assert.equal(await page.evaluate(()=>document.body.style.overflow), 'hidden')
    assert.equal(await page.evaluate(()=>document.activeElement.id), 'inner-trigger')
    await page.evaluate(()=>window.fixture.setBusy(true))
    await page.waitForFunction(()=>document.querySelector('[aria-label="外层治理"]').getAttribute('aria-busy')==='true')
    await page.keyboard.press('Escape')
    await page.keyboard.press('Tab')
    assert.equal(await outer.isVisible(), true)
    assert.equal(await page.evaluate(()=>document.activeElement.getAttribute('aria-label')), '外层治理')
    await page.evaluate(()=>window.fixture.setBusy(false))
    await page.keyboard.press('Escape')
    await outer.waitFor({state:'detached'})
    assert.equal(await page.locator('#fixture').evaluate(el=>el.inert), false)
    assert.equal(await page.locator('#outside').evaluate(el=>el.inert), false)
    assert.equal(await page.evaluate(()=>document.body.style.overflow), 'scroll')
    assert.equal(await page.evaluate(()=>document.activeElement.id), 'first-trigger')
    await page.getByRole('button',{name:'模拟多项校验失败',exact:true}).click()
    assert.equal(await page.evaluate(()=>document.activeElement.getAttribute('aria-label')), '审核表单错误汇总')
    await page.getByRole('button',{name:'购方名称：请确认当前原件',exact:true}).click()
    assert.equal(await page.evaluate(()=>document.activeElement.id), 'buyer_name')
    assert.equal(await page.locator('#buyer_name').inputValue(), 'synthetic')
    await page.getByRole('button',{name:'打开治理弹窗',exact:true}).click()
    await page.setViewportSize({width:375,height:375})
    await page.evaluate(()=>document.documentElement.style.fontSize='200%')
    const box = await outer.boundingBox()
    assert.ok(box.y >= -1 && box.y+box.height <= 376, '短视口中的弹窗必须可完整滚动')
    await page.keyboard.press('Tab')
    await page.waitForFunction(() => {
      const dialog = document.querySelector('[aria-label="外层治理"]')
      const focus = document.activeElement.getBoundingClientRect(), bounds = dialog.getBoundingClientRect()
      return dialog.contains(document.activeElement) && focus.top >= bounds.top - 1 && focus.bottom <= bounds.bottom + 1
    })
    const inside = await outer.evaluate(el => {
      const focus = document.activeElement.getBoundingClientRect(), bounds = el.getBoundingClientRect()
      return focus.top >= bounds.top - 1 && focus.bottom <= bounds.bottom + 1
    })
    if (!inside) console.log(JSON.stringify(await outer.evaluate(el => ({focus:document.activeElement.outerHTML.slice(0,200),focusedBounds:document.activeElement.getBoundingClientRect().toJSON(),dialogBounds:el.getBoundingClientRect().toJSON(),scrollTop:el.scrollTop,scrollHeight:el.scrollHeight}))))
    assert.equal(inside, true, '放大文字后的弹窗键盘焦点必须可见')
    await page.screenshot({path:path.join(output,'ui-ux-modal-375.png'),fullPage:true})
    await page.evaluate(()=>document.getElementById('first-trigger').remove())
    await page.keyboard.press('Escape')
    await outer.waitFor({state:'detached'})
    assert.equal(await page.evaluate(()=>document.activeElement.id), 'fallback')
    assert.deepEqual(errors,[])
    const result={ nestedModal:true, busyFocus:true, backgroundInert:true, scrollRestored:true, focusFallback:true, errorSummary:true, shortViewport:true, errors }
    await fs.writeFile(path.join(output,'ui-ux-report.json'),JSON.stringify(result,null,2))
    console.log(JSON.stringify(result))
  } catch(error) {
    console.error(JSON.stringify({errors}))
    await page.screenshot({path:path.join(output,'ui-ux-failure.png'),fullPage:true})
    throw error
  } finally { await browser.close() }
}
main().catch(error=>{console.error(error);process.exitCode=1})
