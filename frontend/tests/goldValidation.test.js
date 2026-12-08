import assert from 'node:assert/strict'
import test from 'node:test'
import { CURRENT_GOLD_SCHEMA_VERSION, isGoldDateField, normalizeGoldDate, goldValidationMessage } from '../src/api/goldValidation.js'
import { ApiError, INVOICE_FIELDS } from '../src/api/client.js'

test('Schema5两日期均使用date，历史入账datetime保留', () => {
  assert.equal(CURRENT_GOLD_SCHEMA_VERSION, '5.0.0')
  assert.equal(isGoldDateField('bookkeeping_datetime', '5.0.0'), true)
  assert.equal(isGoldDateField('bookkeeping_datetime', '4.0.0'), false)
  assert.equal(isGoldDateField('invoice_date', '4.0.0'), true)
})

test('两种年月日格式归一化，拒绝无效日期及混合分隔符', () => {
  assert.equal(normalizeGoldDate('2026-08-10'), '2026-08-10')
  assert.equal(normalizeGoldDate('2026/08/10'), '2026-08-10')
  assert.equal(normalizeGoldDate('2028/02/29'), '2028-02-29')
  for (const value of ['2026/02/29', '2026/13/01', '2026/08-10', '0000/01/01', '2026/08/10 12:00']) {
    assert.equal(normalizeGoldDate(value), null)
  }
})

test('只展示固定字段和已知原因，不输出原请求值或任意错误正文', () => {
  const payload = { code: 'unprocessable_entity',
    message: 'Gold field validation failed:bookkeeping_datetime:date_format;invoice_total_tax_price:decimal_parsing' }
  const message = goldValidationMessage(payload, INVOICE_FIELDS)
  assert.ok(message.includes('入账日期'))
  assert.ok(message.includes('数字金额'))
  const error = new ApiError(422, payload.code, '请求字段校验失败', payload)
  assert.equal(error.goldValidationError, message)
  assert.equal(error.payload, null)
  assert.equal(goldValidationMessage({ ...payload,
    message: 'Gold field validation failed:tenant_id:string_type;invoice_number:secret_value' }, INVOICE_FIELDS), null)
})
