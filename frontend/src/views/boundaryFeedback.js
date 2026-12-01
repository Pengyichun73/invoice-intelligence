export function boundaryFeedback(batch) {
  const pending = (batch?.files || []).filter(file => file.status === 'needs_review'
    && file.error_code?.startsWith('boundary_'))
  if (!pending.length) return ''
  const reasons = [...new Set(pending.map(file => ({
    boundary_schema_invalid: '边界识别返回格式不符合要求',
    boundary_content_missing: '边界识别未返回可读取内容',
    boundary_geometry_invalid: '票据区域坐标、重叠或页面覆盖未通过校验',
  })[file.error_code] || '边界识别结果未通过校验'))]
  return `${reasons.join('；')}。已停止重复请求，请逐文件确认票据区域；尚未开始字段提取。`
}
