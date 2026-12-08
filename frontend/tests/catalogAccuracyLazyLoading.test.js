import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { compileScript, parse } from '@vue/compiler-sfc'
import * as Vue from 'vue'
import * as icons from 'lucide-vue-next'
import * as client from '../src/api/client.js'
import * as accuracy from '../src/views/catalogAccuracyValidation.js'
import { useTaskPage } from '../src/composables/useTaskPage.js'

// 编译真实组件并用无 DOM renderer 执行其生命周期，外部接口全部隔离。
const { descriptor } = parse(readFileSync(new URL('../src/components/CatalogAccuracyValidation.vue', import.meta.url), 'utf8'))
const script = compileScript(descriptor, { id: 'accuracy-lazy', genDefaultAs: 'component' })
const body = script.content.replace(/^import .* from .*$/gm, '')
const renderer = Vue.createRenderer({
  createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
  insert() {}, remove() {}, setText() {}, setElementText() {}, patchProp() {},
  parentNode: () => null, nextSibling: () => null,
})

async function settle() {
  await new Promise(resolve => setImmediate(resolve))
  await Vue.nextTick()
}

function mount(context, active = true) {
  const calls = []
  const api = {
    memoryAccuracyValidation: async () => {
      calls.push('status')
      return { status: active ? 'active' : 'idle', fields: [], checks: [], targets: [],
        gold: { document_id: 'gold-isolated' } }
    },
    goldSources: async () => { calls.push('list'); return { items: [], next_offset: null } },
    frozenGoldDetail: async id => { calls.push(`detail:${id}`); return { fields: {} } },
    goldSource: async id => { calls.push(`source:${id}`); return { page_count: 1 } },
    goldPage: async id => { calls.push(`image:${id}`); return new Blob(['isolated']) },
  }
  const bindings = { ...Vue, ...icons, ...client, ...accuracy, governanceApi: api }
  const names = Object.keys(script.imports)
  const component = new Function(...names, `${body}\nreturn component`)(...names.map(name => bindings[name]))
  component.render = () => null
  const vnode = Vue.h(component, { indexVersion: 'case-isolated', indexActive: active, kind: 'memory' })
  const root = {}
  renderer.render(vnode, root)
  context.after(() => renderer.render(null, root))
  return { calls, state: vnode.component.setupState }
}

test('已激活验收展开只读状态，Gold 原件按需读取且收起重开不重复请求', async context => {
  const { calls, state } = mount(context)
  await settle()
  assert.deepEqual(calls, ['status'])
  state.state.documentId = 'gold-isolated'
  await settle()
  assert.deepEqual(calls, ['status'])
  state.toggleOriginal({ target: { open: true } })
  await settle()
  assert.deepEqual(calls.slice(1), ['detail:gold-isolated', 'source:gold-isolated', 'image:gold-isolated'])
  state.toggleOriginal({ target: { open: false } })
  state.toggleOriginal({ target: { open: true } })
  await settle()
  assert.equal(calls.length, 4)
})

test('待发布验收可读Gold列表，但未展开原件不请求图片', async context => {
  const { calls, state } = mount(context, false)
  await settle()
  assert.deepEqual(calls, ['status', 'list'])
  state.state.documentId = 'another-gold'
  await settle()
  assert.deepEqual(calls, ['status', 'list'])
})

test('案例版本首屏只读取摘要，完整核验由按钮触发且旧响应不能覆盖新版本', async context => {
  const { descriptor: page } = parse(readFileSync(new URL('../src/views/IndexGovernance.vue', import.meta.url), 'utf8'))
  const compiled = compileScript(page, { id: 'index-lazy', genDefaultAs: 'component' })
  const source = compiled.content.replace(/^import[\s\S]*?from '[^']+'\r?$/gm, '')
  const calls = []
  let resolveVerification
  const api = {
    indexes: async () => ({ versions: ['case-one', 'case-two'] }),
    fieldSemanticIndexes: async () => ({ versions: [] }),
    ocrMetrics: async () => ({}),
    index: async (version, options) => {
      calls.push([version, options])
      if (!options?.summaryOnly) return new Promise(resolve => { resolveVerification = resolve })
      return { index_version: version, is_active: true, projection_counts: { indexed: 90 } }
    },
    exampleIndexHealth: async () => { throw new Error('首屏不能检查Milvus') },
  }
  const bindings = { ...Vue, ...icons, ...client, governanceApi: api,
    useTaskPage,
    useNotifications: () => ({}), sourceReason: value => value, semanticActivationProblems: () => [],
    ActionDialog: {}, CatalogAccuracyValidation: {}, PageHeader: {}, ResourceState: {}, StatusBadge: {},
  }
  const names = Object.keys(compiled.imports)
  const component = new Function(...names, `${source}\nreturn component`)(...names.map(name => bindings[name]))
  component.render = () => null
  const vnode = Vue.h(component)
  const root = {}
  renderer.render(vnode, root)
  context.after(() => renderer.render(null, root))
  await settle()
  const state = vnode.component.setupState
  assert.deepEqual(calls, [['case-one', { summaryOnly: true }]])
  assert.equal(state.caseAccuracyOpen, false)
  assert.equal(state.caseHealth.result, null)
  const verification = state.verifyCaseIndex()
  state.caseVersion = 'case-two'
  await state.loadCaseIndex()
  resolveVerification({ index_version: 'case-one', effective_memory_mode: 'apply' })
  await verification
  assert.equal(state.caseState.index.index_version, 'case-two')
  assert.equal(state.caseState.index.effective_memory_mode, undefined)
})
