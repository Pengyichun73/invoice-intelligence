import test from 'node:test'
import assert from 'node:assert/strict'
import { aliasDirectoryContains, aliasPublicationLabel, groupAliasRecords, isOwnCanonicalLabel } from '../src/views/aliasGrouping.js'

test('仅排除本字段标准名称，保留跨字段冲突及真实别名', () => {
  const definitions = [{ canonical_field_path: 'bookkeeping_datetime', display_name: '入账日期' },
    { canonical_field_path: 'invoice_date', display_name: '发票日期' }]
  for (const alias_text of ['入账日期', '入账日期：', 'bookkeeping_datetime']) {
    assert.equal(isOwnCanonicalLabel({ canonical_field_path: 'bookkeeping_datetime', alias_text }, definitions), true)
  }
  assert.equal(isOwnCanonicalLabel({ canonical_field_path: 'invoice_date', alias_text: '入账日期', canonical_collision: true }, definitions), false)
  assert.equal(isOwnCanonicalLabel({ canonical_field_path: 'bookkeeping_datetime', alias_text: '记账日' }, definitions), false)
  assert.equal(isOwnCanonicalLabel({ canonical_field_path: 'bookkeeping_datetime', alias_text: '入账日期', is_negative: true }, definitions), false)
  assert.equal(isOwnCanonicalLabel({ canonical_field_path: 'bookkeeping_datetime', alias_text: '入账日期' }, []), false)
})

const base = { alias_id: 'a', schema_version: '5.0.0', document_type: 'invoice',
  canonical_field_path: 'buyer_name', normalized_alias: '名称', alias_text: '名称',
  context_anchors: [], status: 'approved', revision: 1, updated_at: '2026-10-13T00:00:00Z' }
test('目录收录不标为索引激活，缺约束明确待核对', () => {
  const definition = { ...base, aliases: [base] }
  assert.equal(aliasPublicationLabel(base, definition), '已加入当前字段目录')
  assert.equal(aliasPublicationLabel(base, { ...definition, aliases: [] }), '已批准，待加入当前字段目录')
  assert.equal(aliasPublicationLabel({ ...base, context_anchors: undefined }, definition), '发布状态待核对')
  assert.equal(aliasPublicationLabel({ ...base, status: 'pending' }, { ...definition, aliases: [] }), '')
})

const anchor = { anchor_id: 'x', text: '购方', normalized_text: '购方', relation: 'above', max_distance: null, is_negative: false }

test('同约束跨策略记录分组，主记录取最新候选，保留状态、ID和支持数量', () => {
  const records = [base, { ...base, alias_id: 'b', status: 'suspended', revision: 2,
    updated_at: '2026-10-14T00:00:00Z', policy_version: 'new', support: { source_count: 3 } },
  { ...base, alias_id: 'catalog', catalogAlias: true, updated_at: '2026-10-15T00:00:00Z' }]
  const [group] = groupAliasRecords(records)
  assert.equal(group.records.length, 3)
  assert.equal(group.primary.alias_id, 'b')
  assert.equal(group.primary.status, 'suspended')
  assert.equal(group.primary.support.source_count, 3)
  assert.equal(group.historyCount, 2)
  assert.equal(base.revision, 1)
})

test('角色、字段、文档类型、Schema、距离及正负约束不同不能合并', () => {
  const item = { ...base, context_anchors: [anchor] }
  for (const changed of [{ canonical_field_path: 'seller_name' }, { schema_version: '4.0.0' },
    { document_type: 'other' }, { is_negative: true },
    { context_anchors: [{ ...anchor, text: '销货方', normalized_text: '销货方' }] },
    { context_anchors: [{ ...anchor, max_distance: 45 }] },
    { context_anchors: [{ ...anchor, is_negative: true }] },
    { context_anchors: [{ ...anchor, relation: 'same_line' }] }]) {
    assert.equal(groupAliasRecords([item, { ...item, ...changed, alias_id: 'b' }]).length, 2)
  }
})

test('约束顺序及引用ID不影响等价，缺失契约保持独立', () => {
  const other = { ...anchor, text: '角色', normalized_text: '角色' }
  assert.equal(groupAliasRecords([{ ...base, context_anchors: [anchor, other] },
    { ...base, alias_id: 'b', context_anchors: [other, { ...anchor, anchor_id: 'new' }] }]).length, 1)
  assert.equal(groupAliasRecords([base, { ...base, alias_id: 'b', context_anchors: undefined }]).length, 2)
})

test('目录可见性比较完整约束，不能只凭同名显示已激活', () => {
  const definition = { ...base, aliases: [{ ...base, context_anchors: [anchor] }] }
  assert.equal(aliasDirectoryContains(base, definition), false)
  assert.equal(aliasDirectoryContains({ ...base, context_anchors: [anchor] }, definition), true)
})
