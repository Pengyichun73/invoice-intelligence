import test from 'node:test'
import assert from 'node:assert/strict'
import { createRenderer, defineComponent, h, nextTick, provide, ref } from 'vue'
import { taskWorkspaceKey, useTaskPage } from '../src/composables/useTaskPage.js'

const renderer = createRenderer({ createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
  insert() {}, remove() {}, setText() {}, setElementText() {}, patchProp() {}, parentNode: () => null, nextSibling: () => null })
async function settle() { await nextTick(); await new Promise(resolve => setImmediate(resolve)); await nextTick() }

test('恢复仅读取目标，切换显示模式及本页更新引用不会再次读取或执行动作', async context => {
  const route = ref({ page: 'indexes', mode: 'guided', step: 'select', refs: { indexVersion: 'first' } })
  const selected = ref('')
  const reads = [], decisions = [], reports = []
  let task
  const child = defineComponent({ setup() {
    task = useTaskPage('indexes', () => ({ available: ['select'], refs: { indexVersion: selected.value || null } }), async refs => {
      reads.push(refs.indexVersion)
      selected.value = refs.indexVersion
    })
    return () => null
  } })
  const parent = defineComponent({ setup() {
    provide(taskWorkspaceKey, { route, publish(page, report) {
      reports.push(report)
      if (report.refs.indexVersion) route.value = { ...route.value, refs: { indexVersion: report.refs.indexVersion } }
    }, clearDraft: page => decisions.push(page), navigate: value => { route.value = value } })
    return () => h(child)
  } })
  const root = {}
  renderer.render(h(parent), root)
  context.after(() => renderer.render(null, root))
  await settle()
  assert.deepEqual(reads, ['first'])
  route.value = { ...route.value, mode: 'expert' }
  await settle()
  assert.deepEqual(reads, ['first'])
  selected.value = 'selected-in-page'
  await settle()
  assert.deepEqual(reads, ['first'])
  route.value = { ...route.value, refs: { indexVersion: 'second' } }
  await settle()
  assert.deepEqual(reads, ['first', 'second'])
  assert.deepEqual(decisions, [])
  assert.equal(task.show('select'), true)
  assert.ok(reports.length > 0)
})
