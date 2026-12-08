from dataclasses import replace

import pytest
from pydantic import ValidationError

from invoice_intelligence.api.schemas.workflows import FieldBindingReviewDecisionRequest
from invoice_intelligence.domain.field_semantics import ReviewOCRBox
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)
from invoice_intelligence.infrastructure.qwen.client import QwenRemoteClient
from invoice_intelligence.workflow.state import (
    human_correction_from_state,
    human_correction_to_state,
)
from tests.test_field_binding_manual_selection import make_evidence


def test_review_boxes_reject_mixed_scope_and_invalid_coordinates():
    first = ReviewOCRBox("r1", "Synthetic", (10, 10, 30, 30), "page-a")
    with pytest.raises(ValueError, match="one current source"):
        replace(
            make_evidence(),
            review_ocr_boxes=(first, replace(first, reference_id="r2", source_scope="page-b")),
        )
    with pytest.raises(ValueError):
        replace(first, bounding_box=(10, 10, 0, 0))


def test_http_reference_index_exclusive_and_checkpoint_roundtrip():
    base = {
        "evidence_id": "e",
        "selected_canonical_field_path": "invoice_number",
        "reason": "Checked",
    }
    with pytest.raises(ValidationError):
        FieldBindingReviewDecisionRequest(
            **base, selected_association_index=0, selected_ocr_reference="ref"
        )
    raw = {
        "corrected_invoice": None,
        "fields": [],
        "reviewer_id": "trusted-reviewer",
        "document_type": None,
        "field_bindings": [{**base, "action": "map", "selected_ocr_reference": "ref"}],
    }
    correction = human_correction_from_state(raw)
    assert human_correction_from_state(human_correction_to_state(correction)) == correction
    payload = SQLAlchemyBusinessRepository._human_correction_payload(correction)
    assert SQLAlchemyBusinessRepository._human_correction_from_payload(payload) == correction


def test_structured_failure_diagnostics_never_include_values():
    with pytest.raises(ValidationError) as failure:
        FieldBindingReviewDecisionRequest(
            evidence_id="e",
            reason="Checked",
            selected_canonical_field_path="invoice_number",
            selected_association_index="PRIVATE_VALUE",
        )
    details = QwenRemoteClient._error_details(failure.value)
    assert details["failure_stage"] == "structured_response_validation"
    assert "PRIVATE_VALUE" not in str(details)
    assert "input" not in str(details)
