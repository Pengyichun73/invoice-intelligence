import test from 'node:test'
import assert from 'node:assert/strict'
import { reactive } from 'vue'
import { appendBoundaryRegion, boundaryDraftErrors, boundaryDraftKey, createBoundaryDraft, removeBoundaryRegion, serializeBoundaryGroups } from '../src/views/boundaryEditing.js'

const region = (page = 1, left = 0, right = .4) => ({ page_number: page, left, top: .1, right, bottom: .9 })

test('Vue响应式边界可复制且文件、批次草稿不共享坐标', () => {
  const source = reactive({ revision: 1, groups: [{ regions: [region()] }] })
  const first = createBoundaryDraft(source)
  const second = createBoundaryDraft(source)
  first.groups[0].regions[0].left = .2
  assert.equal(second.groups[0].regions[0].left, 0)
  assert.equal(source.groups[0].regions[0].left, 0)
  assert.notEqual(boundaryDraftKey('batch-a', 'file-a'), boundaryDraftKey('batch-b', 'file-a'))
  assert.notEqual(boundaryDraftKey('batch-a', 'file-a'), boundaryDraftKey('batch-a', 'file-b'))
  assert.equal(first.revision, 1)
})

test('默认连续框选新建票据，跨页合并必须显式指定已有票据', () => {
  const draft = createBoundaryDraft({ revision: 2, groups: [] })
  assert.equal(appendBoundaryRegion(draft, region()), true)
  assert.equal(appendBoundaryRegion(draft, region(1, .5, 1)), true)
  assert.equal(appendBoundaryRegion(draft, region(2), 0), true)
  assert.deepEqual(draft.groups.map(group => group.regions.map(item => item.sequence)), [[1, 3], [2]])
  assert.equal(draft.dirty, true)
  assert.deepEqual(boundaryDraftErrors(draft, 2), [])
  assert.equal(serializeBoundaryGroups(draft)[0].regions.length, 2)
  assert.deepEqual(Object.keys(serializeBoundaryGroups(draft)[0].regions[0]).sort(), ['bottom', 'left', 'page_number', 'right', 'top'])
})

test('删除空组不留下重复票据编号，新增框编号不复用删除编号', () => {
  const draft = createBoundaryDraft({ revision: 1, groups: [] })
  appendBoundaryRegion(draft, region())
  appendBoundaryRegion(draft, region(1, .5, 1))
  removeBoundaryRegion(draft, 0, 0)
  appendBoundaryRegion(draft, region())
  assert.deepEqual(draft.groups.map(group => group.regions[0].sequence), [2, 3])
})

test('框选缺页、重叠、越界及超出五张票据不能正常保存', () => {
  const draft = createBoundaryDraft({ revision: 1, groups: [] })
  assert.ok(boundaryDraftErrors(draft, 1).length)
  assert.equal(appendBoundaryRegion(draft, { ...region(), right: 2 }), false)
  appendBoundaryRegion(draft, region())
  assert.ok(boundaryDraftErrors(draft, 2).length)
  appendBoundaryRegion(draft, region())
  assert.match(boundaryDraftErrors(draft, 1)[0], /重叠/)
  appendBoundaryRegion(draft, region(2))
  appendBoundaryRegion(draft, region(3))
  appendBoundaryRegion(draft, region(4))
  assert.equal(appendBoundaryRegion(draft, region(5)), false)
})
