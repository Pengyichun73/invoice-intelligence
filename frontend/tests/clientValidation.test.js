import assert from 'node:assert/strict'
import test from 'node:test'
import { apiRequest, requestValidationFields, localizedText, formatFieldValue } from '../src/api/client.js'

test('审核原因中文化且字段路径和数据保持原文，null不显示未记录', () => {
  assert.equal(localizedText('Correct action must change the model value: bookkeeping_datetime'),
    '人工修正必须改变原值；原值正确时请选择“明确确认正确”：bookkeeping_datetime')
  assert.match(localizedText('Selected OCR reference conflicts with the reviewed field'), /所选 OCR 框/)
  assert.equal(formatFieldValue('is_seal', null), '空值（NULL）')
  assert.equal(formatFieldValue('is_seal', 'NULL'), 'NULL')
  assert.equal(formatFieldValue('invoice_number', '001Ab'), '001Ab')
  assert.equal(formatFieldValue('is_seal', undefined), '未记录')
})

test('仅解析固定 InvoiceExtraction 字段和已知错误类型', () => {
  const result = requestValidationFields({
    code: 'request_validation_error',
    message: 'Request validation failed: body.corrected_invoice.bookkeeping_datetime:datetime_from_date_parsing; body.corrected_invoice.invoice_date:date_from_datetime_parsing; body.corrected_invoice.tenant_id:string_type',
  })
  assert.deepEqual(result, {
    bookkeeping_datetime: '请输入有效的入账日期',
    invoice_date: '请输入有效的开票日期',
  })
})

test('非请求校验错误和未知诊断不产生字段映射', () => {
  assert.deepEqual(requestValidationFields({ code: 'unprocessable_entity', message: 'x' }), {})
  assert.deepEqual(requestValidationFields({ code: 'request_validation_error', message: 'private response' }), {})
})

test('请求校验错误不向用户展示原始远端诊断', async () => {
  const originalFetch = globalThis.fetch
  globalThis.fetch = async () => new Response(JSON.stringify({
    code: 'request_validation_error',
    message: 'Request validation failed: body.corrected_invoice.bookkeeping_datetime:datetime_from_date_parsing',
  }), { status: 422, headers: { 'Content-Type': 'application/json' } })
  try {
    await assert.rejects(
      () => apiRequest('/api/v1/reviews/run_test'),
      (error) => error.message === '请求字段校验失败'
        && error.fieldErrors.bookkeeping_datetime === '请输入有效的入账日期',
    )
  } finally {
    globalThis.fetch = originalFetch
  }
})
