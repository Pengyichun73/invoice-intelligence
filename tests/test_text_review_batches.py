"""超限汇总必须继续远程审查；仅使用合成证据和 Mock。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.ports.current_evidence_review import (
    CurrentEvidenceBatchResult,
    TextFieldReview,
)
from invoice_intelligence.application.services.text_review_batch import (
    MAX_FULL_EVIDENCE_PAYLOAD_CHARS,
    ReviewPayloadTooLarge,
    encode_payload,
    merge_review_batches,
    prepare_review_batches,
    review_payload,
)
from tests.test_field_pattern_matching import fixture
from tests.test_text_review_v2 import candidates, full_evidence, responses, schema, summaries


def large_evidence():
    original = full_evidence()
    return replace(original, observations=tuple(
        replace(original.observations[0], reference=f"o{index:03d}", text="合成证据" * 1000)
        for index in range(32)
    ))


def prepared_batches(package=None):
    return prepare_review_batches(
        (), (), candidates(count=2), schema(), summaries(), {},
        full_evidence=package or large_evidence(),
    )


def test_large_summary_keeps_every_observation_and_complete_competition_group():
    package = large_evidence()
    batches = prepared_batches(package)
    assert len(batches) > 1
    assert tuple(o for b in batches for o in b.full_evidence.visual) == package.visual
    assert tuple(o for b in batches for o in b.full_evidence.observations) == package.observations
    for batch in batches:
        assert len(encode_payload(batch.payload)) <= MAX_FULL_EVIDENCE_PAYLOAD_CHARS
        assert len(batch.field_summary) == len(batch.payload["schema_fields"]) == 18
        assert batch.review_candidates == candidates(count=2)


def test_small_summary_stays_one_request():
    batches = prepared_batches(full_evidence())
    assert len(batches) == 1
    assert batches[0].full_evidence == full_evidence()


def test_single_oversized_observation_is_not_silently_truncated():
    package = large_evidence()
    package = replace(package, observations=(replace(package.observations[0], text="x" * 100_000),))
    with pytest.raises(ReviewPayloadTooLarge):
        prepared_batches(package)


@pytest.mark.asyncio
async def test_application_sends_and_audits_every_summary_batch():
    service, document, baseline, *_ = fixture()
    service._provider = SimpleNamespace(suggest_review_batch=AsyncMock(
        return_value=CurrentEvidenceBatchResult((), (), responses()),
    ))
    service._artifacts = SimpleNamespace(store_evaluation_evidence=AsyncMock())
    result = await service.apply(
        tenant_id="tenant", document=document, baseline=baseline, context=None,
        current_run_id="synthetic-run", review_candidates=candidates(count=2),
        schema_fields=schema(), field_summary=summaries(), full_evidence=large_evidence(),
    )
    calls = service._provider.suggest_review_batch.await_args_list
    assert len(calls) == len(prepared_batches()) > 1
    assert service._artifacts.store_evaluation_evidence.await_count == len(calls)
    checksums = {
        call.kwargs["payload"]["input_checksum"]
        for call in service._artifacts.store_evaluation_evidence.await_args_list
    }
    assert len(checksums) == len(calls)
    for call in calls:
        kwargs = {k: v for k, v in call.kwargs.items() if k != "document_id"}
        assert len(encode_payload(review_payload(**kwargs))) <= MAX_FULL_EVIDENCE_PAYLOAD_CHARS
    assert len(result.current_evidence_reviews) == 18
    assert result.invoice is baseline.invoice


def review_batches(prepared, mode):
    batches = []
    for index, batch in enumerate(prepared):
        refs = tuple(o.reference for o in batch.full_evidence.observations)
        item = TextFieldReview(
            field_path="invoice_number", outcome="selected", candidate_id="r00",
            relation="literal", selected_observation_refs=refs[:1],
        )
        if mode == "cross_batch":
            item = item.model_copy(update={"selected_observation_refs": ("o999",)})
        elif mode == "different" and index:
            item = item.model_copy(update={"candidate_id": "r01"})
        elif mode == "conflict" and index:
            item = TextFieldReview(field_path="invoice_number", outcome="conflict")
        items = (item, *[r for r in responses() if r.field_path != "invoice_number"])
        if mode == "missing" and index:
            items = items[1:]
        elif mode == "duplicate" and index:
            items = (*items, item)
        batches.append(CurrentEvidenceBatchResult((), (), items))
    return tuple(batches)


@pytest.mark.parametrize("mode,expected", [
    ("same", "selected"), ("cross_batch", "insufficient"), ("different", "insufficient"),
    ("conflict", "conflict"), ("missing", "insufficient"), ("duplicate", "insufficient"),
])
def test_merge_never_applies_incomplete_or_conflicting_batch_selection(mode, expected):
    prepared = prepared_batches()
    merged = merge_review_batches(review_batches(prepared, mode), prepared)
    review = next(r for r in merged.field_reviews if r.field_path == "invoice_number")
    assert review.outcome == expected
    if expected == "selected":
        assert len(review.selected_observation_refs) == len(prepared)
    else:
        assert review.candidate_id is None
        assert not review.selected_observation_refs


def test_merge_rejects_mismatched_response_counts():
    with pytest.raises(ValueError):
        merge_review_batches((), prepared_batches())
