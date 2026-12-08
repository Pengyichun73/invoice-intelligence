"""已通过值保持只读，值盲模式排序仍可核验；仅使用合成证据。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.ports.current_evidence_review import (
    CurrentEvidenceBatchResult,
    ReviewFieldSummary,
    TextFieldReview,
)
from invoice_intelligence.application.ports.field_label_matching import FieldPatternMatch
from invoice_intelligence.domain.field_semantics import FieldBindingStatus
from tests.test_field_pattern_matching import fixture
from tests.test_pattern_requalification import setup_binding
from tests.test_text_review_v2 import schema, summaries


def all_summaries(summary):
    return tuple(summary if s.field_path == summary.field_path else s for s in summaries())


def readonly_fixture():
    service, document, baseline, context, provider, _, _ = fixture()
    _, source, _, _ = setup_binding()
    original = baseline.field_binding_evidence[0]
    chosen = original.association_candidates[1]
    decision = replace(
        source.binding_decision, status=FieldBindingStatus.ACCEPTED,
        selected_canonical_field_path="invoice_number", requires_review=False,
    )
    link = replace(
        original, binding_decision=decision, association_verified=True,
        current_value_unique=True, current_value_text=chosen.value_text,
        current_value_box=chosen.value_box, current_value_source="ocr:adjacent",
    )
    baseline = replace(baseline, field_binding_evidence=(link,))
    summary = ReviewFieldSummary(
        "invoice_number", chosen.value_text, chosen.value_text, "accepted", True,
        None, "available",
    )
    return service, document, baseline, context, provider, summary


@pytest.mark.asyncio
@pytest.mark.parametrize("target,conflict", [("c01", False), ("c00", False), ("c01", True)])
async def test_readonly_pattern_ranking_preserves_value_binding_score_and_competition(
    target, conflict,
):
    service, document, baseline, context, provider, summary = readonly_fixture()
    original = baseline.field_binding_evidence[0]
    provider.suggest_review_batch = AsyncMock(return_value=CurrentEvidenceBatchResult(
        (), (FieldPatternMatch(
            target, "invoice_number", "ambiguous" if conflict else "equivalent",
            () if conflict else ("p00",), ("p00",) if conflict else (),
        ),), (TextFieldReview(field_path="invoice_number", outcome="consistent"),),
    ))
    result = await service.apply(
        tenant_id="tenant", document=document, baseline=baseline, context=context,
        field_summary=all_summaries(summary), schema_fields=schema(),
    )
    sent = provider.suggest_review_batch.call_args.kwargs["candidates"]
    assert len(sent) == 2
    updated = result.field_binding_evidence[0]
    assert result.invoice is baseline.invoice
    assert result.ocr_comparisons == baseline.ocr_comparisons
    assert updated.binding_decision == original.binding_decision
    assert updated.current_value_box == original.current_value_box
    assert updated.current_value_text == original.current_value_text
    assert updated.association_verified == original.association_verified
    assert set(updated.association_candidates) == set(original.association_candidates)
    assert updated.pattern_matches[0].applied_to_ranking == (target == "c01" and not conflict)
    assert not updated.pattern_matches[0].applied_to_scoring
    if target == "c01" and not conflict:
        assert updated.association_candidates[0] == original.association_candidates[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["null", "rejected", "restricted", "truncated"])
async def test_protected_unavailable_fields_never_send_pattern_candidates(change):
    service, document, baseline, context, provider, summary = readonly_fixture()
    if change == "null":
        summary = replace(summary, current_value=None)
    elif change == "rejected":
        summary = replace(summary, gate="rejected")
    elif change == "restricted":
        summary = replace(summary, source_status="remote_data_restricted")
    else:
        summary = replace(summary, truncated=True)
    provider.suggest_review_batch = AsyncMock(return_value=CurrentEvidenceBatchResult((), (), ()))
    result = await service.apply(
        tenant_id="tenant", document=document, baseline=baseline, context=context,
        field_summary=all_summaries(summary), schema_fields=schema(),
    )
    assert not provider.suggest_review_batch.call_args.kwargs["candidates"]
    assert not result.field_binding_evidence[0].pattern_matches


@pytest.mark.asyncio
async def test_accepted_readonly_pattern_never_rebinds_or_rescores():
    from invoice_intelligence.application.services.multi_source_ocr_comparison import (
        DeterministicMultiSourceOCRComparisonService,
    )

    service, document, baseline, context, provider, summary = readonly_fixture()
    provider.suggest_review_batch = AsyncMock(return_value=CurrentEvidenceBatchResult(
        (), (FieldPatternMatch("c01", "invoice_number", "equivalent", ("p00",), ()),),
        (TextFieldReview(field_path="invoice_number", outcome="consistent"),),
    ))
    matched = await service.apply(
        tenant_id="tenant", document=document, baseline=baseline, context=context,
        field_summary=all_summaries(summary), schema_fields=schema(),
    )
    comparison = object.__new__(DeterministicMultiSourceOCRComparisonService)
    comparison._binding_service = SimpleNamespace(rebind_verified_patterns=AsyncMock())
    result = await comparison.requalify_patterns(
        tenant_id="tenant", document_type="InvoiceExtraction", result=matched,
    )
    comparison._binding_service.rebind_verified_patterns.assert_not_awaited()
    assert result.field_binding_evidence[0].binding_decision == (
        baseline.field_binding_evidence[0].binding_decision
    )
    assert not result.field_binding_evidence[0].pattern_matches[0].applied_to_scoring
