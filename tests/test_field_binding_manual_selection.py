from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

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
    FieldValueAssociation,
    ReviewOCRBox,
)
from invoice_intelligence.domain.workflow import WorkflowIdentity


def make_review_service(definition):
    service = object.__new__(FieldSemanticBindingService)
    service._schema_version = "3.0.0"
    service._catalog = SimpleNamespace(get_definition=AsyncMock(return_value=definition))
    service._query_facts_resolver = SimpleNamespace(current_facts=lambda _: None)
    service._alias_learning = SimpleNamespace(
        record_human_mapping=AsyncMock(
            return_value=SimpleNamespace(support=SimpleNamespace(support_id="support-1")),
        )
    )
    return service


def make_evidence():
    summary = FieldBindingDecisionSummary(
        decision_id="decision-1",
        evidence_id="evidence-1",
        document_type="InvoiceExtraction",
        schema_version="3.0.0",
        status=FieldBindingStatus.REVIEW_REQUIRED,
        selected_canonical_field_path=None,
        reason_codes=("field_binding.ambiguous",),
        catalog_version=FieldSemanticCatalogVersion("catalog-1"),
        index_version=None,
        policy_version="v1",
        authority=FieldBindingDecisionAuthority.DETERMINISTIC_POLICY,
        top1_score=None,
        top2_score=None,
        score_margin=None,
        requires_review=True,
    )
    return FieldBindingEvidence(
        evidence_id="evidence-1",
        document_id="document-1",
        page_number=1,
        image_reference="document-1/page-1",
        observed_label="DN/CN",
        normalized_label="dn/cn",
        nearby_text=(),
        candidate_field_paths=("invoice_number",),
        binding_decision=summary,
    )


@pytest.mark.asyncio
async def test_reviewer_can_select_schema_field_outside_model_shortlist():
    service = make_review_service(SimpleNamespace(is_valid=True))
    result = await service.confirm_reviewed_binding(
        tenant_id="tenant-1",
        identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
        reviewer_id="reviewer-1",
        invoice=None,
        evidence=make_evidence(),
        review=FieldBindingReviewDecision(
            evidence_id="evidence-1",
            selected_canonical_field_path="is_seal",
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
            reviewer_id="reviewer-1",
            invoice=None,
            evidence=make_evidence(),
            review=FieldBindingReviewDecision(
                evidence_id="evidence-1",
                selected_canonical_field_path="unknown_field",
                reason="Unrecognized field",
            ),
        )


@pytest.mark.asyncio
async def test_accepted_but_unverified_binding_can_be_confirmed():
    evidence = make_evidence()
    evidence = replace(
        evidence,
        binding_decision=replace(
            evidence.binding_decision,
            status=FieldBindingStatus.ACCEPTED,
            selected_canonical_field_path="invoice_number",
            requires_review=False,
        ),
    )
    service = make_review_service(SimpleNamespace(is_valid=True))
    result = await service.confirm_reviewed_binding(
        tenant_id="tenant-1",
        identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
        reviewer_id="reviewer-1",
        invoice=None,
        evidence=evidence,
        review=FieldBindingReviewDecision(
            evidence_id=evidence.evidence_id,
            selected_canonical_field_path="is_seal",
            reason="Current document identifies DN/CN",
        ),
    )
    assert result.binding_decision.authority is FieldBindingDecisionAuthority.HUMAN_REVIEWER
    assert result.binding_decision.selected_canonical_field_path == "is_seal"
    assert not result.association_verified
    service._alias_learning.record_human_mapping.assert_awaited_once()
    assert "field_binding.learning_evidence_insufficient" in result.binding_decision.reason_codes


@pytest.mark.asyncio
async def test_verified_accepted_binding_cannot_be_confirmed_again():
    evidence = make_evidence()
    evidence = replace(
        evidence,
        current_value_unique=True,
        current_value_text="SYNTHETIC-123",
        bounding_box=(10, 10, 100, 30),
        current_value_source="ocr:inline",
        current_value_box=(10, 10, 100, 30),
        association_verified=True,
        association_candidates=(
            FieldValueAssociation(
                "invoice_number",
                (10, 10, 100, 30),
                "SYNTHETIC-123",
                "synthetic-scope",
                "inline",
                1.0,
                (),
            ),
        ),
        binding_decision=replace(
            evidence.binding_decision,
            status=FieldBindingStatus.ACCEPTED,
            selected_canonical_field_path="invoice_number",
            requires_review=False,
        ),
    )
    service = make_review_service(SimpleNamespace(is_valid=True))
    with pytest.raises(HumanCorrectionError):
        await service.confirm_reviewed_binding(
            tenant_id="tenant-1",
            identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
            reviewer_id="reviewer-1",
            invoice=None,
            evidence=evidence,
            review=FieldBindingReviewDecision(
                evidence_id=evidence.evidence_id,
                selected_canonical_field_path="invoice_number",
                reason="Confirm again",
            ),
        )
    service._alias_learning.record_human_mapping.assert_not_awaited()


class ReviewInvoice(BaseModel):
    invoice_number: str | None = None


@pytest.mark.asyncio
async def test_inline_saved_box_matches_traceable_value_fragment_without_overwriting_raw():
    box = ReviewOCRBox("inline-box", "单据编号：SYNTHETIC-123", (10, 10, 260, 30), "scope-a")
    candidate = FieldValueAssociation(
        "invoice_number",
        box.bounding_box,
        "SYNTHETIC-123",
        "scope-a",
        "inline",
        0.8,
    )
    evidence = replace(
        make_evidence(),
        observed_label="单据编号",
        normalized_label="单据编号",
        bounding_box=box.bounding_box,
        association_candidates=(candidate,),
        review_ocr_boxes=(box,),
    )
    service = make_review_service(SimpleNamespace(is_valid=True))
    result = await service.confirm_reviewed_binding(
        tenant_id="tenant-1",
        identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
        reviewer_id="reviewer-1",
        invoice=ReviewInvoice(invoice_number=candidate.value_text),
        evidence=evidence,
        document_evidence=(evidence,),
        review=FieldBindingReviewDecision(
            evidence.evidence_id,
            "invoice_number",
            "核对同框片段",
            selected_ocr_reference=box.reference_id,
        ),
        record_alias_candidate=False,
    )
    assert result.current_value_text == "SYNTHETIC-123"
    assert result.review_ocr_boxes[0].text == box.text
    assert result.human_selected_ocr_reference == box.reference_id
    assert result.human_association_confirmed
    assert not result.association_verified
    service._alias_learning.record_human_mapping.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["label", "scope", "geometry", "text", "role"])
async def test_inline_fragment_cannot_be_inferred_from_unrelated_raw_box(failure):
    box = ReviewOCRBox("inline-box", "单据编号：SYNTHETIC-123", (10, 10, 260, 30), "scope-a")
    candidate = FieldValueAssociation(
        "invoice_number",
        box.bounding_box,
        "SYNTHETIC-123",
        "scope-a",
        "inline",
        0.8,
    )
    evidence = replace(
        make_evidence(),
        observed_label="单据编号",
        normalized_label="单据编号",
        bounding_box=box.bounding_box,
        association_candidates=(candidate,),
        review_ocr_boxes=(box,),
    )
    if failure == "label":
        evidence = replace(evidence, observed_label="其他", normalized_label="其他")
    elif failure == "scope":
        evidence = replace(
            evidence, association_candidates=(replace(candidate, source_scope="other"),)
        )
    elif failure == "geometry":
        evidence = replace(evidence, bounding_box=(10, 40, 100, 60))
    elif failure == "text":
        evidence = replace(
            evidence, association_candidates=(replace(candidate, value_text="OTHER"),)
        )
    else:
        evidence = replace(evidence, role_conflicts=("seller_name",))
    service = make_review_service(SimpleNamespace(is_valid=True))
    with pytest.raises(HumanCorrectionError):
        await service.confirm_reviewed_binding(
            tenant_id="tenant-1",
            identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
            reviewer_id="reviewer-1",
            invoice=ReviewInvoice(invoice_number="SYNTHETIC-123"),
            evidence=evidence,
            review=FieldBindingReviewDecision(
                evidence.evidence_id,
                "invoice_number",
                "核对同框片段",
                selected_ocr_reference=box.reference_id,
            ),
        )


@pytest.mark.asyncio
async def test_saved_raw_box_records_manual_selection_without_learning():
    box = ReviewOCRBox("saved-box", "SYNTHETIC-123", (150, 90, 260, 110), "scope-a")
    evidence = replace(make_evidence(), review_ocr_boxes=(box,))
    service = make_review_service(SimpleNamespace(is_valid=True))
    result = await service.confirm_reviewed_binding(
        tenant_id="tenant-1",
        identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
        reviewer_id="reviewer-1",
        invoice=ReviewInvoice(invoice_number=box.text),
        evidence=evidence,
        review=FieldBindingReviewDecision(
            evidence.evidence_id,
            "invoice_number",
            "Checked original",
            selected_ocr_reference=box.reference_id,
        ),
    )
    assert result.human_selected_ocr_reference == box.reference_id
    assert result.current_value_box == box.bounding_box
    assert not result.association_verified and not result.current_value_unique
    assert result.human_association_confirmed
    service._alias_learning.record_human_mapping.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reference,value,conflicts",
    [
        ("unknown", "SYNTHETIC-123", ()),
        ("saved-box", "OTHER", ()),
        ("saved-box", "SYNTHETIC-123", ("buyer_name",)),
    ],
)
async def test_raw_box_invalid_reference_value_or_role_rejected(reference, value, conflicts):
    box = ReviewOCRBox("saved-box", "SYNTHETIC-123", (150, 90, 260, 110), "scope-a")
    evidence = replace(make_evidence(), review_ocr_boxes=(box,), role_conflicts=conflicts)
    service = make_review_service(SimpleNamespace(is_valid=True))
    with pytest.raises(HumanCorrectionError):
        await service.confirm_reviewed_binding(
            tenant_id="tenant-1",
            identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
            reviewer_id="reviewer-1",
            invoice=ReviewInvoice(invoice_number=value),
            evidence=evidence,
            review=FieldBindingReviewDecision(
                evidence.evidence_id,
                "invoice_number",
                "Checked original",
                selected_ocr_reference=reference,
            ),
        )
    service._alias_learning.record_human_mapping.assert_not_awaited()


def test_raw_reference_and_index_are_mutually_exclusive():
    with pytest.raises(ValueError, match="mutually exclusive"):
        FieldBindingReviewDecision(
            "e",
            "invoice_number",
            "reason",
            selected_association_index=0,
            selected_ocr_reference="ref",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_value", ["1,200.00", "壹仟贰佰元整"])
async def test_amount_box_selection_uses_shared_numeric_equivalence(raw_value):
    from decimal import Decimal

    from invoice_intelligence.domain.invoice import InvoiceExtraction

    invoice = InvoiceExtraction.model_validate(
        {
            **{key: None for key in InvoiceExtraction.model_fields},
            "invoice_total_amount": Decimal("1200"),
        }
    )
    candidate = FieldValueAssociation(
        "invoice_total_amount",
        (300, 800, 380, 820),
        raw_value,
        "synthetic-scope",
        "summary",
        0.8,
        ("current_label_value_candidate",),
    )
    evidence = replace(
        make_evidence(),
        observed_label="金额",
        normalized_label="金额",
        bounding_box=(300, 10, 340, 30),
        association_candidates=(candidate,),
    )
    service = make_review_service(SimpleNamespace(is_valid=True))
    result = await service.confirm_reviewed_binding(
        tenant_id="tenant-1",
        identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
        reviewer_id="reviewer-1",
        invoice=invoice,
        evidence=evidence,
        review=FieldBindingReviewDecision(
            evidence_id=evidence.evidence_id,
            selected_canonical_field_path="invoice_total_amount",
            selected_association_index=0,
            reason="Checked current synthetic total row",
        ),
    )
    assert result.human_association_confirmed and not result.association_verified
    assert result.current_value_box == candidate.value_box
    assert result.current_value_text == raw_value


def located_evidence(*, repeated=False):
    values = (
        FieldValueAssociation(
            "invoice_number",
            (110, 10, 180, 30),
            "SYNTHETIC-123",
            "synthetic-scope",
            "adjacent",
            0.9,
            ("explicit_label",),
        ),
    )
    if repeated:
        values += (replace(values[0], value_box=(110, 40, 180, 60), ranking_score=0.8),)
    return replace(make_evidence(), bounding_box=(10, 10, 100, 30), association_candidates=values)


@pytest.mark.asyncio
@pytest.mark.parametrize("index,learned", [(None, False), (0, True), (1, True)])
async def test_duplicate_values_require_explicit_current_box(index, learned):
    service = make_review_service(SimpleNamespace(is_valid=True))
    evidence = located_evidence(repeated=True)
    result = await service.confirm_reviewed_binding(
        tenant_id="tenant-1",
        identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
        reviewer_id="reviewer-1",
        invoice=ReviewInvoice(invoice_number="SYNTHETIC-123"),
        evidence=evidence,
        document_evidence=(evidence,),
        review=FieldBindingReviewDecision(
            evidence_id=evidence.evidence_id,
            selected_canonical_field_path="invoice_number",
            selected_association_index=index,
            reason="Checked synthetic OCR association",
        ),
    )
    assert result.human_association_confirmed is learned
    assert not result.association_verified
    service._alias_learning.record_human_mapping.assert_awaited_once()
    if learned:
        assert result.current_value_box == evidence.association_candidates[index].value_box
        assert result.current_value_source == "ocr:adjacent"


@pytest.mark.asyncio
async def test_unique_current_box_can_create_pending_alias():
    service = make_review_service(SimpleNamespace(is_valid=True))
    evidence = located_evidence()
    result = await service.confirm_reviewed_binding(
        tenant_id="tenant-1",
        identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
        reviewer_id="reviewer-1",
        invoice=ReviewInvoice(invoice_number="SYNTHETIC-123"),
        evidence=evidence,
        document_evidence=(evidence,),
        review=FieldBindingReviewDecision(
            evidence_id=evidence.evidence_id,
            selected_canonical_field_path="invoice_number",
            reason="Checked synthetic OCR association",
        ),
    )
    assert not result.human_association_confirmed and not result.association_verified
    service._alias_learning.record_human_mapping.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["value", "source", "role", "index", "truncated"])
async def test_box_selection_cannot_override_evidence_failures(failure):
    service = make_review_service(SimpleNamespace(is_valid=True))
    evidence = located_evidence(repeated=True)
    invoice = ReviewInvoice(invoice_number="SYNTHETIC-123")
    index = 0
    if failure == "value":
        invoice.invoice_number = "DIFFERENT"
    elif failure == "source":
        evidence = replace(
            evidence,
            association_candidates=(
                evidence.association_candidates[0],
                replace(evidence.association_candidates[1], source_scope="different-source"),
            ),
        )
    elif failure == "role":
        evidence = replace(evidence, role_conflicts=("seller_name",))
    elif failure == "index":
        index = 23
    else:
        evidence = replace(
            evidence, association_reason_codes=("ocr_comparison.association_candidates_truncated",)
        )
    with pytest.raises(HumanCorrectionError):
        await service.confirm_reviewed_binding(
            tenant_id="tenant-1",
            identity=WorkflowIdentity("thread-1", "run-1", "document-1"),
            reviewer_id="reviewer-1",
            invoice=invoice,
            evidence=evidence,
            review=FieldBindingReviewDecision(
                evidence_id=evidence.evidence_id,
                selected_canonical_field_path="invoice_number",
                selected_association_index=index,
                reason="Checked synthetic OCR association",
            ),
        )
    service._alias_learning.record_human_mapping.assert_not_awaited()
