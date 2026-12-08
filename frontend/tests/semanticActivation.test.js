import test from 'node:test'
import assert from 'node:assert/strict'
import { semanticActivationProblems } from '../src/views/semanticActivation.js'

test('缺失验收引用时明确阻止提交，填写发布原因不能解除', () => {
  const problems = semanticActivationProblems('', '', '发布目录')
  assert.equal(problems.length, 2)
  assert.match(problems[0], /验收对象/)
  assert.match(problems[1], /checksum/)
})

test('验收引用及原因满足API格式，存在性仍由后端核验', () => {
  assert.deepEqual(semanticActivationProblems(' object ', 'a'.repeat(64), ' 发布 '), [])
  assert.equal(semanticActivationProblems('object', 'A'.repeat(64), '发布').length, 1)
  assert.equal(semanticActivationProblems('object', 'a'.repeat(63), '发布').length, 1)
  assert.equal(semanticActivationProblems('object', 'a'.repeat(64), ' ').length, 1)
})

test('超过接口长度限制不能提交', () => {
  assert.equal(semanticActivationProblems('x'.repeat(129), 'a'.repeat(64), 'x'.repeat(2001)).length, 2)
})
