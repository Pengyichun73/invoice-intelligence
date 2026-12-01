export function semanticActivationProblems(objectId, checksum, reason) {
  const problems = []
  const id = (objectId || '').trim()
  if (!id || id.length > 128) problems.push('请提供正式目录准确性验收对象 ID（1至128字符）')
  if (!/^[a-f0-9]{64}$/.test((checksum || '').trim())) {
    problems.push('请提供验收记录的64位小写十六进制 checksum')
  }
  const text = (reason || '').trim()
  if (!text || text.length > 2000) problems.push('请填写发布原因（1至2000字符）')
  return problems
}
