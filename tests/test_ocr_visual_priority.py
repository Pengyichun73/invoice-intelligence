"""合成字段核对视觉主值优先与OCR异值，禁止相似度伪一致。"""

import pytest

from invoice_intelligence.application.services.extraction_validation import (
    EvidenceBasedExtractionValidator,
)
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    DeterministicMultiSourceOCRComparisonService,
    OCRComparisonPolicy,
)
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    FieldEvidence,
    OCRComparisonOutcome,
    OCRFieldObservation,
    Readability,
)
from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import SignalVerdict
from invoice_intelligence.infrastructure.corrections.scopes import PydanticCorrectionScopeResolver


def legacy(path, primary, candidates, evidence=None):
    return EvidenceBasedExtractionValidator._ocr_signal(
        path,
        primary,
        evidence,
        (OCRFieldObservation(path, 1, tuple(candidates)),),
        0.01,
    )


@pytest.mark.parametrize(
    ("path", "primary", "ocr"),
    [
        ("invoice_number", "INV-000001", "INV-000002"),
        ("invoice_number", "001-02", "00102"),
        ("po_number", "Ab-001", "ab-001"),
        ("voucher_number", "000123", "123"),
        ("attribute_1", "A/01", "A01"),
        ("seller_name", "Example North", "Example South"),
        ("invoice_remark", "first item", "firstitem"),
        ("is_seal", "DN", "CN"),
    ],
)
def test_legacy_real_difference_fails_even_with_low_similarity_threshold(path, primary, ocr):
    signal = legacy(path, primary, [ocr])
    assert signal.verdict is SignalVerdict.FAILED
    assert signal.score == 0
    assert "保留视觉值" in signal.message


@pytest.mark.parametrize(
    ("path", "primary", "ocr"),
    [
        ("invoice_number", " 001-02 ", "001-02"),
        ("invoice_total_amount", "100.00", "100"),
        ("invoice_date", "2026-12-08", "2026/12/08"),
        ("currency", "人民币（CNY）", "人民币(CNY)"),
        ("seller_name", "Example（North）", "Example(North)"),
        ("is_seal", "NULL", " null "),
        ("is_seal", None, " NULL "),
    ],
)
def test_existing_explicit_value_semantics_still_match(path, primary, ocr):
    assert legacy(path, primary, [ocr]).verdict is SignalVerdict.PASSED


def test_alternate_visual_or_matching_ocr_candidate_cannot_hide_another_difference():
    evidence = FieldEvidence(
        "invoice_number", EvidenceSource.VISUAL, 1, ("OTHER-123",), Readability.READABLE, ()
    )
    assert legacy("invoice_number", "CURRENT-123", ["OTHER-123"], evidence).verdict is (
        SignalVerdict.FAILED
    )
    assert legacy("invoice_number", "CURRENT-123", ["CURRENT-123", "OTHER-123"]).verdict is (
        SignalVerdict.FAILED
    )


@pytest.mark.parametrize("ocr", ["INV-000002", "INV000001", "000001"])
def test_central_comparison_keeps_primary_candidate_and_separate_ocr_difference(ocr):
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    service._policy = OCRComparisonPolicy(version="synthetic")
    definition = next(
        item
        for item in PydanticCorrectionScopeResolver(
            vendor_feature_fields=(),
            template_feature_fields=(),
        ).read_field_semantics(InvoiceExtraction, "5.0.0", FieldSemanticCatalogVersion("fixture"))
        if item.canonical_field_path == "invoice_number"
    )
    primary = {"invoice_number": ("INV-000001",)}
    (comparison,) = service._compare_paths(
        vision=primary,
        observations=(OCRFieldObservation("invoice_number", 1, (ocr,)),),
        definitions={"invoice_number": definition},
        unresolved={},
        unavailable=False,
        partial_unavailable=False,
        provider_anomalies=(),
        visual_unresolved=frozenset(),
    )
    assert comparison.outcome is OCRComparisonOutcome.CONFLICTING
    assert comparison.review_required
    assert comparison.vision_candidates == ("INV-000001",)
    assert comparison.ocr_candidates == (ocr,)
    assert primary == {"invoice_number": ("INV-000001",)}
