from dataclasses import replace

import pytest

from invoice_intelligence.application.errors import HumanCorrectionError
from invoice_intelligence.application.services.extraction_validation import (
    EvidenceBasedExtractionValidator,
    ValidationPolicy,
    ValidationThresholds,
)
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionAnomaly,
    ExtractionResult,
    FieldEvidence,
    Readability,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import (
    FieldReviewDecision,
    HumanCorrection,
    HumanReviewAction,
    ReviewField,
    ReviewRequest,
    ValidationRoute,
)
from invoice_intelligence.infrastructure.corrections.pydantic import PydanticHumanCorrectionApplier
from invoice_intelligence.infrastructure.serialization.pydantic import (
    PydanticInvoiceSchemaInspector,
)


def scenario():
    invoice = InvoiceExtraction.model_validate(
        {path: None for path in InvoiceExtraction.model_fields}
    )
    evidence = tuple(
        FieldEvidence(
            path,
            EvidenceSource.HUMAN_CORRECTION,
            1,
            (),
            Readability.READABLE,
            (),
        )
        for path in InvoiceExtraction.model_fields
    )
    result = ExtractionResult(invoice=invoice, field_evidence=evidence, anomalies=())
    field = ReviewField("invoice_number", None, (), (), ("需核对",), "核对原件")
    request = ReviewRequest((field,))
    correction = HumanCorrection(
        None,
        (
            FieldReviewDecision(
                "invoice_number",
                HumanReviewAction.CONFIRM_CORRECT,
                None,
                None,
            ),
        ),
        "synthetic-reviewer",
        None,
    )
    applier = PydanticHumanCorrectionApplier(
        schema_version="4.0.0",
        vendor_feature_fields=(),
        template_feature_fields=(),
    )
    return applier, result, request, correction


def validator():
    return EvidenceBasedExtractionValidator(
        ValidationPolicy(ValidationThresholds(), {}),
        PydanticInvoiceSchemaInspector(),
    )


def test_only_requested_field_requires_confirmation_and_existing_facts_survive():
    applier, result, request, correction = scenario()
    reviewed, _ = applier.apply(
        result,
        correction,
        request,
        InvoiceExtraction,
        DocumentReference("doc", "memory://doc", "image/png", "a" * 64),
    )
    assert reviewed.invoice == result.invoice
    prior = {item.field_path: item for item in result.field_evidence}
    current = {item.field_path: item for item in reviewed.field_evidence}
    assert current["buyer_name"] == prior["buyer_name"]
    assert validator().validate(reviewed).route is ValidationRoute.ACCEPTED


def test_extra_fields_are_not_authorized_by_global_pattern_failure():
    applier, result, request, correction = scenario()
    notice = ReviewField(
        None,
        None,
        (),
        ("provider_anomaly.field_pattern.matching_unavailable",),
        ("增强失败",),
        "核对原件",
    )
    request = replace(request, fields=(*request.fields, notice))
    correction = replace(
        correction,
        fields=(
            *correction.fields,
            FieldReviewDecision(
                "buyer_name",
                HumanReviewAction.CONFIRM_CORRECT,
                None,
                None,
            ),
        ),
    )
    with pytest.raises(HumanCorrectionError, match="unexpected fields"):
        applier.apply(
            result,
            correction,
            request,
            InvoiceExtraction,
            DocumentReference("doc", "memory://doc", "image/png", "a" * 64),
        )


@pytest.mark.parametrize("unreadable", [False, True])
def test_shadow_notice_preserves_baseline_accepted_and_review_routes(unreadable):
    _, baseline, _, _ = scenario()
    if unreadable:
        baseline = replace(
            baseline,
            field_evidence=(
                replace(
                    baseline.field_evidence[0],
                    source=EvidenceSource.VISUAL,
                    readability=Readability.UNREADABLE,
                ),
                *baseline.field_evidence[1:],
            ),
        )
    result = replace(
        baseline,
        anomalies=(
            ExtractionAnomaly(
                "field_pattern.shadow_matching_unavailable",
                "shadow技术告警",
                None,
                None,
            ),
        ),
    )
    assert validator().validate(result) == validator().validate(baseline)
    assert validator().validate(result).route is (
        ValidationRoute.REVIEW_REQUIRED if unreadable else ValidationRoute.ACCEPTED
    )


@pytest.mark.parametrize("code", ["document_invalid", "field_pattern.matching_unavailable"])
def test_other_global_anomalies_still_require_review(code):
    _, baseline, _, _ = scenario()
    result = replace(baseline, anomalies=(ExtractionAnomaly(code, "需处理", None, None),))
    assert validator().validate(result).route is ValidationRoute.REVIEW_REQUIRED
