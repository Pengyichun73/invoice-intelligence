from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from invoice_intelligence.application.errors import VisionExtractionError
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.examples import (
    ExampleLabelType,
    IndexVersion,
    RetrievalPolicyVersion,
    ReviewedExamplePromptContext,
    ReviewedExamplePromptReference,
)
from invoice_intelligence.domain.extraction import VisionPromptContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.vision.structured import (
    build_extraction_result,
    build_qwen_response_format,
    build_vision_response_model,
    compile_prompt_context_sections,
    load_vision_response_json,
    schema_retry_instruction,
    validation_error_diagnostics,
    vision_error_diagnostics,
)


def test_reviewed_prompt_context_never_contains_prior_invoice_values() -> None:
    reference = ReviewedExamplePromptReference(
        example_id="example-1",
        document_type="invoice",
        field_path="invoice_number",
        schema_version="3.0.0",
        label_type=ExampleLabelType.CORRECTED,
        model_value="PRIOR-ERROR-999",
        reviewed_value="PRIOR-TRUTH-999",
        correction_reason="previous value PRIOR-TRUTH-999",
        index_version=IndexVersion("legacy-v1"),
    )
    reviewed = ReviewedExamplePromptContext(
        trace_ids=("trace-1",),
        verified_correct_examples=(),
        reviewed_correction_examples=(reference,),
        reviewed_negative_examples=(),
        conflicting_field_paths=(),
        retrieval_policy_version=RetrievalPolicyVersion("v1"),
    )
    sections = compile_prompt_context_sections(
        VisionPromptContext(reviewed_examples=reviewed)
    )
    payload = "\n".join(section for _, section in sections)
    assert "invoice_number" not in payload
    assert "PRIOR-ERROR-999" not in payload
    assert "PRIOR-TRUTH-999" not in payload
    assert "correction_reason" not in payload


def _invoice_payload() -> dict[str, object | None]:
    return {field_path: None for field_path in InvoiceExtraction.model_fields}


def _evidence(field_path: str) -> dict[str, object]:
    return {
        "field_path": field_path,
        "source": "visual",
        "page_number": None,
        "candidate_values": [],
        "readability": "missing",
        "validation_signals": ["not_visible"],
        "ambiguous": False,
    }


def _response_payload(paths: list[str]) -> dict[str, Any]:
    return {
        "invoice": _invoice_payload(),
        "evidence": [_evidence(path) for path in paths],
        "anomalies": [],
        "field_binding_evidence": [],
    }


def _image() -> VisionImage:
    return VisionImage(
        content=b"not-used-by-contract-validation",
        mime_type="image/png",
        page_number=1,
        width=1000,
        height=1000,
    )


def test_complete_null_invoice_has_exact_evidence_coverage() -> None:
    response_model = build_vision_response_model(InvoiceExtraction)
    field_paths = list(InvoiceExtraction.model_fields)
    parsed = response_model.model_validate(_response_payload(field_paths))

    result = build_extraction_result(
        parsed,
        (_image(),),
        document_id="document-1",
        provider_name="test",
    )

    assert result.invoice == InvoiceExtraction.model_validate(_invoice_payload())
    assert {item.field_path for item in result.field_evidence} == set(field_paths)


def test_transport_schema_requires_each_evidence_key_without_changing_entity() -> None:
    original = InvoiceExtraction.model_json_schema()
    schema = build_qwen_response_format(
        InvoiceExtraction, keyed_evidence=True,
    )["json_schema"]["schema"]
    evidence = schema["properties"]["evidence"]
    assert evidence["type"] == "object"
    assert evidence["additionalProperties"] is False
    assert set(evidence["required"]) == set(InvoiceExtraction.model_fields)
    assert len(evidence["required"]) == 18
    for item in evidence["properties"].values():
        assert "field_path" not in item["properties"]
        assert item["additionalProperties"] is False
    assert InvoiceExtraction.model_json_schema() == original


def test_legacy_wire_contract_stays_default_until_prompt_migration() -> None:
    from invoice_intelligence.infrastructure.vision.structured import (
        KEYED_EVIDENCE_PROMPT_VERSION,
        build_vision_prompt_set,
    )

    old = build_qwen_response_format(InvoiceExtraction)["json_schema"]["schema"]
    assert old["properties"]["evidence"]["type"] == "array"
    old_prompt = build_vision_prompt_set("invoice-vision-extraction-v4-date-only")
    new_prompt = build_vision_prompt_set(KEYED_EVIDENCE_PROMPT_VERSION)
    assert "The evidence array" in old_prompt.system
    assert "The evidence object" in new_prompt.system
    assert old_prompt.system != new_prompt.system


@pytest.mark.parametrize("missing", [None, "invoice_number", "seller_name", "currency"])
def test_keyed_evidence_preserves_coverage_gate(missing) -> None:
    paths = [path for path in InvoiceExtraction.model_fields if path != missing]
    payload = _response_payload(paths)
    payload["evidence"] = {
        item["field_path"]: {k: v for k, v in item.items() if k != "field_path"}
        for item in payload["evidence"]
    }
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    if missing:
        with pytest.raises(VisionExtractionError, match=f"coverage:missing={missing}"):
            build_extraction_result(
                parsed, (_image(),), document_id="synthetic", provider_name="test",
            )
    else:
        result = build_extraction_result(
            parsed, (_image(),), document_id="synthetic", provider_name="test",
        )
        assert len(result.field_evidence) == 18


def test_keyed_evidence_cannot_supply_a_different_field_reference() -> None:
    payload = _response_payload([])
    payload["evidence"] = {"invoice_number": _evidence("seller_name")}
    with pytest.raises(ValidationError, match="must not repeat field_path"):
        build_vision_response_model(InvoiceExtraction).model_validate(payload)


def test_raw_duplicate_evidence_keys_are_rejected() -> None:
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        load_vision_response_json('{"evidence":{"invoice_number":{},"invoice_number":{}}}')


def test_keyed_provider_response_keeps_values_and_page_validation() -> None:
    import json
    from types import SimpleNamespace

    from invoice_intelligence.infrastructure.qwen.vision import (
        QwenVisionExtractionProvider,
        _StructuredResponseError,
    )

    payload = _response_payload(list(InvoiceExtraction.model_fields))
    payload["invoice"]["invoice_total_amount"] = "1,200.00"
    keyed = {
        item["field_path"]: {k: v for k, v in item.items() if k != "field_path"}
        for item in payload["evidence"]
    }
    keyed["invoice_total_amount"].update(
        page_number=1, candidate_values=["1,200.00"], readability="readable",
    )
    payload["evidence"] = keyed
    model = build_vision_response_model(InvoiceExtraction)

    def parse():
        return QwenVisionExtractionProvider._parse_completion(
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content=json.dumps(payload),
            ))]), model, InvoiceExtraction, (_image(),), "synthetic",
        )

    result = parse()
    assert str(result.invoice.invoice_total_amount) == "1200.00"
    keyed["invoice_total_amount"]["page_number"] = 2
    with pytest.raises(_StructuredResponseError) as error:
        parse()
    assert any("page_unknown" in item for item in error.value.diagnostics)


@pytest.mark.parametrize("target,updates,rule,path", [
    ("evidence", {"page_number": 2}, "page_unknown", "evidence.0.page_number"),
    ("evidence", {"readability": "readable"}, "readable_without_candidate",
     "evidence.0.candidate_values"),
    ("evidence", {"readability": "partially_readable"}, "readable_without_candidate",
     "evidence.0.candidate_values"),
    ("anomalies", {"code": "synthetic", "message": "synthetic", "field_path": None,
                   "page_number": 2}, "page_unknown", "anomalies.0.page_number"),
])
def test_result_contract_failure_identifies_rule_and_reference(target, updates, rule, path):
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    if target == "evidence":
        payload[target][0].update(updates)
    else:
        payload[target].append(updates)
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    with pytest.raises(VisionExtractionError) as error:
        build_extraction_result(
            parsed, (_image(),), document_id="document-1", provider_name="test",
        )
    diagnostics = vision_error_diagnostics(error.value)
    assert f"contract:rule={rule}:path={path}:expected=" in diagnostics[0]
    assert "response:VisionExtractionError" not in diagnostics
    if target == "evidence":
        assert "field=invoice_unique_code" in diagnostics[0]


@pytest.mark.parametrize("anomalies,rule", [([], "null_invoice_anomaly")])
def test_null_invoice_missing_anomaly_has_precise_diagnostic(anomalies, rule):
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    payload.update(invoice=None, anomalies=anomalies)
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    with pytest.raises(VisionExtractionError) as error:
        build_extraction_result(
            parsed, (_image(),), document_id="document-1", provider_name="test",
        )
    assert f"contract:rule={rule}:" in vision_error_diagnostics(error.value)[0]


@pytest.mark.parametrize("updates,rule,path", [
    ({"page_number": 2}, "page_unknown", "page_number"),
    ({"bounding_box": {"left": 10, "top": 10, "right": 10, "bottom": 20}},
     "box_area_invalid", "bounding_box"),
    ({"observed_label": "  "}, "label_empty", "observed_label"),
])
def test_binding_contract_failure_identifies_observation(updates, rule, path):
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    item = dict(observed_label="synthetic", page_number=1, bounding_box=None,
                nearby_text=[], observed_value_type=None, context_observations=[])
    item.update(updates)
    payload["field_binding_evidence"] = [item]
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    with pytest.raises(VisionExtractionError) as error:
        build_extraction_result(
            parsed, (_image(),), document_id="document-1", provider_name="test",
        )
    assert (
        f"contract:rule={rule}:path=field_binding_evidence.0.{path}:expected="
        in vision_error_diagnostics(error.value)[0]
    )


def test_missing_null_invoice_evidence_and_document_identity_diagnostics():
    payload = dict(invoice=None, evidence=[], anomalies=[], field_binding_evidence=[])
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    cases = (("document-1", "evidence_missing"), (" document-1", "document_identity"))
    for document_id, rule in cases:
        with pytest.raises(VisionExtractionError) as error:
            build_extraction_result(
                parsed, (_image(),), document_id=document_id, provider_name="test",
            )
        assert f"contract:rule={rule}:" in vision_error_diagnostics(error.value)[0]


@pytest.mark.parametrize("path", ["invoice_date", "bookkeeping_datetime"])
@pytest.mark.parametrize("value", [20260103, 20260103.0, "20260103", "1767398400", "1e9", True])
def test_numeric_temporal_values_never_become_unix_timestamps(path, value) -> None:
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    payload["invoice"][path] = value
    evidence = next(item for item in payload["evidence"] if item["field_path"] == path)
    evidence.update(
        candidate_values=[str(value)], readability="readable", page_number=1,
    )
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    result = build_extraction_result(
        parsed, (_image(),), document_id="document-1", provider_name="test",
    )
    assert getattr(result.invoice, path) is None
    assert payload["invoice"][path] == value
    current = next(item for item in result.field_evidence if item.field_path == path)
    assert current.candidate_values == (str(value),)
    assert current.ambiguous
    assert any(
        item.code == "vision_provider_type_mismatch" and item.field_path == path
        for item in result.anomalies
    )


@pytest.mark.parametrize("path,value", [
    ("invoice_date", "2026-01-03"),
    ("bookkeeping_datetime", "2026-01-03T12:34:56+08:00"),
])
def test_explicit_calendar_values_remain_valid(path, value) -> None:
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    payload["invoice"][path] = value
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    assert getattr(parsed.invoice, path) is not None
    assert parsed.anomalies == []


@pytest.mark.parametrize("value", ["2026-01-03", "2026/01/03", "2026.1.3"])
def test_date_only_bookkeeping_uses_authorized_day_precision(value) -> None:
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    payload["invoice"]["bookkeeping_datetime"] = value
    next(item for item in payload["evidence"]
         if item["field_path"] == "bookkeeping_datetime")["candidate_values"] = [value]
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    assert parsed.invoice.bookkeeping_datetime.isoformat() == "2026-01-03"
    evidence = next(
        item for item in parsed.evidence if item.field_path == "bookkeeping_datetime"
    )
    assert not evidence.ambiguous
    assert evidence.candidate_values == [value]
    assert parsed.anomalies == []
    assert payload["invoice"]["bookkeeping_datetime"] == value


@pytest.mark.parametrize("value,expected", [("1,234.00", "1234.00"), ("-12,345.60", "-12345.60")])
def test_decimal_grouping_is_losslessly_normalized(value, expected) -> None:
    from decimal import Decimal

    payload = _response_payload(list(InvoiceExtraction.model_fields))
    payload["invoice"]["invoice_total_amount"] = value
    payload["invoice"]["invoice_number"] = "000aB"
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    assert parsed.invoice.invoice_total_amount == Decimal(expected)
    assert parsed.invoice.invoice_number == "000aB"
    assert payload["invoice"]["invoice_total_amount"] == value
    assert parsed.anomalies == []


@pytest.mark.parametrize("value", ["12,34.00", "1,23,456.00", "1.234,00"])
def test_invalid_decimal_grouping_is_not_repaired(value) -> None:
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    payload["invoice"]["invoice_total_amount"] = value
    with pytest.raises(ValidationError):
        build_vision_response_model(InvoiceExtraction).model_validate(payload)


def test_chinese_amount_is_stored_as_decimal_without_losing_raw_evidence():
    from decimal import Decimal

    payload = _response_payload(list(InvoiceExtraction.model_fields))
    payload["invoice"]["invoice_total_tax_price"] = "壹佰贰拾元整"
    evidence = next(item for item in payload["evidence"]
                    if item["field_path"] == "invoice_total_tax_price")
    evidence.update(readability="readable", page_number=1, candidate_values=["120.00"])
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    assert parsed.invoice.invoice_total_tax_price == Decimal("120")
    current = next(item for item in parsed.evidence if item.field_path == "invoice_total_tax_price")
    assert current.candidate_values == ["120.00", "壹佰贰拾元整"]
    assert not current.ambiguous and not parsed.anomalies
    assert payload["invoice"]["invoice_total_tax_price"] == "壹佰贰拾元整"


def test_disagreeing_amount_representations_keep_both_and_require_review():
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    payload["invoice"]["invoice_total_tax_price"] = "120.00"
    evidence = next(item for item in payload["evidence"]
                    if item["field_path"] == "invoice_total_tax_price")
    evidence.update(readability="readable", page_number=1, candidate_values=["壹佰叁拾元整"])
    parsed = build_vision_response_model(InvoiceExtraction).model_validate(payload)
    assert parsed.invoice.invoice_total_tax_price is None
    current = next(item for item in parsed.evidence if item.field_path == "invoice_total_tax_price")
    assert current.ambiguous
    assert set(current.candidate_values) == {"120.00", "壹佰叁拾元整"}
    assert parsed.anomalies[0].code == "vision_amount_representation_conflict"


def test_missing_evidence_path_is_rejected_with_safe_diagnostic() -> None:
    response_model = build_vision_response_model(InvoiceExtraction)
    field_paths = list(InvoiceExtraction.model_fields)
    parsed = response_model.model_validate(_response_payload(field_paths[1:]))

    with pytest.raises(
        VisionExtractionError,
        match=r"^coverage:missing=invoice_unique_code$",
    ):
        build_extraction_result(
            parsed,
            (_image(),),
            document_id="document-1",
            provider_name="test",
        )


def test_duplicate_evidence_path_is_rejected_with_safe_diagnostic() -> None:
    response_model = build_vision_response_model(InvoiceExtraction)
    field_paths = list(InvoiceExtraction.model_fields)
    parsed = response_model.model_validate(
        _response_payload([*field_paths, field_paths[0]])
    )

    with pytest.raises(
        VisionExtractionError,
        match=r"^coverage:duplicate=invoice_unique_code$",
    ):
        build_extraction_result(
            parsed,
            (_image(),),
            document_id="document-1",
            provider_name="test",
        )


def test_extra_evidence_path_is_rejected_with_safe_diagnostic() -> None:
    response_model = build_vision_response_model(InvoiceExtraction)
    field_paths = list(InvoiceExtraction.model_fields)
    parsed = response_model.model_validate(
        _response_payload([*field_paths, "invoice_code"])
    )

    with pytest.raises(
        VisionExtractionError,
        match=r"^coverage:extra=invoice_code$",
    ):
        build_extraction_result(
            parsed,
            (_image(),),
            document_id="document-1",
            provider_name="test",
        )


def test_invalid_evidence_path_is_redacted_from_coverage_diagnostic() -> None:
    response_model = build_vision_response_model(InvoiceExtraction)
    field_paths = list(InvoiceExtraction.model_fields)
    parsed = response_model.model_validate(
        _response_payload([*field_paths, "sensitive value"])
    )

    with pytest.raises(VisionExtractionError, match=r"^coverage:extra=invalid_path$") as error:
        build_extraction_result(
            parsed,
            (_image(),),
            document_id="document-1",
            provider_name="test",
        )

    assert "sensitive value" not in str(error.value)


def test_coverage_reports_missing_extra_and_duplicate_in_one_failure() -> None:
    response_model = build_vision_response_model(InvoiceExtraction)
    field_paths = list(InvoiceExtraction.model_fields)
    parsed = response_model.model_validate(
        _response_payload([*field_paths[1:], "invoice_code", field_paths[1]])
    )

    with pytest.raises(VisionExtractionError) as captured:
        build_extraction_result(
            parsed,
            (_image(),),
            document_id="document-1",
            provider_name="test",
        )

    assert vision_error_diagnostics(captured.value) == (
        "coverage:missing=invoice_unique_code",
        "coverage:extra=invoice_code",
        "coverage:duplicate=company_name",
    )


def test_pydantic_diagnostics_classify_missing_extra_and_type_without_values() -> None:
    response_model = build_vision_response_model(InvoiceExtraction)
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    invoice = payload["invoice"]
    assert isinstance(invoice, dict)
    invoice.pop("po_number")
    invoice["invoice_code"] = "must-not-leak"
    invoice["invoice_total_amount"] = "not-a-decimal"

    with pytest.raises(ValidationError) as captured:
        response_model.model_validate(payload)

    diagnostics = validation_error_diagnostics(captured.value)
    rendered = ";".join(diagnostics)
    assert "schema:missing=invoice.po_number" in diagnostics
    assert "schema:extra=invoice.invoice_code" in diagnostics
    assert "schema:type=invoice.invoice_total_amount" in rendered
    assert "must-not-leak" not in rendered
    assert "not-a-decimal" not in rendered


def test_current_failure_shape_reports_old_branch_fields_without_values() -> None:
    response_model = build_vision_response_model(InvoiceExtraction)
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    invoice = payload["invoice"]
    assert isinstance(invoice, dict)
    for field_path in (
        "po_number",
        "bookkeeping_datetime",
        "attribute_1",
        "currency",
        "is_seal",
    ):
        invoice.pop(field_path)
    invoice.update(
        {
            "invoice_code": "must-not-leak",
            "invoice_type_desc": "must-not-leak",
            "buyer_tax_number": "must-not-leak",
            "item_tax_rate": "not-a-decimal",
        }
    )

    with pytest.raises(ValidationError) as captured:
        response_model.model_validate(payload)

    diagnostics = validation_error_diagnostics(captured.value)
    rendered = ";".join(diagnostics)
    assert "schema:missing=invoice.po_number" in diagnostics
    assert "schema:missing=invoice.currency" in diagnostics
    assert "schema:extra=invoice.invoice_code" in diagnostics
    assert "schema:extra=invoice.item_tax_rate" in diagnostics
    assert "must-not-leak" not in rendered
    assert "not-a-decimal" not in rendered


def test_retry_instruction_separates_schema_and_coverage_failures() -> None:
    instruction = schema_retry_instruction(
        (
            "schema:missing=invoice.po_number",
            "schema:extra=invoice.invoice_code",
            "schema:type=invoice.invoice_total_amount:decimal_parsing",
            "coverage:missing=currency",
            "coverage:extra=invoice_code",
            "coverage:duplicate=invoice_number",
        )
    )

    assert "PROMPT_VERSION=invoice-vision-extraction-v4-date-only" in instruction
    assert "required invoice fields, using null when not visible: invoice.po_number" in instruction
    assert "undeclared invoice fields: invoice.invoice_code" in instruction
    assert "evidence item for these selected invoice fields: currency" in instruction
    assert "evidence paths outside the selected invoice fields: invoice_code" in instruction
    assert "duplicate paths: invoice_number" in instruction
    assert "decimal_parsing" in instruction
