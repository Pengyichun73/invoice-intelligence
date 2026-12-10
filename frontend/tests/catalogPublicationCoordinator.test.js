import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { compileScript, compileTemplate, parse } from '@vue/compiler-sfc'
import { aliasPublicationLabel, filterCatalogVersions, preserveCatalogSelection, publicationStageLabel, publicationStep } from '../src/views/catalogPublication.js'

test('发布摘要按外层发布阶段和发布范围解释生效状态', () => {
  const current = { status: 'catalog_issued', memory_validation: { status: 'issued' } }
  assert.match(publicationStep(current), /字段索引验收已签发/)
  assert.match(publicationStep({ ...current, validation_mode: 'governance' }), /字段投影已就绪/)
  assert.match(publicationStep({ ...current, status: 'waiting_switch' }), /等待运维/)
  assert.match(publicationStep({ ...current, status: 'rolled_back', overview: { runtime_available: true } }), /原发布组合已恢复。可执行受控切换/)
  assert.match(publicationStep({ status: 'completed', release_scope: 'field_only' }), /字段目录和字段索引已生效/)
  assert.match(publicationStep({ status: 'completed', release_scope: 'paired' }), /字段与案例组合已生效/)
})

test('概览失败不会阻断发布列表，且保留已加载数据', async () => {
  const source = readFileSync(new URL('../src/views/FieldSemantics.vue', import.meta.url), 'utf8')
  const body = source.match(/async function loadPublicationRecords\(\) \{([\s\S]*?)\n\}/)[1]
  const load = new (Object.getPrototypeOf(async function () {}).constructor)('publication', 'governanceApi', body)
  const publication = { overview: { saved: true }, records: [], error: 'old' }
  let resolveOverview
  let listRead = false
  const pending = load(publication, {
    catalogPublicationOverview: () => new Promise((resolve, reject) => { resolveOverview = reject }),
    catalogPublications: async () => { listRead = true; return [{ publication_id: 'saved' }] },
  })
  assert.equal(listRead, true)
  resolveOverview(new Error('概览读取超时'))
  await pending
  assert.deepEqual(publication.records, [{ publication_id: 'saved' }])
  assert.deepEqual(publication.overview, { saved: true })
  assert.equal(publication.recordsError, '概览读取超时')
  assert.equal(publication.error, 'old')
})

test('刷新仅恢复可信列表内的上次发布，不能读取其他记录', async () => {
  const source = readFileSync(new URL('../src/views/FieldSemantics.vue', import.meta.url), 'utf8')
  const body = source.match(/async function loadPublicationRecords\(\) \{([\s\S]*?)\n\}/)[1]
  const load = new (Object.getPrototypeOf(async function () {}).constructor)(
    'publication', 'governanceApi', 'sessionStorage', 'readPublication', 'directoryView', body)
  for (const selected of ['saved', 'unavailable']) {
    const reads = []
    const view = { value: 'current' }
    await load({ current: null, busy: false, records: [], error: '' }, {
      catalogPublicationOverview: async () => ({}),
      catalogPublications: async () => [{ publication_id: 'saved' }],
    }, { getItem: () => selected }, async id => { reads.push(id) }, view)
    assert.deepEqual(reads, selected === 'saved' ? ['saved'] : [])
    assert.equal(view.value, selected === 'saved' ? 'progress' : 'current')
  }
})

test('批准与生效分离，逐规则状态以 Application 返回为准', () => {
  const item = { status: 'approved', canonical_field_path: 'attribute_1', normalized_alias: '供应商代码', promoted_catalog_version: 'new' }
  const rules = [{ catalog_version: 'new', field_path: 'attribute_1', normalized_alias: '供应商代码', is_negative: false, publication_status: 'pending' }]
  const overview = { release_status: 'consistent', alias_publication: rules }
  assert.equal(aliasPublicationLabel(item, [], overview), '已批准待发布')
  rules[0].publication_status = 'released'
  assert.equal(aliasPublicationLabel(item, [], overview), '已纳入正式使用目录')
  rules[0].publication_status = 'blocked'
  assert.equal(aliasPublicationLabel(item, [], overview), '已纳入活动目录，正式发布未核验一致')
  rules[0].field_path = 'seller_name'
  assert.equal(aliasPublicationLabel(item, [], overview), '已批准，当前有效发布规则未确认')
})

test('刷新保留空选择、失效选择和输入顺序，不静默替换目录', () => {
  assert.deepEqual(preserveCatalogSelection([], ['missing', 'old', 'missing']), ['missing', 'old'])
  assert.deepEqual(preserveCatalogSelection([{ catalog_version: 'active', is_valid: true }], []), [])
  const versions = ['historical', 'invalid', 'included', 'pending', 'active'].map(publication_status => ({ publication_status }))
  assert.deepEqual(filterCatalogVersions(versions, 'history').map(item => item.publication_status), ['historical', 'invalid', 'included'])
  assert.equal(publicationStageLabel('in_progress_or_unknown'), '执行中或结果未确认')
  assert.equal(publicationStageLabel('publication_changed'), '发布状态已变化')
})

for (const file of ['components/CatalogMergePanel.vue', 'components/CatalogPublicationProgress.vue', 'components/ActionDialog.vue', 'views/FieldSemantics.vue']) {
  test(`集中发布组件可编译：${file}`, () => {
    const filename = new URL(`../src/${file}`, import.meta.url)
    const { descriptor, errors } = parse(readFileSync(filename, 'utf8'), { filename: file })
    assert.deepEqual(errors, [])
    const script = compileScript(descriptor, { id: file })
    const template = compileTemplate({ source: descriptor.template.content, filename: file, id: file, compilerOptions: { bindingMetadata: script.bindings } })
    assert.deepEqual(template.errors, [])
  })
}
