from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import HumanCorrectionError
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldSemanticBindingService,
)
from invoice_intelligence.domain.field_semantics import (
    FieldBindingDecisionAuthority,
    FieldBindingDecisionSummary,
    FieldBindingEvidence,
    FieldBindingReviewDecision,
    FieldBindingStatus,
    FieldSemanticCatalogVersion,
)
from invoice_intelligence.domain.workflow import WorkflowIdentity


def make_review_service(definition):
    service = object.__new__(FieldSemanticBindingService)
    service._schema_version = "3.0.0"
    service._catalog = SimpleNamespace(get_definition=AsyncMock(return_value=definition))
    service._query_facts_resolver = SimpleNamespace(current_facts=lambda _: None)
    service._alias_learning = SimpleNamespace(record_human_mapping=AsyncMock(
        return_value=SimpleNamespace(support=SimpleNamespace(support_id="support-1")),
    ))
    return service


def make_evidence():
    summary = FieldBindingDecisionSummary(
        decision_id="decision-1", evidence_id="evidence-1",
        document_type="InvoiceExtraction", schema_version="3.0.0",
        status=FieldBindingStatus.REVIEW_REQUIRED,
        selected_canonical_field_path=None, reason_codes=("field_binding.ambiguous",),
        catalog_version=FieldSemanticCatalogVersion("catalog-1"),
        index_version=None, policy_version="v1",
        authority=FieldBindingDecisionAuthority.DETERMINISTIC_POLICY,
        top1_score=None, top2_score=None, score_margin=None, requires_review=True,
    )
    return FieldBindingEvidence(
        evidence_id="evidence-1", document_id="document-1", page_number=1,
        image_reference="document-1/page-1", observed_label="DN/CN",
        normalized_label="dn/cn", nearby_text=(),
        candidate_field_paths=("invoice_number",), binding_decision=summary,
    )


@pytest.mark.asyncio
async def test_reviewer_can_select_schema_field_outside_model_shortlist():
    service = make_review_service(SimpleNamespace(is_valid=True))
    result = await service.confirm_reviewed_binding(
        tenant_id="tenant-1",
        identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
        reviewer_id="reviewer-1", invoice=None, evidence=make_evidence(),
        review=FieldBindingReviewDecision(
            evidence_id="evidence-1", selected_canonical_field_path="is_seal",
            reason="Current document shows DN/CN",
        ),
    )
    assert result.binding_decision.selected_canonical_field_path == "is_seal"
    assert result.candidate_field_paths == ("invoice_number", "is_seal")


@pytest.mark.asyncio
async def test_reviewer_cannot_select_field_missing_from_schema():
    service = make_review_service(None)
    with pytest.raises(HumanCorrectionError):
        await service.confirm_reviewed_binding(
            tenant_id="tenant-1",
            identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
            reviewer_id="reviewer-1", invoice=None, evidence=make_evidence(),
            review=FieldBindingReviewDecision(
                evidence_id="evidence-1", selected_canonical_field_path="unknown_field",
                reason="Unrecognized field",
            ),
        )
