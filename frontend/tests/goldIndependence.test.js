import test from 'node:test'
import assert from 'node:assert/strict'
import { goldReferenceContext, loadCurrentGoldSource, loadGoldReferenceDrafts } from '../src/views/goldIndependence.js'

test('切换原件时迟到的详情不得覆盖当前checksum和页数', async () => {
  let generation = 1
  let resolveOld
  let detail = null
  const first = loadCurrentGoldSource({ load: () => new Promise(resolve => { resolveOld = resolve }),
    current: () => generation === 1, apply: value => { detail = value } })
  generation = 2
  await loadCurrentGoldSource({ load: async () => ({ document_checksum: 'B', page_count: 2 }),
    current: () => generation === 2, apply: value => { detail = value } })
  resolveOld({ document_checksum: 'A', page_count: 1 })
  assert.equal(await first, false)
  assert.deepEqual(detail, { document_checksum: 'B', page_count: 2 })
})

test('独立核对不请求本轮模型结果，只读取人工作参考且不自动预填', async () => {
  const calls = []
  await loadGoldReferenceDrafts({ independent: true,
    loadRun: () => calls.push('model'), loadHuman: prefill => calls.push(['human', prefill]) })
  assert.deepEqual(calls, [['human', false]])
})

test('辅助模式需要显式选择，迟到结果不能覆盖独立视图', async () => {
  const calls = []
  await loadGoldReferenceDrafts({ independent: false, current: () => false,
    loadRun: () => calls.push('model'), loadHuman: () => calls.push('human') })
  assert.deepEqual(calls, [])
})

test('参考上下文绑定原件且丢弃值，不接受跨原件或非Schema字段', () => {
  const detail = { document_id: 'doc', document_checksum: 'checksum', fields: {
    invoice_number: { status: 'confirmed', value: 'private-synthetic' },
    buyer_name: { status: 'ai_only' }, unknown: { status: 'confirmed' },
  } }
  const result = goldReferenceContext(detail, 'doc', 'checksum', ['invoice_number', 'buyer_name'])
  assert.equal(result.human.length, 1)
  assert.equal(result.ai.length, 1)
  assert.equal(JSON.stringify(result).includes('private-synthetic'), false)
  assert.equal(goldReferenceContext(detail, 'other', 'checksum', ['invoice_number']), null)
})
