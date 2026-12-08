import assert from 'node:assert/strict'
import test from 'node:test'
import { contextConflictGroups, catalogConflictLabel } from '../src/views/catalogMergeDiagnostics.js'

const anchor = { normalized_text: 'section', text: 'section', relation: 'same_block',
  max_distance: 45, is_negative: false }
const source = { alias_id: 'a', document_type: 'InvoiceExtraction',
  canonical_field_path: 'invoice_collection_type_desc', normalized_alias: 'method',
  alias_text: 'method', is_negative: false, context_anchors: [anchor] }
const preview = sources => ({ conflicts: ['context_anchor_conflict'], effective_sources: sources })

test('对比有效来源的距离和正负向约束，不误合并跨字段来源', () => {
  const changed = { ...source, alias_id: 'b', context_anchors: [{ ...anchor, max_distance: null }] }
  const unrelated = { ...source, alias_id: 'c', canonical_field_path: 'buyer_name' }
  const groups = contextConflictGroups(preview([source, changed, unrelated]))
  assert.equal(groups.length, 1)
  assert.deepEqual(groups[0].sources.map(item => item.alias_id), ['a', 'b'])
  assert.equal(contextConflictGroups(preview([source, { ...source, alias_id: 'd' }])).length, 0)
  assert.equal(contextConflictGroups(preview([source, { ...source, alias_id: 'e',
    context_anchors: [{ ...anchor, is_negative: true }] }])).length, 1)
})

test('只使用有效来源，旧响应不伪造约束，未知原因码保留', () => {
  assert.deepEqual(contextConflictGroups({ conflicts: ['context_anchor_conflict'], sources: [source] }), [])
  assert.deepEqual(contextConflictGroups(null), [])
  assert.equal(catalogConflictLabel('unknown'), 'unknown')
  assert.equal(catalogConflictLabel('context_anchor_conflict'), '同一别名的上下文约束不一致')
})
