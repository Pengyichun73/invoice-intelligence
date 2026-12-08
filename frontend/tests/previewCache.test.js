import test from 'node:test'
import assert from 'node:assert/strict'
import { nextTick, ref, watch } from 'vue'
import { createPreviewCache, previewCacheKey } from '../src/views/previewCache.js'

test('同一图片并发及已加载请求复用缓存，尺寸保留', async () => {
  let loads = 0
  let urls = 0
  const cache = createPreviewCache({ createUrl: () => `blob:${++urls}` })
  const load = async () => { loads++; return 'isolated-image' }
  const first = cache.get('page-a', load)
  const second = cache.get('page-a', load)
  assert.equal(first, second)
  const entry = await first
  entry.width = 100
  entry.height = 80
  assert.equal(await cache.get('page-a', load), entry)
  assert.equal(cache.peek('page-a').width, 100)
  assert.equal(loads, 1)
  assert.equal(urls, 1)
})

test('批次、源件或子票、文档和页码分别隔离', () => {
  const keys = [
    previewCacheKey('batch-a', 'child', 'item-a', 'doc-a', 1),
    previewCacheKey('batch-b', 'child', 'item-a', 'doc-a', 1),
    previewCacheKey('batch-a', 'source', 'item-a', 'doc-a', 1),
    previewCacheKey('batch-a', 'child', 'item-b', 'doc-a', 1),
    previewCacheKey('batch-a', 'child', 'item-a', 'doc-b', 1),
    previewCacheKey('batch-a', 'child', 'item-a', 'doc-a', 2),
  ]
  assert.equal(new Set(keys).size, keys.length)
})

test('读取失败不缓存错误，再次显式读取可成功', async () => {
  const cache = createPreviewCache({ createUrl: () => 'blob:retry' })
  await assert.rejects(cache.get('page-a', async () => { throw new Error('isolated failure') }))
  assert.equal(cache.peek('page-a'), undefined)
  assert.equal((await cache.get('page-a', async () => 'image')).url, 'blob:retry')
})

test('清除时释放已加载URL，旧迟到响应不污染新缓存', async () => {
  const revoked = []
  let resolve
  const cache = createPreviewCache({ createUrl: value => `blob:${value}`, revokeUrl: url => revoked.push(url) })
  await cache.get('loaded', async () => 'loaded')
  const old = cache.get('pending', () => new Promise(done => { resolve = done }))
  await Promise.resolve()
  cache.clear()
  assert.deepEqual(revoked, ['blob:loaded'])
  const current = await cache.get('pending', async () => 'new')
  resolve('old')
  assert.equal(await old, null)
  assert.equal(cache.peek('pending'), current)
})

test('轮询替换同内容批次对象不会触发稳定来源监听', async () => {
  const state = ref({ batchId: 'batch-a', itemId: 'item-a', documentId: 'doc-a' })
  let changes = 0
  const stop = watch([() => state.value.batchId, () => state.value.itemId, () => state.value.documentId], () => { changes++ })
  state.value = { ...state.value }
  await nextTick()
  assert.equal(changes, 0)
  state.value = { ...state.value, documentId: 'doc-b' }
  await nextTick()
  assert.equal(changes, 1)
  stop()
})
