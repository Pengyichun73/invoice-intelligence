"""Isolated paired evaluation safety checks."""

from copy import deepcopy
from dataclasses import dataclass, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.services.memory_benefit_evaluation import (
    FrozenInvoiceGold,
    MemoryBenefitEvaluationService,
)
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.examples import (
    ExampleLabelType,
    ExampleProjectionContract,
    IndexVersion,
    RetrievalPolicyVersion,
    ReviewedExamplePromptContext,
    ReviewedExamplePromptReference,
)
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionResult,
    FieldEvidence,
    OCRComparisonOutcome,
    RawOCRObservation,
    Readability,
)
from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion
from invoice_intelligence.domain.governance import IndexProjectionCounts
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import (
    FieldDecision,
    ValidationOutcome,
    ValidationRoute,
)

VERSIONS = {
    "schema_version": "4.0.0",
    "model_version": "test-model",
    "prompt_version": "test-prompt",
    "catalog_version": "test-catalog",
    "index_version": "field-pattern-v1-test",
}


class _BaselineArtifacts:
    def __init__(self):
        self.saved = None
        self.fail_save = False

    async def load_evaluation_baseline(self, **kwargs):
        return (deepcopy(self.saved), {"checksum": "a" * 64}) if self.saved else None

    async def store_evaluation_evidence(self, **kwargs):
        if kwargs.get("stage") == "baseline":
            if self.fail_save:
                raise OSError("synthetic storage failure")
            self.saved = deepcopy(kwargs["payload"])
        return {"checksum": "a" * 64}


class _BaselineCodec:
    def __init__(self):
        self.results = {}

    def dump(self, result):
        key = str(len(self.results))
        self.results[key] = result
        return {"result_key": key}

    def load(self, payload, schema):
        return self.results[payload["result_key"]]


@pytest.mark.asyncio
async def test_retrieval_failure_reuses_successful_baseline_and_original_timings():
    extraction, retrieval = _Extraction(), _Retrieval()
    artifacts, codec = _BaselineArtifacts(), _BaselineCodec()
    original = retrieval.retrieve_for_extraction
    retrieval.retrieve_for_extraction = AsyncMock(side_effect=TimeoutError("synthetic timeout"))
    service = MemoryBenefitEvaluationService(
        extraction_service=extraction,
        validator=_Validator(),
        example_retrieval=retrieval,
        leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog(),
        runtime_versions=RUNTIME_VERSIONS,
        artifacts=artifacts,
        codec=codec,
    )
    with pytest.raises(TimeoutError):
        await service.run_case(tenant_id="isolated-tenant", gold=_gold(), job_id="job-1")
    assert artifacts.saved is not None
    retrieval.retrieve_for_extraction = original
    rows = await service.run_case(tenant_id="isolated-tenant", gold=_gold(), job_id="job-1")
    assert len(extraction.calls) == 1
    assert rows[0]["elapsed_ms"] == round(artifacts.saved["vision_ms"], 3)
    assert rows[1]["elapsed_ms"] == round(artifacts.saved["ocr_ms"], 3)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed",
    [
        "document_checksum",
        "versions",
        "policies",
        "job_id",
    ],
)
async def test_incompatible_baseline_stops_without_remote_reextraction(changed):
    extraction, retrieval = _Extraction(), _Retrieval()
    artifacts, codec = _BaselineArtifacts(), _BaselineCodec()
    service = MemoryBenefitEvaluationService(
        extraction_service=extraction,
        validator=_Validator(),
        example_retrieval=retrieval,
        leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog(),
        runtime_versions=RUNTIME_VERSIONS,
        artifacts=artifacts,
        codec=codec,
    )
    await service.run_case(tenant_id="isolated-tenant", gold=_gold(), job_id="job-1")
    artifacts.saved[changed] = "changed"
    from invoice_intelligence.application.errors import ResourceConflictError

    with pytest.raises(
        ResourceConflictError,
        match="bindings changed",
    ):
        await service.run_case(tenant_id="isolated-tenant", gold=_gold(), job_id="job-1")
    assert len(extraction.calls) == 1


@pytest.mark.asyncio
async def test_baseline_save_failure_stops_before_memory_calls():
    extraction, retrieval = _Extraction(), _Retrieval()
    artifacts = _BaselineArtifacts()
    artifacts.fail_save = True
    service = MemoryBenefitEvaluationService(
        extraction_service=extraction,
        validator=_Validator(),
        example_retrieval=retrieval,
        leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog(),
        runtime_versions=RUNTIME_VERSIONS,
        artifacts=artifacts,
        codec=_BaselineCodec(),
    )
    with pytest.raises(OSError):
        await service.run_case(tenant_id="isolated-tenant", gold=_gold(), job_id="job-1")
    assert retrieval.requests == []


@pytest.mark.parametrize(
    "path,expected,actual,correct",
    [
        ("company_name", "Example（North） Ltd", "Example(North) Ltd", True),
        ("seller_name", "Example，Ltd", "Example,Ltd", True),
        ("buyer_name", "Example (North)", "Example North", False),
        ("company_name", "Example Ltd", "EXAMPLE Ltd", False),
        ("invoice_number", "AB（01）", "AB(01)", False),
    ],
)
def test_new_judgments_use_explicit_name_policy_without_changing_gold(
    path, expected, actual, correct
):
    gold = _gold()
    gold = replace(gold, invoice=gold.invoice.model_copy(update={path: expected}))
    result = ExtractionResult(
        gold.invoice.model_copy(update={path: actual}),
        (),
        (),
    )
    evaluator = object.__new__(MemoryBenefitEvaluationService)
    evaluator._validator = _Validator()
    row = evaluator._judgments(gold, "vision", result, 0.0, (), VERSIONS)
    assert row["fields"][path]["correct"] is correct
    assert row["name_comparison_policy_version"] == "name-punctuation-v1"
    assert getattr(gold.invoice, path) == expected
    assert getattr(result.invoice, path) == actual


def _gold() -> FrozenInvoiceGold:
    values = dict.fromkeys(InvoiceExtraction.model_fields)
    values["invoice_number"] = "PRIVATE-INVOICE-ANSWER"
    fields = {
        path: (
            {
                "state": "present",
                "value": value,
                "page_number": 1,
                "bounding_box": [0, 0, 0.5, 0.5],
                "observed_text": "PRIVATE-TEXT",
            }
            if value is not None
            else {"state": "absent", "value": None}
        )
        for path, value in values.items()
    }
    document = DocumentReference("doc", "isolated://doc", "image/png", "a" * 64)
    return FrozenInvoiceGold.from_row(
        {
            "case_id": "case-1",
            "document_checksum": document.checksum,
            "template_group": "group-1",
            "gold_complete": True,
            "fields": fields,
            **VERSIONS,
        },
        document,
    )


@dataclass
class _Comparison:
    canonical_field_path: str = "invoice_number"
    outcome: OCRComparisonOutcome = OCRComparisonOutcome.CORROBORATED
    reason_codes: tuple[str, ...] = ()
    conflicting_sources: tuple[str, ...] = ()
    review_required: bool = True


class _Extraction:
    def __init__(self, *, ocr_healthy: bool = True) -> None:
        self.calls: list[dict[str, object]] = []
        self.ocr_healthy = ocr_healthy

    async def extract(self, document, schema, tenant_id, prompt_context=None, **options):
        self.calls.append({"prompt_context": prompt_context, **options})
        vision = ExtractionResult(
            invoice=_gold().invoice,
            field_evidence=(
                FieldEvidence(
                    "invoice_number",
                    EvidenceSource.VISUAL,
                    1,
                    ("CURRENT-123",),
                    Readability.READABLE,
                    (),
                ),
            ),
            anomalies=(),
        )
        options["vision_baseline_sink"](vision)
        return ExtractionResult(
            invoice=vision.invoice,
            field_evidence=vision.field_evidence,
            anomalies=(),
            raw_ocr_observations=(
                RawOCRObservation(
                    source_id="synthetic",
                    provider_name="mock",
                    provider_version="1",
                    model_version="1",
                    page_number=1,
                    observed_text="SYNTHETIC",
                    normalized_text="SYNTHETIC",
                    bounding_box=(1, 1, 20, 20),
                    provider_score=1.0,
                ),
            )
            if options["include_ocr"] and self.ocr_healthy
            else (),
            ocr_comparisons=(_Comparison(),) if options["include_ocr"] and self.ocr_healthy else (),
        )


class _Validator:
    def validate(self, result):
        return ValidationOutcome(
            route=ValidationRoute.REVIEW_REQUIRED,
            field_decisions=tuple(
                FieldDecision(
                    field_path=path,
                    current_value=None,
                    candidate_values=(),
                    signals=(),
                    score=0.0,
                    route=(
                        ValidationRoute.REVIEW_REQUIRED
                        if path == "invoice_number"
                        else ValidationRoute.ACCEPTED
                    ),
                    user_action=None,
                )
                for path in InvoiceExtraction.model_fields
            ),
            issues=(),
        )


class _Retrieval:
    def evaluation_model_versions(self):
        return {"embedding_model_version": "synthetic-embedding-v1"}

    def __init__(
        self,
        version: str = VERSIONS["index_version"],
        *,
        contract=ExampleProjectionContract.FIELD_PATTERN_V1,
        changed_version: str | None = None,
    ):
        self.version = version
        self.contract = contract
        self.changed_version = changed_version
        self.calls: list[bool] = []
        self.requests = []

    async def active_index_governance(self, tenant_id):
        return SimpleNamespace(
            index_version=IndexVersion(self.version),
            projection_contract=self.contract,
        )

    async def active_index_version(self, tenant_id):
        return IndexVersion(self.changed_version or self.version)

    async def retrieve_for_extraction(
        self,
        tenant_id,
        invoice,
        evidence,
        *,
        persist_telemetry,
        fail_on_error,
        binding_evidence,
        document_id,
        index_version=None,
        excluded_document_ids=(),
        excluded_checksums=(),
    ):
        self.calls.append(persist_telemetry)
        self.requests.append((index_version, excluded_document_ids, excluded_checksums))
        assert fail_on_error is True
        reference = ReviewedExamplePromptReference(
            example_id="example-1",
            document_type="invoice",
            field_path="invoice_number",
            schema_version="4.0.0",
            label_type=ExampleLabelType.CONFIRMED_CORRECT,
            model_value=None,
            reviewed_value=None,
            correction_reason=None,
            index_version=IndexVersion(self.version),
        )
        return ReviewedExamplePromptContext(
            trace_ids=(),
            verified_correct_examples=(reference,),
            reviewed_correction_examples=(),
            reviewed_negative_examples=(),
            conflicting_field_paths=(),
            retrieval_policy_version=RetrievalPolicyVersion("test"),
        )

    async def index_governance(self, tenant_id, version):
        return SimpleNamespace(
            tenant_id=tenant_id,
            index_version=version,
            schema_version="4.0.0",
            is_valid=True,
            projection_contract=self.contract,
            projection_counts=IndexProjectionCounts(indexed=6),
        )


@pytest.mark.asyncio
async def test_pinned_index_ignores_active_switch_and_excludes_full_dataset():
    extraction = _Extraction()
    retrieval = _Retrieval(changed_version="unrelated-active")
    integrity = SimpleNamespace(verified_example_digest=AsyncMock(return_value="d" * 64))
    service = MemoryBenefitEvaluationService(
        extraction_service=extraction,
        validator=_Validator(),
        example_retrieval=retrieval,
        leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog(),
        runtime_versions=RUNTIME_VERSIONS,
        integrity_verifier=integrity,
    )
    rows = await service.run_case(
        tenant_id="isolated-tenant",
        gold=_gold(),
        index_version=retrieval.version,
        index_content_digest="d" * 64,
        excluded_document_ids=("doc", "other-eval"),
        excluded_checksums=("a" * 64, "b" * 64),
    )
    assert rows[0]["index_version"] == retrieval.version
    assert retrieval.requests == [
        (IndexVersion(retrieval.version), ("doc", "other-eval"), ("a" * 64, "b" * 64))
    ]
    assert len(extraction.calls) == 1


@pytest.mark.asyncio
async def test_pinned_index_content_drift_stops_before_remote_extraction():
    extraction = _Extraction()
    service = MemoryBenefitEvaluationService(
        extraction_service=extraction,
        validator=_Validator(),
        example_retrieval=_Retrieval(),
        leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog(),
        runtime_versions=RUNTIME_VERSIONS,
        integrity_verifier=SimpleNamespace(
            verified_example_digest=AsyncMock(return_value="c" * 64),
        ),
    )
    with pytest.raises(ValueError, match="content changed"):
        await service.run_case(
            tenant_id="isolated-tenant",
            gold=_gold(),
            index_version=VERSIONS["index_version"],
            index_content_digest="d" * 64,
        )
    assert extraction.calls == []


class _Leakage:
    def __init__(self, found: bool = False) -> None:
        self.found = found

    async def has_indexed_source(self, tenant_id, index_version, document_checksum):
        return self.found


class _Catalog:
    def __init__(
        self,
        version: str = VERSIONS["catalog_version"],
        *,
        changed_version: str | None = None,
    ) -> None:
        self.version = version
        self.changed_version = changed_version
        self.calls = 0

    async def list_definitions(self, tenant_id):
        self.calls += 1
        return (
            type(
                "Definition",
                (),
                {
                    "catalog_version": FieldSemanticCatalogVersion(
                        self.changed_version
                        if self.calls > 1 and self.changed_version
                        else self.version
                    ),
                },
            )(),
        )

    async def prompt_catalog(self, tenant_id):
        from types import SimpleNamespace

        return SimpleNamespace(
            definitions=(
                SimpleNamespace(
                    canonical_field_path="invoice_number",
                    approved_aliases=("发票号",),
                    negative_aliases=(),
                    context_anchors=(),
                ),
            )
        )


RUNTIME_VERSIONS = {
    key: VERSIONS[key] for key in ("schema_version", "model_version", "prompt_version")
}


@pytest.mark.asyncio
async def test_three_variants_use_real_extraction_without_persistent_artifacts():
    extraction, retrieval = _Extraction(), _Retrieval()
    service = MemoryBenefitEvaluationService(
        extraction_service=extraction,
        validator=_Validator(),
        example_retrieval=retrieval,
        leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog(),
        runtime_versions=RUNTIME_VERSIONS,
    )
    rows = await service.run_case(tenant_id="isolated-tenant", gold=_gold())
    assert [row["variant"] for row in rows] == ["vision", "vision_ocr", "vision_ocr_memory"]
    assert [call["include_ocr"] for call in extraction.calls] == [True]
    assert [call["targeted_reread_mode"] for call in extraction.calls] == ["off"]
    assert all(call["persist_artifacts"] is False for call in extraction.calls)
    assert retrieval.calls == [False]
    assert rows[2]["retrieved_example_ids"] == ["example-1"]
    assert rows[1]["image_quality"] == "unknown"
    assert rows[1]["ocr_status"] == "available"
    assert rows[1]["error_category"] == "none"
    assert "PRIVATE-INVOICE-ANSWER" not in str(rows)
    assert "PRIVATE-TEXT" not in str(rows)


@pytest.mark.asyncio
async def test_ocr_failure_preserves_visual_baseline_and_cached_resume():
    extraction = _Extraction(ocr_healthy=False)
    artifacts, codec = _BaselineArtifacts(), _BaselineCodec()
    service = MemoryBenefitEvaluationService(
        extraction_service=extraction,
        validator=_Validator(),
        example_retrieval=_Retrieval(),
        leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog(),
        runtime_versions=RUNTIME_VERSIONS,
        artifacts=artifacts,
        codec=codec,
    )
    rows = await service.run_case(tenant_id="isolated-tenant", gold=_gold(), job_id="job-1")
    assert rows[0]["fields"] == rows[1]["fields"]
    assert rows[1]["ocr_healthy"] is False
    resumed = await service.run_case(tenant_id="isolated-tenant", gold=_gold(), job_id="job-1")
    assert resumed[1]["fields"] == rows[1]["fields"]
    assert len(extraction.calls) == 1


@pytest.mark.asyncio
async def test_pdf_text_is_not_reported_as_ocr_health():
    class PdfExtraction(_Extraction):
        async def extract(self, *args, **kwargs):
            result = await super().extract(*args, **kwargs)
            return replace(result, raw_ocr_observations=tuple(
                replace(
                    item, provider_name="pdf_text_layer", provider_score=None, bounding_box=None
                )
                for item in result.raw_ocr_observations
            ))
    service = MemoryBenefitEvaluationService(
        extraction_service=PdfExtraction(), validator=_Validator(),
        example_retrieval=_Retrieval(), leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog(), runtime_versions=RUNTIME_VERSIONS,
    )
    rows = await service.run_case(tenant_id="isolated-tenant", gold=_gold())
    assert rows[1]["ocr_healthy"] is False
    assert rows[1]["ocr_status"] == "unavailable"
    assert rows[1]["pdf_text_available"] is True


@pytest.mark.asyncio
async def test_non_value_blind_index_stops_before_provider_calls():
    extraction = _Extraction()
    service = MemoryBenefitEvaluationService(
        extraction_service=extraction,
        validator=_Validator(),
        example_retrieval=_Retrieval(contract=None),
        leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog(),
        runtime_versions=RUNTIME_VERSIONS,
    )
    with pytest.raises(ValueError, match="active value-blind index"):
        await service.run_case(tenant_id="isolated-tenant", gold=_gold())
    assert extraction.calls == []


def test_gold_requires_current_image_evidence_and_runtime_versions():
    gold = _gold()
    with pytest.raises(ValueError, match="runtime version"):
        MemoryBenefitEvaluationService(
            extraction_service=_Extraction(),
            validator=_Validator(),
            example_retrieval=_Retrieval(),
            leakage_repository=_Leakage(),
            field_semantic_catalog=_Catalog(),
            runtime_versions={"schema_version": "4.0.0"},
        )
    assert gold.invoice.invoice_number == "PRIVATE-INVOICE-ANSWER"


@pytest.mark.asyncio
async def test_same_checksum_index_overlap_is_recorded_for_benefit_gate():
    extraction = _Extraction()
    service = MemoryBenefitEvaluationService(
        extraction_service=extraction,
        validator=_Validator(),
        example_retrieval=_Retrieval(),
        leakage_repository=_Leakage(True),
        field_semantic_catalog=_Catalog(),
        runtime_versions=RUNTIME_VERSIONS,
    )
    rows = await service.run_case(tenant_id="isolated-tenant", gold=_gold())
    assert all(row["index_source_overlap"] is True for row in rows)
    assert len(extraction.calls) == 1


@pytest.mark.asyncio
async def test_catalog_change_during_evaluation_rejects_paired_result():
    extraction = _Extraction()
    service = MemoryBenefitEvaluationService(
        extraction_service=extraction,
        validator=_Validator(),
        example_retrieval=_Retrieval(),
        leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog(changed_version="other-catalog"),
        runtime_versions=RUNTIME_VERSIONS,
    )
    with pytest.raises(ValueError, match="runtime changed"):
        await service.run_case(tenant_id="isolated-tenant", gold=_gold())
    assert len(extraction.calls) == 1


@pytest.mark.asyncio
async def test_index_change_during_evaluation_rejects_paired_result():
    extraction = _Extraction()
    service = MemoryBenefitEvaluationService(
        extraction_service=extraction,
        validator=_Validator(),
        example_retrieval=_Retrieval(changed_version="other-index"),
        leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog(),
        runtime_versions=RUNTIME_VERSIONS,
    )
    with pytest.raises(ValueError, match="Active index changed"):
        await service.run_case(tenant_id="isolated-tenant", gold=_gold())
    assert len(extraction.calls) == 1


@pytest.mark.asyncio
async def test_gold_historical_versions_do_not_replace_current_runtime():
    service = MemoryBenefitEvaluationService(
        extraction_service=_Extraction(),
        validator=_Validator(),
        example_retrieval=_Retrieval("current-index"),
        leakage_repository=_Leakage(),
        field_semantic_catalog=_Catalog("current-catalog"),
        runtime_versions=RUNTIME_VERSIONS,
    )
    rows = await service.run_case(tenant_id="isolated-tenant", gold=_gold())
    assert all(row["index_version"] == "current-index" for row in rows)
    assert all(row["catalog_version"] == "current-catalog" for row in rows)
    assert _gold().versions == VERSIONS
