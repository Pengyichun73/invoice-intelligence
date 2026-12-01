export function latestDeterministicAssessment(detail) {
  if (!detail) return undefined
  const policy = detail.approval_policy_version ?? detail.policy_version
  return (detail.assessments || []).filter((item) =>
    item.source === 'deterministic' && item.policy_version === policy,
  ).reduce((latest, item) => {
    if (!latest) return item
    const time = Date.parse(item.assessed_at)
    const previous = Date.parse(latest.assessed_at)
    return time > previous || (time === previous && item.assessment_id > latest.assessment_id)
      ? item : latest
  }, undefined)
}
