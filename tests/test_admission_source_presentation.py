import json

import pytest
from test_reviewed_source_validation import fixture

from invoice_intelligence.api.presenters import present_memory_admission_detail
from invoice_intelligence.application.services.memory_governance import (
    MemoryAdmissionDetail,
    MemoryAdmissionGovernanceItem,
)
from invoice_intelligence.application.services.source_evidence_revision import SourceEvidenceSummary


@pytest.mark.parametrize("status,reasons", [
    ("eligible", ()),
    ("blocked", ("reviewed_source.not_eligible", "source.pattern_unverified")),
    ("needs_source_revision", ("source.human_confirmation_required",)),
])
def test_admission_detail_serializes_source_tuple_as_json_array(status, reasons):
    _, example, _, _, admission, _, _ = fixture()
    admission.policy_version = "memory-admission-v1"
    admission.created_at = admission.updated_at = example.created_at
    summary = SourceEvidenceSummary(
        status, reasons, example.run_id, example.document_id, "a" * 64, "evidence-1",
        {"association_candidates": []},
        diagnostics={"observations": [], "next_actions": []},
    )
    detail = MemoryAdmissionDetail(
        MemoryAdmissionGovernanceItem(admission, example), (), (), (),
        source_evidence_summary=summary,
    )
    payload = json.loads(present_memory_admission_detail(detail).model_dump_json())
    assert payload["source_evidence_summary"]["reason_codes"] == list(reasons)
    assert summary.reason_codes == reasons


def test_legacy_admission_detail_without_source_summary_remains_readable():
    _, example, _, _, admission, _, _ = fixture()
    admission.policy_version = "memory-admission-v1"
    admission.created_at = admission.updated_at = example.created_at
    detail = MemoryAdmissionDetail(MemoryAdmissionGovernanceItem(admission, example), (), (), ())
    assert present_memory_admission_detail(detail).source_evidence_summary is None
