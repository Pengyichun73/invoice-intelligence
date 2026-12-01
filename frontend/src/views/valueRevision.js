export function valueRevisionDraft(detail) {
  const summary = detail.source_evidence_summary
  return {
    exampleId: detail.example_id,
    expectedRevision: detail.revision,
    documentChecksum: summary.document_checksum,
    snapshotChecksum: summary.source_snapshot_checksum,
    value: detail.reviewed_value == null ? '' : String(detail.reviewed_value),
    isNull: detail.reviewed_value === null,
    evidenceId: '', ocrReference: '', reason: '',
  }
}

export function valueRevisionBody(draft) {
  if (!draft.reason.trim()) throw new Error('请填写更正原因')
  return {
    expected_revision: draft.expectedRevision,
    document_checksum: draft.documentChecksum,
    source_snapshot_checksum: draft.snapshotChecksum,
    corrected_value: draft.isNull ? null : draft.value,
    reason: draft.reason.trim(),
    evidence_id: draft.ocrReference ? draft.evidenceId : null,
    ocr_reference: draft.ocrReference || null,
  }
}
