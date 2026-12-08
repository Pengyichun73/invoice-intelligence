"""可选OCR与PDF文字辅助策略，全部使用合成数据，不启动推理服务。"""

import asyncio
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pymupdf
import pytest
from pydantic import BaseModel

from invoice_intelligence.application.services.extraction_validation import (
    EvidenceBasedExtractionValidator,
    ValidationPolicy,
    ValidationThresholds,
)
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    DeterministicMultiSourceOCRComparisonService,
    OCRComparisonPolicy,
)
from invoice_intelligence.application.services.ocr_readiness import optional_ocr_available
from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
from invoice_intelligence.domain.document import DocumentProcessingLimits, VisionImage
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionResult,
    FieldEvidence,
    OCRComparisonOutcome,
    OCRFieldObservation,
    OCRProviderStatus,
    OCRVisionComparison,
    RawOCRObservation,
    RawOCRResult,
    Readability,
)
from invoice_intelligence.domain.field_semantics import (
    FieldBindingStatus,
    FieldSemanticCatalogVersion,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import ValidationRoute
from invoice_intelligence.infrastructure.corrections.scopes import PydanticCorrectionScopeResolver
from invoice_intelligence.infrastructure.documents.processor import PillowMuPdfDocumentProcessor
from invoice_intelligence.infrastructure.ocr.paddlex_http import (
    PaddleXOCRHttpAdapter,
    _OCRResponsePayload,
)
from invoice_intelligence.infrastructure.ocr.pdf_text import PdfTextLayerOCRProvider
from invoice_intelligence.infrastructure.serialization.pydantic import (
    PydanticInvoiceSchemaInspector,
)


class InvoiceNumber(BaseModel):
    invoice_number: str


class Amounts(BaseModel):
    invoice_total_amount: Decimal
    invoice_total_tax_amount: Decimal
    invoice_total_tax_price: Decimal


def visual_result(invoice):
    return ExtractionResult(invoice, tuple(
        FieldEvidence(path, EvidenceSource.VISUAL, 1, (str(value),), Readability.READABLE, ())
        for path, value in invoice.model_dump().items()
    ), ())


@pytest.mark.parametrize("outcome", [None, OCRComparisonOutcome.VISION_ONLY,
                                     OCRComparisonOutcome.UNAVAILABLE])
@pytest.mark.parametrize("amounts", [False, True])
def test_readable_visual_values_do_not_require_ocr(outcome, amounts):
    invoice = (
        Amounts(invoice_total_amount=100, invoice_total_tax_amount=13, invoice_total_tax_price=113)
        if amounts else InvoiceNumber(invoice_number="SYN-1")
    )
    result = visual_result(invoice)
    if outcome is not None:
        result = replace(result, ocr_comparisons=tuple(
            OCRVisionComparison(path, (str(value),), (), (), (), outcome, (), False)
            for path, value in invoice.model_dump().items()
        ))
    validator = EvidenceBasedExtractionValidator(
        ValidationPolicy(ValidationThresholds(), {}), PydanticInvoiceSchemaInspector(),
    )
    assert validator.validate(result).route is ValidationRoute.ACCEPTED
    unreadable = replace(result, field_evidence=tuple(
        replace(item, readability=Readability.UNREADABLE) for item in result.field_evidence
    ))
    assert validator.validate(unreadable).route is ValidationRoute.REVIEW_REQUIRED


def raw(text, score=0.49, provider="synthetic"):
    return RawOCRObservation("line", provider, "1", "1", 1, text, text,
                             bounding_box=None, provider_score=score)


def comparison_service():
    definitions = PydanticCorrectionScopeResolver(
        vendor_feature_fields=(), template_feature_fields=(),
    ).read_field_semantics(InvoiceExtraction, "5.0.0", FieldSemanticCatalogVersion("synthetic"))
    binding = SimpleNamespace(bind=AsyncMock(side_effect=AssertionError("No OCR boxes to bind")))
    service = DeterministicMultiSourceOCRComparisonService(
        catalog=SimpleNamespace(list_definitions=AsyncMock(return_value=definitions)),
        binding_service=binding,
        schema_inspector=PydanticInvoiceSchemaInspector(), schema_version="5.0.0",
        policy=OCRComparisonPolicy(version="optional-v1"),
    )
    return service, binding


@pytest.mark.asyncio
@pytest.mark.parametrize("score", [None, 0.0, 0.49])
async def test_low_score_text_is_discarded_without_overwriting_or_blocking_vision(score):
    service, binding = comparison_service()
    result = visual_result(InvoiceNumber(invoice_number="SYN-1"))
    compared = await service.compare(
        tenant_id="tenant", document_id="document", document_type="invoice", result=result,
        raw_results=(RawOCRResult(OCRProviderStatus.AVAILABLE,
                                 observations=(raw("发票号: WRONG", score),)),),
    )
    assert compared.invoice is result.invoice
    assert compared.raw_ocr_observations == compared.ocr_observations == ()
    assert not compared.ocr_comparisons[0].review_required
    binding.bind.assert_not_awaited()


def test_score_boundary_and_unscored_pdf_are_distinct():
    policy = OCRComparisonPolicy(version="optional-v1")
    assert policy.accepts_provider_score(raw("accepted", 0.5))
    assert not policy.accepts_provider_score(raw("discarded", 0.499))
    assert policy.accepts_provider_score(raw("pdf", None, "pdf_text_layer"))


@pytest.mark.asyncio
async def test_optional_readiness_exception_is_unavailable():
    assert not await optional_ocr_available(None)
    assert not await optional_ocr_available(
        SimpleNamespace(check_ready=AsyncMock(side_effect=TimeoutError))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("text,supported", [("发票号: SYN-1", True), ("发票号: OTHER", False)])
async def test_pdf_text_only_supports_visual_values_without_fake_coordinates(text, supported):
    image = VisionImage(b"synthetic", "image/png", 1, 800, 600, text_layer=text)
    pdf = await PdfTextLayerOCRProvider().observe_raw((image,))
    assert all(
        item.bounding_box is None and item.provider_score is None for item in pdf.observations
    )
    service, binding = comparison_service()
    baseline = visual_result(InvoiceNumber(invoice_number="SYN-1"))
    result = await service.compare(
        tenant_id="tenant", document_id="document", document_type="invoice", result=baseline,
        raw_results=(pdf,),
    )
    assert result.invoice is baseline.invoice
    assert result.ocr_observations == result.field_binding_evidence == ()
    comparison = result.ocr_comparisons[0]
    assert not comparison.review_required
    assert ("pdf_text_layer" in comparison.supporting_sources) is supported
    binding.bind.assert_not_awaited()


def test_pdf_render_preserves_bounded_text_layer():
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=300, height=200)
        page.insert_text((20, 30), "Invoice synthetic reference number ABC0123456789")
        content = pdf.tobytes()
    pages = PillowMuPdfDocumentProcessor._render_pdf(
        content, 1, DocumentProcessingLimits(100_000, 1, 72, 2048, 4_000_000),
    )
    assert "ABC0123456789" in pages[0].text_layer
    assert pages[0].mime_type == "image/png"


@pytest.mark.parametrize("has_visual_conflict", [False, True])
def test_unbound_ocr_does_not_block_but_visual_ambiguity_still_does(has_visual_conflict):
    service, _ = comparison_service()
    definitions = PydanticCorrectionScopeResolver(
        vendor_feature_fields=(), template_feature_fields=(),
    ).read_field_semantics(InvoiceExtraction, "5.0.0", FieldSemanticCatalogVersion("synthetic"))
    definition = next(item for item in definitions if item.canonical_field_path == "invoice_number")
    observation = OCRFieldObservation(
        "invoice_number", 1, ("OTHER",), bounding_box=(1, 1, 10, 10),
        binding_status=FieldBindingStatus.REVIEW_REQUIRED,
    )
    comparisons = service._compare_paths(
        vision={"invoice_number": ("SYN-1",)}, observations=(observation,),
        definitions={"invoice_number": definition},
        unresolved={"invoice_number": {"binding_not_resolved"}},
        visual_unresolved=frozenset({"invoice_number"}) if has_visual_conflict else frozenset(),
        unavailable=False, partial_unavailable=False, provider_anomalies=(),
    )
    result = replace(visual_result(InvoiceNumber(invoice_number="SYN-1")),
                     ocr_observations=(observation,), ocr_comparisons=comparisons)
    validator = EvidenceBasedExtractionValidator(
        ValidationPolicy(ValidationThresholds(), {}), PydanticInvoiceSchemaInspector(),
    )
    assert (
        validator.validate(result).route is ValidationRoute.REVIEW_REQUIRED
    ) is has_visual_conflict


@pytest.mark.asyncio
@pytest.mark.parametrize("score,retained", [(0.49, False), (0.5, True), (None, True)])
async def test_legacy_ocr_quality_filter_runs_even_without_raw_tasks(score, retained):
    service = VisionExtractionService(
        file_storage=object(), document_processor=object(), provider=object(),
        image_quality_analyzer=object(), limits=object(), field_semantic_catalog=object(),
        correction_scope_resolver=object(), schema_version="5.0.0",
    )
    async def legacy():
        return (OCRFieldObservation("invoice_number", 1, ("OTHER",), provider_score=score),)
    baseline = visual_result(InvoiceNumber(invoice_number="SYN-1"))
    result = await service._add_ocr_evidence(
        result=baseline, legacy_ocr_task=asyncio.create_task(legacy()), raw_ocr_tasks=(),
        tenant_id="tenant", document_id="document",
    )
    assert bool(result.ocr_observations) is retained
    assert result.invoice is baseline.invoice


@pytest.mark.asyncio
async def test_paddlex_filters_low_scores_before_returning_text():
    adapter = PaddleXOCRHttpAdapter()
    try:
        payload = _OCRResponsePayload.model_validate({
            "errorCode": 0, "errorMsg": "Success", "logId": "synthetic",
            "result": {"ocrResults": [{"prunedResult": {
                "rec_texts": ["DISCARD", "KEEP"], "rec_scores": [0.49, 0.5],
                "rec_boxes": [[0, 0, 10, 10], [0, 20, 10, 30]],
            }}]},
        })
        observations = adapter._parse_response(payload, 1, "trace")
        assert [item.observed_text for item in observations] == ["KEEP"]
    finally:
        await adapter.aclose()
