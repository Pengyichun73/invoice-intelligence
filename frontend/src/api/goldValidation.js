// 当前前端字段表单与 InvoiceExtraction Schema 5.0.0 同步；历史记录仍读取其原版本。
export const CURRENT_GOLD_SCHEMA_VERSION = '5.0.0'

export function isGoldDateField(path, schemaVersion) {
  return path === 'invoice_date' || (path === 'bookkeeping_datetime' && schemaVersion === '5.0.0')
}

export function normalizeGoldDate(value) {
  if (typeof value !== 'string' || !/^\d{4}([-/])\d{2}\1\d{2}$/.test(value)) return null
  const [year, month, day] = value.split(/[-/]/).map(Number)
  if (year < 1) return null
  const date = new Date(0)
  date.setUTCFullYear(year, month - 1, day)
  if (date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 || date.getUTCDate() !== day) return null
  return value.replaceAll('/', '-')
}

export function goldValidationMessage(payload, labels) {
  if (payload?.code !== 'unprocessable_entity' || typeof payload.message !== 'string') return null
  const prefix = 'Gold field validation failed:'
  if (!payload.message.startsWith(prefix)) return null
  const reasons = {
    date_format: '必须使用有效的 YYYY-MM-DD 或 YYYY/MM/DD 年月日，不填写时分秒',
    decimal_parsing: '必须填写数字金额，不含货币符号、千位逗号或大写金额文字',
    decimal_type: '必须填写数字金额',
    decimal_not_finite: '必须填写有限数字金额',
    string_type: '必须填写文本',
    date_from_datetime_parsing: '必须填写有效年月日',
    date_from_datetime_inexact: '必须填写年月日，不填写时分秒',
    missing: '缺少值',
    invalid_state: '请选择当前原件可读、不存在或无法辨认',
    state_value_conflict: '字段状态与值不一致；可读字段须有值，不存在或不可辨认须为空',
    evidence_missing: '缺少有效页码、框位或框内实际可见原文',
  }
  const messages = payload.message.slice(prefix.length).split(';').map((item) => {
    const [path, reason, extra] = item.split(':')
    return !extra && labels[path] && reasons[reason]
      ? `${labels[path]}：${reasons[reason]}` : null
  }).filter(Boolean)
  return messages.length ? messages.join('；') : null
}
