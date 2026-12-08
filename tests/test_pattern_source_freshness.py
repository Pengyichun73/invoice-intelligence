"""模型返回后重新读取动态来源资格，不复用发送前结论。"""

from dataclasses import replace
from unittest.mock import AsyncMock, call

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.current_evidence_review import (
    CurrentEvidenceBatchResult,
    ReviewFieldSummary,
    TextFieldReview,
)
from invoice_intelligence.application.ports.field_label_matching import FieldPatternMatch
from invoice_intelligence.application.services.execution_optimization import (
    execution_optimization_scope,
    verify_in_batch,
)
from invoice_intelligence.domain.examples import ExampleLabelType
from invoice_intelligence.domain.invoice import InvoiceExtraction
from tests.test_current_evidence_review import candidate, selection
from tests.test_field_pattern_matching import fixture
from tests.test_text_review_v2 import schema


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("verifier", ["reference", "prior"])
@pytest.mark.parametrize("failure", [False, RuntimeError("synthetic read failure")])
async def test_changed_source_after_response_is_not_applied(enabled, verifier, failure):
    service, document, baseline, context, provider, verify, _ = fixture()
    prior = AsyncMock(return_value=True)
    service._verify_prior_reference = prior
    target = verify if verifier == "reference" else prior
    original_matches = provider.suggest_batch.return_value

    async def respond(**kwargs):
        target.side_effect = failure if isinstance(failure, Exception) else None
        target.return_value = failure
        return original_matches

    provider.suggest_batch.side_effect = respond
    async with execution_optimization_scope("tenant", "new-run", enabled=enabled):
        result = await service.apply(
            tenant_id="tenant",
            document=document,
            baseline=baseline,
            context=context,
            current_run_id="new-run",
        )

    link = result.field_binding_evidence[0]
    assert bool(link.pattern_matches) is (not enabled)
    if enabled:
        assert link.association_candidates == (
            baseline.field_binding_evidence[0].association_candidates
        )
    else:
        assert link.pattern_matches[0].applied_to_ranking
    provider.suggest_batch.assert_awaited_once()
    assert verify.await_count == (2 if enabled else 1)
    assert prior.await_count == (2 if enabled and verifier == "prior" else 1)
    assert result.invoice == baseline.invoice
    assert result.current_evidence_reviews == baseline.current_evidence_reviews


@pytest.mark.asyncio
@pytest.mark.parametrize("current_run_id", [None, "new-run"])
async def test_valid_source_is_checked_again(current_run_id):
    service, document, baseline, context, provider, verify, _ = fixture()
    prior = AsyncMock(return_value=True)
    service._verify_prior_reference = prior
    async with execution_optimization_scope("tenant", "execution", enabled=True):
        result = await service.apply(
            tenant_id="tenant",
            document=document,
            baseline=baseline,
            context=context,
            current_run_id=current_run_id,
        )

    reference = context.verified_correct_examples[0]
    assert verify.await_args_list == [call("tenant", reference), call("tenant", reference)]
    if current_run_id is None:
        prior.assert_not_awaited()
    else:
        assert prior.await_args_list == [
            call("tenant", reference, current_run_id),
            call("tenant", reference, current_run_id),
        ]
    assert result.field_binding_evidence[0].pattern_matches[0].applied_to_ranking
    provider.suggest_batch.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("negative", [False, True])
async def test_invalid_match_does_not_shift_valid_pattern_ids_or_drop_conflicts(negative):
    service, document, baseline, context, provider, verify, _ = fixture()
    first = context.verified_correct_examples[0]
    second = replace(first, example_id="second-example")
    unused = replace(first, example_id="unused-example")
    if negative:
        first = replace(first, label_type=ExampleLabelType.CONFIRMED_INCORRECT)
        context = replace(
            context, verified_correct_examples=(second, unused), reviewed_negative_examples=(first,)
        )
        stale_id, valid_id = "p02", "p00"
    else:
        context = replace(context, verified_correct_examples=(first, second, unused))
        stale_id, valid_id = "p00", "p01"
    returned = False

    async def verify_live(tenant_id, reference):
        return not returned or reference.example_id != first.example_id

    async def respond(**kwargs):
        nonlocal returned
        returned = True
        return (
            FieldPatternMatch("c00", "invoice_number", "equivalent", (valid_id,), (stale_id,))
            if negative
            else FieldPatternMatch("c00", "invoice_number", "equivalent", (stale_id,), ()),
            FieldPatternMatch("c01", "invoice_number", "equivalent", (valid_id,), ()),
        )

    verify.side_effect = verify_live
    provider.suggest_batch.side_effect = respond
    async with execution_optimization_scope("tenant", "execution", enabled=True):
        result = await service.apply(
            tenant_id="tenant",
            document=document,
            baseline=baseline,
            context=context,
        )

    uses = result.field_binding_evidence[0].pattern_matches
    assert len(uses) == 1
    assert uses[0].candidate_id == "c01"
    assert uses[0].supporting_example_ids == (second.example_id,)
    assert uses[0].applied_to_ranking
    assert verify.await_count == 5
    assert sum(args.args[1] == unused for args in verify.await_args_list) == 1
    provider.suggest_batch.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", [False, True])
async def test_source_read_failure_keeps_current_evidence_review_independent(summary):
    service, document, baseline, context, provider, verify, _ = fixture()
    match = provider.suggest_batch.return_value[0]

    async def respond(**kwargs):
        verify.side_effect = RuntimeError("synthetic read failure")
        return CurrentEvidenceBatchResult(
            (selection(),),
            (match,),
            (TextFieldReview(field_path="invoice_number", outcome="selected", candidate_id="r00"),)
            if summary
            else (),
        )

    provider.suggest_review_batch = AsyncMock(side_effect=respond)
    summaries = (
        tuple(
            ReviewFieldSummary(
                path,
                "000123" if path == "invoice_number" else None,
                "000123" if path == "invoice_number" else None,
                "review_required",
                path != "invoice_number",
                None,
                "available" if path == "invoice_number" else "source_unavailable",
                ("r00",) if path == "invoice_number" else (),
            )
            for path in InvoiceExtraction.model_fields
        )
        if summary
        else ()
    )
    async with execution_optimization_scope("tenant", "execution", enabled=True):
        result = await service.apply(
            tenant_id="tenant",
            document=document,
            baseline=baseline,
            context=context,
            review_candidates=(candidate(),),
            field_summary=summaries,
            schema_fields=schema() if summary else (),
        )

    assert not result.field_binding_evidence[0].pattern_matches
    assert len(result.current_evidence_reviews) == (18 if summary else 1)
    review = next(
        item for item in result.current_evidence_reviews if item.field_path == "invoice_number"
    )
    assert review.outcome == "selected"
    assert review.candidate_id == "r00"
    assert review.reference_error is None
    assert verify.await_count == 2
    provider.suggest_review_batch.assert_awaited_once()
    provider.suggest_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_unused_sources_are_not_rechecked_after_empty_response():
    service, document, baseline, context, provider, verify, _ = fixture()
    provider.suggest_batch.return_value = ()
    async with execution_optimization_scope("tenant", "execution", enabled=True):
        result = await service.apply(
            tenant_id="tenant",
            document=document,
            baseline=baseline,
            context=context,
        )

    verify.assert_awaited_once()
    provider.suggest_batch.assert_awaited_once()
    assert not result.field_binding_evidence[0].pattern_matches


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_projection_checks_are_batched_separately_on_each_side_of_model(enabled):
    service, document, baseline, context, provider, verify, _ = fixture()
    first = context.verified_correct_examples[0]
    references = tuple(replace(first, example_id=f"example-{i}") for i in range(3))
    context = replace(context, verified_correct_examples=references)
    phase = "before"
    reads = []

    async def read_projection():
        reads.append(phase)
        return phase

    async def verify_live(tenant_id, reference, *args):
        assert await verify_in_batch(tenant_id, ("projection",), read_projection) == phase
        return True

    verify.side_effect = verify_live
    prior = AsyncMock(side_effect=verify_live)
    service._verify_prior_reference = prior

    async def respond(**kwargs):
        nonlocal phase
        assert reads == ["before"] * (2 if enabled else 6)
        phase = "after"
        return (
            FieldPatternMatch("c00", "invoice_number", "equivalent", ("p00",), ()),
            FieldPatternMatch("c01", "invoice_number", "equivalent", ("p01",), ()),
        )

    provider.suggest_batch.side_effect = respond
    async with execution_optimization_scope("tenant", "new-run", enabled=enabled):
        result = await service.apply(
            tenant_id="tenant",
            document=document,
            baseline=baseline,
            context=context,
            current_run_id="new-run",
        )

    assert reads == (["before", "before", "after", "after"] if enabled else ["before"] * 6)
    assert verify.await_count == (5 if enabled else 3)
    assert prior.await_count == (5 if enabled else 3)
    assert len(result.field_binding_evidence[0].pattern_matches) == 2
    provider.suggest_batch.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["before", "after"])
@pytest.mark.parametrize("failure", ["changed", "unavailable"])
async def test_batch_exit_revalidation_failure_blocks_pattern_application(stage, failure):
    service, document, baseline, context, provider, verify, _ = fixture()
    projection = AsyncMock(
        side_effect=(
            ["v1", "v2" if failure == "changed" else RuntimeError("synthetic read failure")]
            if stage == "before"
            else [
                "v1",
                "v1",
                "v2",
                "v3" if failure == "changed" else RuntimeError("synthetic read failure"),
            ]
        )
    )

    async def verify_live(tenant_id, reference):
        await verify_in_batch(tenant_id, ("projection",), projection)
        return True

    verify.side_effect = verify_live
    provider.suggest_review_batch = AsyncMock(
        return_value=CurrentEvidenceBatchResult(
            (selection(),),
            provider.suggest_batch.return_value,
        )
    )

    async def apply():
        return await service.apply(
            tenant_id="tenant",
            document=document,
            baseline=baseline,
            context=context,
            review_candidates=(candidate(),),
        )

    async with execution_optimization_scope("tenant", "execution", enabled=True):
        if stage == "before":
            with pytest.raises(ResourceConflictError if failure == "changed" else RuntimeError):
                await apply()
            provider.suggest_review_batch.assert_not_awaited()
        else:
            result = await apply()
            assert not result.field_binding_evidence[0].pattern_matches
            assert result.field_binding_evidence[0].association_candidates == (
                baseline.field_binding_evidence[0].association_candidates
            )
            assert result.current_evidence_reviews[0].outcome == "selected"
            provider.suggest_review_batch.assert_awaited_once()

    assert projection.await_count == (2 if stage == "before" else 4)
    provider.suggest_batch.assert_not_awaited()
