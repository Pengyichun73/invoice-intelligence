"""语义复核仅处理有锚点的当前表达；所有样本为合成数据。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.ports.current_evidence_review import (
    CurrentEvidenceBatchResult,
    TextFieldReview,
)
from invoice_intelligence.application.ports.field_label_matching import FieldPatternMatch
from invoice_intelligence.application.services.current_evidence_review import apply_review_choices
from invoice_intelligence.application.services.field_association_contract import ocr_source_scope
from invoice_intelligence.application.services.semantic_text_review import (
    comparison_checksum,
    effective_review_result,
    equivalent_expressions,
    expression_map,
)
from invoice_intelligence.application.services.text_review_batch import validate_field_reviews
from invoice_intelligence.domain.extraction import (
    CurrentEvidenceReview,
    ExtractionResult,
    OCRComparisonOutcome,
    OCRFieldObservation,
    OCRVisionComparison,
)
from invoice_intelligence.domain.field_semantics import FieldBindingStatus
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec
from tests.test_current_evidence_review import candidate
from tests.test_field_pattern_matching import fixture
from tests.test_pattern_requalification import setup_binding
from tests.test_text_review_v2 import responses, schema, summaries


@pytest.mark.parametrize("path,values,relation,category,expected", [
    ("currency", ("CNY", "人民币（CNY）"), "semantic", "abbreviation", True),
    ("invoice_collection_type_desc", ("EDI", "电子交换(EDI)"), "semantic", "abbreviation", True),
    ("currency", ("CNY", "人民币(USD)"), "semantic", "abbreviation", False),
    ("currency", ("甲(CNY)", "乙(CNY)"), "semantic", "abbreviation", False),
    ("currency", ("CNY", "非人民币(CNY)"), "semantic", "abbreviation", False),
    ("po_number", ("0012", "12"), "format", None, False),
    ("po_number", ("AB", "采购(AB)"), "semantic", "abbreviation", False),
    ("invoice_total_amount", ("1,200.00", "1200"), "format", None, True),
    ("invoice_total_amount", ("1200", "12"), "semantic", "unit", False),
    ("invoice_date", ("2026/08/01", "2026-08-01"), "format", None, True),
    ("invoice_date", ("2026-08-01", "2026-08-02"), "semantic", "context", False),
    ("company_name", ("甲（中国）", "甲(中国)"), "format", None, True),
    ("seller_name", ("甲有限公司", "乙有限公司"), "semantic", "context", False),
    ("invoice_remark", ("第一段；第二段", "第一段"), "semantic", "context", False),
])
def test_shared_expression_policy(path, values, relation, category, expected):
    assert equivalent_expressions(path, values, relation, category) is expected


def test_v3_requires_all_competing_references_and_keeps_other_fields():
    cs = (replace(candidate(), field_path="currency", current_value="示例(CNY)",
                  vision_values=("CNY",), source_qualified=True),)
    refs = tuple(expression_map(cs))
    selected = TextFieldReview(field_path="currency", outcome="selected", candidate_id="r00",
                              relation="semantic", relation_category="abbreviation",
                              expression_references=refs)
    result = validate_field_reviews(
        cs, summaries(), (selected, *responses()), semantic_enabled=True,
    )
    assert next(r for r in result if r.field_path == "currency").reference_error == (
        "duplicate_field")
    result = validate_field_reviews(cs, summaries(), (selected,), semantic_enabled=True)
    assert next(r for r in result if r.field_path == "currency").outcome == "selected"
    invalid = selected.model_copy(update={"expression_references": ("r00",)})
    result = validate_field_reviews(cs, summaries(), (invalid,), semantic_enabled=True)
    assert next(r for r in result if r.field_path == "currency").reference_error


def test_search_hits_remain_candidates_but_cannot_prove_value_equivalence():
    accepted = replace(candidate(), field_path="currency", current_value="示例(CNY)",
                       vision_values=("CNY",), source_qualified=True)
    search = replace(accepted, candidate_id="r01", current_value="其他搜索文本",
                     source_qualified=False)
    expressions = expression_map((accepted, search))
    assert "r01" not in expressions and "r00" in expressions
    assert any(text == "CNY" for _, text in expressions.values())
    item = TextFieldReview(field_path="currency", outcome="selected", candidate_id="r01",
                           relation="semantic", relation_category="abbreviation",
                           expression_references=tuple(expressions))
    result = validate_field_reviews((accepted, search), summaries(), (item,), semantic_enabled=True)
    assert next(r for r in result if r.field_path == "currency").reference_error


@pytest.mark.asyncio
async def test_invalid_history_match_does_not_discard_independent_current_selection():
    service, document, baseline, context, _, _, _ = fixture()
    selected = TextFieldReview(field_path="invoice_number", outcome="selected", candidate_id="r00")
    service._provider = SimpleNamespace(suggest_review_batch=AsyncMock(return_value=
        CurrentEvidenceBatchResult((), (
            FieldPatternMatch("c00", "invoice_number", "equivalent", (), ()),
        ), (selected, *[r for r in responses() if r.field_path != "invoice_number"]))))
    result = await service.apply(
        tenant_id="tenant", document=document, baseline=baseline, context=context,
        current_run_id="synthetic", review_candidates=(candidate(),),
        schema_fields=schema(), field_summary=summaries(),
    )
    review = next(r for r in result.current_evidence_reviews if r.field_path == "invoice_number")
    assert review.outcome == "selected" and review.reference_error is None
    assert not any(m.applied_to_ranking for link in result.field_binding_evidence
                   for m in link.pattern_matches)
    service._provider.suggest_review_batch.assert_awaited_once()


def accepted_currency():
    _, link, _, _ = setup_binding()
    scope = ocr_source_scope(page_number=1, provider_name="mock", provider_version="1",
                             model_version="1", source_id="ocr", source_reference="page")
    decision = replace(link.binding_decision, status=FieldBindingStatus.ACCEPTED,
                       selected_canonical_field_path="currency", requires_review=False)
    association = replace(link.association_candidates[0], field_path="currency",
                          value_text="示例(CNY)", source_scope=scope)
    link = replace(link, observed_label="币种", normalized_label="币种",
                   binding_decision=decision, candidate_field_paths=("currency",),
                   current_value_text=association.value_text, association_candidates=(association,))
    invoice = InvoiceExtraction.model_validate({
        path: "CNY" if path == "currency" else None for path in InvoiceExtraction.model_fields
    })
    comparison = OCRVisionComparison(
        canonical_field_path="currency", outcome=OCRComparisonOutcome.CONFLICTING,
        vision_candidates=("CNY",), ocr_candidates=(association.value_text,),
        supporting_sources=(), conflicting_sources=("visual", "ocr"),
        review_required=True, reason_codes=("ocr_comparison.source_conflict",),
    )
    observation = OCRFieldObservation(
        field_path="currency", page_number=1, candidate_values=(association.value_text,),
        source_id="ocr", provider_name="mock", provider_version="1", model_version="1",
        source_reference="page", bounding_box=association.value_box,
        binding_status=FieldBindingStatus.ACCEPTED,
    )
    c = replace(candidate(), field_path="currency", current_value=association.value_text,
                vision_values=("CNY",), source_scope=scope, source_qualified=True)
    review = CurrentEvidenceReview(
        "currency", "selected", "r00", (link.evidence_id,), "current_structure_support",
        version="current-evidence-review-v3", relation="semantic", relation_category="abbreviation",
        expression_references=tuple(expression_map((c,))),
    )
    result = ExtractionResult(invoice, (), (), field_binding_evidence=(link,),
                              ocr_comparisons=(comparison,), ocr_observations=(observation,),
                              current_evidence_reviews=(review,))
    service = SimpleNamespace(
        _schema_version="5.0.0", compare_bound=AsyncMock(side_effect=lambda **kw: kw["result"]),
        _binding_service=SimpleNamespace(bind=AsyncMock(return_value=SimpleNamespace(
            status=FieldBindingStatus.ACCEPTED, selected_canonical_field_path="currency",
            reason_codes=decision.reason_codes,
            document_type="InvoiceExtraction", to_summary=lambda: decision,
        ))),
    )
    return result, c, service


@pytest.mark.asyncio
async def test_application_preserves_raw_comparison_and_codec_proof():
    original, c, service = accepted_currency()
    result = await apply_review_choices(service, "tenant", original, (c,))
    assert result.current_evidence_reviews[0].applied
    assert result.invoice.currency == "示例(CNY)"
    assert original.invoice.currency == "CNY"
    assert result.ocr_comparisons == original.ocr_comparisons
    assert result.current_evidence_reviews[0].comparison_checksum == comparison_checksum(
        original.ocr_comparisons[0])
    codec = PydanticExtractionStateCodec()
    restored = codec.load(codec.dump(result), InvoiceExtraction)
    assert restored.current_evidence_reviews == result.current_evidence_reviews
    assert effective_review_result(restored).ocr_comparisons[0].outcome is (
        OCRComparisonOutcome.CORROBORATED)
    drifted = replace(restored, ocr_comparisons=(replace(
        restored.ocr_comparisons[0], vision_candidates=("USD",)),))
    assert effective_review_result(drifted).ocr_comparisons[0].outcome is (
        OCRComparisonOutcome.CONFLICTING)


@pytest.mark.asyncio
async def test_v3_provider_uses_same_expression_snapshot_and_one_request():
    import json

    from invoice_intelligence.domain.value_normalization import NORMALIZATION_VERSION
    from invoice_intelligence.infrastructure.qwen.field_label_matching import (
        QwenFieldLabelMatchingProvider,
        _SummaryBatchOutput,
    )

    _, c, _ = accepted_currency()
    c = replace(c, normalization_version=NORMALIZATION_VERSION)
    client = SimpleNamespace(parse_chat=AsyncMock(return_value=SimpleNamespace(choices=[
        SimpleNamespace(message=SimpleNamespace(parsed=_SummaryBatchOutput(
            matches=[], field_reviews=list(responses()),
        ))),
    ])))
    provider = QwenFieldLabelMatchingProvider(
        client=client, payload_guard=SimpleNamespace(validate_redacted_text=lambda *a, **kw: None),
        model="synthetic", prompt_version="synthetic", semantic_review_enabled=True,
    )
    await provider.suggest_review_batch(
        document_id="synthetic", candidates=(), patterns=(), review_candidates=(c,),
        schema_fields=schema(), field_summary=summaries(),
    )
    kwargs = client.parse_chat.await_args.kwargs
    payload = json.loads(kwargs["messages"][1]["content"])
    assert payload["contract"] == "current-evidence-review-v3"
    assert {e["reference"] for e in payload["expressions"]} == set(expression_map((c,)))
    assert "text-review-policy-v3" in provider.policy_identity
    client.parse_chat.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["role", "different", "unverified", "missing_reference"])
async def test_semantic_selection_cannot_override_hard_failure(change):
    baseline, c, service = accepted_currency()
    if change == "role":
        baseline = replace(baseline, field_binding_evidence=(replace(
            baseline.field_binding_evidence[0], role_conflicts=("seller_name",),
            association_verified=False),))
    elif change == "different":
        baseline = replace(
            baseline, invoice=baseline.invoice.model_copy(update={"currency": "USD"}),
        )
    elif change == "unverified":
        baseline = replace(baseline, field_binding_evidence=(replace(
            baseline.field_binding_evidence[0], association_verified=False),))
    else:
        baseline = replace(baseline, current_evidence_reviews=(replace(
            baseline.current_evidence_reviews[0], expression_references=("r00",)),))
    result = await apply_review_choices(service, "tenant", baseline, (c,))
    assert not result.current_evidence_reviews[0].applied
    assert result.invoice == baseline.invoice
