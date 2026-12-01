export function canShowBenefitMetrics(status, run, scenarios) {
  return run?.status === 'completed'
    && scenarios?.run_id === run.run_id
    && (run.metrics?.diagnostic_only === true
      || (status !== 'insufficient_evidence' && run.metrics?.coverage_sufficient === true))
}
