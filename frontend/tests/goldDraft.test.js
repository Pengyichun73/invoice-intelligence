import assert from 'node:assert/strict'
import test from 'node:test'
import { reactive } from 'vue'
import { copyGoldFields, goldDraftDifferences, prefillGoldDraft } from '../src/views/goldDraft.js'
import { governanceApi } from '../src/api/governance.js'
import { ApiError } from '../src/api/client.js'

const empty = () => ({ state: '', value: '', page_number: '', bounding_box: '', observed_text: '' })
const fields = { invoice_number: { state: 'present', value: '0001', page_number: 1,
  bounding_box: [0.1, 0.2, 0.3, 0.4], observed_text: 'synthetic' },
is_seal: { state: 'present', value: false, page_number: 1,
  bounding_box: [0.1, 0.2, 0.3, 0.4], observed_text: 'synthetic' } }

test('两份来源及刷新快照可复制响应式对象且不改变原标注', () => {
  const source = reactive(copyGoldFields(fields))
  const snapshot = copyGoldFields(source)
  assert.deepEqual(snapshot, fields)
  snapshot.invoice_number.bounding_box[0] = 0.05
  snapshot.invoice_number.value = '0002'
  assert.equal(source.invoice_number.bounding_box[0], 0.1)
  assert.equal(source.invoice_number.value, '0001')
})

test('完整预填保留编号、状态、页码、框位、原文及布尔值', () => {
  const form = { invoice_number: empty(), is_seal: empty() }
  prefillGoldDraft(form, fields)
  assert.deepEqual(form.invoice_number, { state: 'present', value: '0001', page_number: '1',
    bounding_box: '0.1,0.2,0.3,0.4', observed_text: 'synthetic' })
  assert.equal(form.is_seal.value, 'false')
  assert.deepEqual(goldDraftDifferences(form, fields), [])
  form.invoice_number.observed_text = 'modified'
  prefillGoldDraft(form, fields)
  assert.equal(form.invoice_number.observed_text, 'modified')
  const changes = goldDraftDifferences(form, fields)
  assert.equal(changes.length, 1)
  assert.equal(changes[0].before.observed_text, 'synthetic')
  assert.equal(changes[0].after.observed_text, 'modified')
})

test('完整修订只发送表单和固定来源快照', async (context) => {
  const originalFetch = globalThis.fetch
  context.after(() => { globalThis.fetch = originalFetch })
  let request
  globalThis.fetch = async (path, options) => {
    request = { path, ...options }
    return { ok: true, status: 200, headers: new Headers(),
      async json() { return { document_id: 'new-document', status: 'open' } } }
  }
  const body = { document_checksum: 'a'.repeat(64), annotation_checksums: ['b'.repeat(64)], fields }
  const result = await governanceApi.reviseGoldDraft('source-document', body)
  assert.equal(request.path, '/api/v1/memory/gold/source-document/draft-revisions')
  assert.equal(request.method, 'POST')
  assert.deepEqual(JSON.parse(request.body), body)
  assert.equal(result.document_id, 'new-document')
})

test('来源变化与已有不同标注采用不同的安全提示', () => {
  const error = (message) => new ApiError(409, 'resource_conflict', '冲突', { message })
  assert.match(error('Gold revision source snapshot changed').goldConflict, /来源/)
  assert.match(error('Annotator already submitted different evidence').goldConflict, /修订/)
  assert.equal(error('untrusted arbitrary content').goldConflict, null)
})
