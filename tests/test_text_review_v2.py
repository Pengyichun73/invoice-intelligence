"""18字段汇总、完整竞争组和逐字段降级；只使用合成证据。"""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.ports.current_evidence_review import (
    CurrentEvidenceBatchResult,
    FullEvidenceObservation,
    FullEvidencePackage,
    ReviewFieldSummary,
    TextFieldReview,
)
from invoice_intelligence.application.services.text_review_batch import (
    MAX_PAYLOAD_CHARS,
    build_field_summary,
    encode_payload,
    prepare_batch,
    validate_field_reviews,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.value_normalization import NORMALIZATION_VERSION
from invoice_intelligence.infrastructure.qwen.field_label_matching import (
    QwenFieldLabelMatchingProvider,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec
from tests.test_current_evidence_review import candidate
from tests.test_field_pattern_matching import fixture


def schema():
    return tuple(
        {
            "field_path": path,
            "display_name": path,
            "description": "合成字段",
            "value_type": "string",
        }
        for path in InvoiceExtraction.model_fields
    )


def summaries():
    return tuple(
        ReviewFieldSummary(path, "test", "test", "review_required", False, None, "available")
        for path in InvoiceExtraction.model_fields
    )


def candidates(path="invoice_number", count=1, offset=0):
    return tuple(
        replace(
            candidate(),
            candidate_id=f"r{index + offset:02d}",
            field_path=path,
            evidence_id=f"label-{index + offset}",
            value_box=(index * 20, 0, index * 20 + 10, 10),
            normalization_version=NORMALIZATION_VERSION,
        )
        for index in range(count)
    )


def responses():
    return tuple(
        TextFieldReview(field_path=path, outcome="consistent")
        for path in InvoiceExtraction.model_fields
    )


def full_evidence():
    return FullEvidencePackage(
        contract="current-evidence-review-v4",
        visual=(FullEvidenceObservation("v00", "visual", "invoice_number", "000123",
                                        None, None, None),),
        observations=(FullEvidenceObservation("o00", "ocr", None, "发票号:000123", 1,
                                              (10, 10, 100, 30), "ocr:mock:1:1:source"),),
        candidates=(), field_summary=(), semantic_index=(),
    )


def test_full_evidence_payload_keeps_unbound_ocr_observations_and_v4_contract():
    from invoice_intelligence.application.services.text_review_batch import review_payload

    payload = review_payload((), (), (), schema(), summaries(), full_evidence=full_evidence())
    assert payload["contract"] == "current-evidence-review-v4"
    assert payload["full_evidence"]["observations"][0]["reference"] == "o00"
    assert payload["full_evidence"]["observations"][0]["text"] == "发票号:000123"


def test_v4_observation_reference_is_required_and_bounded():
    from invoice_intelligence.application.services.text_review_batch import (
        validate_field_reviews,
    )

    item = TextFieldReview(
        field_path="invoice_number", outcome="selected", candidate_id="r00",
        relation="literal", expression_references=("v00_00",),
        selected_observation_refs=("o00",),
    )
    result = validate_field_reviews(
        candidates("invoice_number"), summaries(),
        (item, *[i for i in responses() if i.field_path != "invoice_number"]),
        full_evidence=full_evidence(),
    )
    review = next(r for r in result if r.field_path == "invoice_number")
    assert review.version == "current-evidence-review-v4"
    assert review.selected_observation_refs == ("o00",)
    invalid = item.model_copy(update={"selected_observation_refs": ("o99",)})
    result = validate_field_reviews(
        candidates("invoice_number"), summaries(),
        (invalid, *[i for i in responses() if i.field_path != "invoice_number"]),
        full_evidence=full_evidence(),
    )
    assert next(r for r in result if r.field_path == "invoice_number").reference_error == (
        "unknown_observation"
    )


def test_more_than_24_candidates_remain_complete_and_same_value_boxes_compete():
    cs = (
        *candidates("po_number", 27),
        *candidates("seller_name", 2, 27),
        *candidates("invoice_total_tax_price", 3, 29),
    )
    batch = prepare_batch((), (), cs, schema(), summaries(), {})
    assert len(batch.review_candidates) == 32
    assert len({c.value_box for c in batch.review_candidates}) == 27
    assert len(batch.field_summary) == 18
    assert len(encode_payload(batch.payload)) <= MAX_PAYLOAD_CHARS
    assert {c.field_path for c in batch.review_candidates} == {
        "po_number",
        "seller_name",
        "invoice_total_tax_price",
    }


def test_budget_excludes_whole_group_and_only_deduplicates_exact_delivery():
    cs = candidates(count=65)
    batch = prepare_batch((), (), (*cs, cs[0]), schema(), summaries(), {})
    assert not batch.review_candidates
    assert (
        next(s for s in batch.field_summary if s.field_path == "invoice_number").coverage_status
        == "budget_excluded"
    )
    assert len(batch.field_summary) == 18
    only = prepare_batch((), (), (cs[0], cs[0]), schema(), summaries(), {})
    assert len(only.review_candidates) == 1


def test_long_value_is_not_truncated_into_selectable_candidate():
    cs = (replace(candidates()[0], current_value="a" * 513),)
    batch = prepare_batch((), (), cs, schema(), summaries(), {})
    assert not batch.review_candidates
    assert (
        next(s for s in batch.field_summary if s.field_path == "invoice_number").coverage_status
        == "text_too_long"
    )


@pytest.mark.parametrize(
    "case,error",
    [
        ("missing", "missing_field"),
        ("duplicate", "duplicate_field"),
        ("unknown", "unknown_candidate"),
        ("other_field", "candidate_field_mismatch"),
        ("invented_format", "format_rule_incompatible"),
        ("readonly", "readonly_field"),
    ],
)
def test_bad_field_does_not_discard_independent_valid_suggestion(case, error):
    cs = (*candidates(), *candidates("po_number", offset=1))
    items = [i for i in responses() if i.field_path not in {"po_number", "invoice_number"}]
    items.append(TextFieldReview(field_path="po_number", outcome="selected", candidate_id="r01"))
    current = TextFieldReview(field_path="invoice_number", outcome="selected", candidate_id="r00")
    ss = summaries()
    if case == "duplicate":
        items.append(current)
    if case == "unknown":
        current = current.model_copy(update={"candidate_id": "r99"})
    if case == "other_field":
        current = current.model_copy(update={"candidate_id": "r01"})
    if case == "invented_format":
        current = current.model_copy(update={"format_rule": "invent"})
    if case == "readonly":
        ss = tuple(replace(s, readonly=True) if s.field_path == "invoice_number" else s for s in ss)
    if case != "missing":
        items.append(current)
    result = validate_field_reviews(cs, ss, tuple(items))
    assert next(r for r in result if r.field_path == "invoice_number").reference_error == error
    good = next(r for r in result if r.field_path == "po_number")
    assert good.outcome == "selected" and good.evidence_ids == ("label-1",)
    assert len(result) == 18
    codec = PydanticExtractionStateCodec()
    baseline = replace(fixture()[2], current_evidence_reviews=result)
    assert codec.load(codec.dump(baseline), InvoiceExtraction).current_evidence_reviews == result


def test_summary_preserves_nulls_and_marks_long_preview_readonly():
    invoice = InvoiceExtraction.model_validate(dict.fromkeys(InvoiceExtraction.model_fields))
    invoice = invoice.model_copy(update={"invoice_remark": "x" * 700})
    baseline = replace(fixture()[2], invoice=invoice)
    ss = build_field_summary(baseline, schema(), ())
    assert len(ss) == 18
    assert next(s for s in ss if s.field_path == "po_number").current_value is None
    long = next(s for s in ss if s.field_path == "invoice_remark")
    assert long.truncated and len(long.current_value) == 512
    assert long.coverage_status == "text_too_long"


@pytest.mark.asyncio
async def test_provider_reviews_full_summary_without_candidates_or_memory_once():
    from invoice_intelligence.application.services.text_review_observation import (
        observe_text_review,
    )

    captured = {}

    async def parse(**kwargs):
        captured.update(kwargs)
        parsed = kwargs["response_format"].model_validate(
            {"matches": [], "field_reviews": [i.model_dump() for i in responses()]}
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed))])

    client = SimpleNamespace(parse_chat=AsyncMock(side_effect=parse))
    provider = QwenFieldLabelMatchingProvider(
        client=client,
        model="existing-test-model",
        prompt_version="test",
        payload_guard=SimpleNamespace(validate_redacted_text=lambda s, **_: s),
    )
    with observe_text_review() as record:
        result = await provider.suggest_review_batch(
            document_id="current",
            candidates=(),
            patterns=(),
            review_candidates=(),
            schema_fields=schema(),
            field_summary=summaries(),
        )
    assert record.outcome == "summary_response_received"
    payload = json.loads(captured["messages"][1]["content"])
    assert len(payload["field_summary"]) == len(payload["schema_fields"]) == 18
    assert result.field_reviews == responses()
    assert captured["request_budget"].limit is None
    client.parse_chat.assert_awaited_once()


@pytest.mark.asyncio
async def test_application_saves_structured_output_before_reference_checks():
    service, document, baseline, _, _, _, _ = fixture()
    invalid = TextFieldReview(field_path="invoice_number", outcome="selected", candidate_id="r99")
    service._provider = SimpleNamespace(
        suggest_review_batch=AsyncMock(
            return_value=CurrentEvidenceBatchResult(
                (), (), (invalid, *[i for i in responses() if i.field_path != "invoice_number"])
            )
        )
    )
    service._artifacts = SimpleNamespace(store_evaluation_evidence=AsyncMock())
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=None,
        current_run_id="test-run",
        review_candidates=candidates(),
        schema_fields=schema(),
        field_summary=summaries(),
    )
    saved = service._artifacts.store_evaluation_evidence.await_args.kwargs["payload"]
    assert saved["field_reviews"][0]["candidate_id"] == "r99"
    assert saved["sent_references"][0]["candidate_id"] == "r00"
    assert "prompt" not in saved and "current_value" not in saved["sent_references"][0]
    assert (
        next(
            r for r in result.current_evidence_reviews if r.field_path == "invoice_number"
        ).reference_error
        == "unknown_candidate"
    )
    assert len(result.current_evidence_reviews) == 18


@pytest.mark.asyncio
async def test_response_save_failure_never_applies_suggestion():
    service, document, baseline, _, _, _, _ = fixture()
    service._provider = SimpleNamespace(
        suggest_review_batch=AsyncMock(return_value=CurrentEvidenceBatchResult((), (), responses()))
    )
    service._artifacts = SimpleNamespace(
        store_evaluation_evidence=AsyncMock(side_effect=OSError("synthetic"))
    )
    with pytest.raises(OSError):
        await service.apply(
            tenant_id="tenant",
            document=document,
            baseline=baseline,
            context=None,
            current_run_id="test-run",
            schema_fields=schema(),
            field_summary=summaries(),
        )
    service._provider.suggest_review_batch.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_top_level_keeps_all_18_failure_diagnostics_and_baseline():
    from invoice_intelligence.application.ports.field_label_matching import InvalidPatternSuggestion

    service, document, baseline, _, _, _, _ = fixture()
    service._provider = SimpleNamespace(
        suggest_review_batch=AsyncMock(side_effect=InvalidPatternSuggestion("synthetic"))
    )
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=None,
        current_run_id="test",
        schema_fields=schema(),
        field_summary=summaries(),
    )
    assert len(result.current_evidence_reviews) == 18
    assert all(
        r.reference_error == "missing_field" and not r.applied
        for r in result.current_evidence_reviews
    )
    assert result.invoice is baseline.invoice
    service._provider.suggest_review_batch.assert_awaited_once()


def test_remote_field_policy_masks_summary_and_removes_entire_candidate_group():
    from invoice_intelligence.infrastructure.corrections.redaction import (
        PatternSensitiveDataRedactor,
    )
    from invoice_intelligence.infrastructure.qwen.redaction import QwenPayloadGuard

    guard = QwenPayloadGuard(
        correction_redactor=PatternSensitiveDataRedactor(
            policy="mask", field_patterns=("invoice_number$",), hash_salt=None, redact_reason=True
        ),
        allow_vision_images=False,
    )
    provider = QwenFieldLabelMatchingProvider(
        client=SimpleNamespace(), payload_guard=guard, model="test", prompt_version="test"
    )
    cs, ss = provider.prepare_review_inputs(candidates(count=2), summaries())
    assert not cs
    protected = next(s for s in ss if s.field_path == "invoice_number")
    assert protected.readonly and protected.current_value == "[REDACTED]"
    assert protected.source_status == "remote_data_restricted"
    assert len(ss) == 18
    assert provider.prepare_review_inputs(cs, ss) == (cs, ss)


@pytest.mark.asyncio
async def test_all_accepted_fields_still_review_once_without_visual_or_ocr():
    from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
    from invoice_intelligence.domain.extraction import VisionPromptContext

    matcher, document, baseline, _, _, _, _ = fixture()
    values = dict.fromkeys(InvoiceExtraction.model_fields)
    values["invoice_number"] = "000123"
    baseline = replace(baseline, invoice=InvoiceExtraction.model_validate(values))
    matcher._provider = SimpleNamespace(
        suggest_review_batch=AsyncMock(return_value=CurrentEvidenceBatchResult((), (), responses()))
    )
    service = object.__new__(VisionExtractionService)
    service._controlled_text_review_mode = "shadow"
    service._pattern_mode = "off"
    service._targeted_reread_mode = "off"
    service._pattern_matching_service = matcher
    service._correction_scope_resolver = SimpleNamespace(current_facts=lambda _: object())
    service._ocr_comparison_service = SimpleNamespace()
    definitions = tuple(
        SimpleNamespace(
            canonical_field_path=s["field_path"],
            display_name=s["display_name"],
            description=s["description"],
            value_type=s["value_type"],
        )
        for s in schema()
    )
    service._field_semantic_catalog = SimpleNamespace(
        prompt_catalog=AsyncMock(return_value=SimpleNamespace(definitions=definitions))
    )
    service._validate_baseline = lambda _: SimpleNamespace(
        rejected=False,
        field_decisions=tuple(
            SimpleNamespace(field_path=path, route=SimpleNamespace(value="accepted"), signals=())
            for path in InvoiceExtraction.model_fields
        ),
    )
    service._file_storage = SimpleNamespace(read=AsyncMock())
    service._provider = SimpleNamespace(extract=AsyncMock())
    result = await service.refine_baseline(
        document,
        baseline,
        InvoiceExtraction,
        "tenant",
        VisionPromptContext(),
        current_run_id="isolated-test",
    )
    assert len(result.current_evidence_reviews) == 18
    assert result.invoice == baseline.invoice
    matcher._provider.suggest_review_batch.assert_awaited_once()
    service._file_storage.read.assert_not_awaited()
    service._provider.extract.assert_not_awaited()
