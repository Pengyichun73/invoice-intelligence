import test from 'node:test'
import assert from 'node:assert/strict'
import { boundaryFeedback } from '../src/views/boundaryFeedback.js'

test('格式失败与几何失败分别提示，不归因于字段数据', () => {
  const message = boundaryFeedback({ files: [
    { status: 'needs_review', error_code: 'boundary_schema_invalid' },
    { status: 'needs_review', error_code: 'boundary_geometry_invalid' },
  ] })
  assert.match(message, /返回格式/)
  assert.match(message, /坐标、重叠或页面覆盖/)
  assert.match(message, /尚未开始字段提取/)
})

test('已确认文件保留历史错误，但不继续提示人工确认', () => {
  assert.equal(boundaryFeedback({ files: [
    { status: 'proposed', error_code: 'boundary_schema_invalid' },
  ] }), '')
  assert.equal(boundaryFeedback(null), '')
})

test('混合状态仅提示仍待确认文件的错误', () => {
  const message = boundaryFeedback({ files: [
    { status: 'proposed', error_code: 'boundary_geometry_invalid' },
    { status: 'needs_review', error_code: 'boundary_content_missing' },
  ] })
  assert.match(message, /未返回可读取内容/)
  assert.doesNotMatch(message, /重叠/)
})
