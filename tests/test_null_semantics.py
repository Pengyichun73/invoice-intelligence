"""仅用合成数据验证视觉空值语义、证据保留和业务校验边界。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, ConfigDict

from invoice_intelligence.application.services.extraction_validation import (
    EvidenceBasedExtractionValidator,
    ValidationPolicy,
    ValidationThresholds,
)
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionResult,
    FieldEvidence,
    Readability,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import ValidationRoute
from invoice_intelligence.infrastructure.serialization.pydantic import (
    PydanticExtractionStateCodec,
    PydanticInvoiceSchemaInspector,
)
from invoice_intelligence.infrastructure.vision.structured import (
    build_extraction_result,
    build_vision_response_model,
)
from invoice_intelligence.workflow.nodes import InvoiceWorkflowNodes


def response_payload(path, value):
    invoice = dict.fromkeys(InvoiceExtraction.model_fields)
    invoice[path] = value
    return {
        "invoice": invoice,
        "anomalies": [],
        "field_binding_evidence": [],
        "evidence": [
            {
                "field_path": name,
                "source": "visual",
                "page_number": 1,
                "candidate_values": [value] if name == path else [],
                "readability": "readable" if name == path else "missing",
                "validation_signals": [],
                "ambiguous": False,
            }
            for name in InvoiceExtraction.model_fields
        ],
    }


@pytest.mark.parametrize("path", ["is_seal", "buyer_name", "invoice_date", "invoice_total_amount"])
@pytest.mark.parametrize("value", ["NULL", " null ", "NuLl"])
def test_visual_null_literal_becomes_null_without_losing_raw_evidence(path, value):
    from copy import deepcopy

    payload = response_payload(path, value)
    original = deepcopy(payload)
    schema_before = InvoiceExtraction.model_json_schema()
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    assert getattr(parsed.invoice, path) is None
    item = next(item for item in parsed.evidence if item.field_path == path)
    assert item.candidate_values == [value]
    assert "semantic-null-v1" in item.validation_signals
    assert not parsed.anomalies
    result = build_extraction_result(
        parsed,
        (
            VisionImage(
                content=b"synthetic",
                mime_type="image/png",
                page_number=1,
                width=20,
                height=20,
            ),
        ),
        document_id="synthetic",
        provider_name="stub",
    )
    assert getattr(result.invoice, path) is None
    assert next(e for e in result.field_evidence if e.field_path == path).candidate_values == (
        value,
    )
    assert payload == original
    assert InvoiceExtraction.model_json_schema() == schema_before


@pytest.mark.parametrize("value", ["CN", "DN", "0", "NULL-05", "NULL 值说明", "None", "N/A", "-"])
def test_other_text_is_preserved(value):
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(
        response_payload("is_seal", value)
    )
    assert parsed.invoice.is_seal == value


def test_nonnullable_string_and_extra_field_contract_are_preserved():
    class RequiredText(BaseModel):
        model_config = ConfigDict(extra="forbid")
        code: str

    parsed = build_vision_response_model(RequiredText).model_validate(
        {
            "invoice": {"code": "NULL"},
            "evidence": [],
            "anomalies": [],
            "field_binding_evidence": [],
        }
    )
    assert parsed.invoice.code == "NULL"


def visual_result():
    invoice = InvoiceExtraction.model_validate(
        dict.fromkeys(InvoiceExtraction.model_fields) | {"is_seal": "NULL"}
    )
    evidence = tuple(
        FieldEvidence(
            path,
            EvidenceSource.VISUAL if path == "is_seal" else EvidenceSource.HUMAN_CORRECTION,
            1,
            ("NULL",) if path == "is_seal" else (),
            Readability.READABLE,
            (),
        )
        for path in InvoiceExtraction.model_fields
    )
    return ExtractionResult(invoice, evidence, ())


def test_result_normalization_is_idempotent_and_does_not_rewrite_human_fact():
    from invoice_intelligence.application.services.null_semantics import normalize_extraction_nulls

    original = visual_result()
    normalized = normalize_extraction_nulls(original)
    assert original.invoice.is_seal == "NULL"
    assert normalized.invoice.is_seal is None
    assert normalize_extraction_nulls(normalized) is normalized
    assert next(
        e for e in normalized.field_evidence if e.field_path == "is_seal"
    ).candidate_values == ("NULL",)
    reviewed = replace(
        original,
        field_evidence=tuple(
            replace(e, source=EvidenceSource.HUMAN_CORRECTION) for e in original.field_evidence
        ),
    )
    assert normalize_extraction_nulls(reviewed) is reviewed


def test_validator_treats_raw_visual_null_as_missing_instead_of_present_text():
    validator = EvidenceBasedExtractionValidator(
        ValidationPolicy(ValidationThresholds(), {}),
        PydanticInvoiceSchemaInspector(),
    )
    result = validator.validate(visual_result())
    decision = next(d for d in result.field_decisions if d.field_path == "is_seal")
    assert decision.current_value is None
    presence = next(s for s in decision.signals if s.rule == "field_presence")
    assert presence.observed_value is None
    assert decision.route is ValidationRoute.REVIEW_REQUIRED


@pytest.mark.asyncio
async def test_workflow_validates_and_saves_null_without_auto_approving_absence():
    codec = PydanticExtractionStateCodec()
    original = visual_result()
    deps = SimpleNamespace(
        extraction_codec=codec,
        output_schema=InvoiceExtraction,
        extraction_validator=EvidenceBasedExtractionValidator(
            ValidationPolicy(ValidationThresholds(), {}),
            PydanticInvoiceSchemaInspector(),
        ),
        run_repository=SimpleNamespace(upsert_status=AsyncMock()),
        review_repository=SimpleNamespace(upsert_pending_review=AsyncMock()),
        model_call_recorder=None,
        retrieval_telemetry_repository=None,
    )
    nodes = InvoiceWorkflowNodes(deps)
    state = {
        "extraction": codec.dump(original),
        "tenant_id": "synthetic",
        "run_id": "run-synthetic",
        "document_id": "document-synthetic",
        "thread_id": "thread-synthetic",
        "reviewed_example_context": None,
        "correction_context_retrieved": False,
    }
    result = await nodes.validate_extraction(state)
    assert result["extraction"]["invoice"]["is_seal"] is None
    assert state["extraction"]["invoice"]["is_seal"] == "NULL"
    decision = next(d for d in result["field_decisions"] if d["field_path"] == "is_seal")
    assert decision["route"] == ValidationRoute.REVIEW_REQUIRED.value
    assert any(s["rule"] == "field_presence" for s in decision["signals"])
