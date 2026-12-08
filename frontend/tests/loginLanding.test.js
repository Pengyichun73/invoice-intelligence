import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { parse, compileScript } from '@vue/compiler-sfc'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'

const source = readFileSync(new URL('../src/components/LoginLanding.vue', import.meta.url), 'utf8')
const { descriptor } = parse(source)
const compiled = compileScript(descriptor, { id: 'login-landing', inlineTemplate: true, templateOptions: { ssr: true } })
const moduleCode = compiled.content.replace(/from\s+(['"])(vue(?:\/server-renderer)?|lucide-vue-next)\1/g,
  (_, quote, name) => `from ${quote}${import.meta.resolve(name)}${quote}`)
const { default: LoginLanding } = await import(`data:text/javascript;base64,${Buffer.from(moduleCode).toString('base64')}`)

test('登录介绍保留真实处理边界，入口不收集密码', async () => {
  const html = await renderToString(createSSRApp(LoginLanding))
  assert.match(html, /提取 18 个标准字段/)
  assert.match(html, /审核后，符合准入条件的案例可供检索/)
  assert.match(html, /使用项目账号登录/)
  assert.doesNotMatch(html, /<input|<form/)
  assert.doesNotMatch(html, /disabled/)
})

test('身份确认中显示状态并禁用登录，避免重复触发', async () => {
  const html = await renderToString(createSSRApp(LoginLanding, { loading: true }))
  assert.match(html, /role="status"/)
  assert.match(html, /aria-busy="true"/)
  assert.match(html, /class="login-submit"[^>]*disabled/)
  assert.match(html, /正在连接…/)
})

test('登录失败显示可读错误与重试入口，错误内容按文本转义', async () => {
  const html = await renderToString(createSSRApp(LoginLanding, { error: '<script>unsafe</script>', theme: 'dark' }))
  assert.match(html, /role="alert"/)
  assert.match(html, /&lt;script&gt;unsafe&lt;\/script&gt;/)
  assert.doesNotMatch(html, /<script>/)
  assert.match(html, /重新登录工作区/)
  assert.match(html, /aria-label="切换浅色主题"/)
})
