"""检索编排仅复用执行内不可变证据，动态资格必须重新核验。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_field_pattern_retrieval import fixture as pattern_fixture

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.example_retrieval import (
    HybridExampleRetrievalService,
)
from invoice_intelligence.application.services.execution_optimization import (
    execution_optimization_scope,
    verification_batch,
    verify_in_batch,
)
from invoice_intelligence.domain.examples import (
    ExampleLabelType,
    ExampleProjectionContract,
    ModelVersion,
    PromptVersion,
)
from invoice_intelligence.domain.extraction import EvidenceSource, FieldEvidence, Readability
from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion


def make_service(*, enabled=False):
    seed, scope, version, source, recalled = pattern_fixture()
    definitions = tuple(
        SimpleNamespace(
            document_type=scope.document_type, canonical_field_path=path,
            display_name=path, approved_aliases=(), context_anchors=(),
        ) for path in (scope.field_path, "seller_name")
    )
    catalog = SimpleNamespace(
        definitions=definitions, catalog_version=FieldSemanticCatalogVersion(scope.catalog_version),
    )
    projection = seed._projection_repository
    projection.get_active_version = AsyncMock(return_value=version)
    projection.get_index_governance = AsyncMock(return_value=SimpleNamespace(
        is_valid=True, projection_contract=ExampleProjectionContract.FIELD_PATTERN_V1,
    ))
    projection.indexed_catalog_versions = AsyncMock(return_value=(scope.catalog_version,))
    projection.excluded_source_example_ids.return_value = ("excluded-example",)

    async def search(candidate_scope, query, dense, sparse, index_version, options):
        if candidate_scope == scope and options.label_types == (recalled.candidate.label_type,):
            return (recalled,)
        return ()

    seed._index_store.hybrid_search.side_effect = search
    dense = SimpleNamespace(DIMENSIONS=2, embed=AsyncMock(
        side_effect=lambda queries: tuple((float(len(query)), 0.5) for query in queries),
    ))
    service = HybridExampleRetrievalService(
        projection_repository=projection, admission_repository=seed._admissions,
        index_store=seed._index_store, redactor=SimpleNamespace(
            redact_query=Mock(side_effect=lambda query_scope, *args: query_scope.field_path),
        ),
        dense_embedding_provider=dense, sparse_embedding_provider=None,
        reranking_provider=seed._reranker, query_rewrite_provider=None, policy=seed._policy,
        dense_model_version=ModelVersion("dense-v1"), sparse_model_version=None,
        rerank_model_version=ModelVersion("rerank-v1"), prompt_version=PromptVersion("prompt-v1"),
        query_facts_resolver=SimpleNamespace(current_facts=Mock(return_value=SimpleNamespace(
            document_type=scope.document_type, vendor_features={}, template_features={},
        ))),
        field_semantic_catalog=SimpleNamespace(
            prompt_catalog=AsyncMock(return_value=catalog),
            list_definitions=AsyncMock(return_value=definitions),
        ),
        schema_version=scope.schema_version, feature_fingerprint_salt="synthetic-salt",
        max_fields=2, extraction_max_concurrent_fields=2,
        pattern_source=seed._pattern_source, execution_optimization_enabled=enabled,
    )
    service._pattern_source.document_checksum = AsyncMock(return_value="b" * 64)
    service._pattern_source.precedes_run = AsyncMock(return_value=True)
    admission = SimpleNamespace(
        tenant_id=scope.tenant_id, example_id=source.example_id,
        eligible_for_long_term_retrieval=True, updated_at=datetime.now(UTC),
    )
    service._admissions.get = AsyncMock(return_value=admission)
    service._admissions.get_many = AsyncMock(return_value=(admission,))
    evidence = tuple(FieldEvidence(
        field_path=definition.canonical_field_path, page_number=1, candidate_values=(),
        source=EvidenceSource.VISUAL, readability=Readability.MISSING, ambiguous=True,
        validation_signals=(),
    ) for definition in definitions)
    return service, scope, version, evidence


async def extract(service, scope, evidence, **kwargs):
    return await service.retrieve_for_extraction(
        scope.tenant_id, object(), evidence, document_id="current-document",
        persist_telemetry=False, fail_on_error=True, **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("constructor_enabled,scope_enabled,scoped", [
    (False, True, True), (True, False, True), (True, True, False), (True, True, True),
])
async def test_extraction_batch_requires_both_flags_and_execution_scope(
    constructor_enabled, scope_enabled, scoped,
):
    service, scope, _, evidence = make_service(enabled=constructor_enabled)
    if scoped:
        async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=scope_enabled):
            result = await extract(service, scope, evidence)
    else:
        result = await extract(service, scope, evidence)
    optimized = constructor_enabled and scope_enabled and scoped
    assert result is not None
    assert len(result.verified_correct_examples) == 1
    assert result.reviewed_correction_examples == result.reviewed_negative_examples == ()
    assert service._dense_embeddings.embed.await_count == (1 if optimized else 2)
    batches = [call.args[0] for call in service._dense_embeddings.embed.await_args_list]
    assert [len(batch) for batch in batches] == ([2] if optimized else [1, 1])
    assert service._projection_repository.excluded_source_example_ids.await_count == (
        1 if optimized else 6
    )
    assert service._index_store.hybrid_search.await_count == 6
    assert service._admissions.filter_approved_example_ids.await_count == 6
    service._pattern_source.resolve_pattern.assert_awaited_once()
    for call in service._index_store.hybrid_search.await_args_list:
        assert call.args[-1].excluded_example_ids == ("excluded-example",)


@pytest.mark.asyncio
async def test_exact_query_deduplication_and_model_execution_isolation():
    service, scope, _, _ = make_service(enabled=True)
    async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
        await service._prewarm_dense(scope.tenant_id, ("redacted A", "redacted A", "redacted B"))
        first = await service._optimized_dense(scope.tenant_id, "redacted A")
        await service._prewarm_dense(scope.tenant_id, ("redacted B", "redacted A"))
        assert service._dense_embeddings.embed.await_count == 1
        assert first == (10.0, 0.5)
        service._dense_model_version = ModelVersion("dense-v2")
        await service._optimized_dense(scope.tenant_id, "redacted A")
        assert service._dense_embeddings.embed.await_count == 2
        with pytest.raises(ResourceConflictError):
            await service._optimized_dense("other-tenant", "redacted A")
    async with execution_optimization_scope(scope.tenant_id, "run-2", enabled=True):
        await service._optimized_dense(scope.tenant_id, "redacted A")
    async with execution_optimization_scope("other-tenant", "run-2", enabled=True):
        await service._optimized_dense("other-tenant", "redacted A")
    assert service._dense_embeddings.embed.await_count == 4


@pytest.mark.asyncio
async def test_unique_batches_are_bounded_and_keep_query_vector_positions():
    service, scope, _, _ = make_service(enabled=True)
    queries = tuple(f"redacted-{index}" for index in range(65))
    async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
        await service._prewarm_dense(scope.tenant_id, queries)
        for query in queries:
            assert await service._optimized_dense(scope.tenant_id, query) == (len(query), 0.5)
    sizes = [len(call.args[0]) for call in service._dense_embeddings.embed.await_args_list]
    assert sizes == [64, 1]


@pytest.mark.asyncio
async def test_partial_cache_hits_are_not_embedded_again():
    service, scope, _, _ = make_service(enabled=True)
    async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
        await service._prewarm_dense(scope.tenant_id, ("redacted A",))
        await service._prewarm_dense(scope.tenant_id, ("redacted A", "redacted B", "redacted B"))
    assert [call.args[0] for call in service._dense_embeddings.embed.await_args_list] == [
        ("redacted A",), ("redacted B",),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("vectors", [
    (), ((1.0, 2.0),), ((1.0, 2.0), (3.0, 4.0), (5.0, 6.0)),
    ((), ()), ((1.0,), (2.0,)), ((1.0, 2.0), (3.0,)),
    ((float("nan"), 2.0), (3.0, 4.0)), ((1.0, 2.0), (float("inf"), 4.0)),
])
async def test_invalid_batch_never_enters_cache_or_search(vectors):
    service, scope, _, evidence = make_service(enabled=True)
    service._dense_embeddings.embed.side_effect = None
    service._dense_embeddings.embed.return_value = vectors
    async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
        with pytest.raises(ValueError, match="Dense embedding provider"):
            await extract(service, scope, evidence)
        service._index_store.hybrid_search.assert_not_awaited()
        service._dense_embeddings.embed.return_value = ((1.0, 2.0), (3.0, 4.0))
        assert await extract(service, scope, evidence) is not None
    assert service._dense_embeddings.embed.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["admission", "source", "prior", "tenant"])
async def test_live_eligibility_is_not_reused(change):
    service, scope, _, evidence = make_service(enabled=True)
    async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
        first = await extract(service, scope, evidence, current_run_id="current-run")
        assert first is not None
        if change == "admission":
            service._admissions.get_many.return_value[0].eligible_for_long_term_retrieval = False
        elif change == "source":
            service._pattern_source.resolve_pattern.return_value = None
        elif change == "prior":
            service._pattern_source.precedes_run.return_value = False
        else:
            service._admissions.get_many.return_value[0].tenant_id = "other-tenant"
        assert await extract(service, scope, evidence, current_run_id="current-run") is None
    assert service._admissions.get_many.await_count == 2
    service._admissions.get.assert_not_awaited()
    assert service._admissions.filter_approved_example_ids.await_count == 12
    assert service._pattern_source.resolve_pattern.await_count == 2


@pytest.mark.asyncio
async def test_source_exclusions_singleflight_without_concurrent_repository_calls():
    service, scope, _, _ = make_service(enabled=True)
    active = 0

    async def exclusions(*args):
        nonlocal active
        active += 1
        assert active == 1
        await asyncio.sleep(0)
        active -= 1
        return ("excluded-example",)

    service._projection_repository.excluded_source_example_ids.side_effect = exclusions
    async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
        results = await asyncio.gather(*(
            service._excluded_source_ids(scope.tenant_id, ("doc",), ("checksum",))
            for _ in range(4)
        ))
        assert results == [("excluded-example",)] * 4
        await service._excluded_source_ids(scope.tenant_id, ("different-doc",), ("checksum",))
    assert service._projection_repository.excluded_source_example_ids.await_count == 2


@pytest.mark.asyncio
async def test_optimized_candidates_and_category_order_equal_legacy():
    projections = []
    for enabled in (False, True):
        service, scope, _, evidence = make_service(enabled=enabled)
        seed, _, _, _, recalled = pattern_fixture()
        candidates = tuple(replace(
            recalled, candidate=replace(
                recalled.candidate, example_id=f"example-{label.value}", label_type=label,
                redacted_correction_reason=(
                    "reviewed" if label is ExampleLabelType.CORRECTED else None
                ),
            ),
        ) for label in ExampleLabelType)
        sources = tuple(SimpleNamespace(
            **{**vars(seed._projection_repository.get_many.return_value[0]),
               "example_id": item.candidate.example_id, "label_type": item.candidate.label_type},
        ) for item in candidates)
        service._projection_repository.get_many.return_value = sources
        service._admissions.filter_approved_example_ids.return_value = tuple(
            item.candidate.example_id for item in candidates
        )

        async def search(request_scope, query, dense, sparse, version, options):
            return tuple(item for item in candidates if item.candidate.scope == request_scope
                         and item.candidate.label_type in options.label_types)

        async def rerank(query, values, limit):
            return tuple((item.example_id, 0.9) for item in values)

        service._index_store.hybrid_search.side_effect = search
        service._reranker.rerank.side_effect = rerank
        async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
            result = await extract(service, scope, evidence)
        assert result is not None
        projections.append((result.verified_correct_examples, result.reviewed_correction_examples,
                            result.reviewed_negative_examples, result.conflicting_field_paths))
        assert all(len(items) == 1 for items in projections[-1][:3])
    assert projections[0] == projections[1]


@pytest.mark.asyncio
async def test_catalog_fallback_reuses_only_exact_queries_and_checksums():
    service, scope, _, evidence = make_service(enabled=True)
    service._projection_repository.indexed_catalog_versions.return_value = (
        "catalog-older", scope.catalog_version,
    )
    async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
        first = await extract(service, scope, evidence)
        second = await extract(service, scope, evidence)
    assert first.verified_correct_examples == second.verified_correct_examples
    service._dense_embeddings.embed.assert_awaited_once()
    service._pattern_source.document_checksum.assert_awaited_once()
    service._projection_repository.excluded_source_example_ids.assert_awaited_once()
    calls = service._index_store.hybrid_search.await_args_list
    assert len(calls) == 18
    assert [call.args[0].catalog_version for call in calls].count("catalog-older") == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("manifest", ["verified", "missing", "unsealed", "incompatible"])
async def test_historical_catalog_scopes_require_verified_sealed_projection(manifest):
    service, scope, _, evidence = make_service()
    versions = ("catalog-a", "catalog-b", "catalog-c", scope.catalog_version)
    service._projection_repository.indexed_catalog_versions.return_value = versions
    fixed = SimpleNamespace(version=scope.catalog_version)
    service._index_manifests = SimpleNamespace(require_ready=AsyncMock(
        return_value=None if manifest == "missing" else fixed,
    ))
    if manifest == "unsealed":
        service._index_manifests.require_ready.side_effect = ResourceConflictError("Not sealed")
    if manifest == "incompatible":
        service._field_semantic_catalog.list_definitions.return_value = ()
    if manifest == "verified":
        assert await extract(service, scope, evidence) is not None
        queried = {call.args[0].catalog_version
                   for call in service._index_store.hybrid_search.await_args_list}
        assert queried <= set(versions)
        assert service._admissions.filter_approved_example_ids.await_count > 0
    else:
        with pytest.raises((ValueError, ResourceConflictError)):
            await extract(service, scope, evidence)
        service._index_store.hybrid_search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [1, 2])
async def test_field_concurrency_limit_is_unchanged(concurrency):
    service, scope, _, evidence = make_service(enabled=True)
    service._extraction_max_concurrent_fields = concurrency
    original = service.retrieve
    active = peak = 0

    async def retrieve(*args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            return await original(*args, **kwargs)
        finally:
            active -= 1

    service.retrieve = retrieve
    async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
        assert await extract(service, scope, evidence) is not None
    assert peak == concurrency
    assert active == 0


@pytest.mark.asyncio
async def test_cancellation_drains_all_field_tasks():
    service, scope, _, evidence = make_service(enabled=True)
    both_started = asyncio.Event()
    active = 0

    async def retrieve(*args, **kwargs):
        nonlocal active
        active += 1
        if active == 2:
            both_started.set()
        try:
            await asyncio.Future()
        finally:
            active -= 1

    service.retrieve = retrieve
    async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
        task = asyncio.create_task(extract(service, scope, evidence))
        await asyncio.wait_for(both_started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_projection_verification_batches_end_before_extraction_returns(enabled):
    service, scope, _, evidence = make_service(enabled=enabled)
    search = service._index_store.hybrid_search.side_effect
    verify = AsyncMock(return_value=("synthetic-projection", 1))

    async def checked_search(*args):
        await verify_in_batch(scope.tenant_id, ("projection",), verify)
        return await search(*args)

    service._index_store.hybrid_search.side_effect = checked_search
    async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
        assert await extract(service, scope, evidence) is not None
        assert verify.await_count == (2 if enabled else 6)
        before = verify.await_count
        await verify_in_batch(scope.tenant_id, ("projection",), verify)
        await verify_in_batch(scope.tenant_id, ("projection",), verify)
        assert verify.await_count == before + 2
        assert await extract(service, scope, evidence) is not None
        assert verify.await_count == before * 2 + 2
    assert service._admissions.filter_approved_example_ids.await_count == 12


@pytest.mark.asyncio
async def test_projection_drift_at_batch_exit_blocks_context():
    service, scope, _, evidence = make_service(enabled=True)
    search = service._index_store.hybrid_search.side_effect
    verify = AsyncMock(side_effect=[("synthetic-projection", 1), ("synthetic-projection", 2)])

    async def checked_search(*args):
        await verify_in_batch(scope.tenant_id, ("projection",), verify)
        return await search(*args)

    service._index_store.hybrid_search.side_effect = checked_search
    async with execution_optimization_scope(scope.tenant_id, "run-1", enabled=True):
        with pytest.raises(ResourceConflictError, match="Source projection changed"):
            await extract(service, scope, evidence)
    assert verify.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("capacity", [0, 1, 2, 512])
async def test_full_or_partially_full_cache_keeps_valid_nonempty_batches(capacity):
    service, scope, _, _ = make_service(enabled=True)
    queries = ("redacted A", "redacted B", "redacted C")
    async with execution_optimization_scope(
        scope.tenant_id, "run-capacity", enabled=True, max_entries=capacity,
    ) as state:
        if capacity == 512:
            for index in range(capacity):
                await service._optimized_dense(scope.tenant_id, f"existing-{index}")
        service._dense_embeddings.embed.reset_mock()
        await service._prewarm_dense(scope.tenant_id, queries)
        await service._prewarm_dense(scope.tenant_id, ())
        for query in queries:
            assert await service._optimized_dense(scope.tenant_id, query) == (len(query), 0.5)
        assert len(state.tasks) <= capacity
        batches = [call.args[0] for call in service._dense_embeddings.embed.await_args_list]
        assert batches[0] == queries
        assert all(batch and len(batch) <= 64 for batch in batches)


@pytest.mark.asyncio
async def test_empty_prewarm_never_calls_provider():
    service, scope, _, _ = make_service(enabled=True)
    async with execution_optimization_scope(scope.tenant_id, "run-empty", enabled=True):
        await service._prewarm_dense(scope.tenant_id, ())
        assert await service._dense_batch(()) == ()
    service._dense_embeddings.embed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("capacity", [0, 1, 512])
async def test_cancelled_prewarm_drains_owned_work_and_can_retry_in_same_scope(capacity):
    service, scope, _, _ = make_service(enabled=True)
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def blocked_embed(queries):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    service._dense_embeddings.embed.side_effect = blocked_embed
    async with execution_optimization_scope(
        scope.tenant_id, "run-cancel", enabled=True, max_entries=capacity,
    ) as state:
        before = asyncio.all_tasks()
        task = asyncio.create_task(service._prewarm_dense(scope.tenant_id, ("A", "B", "C")))
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set()
        assert not (asyncio.all_tasks() - before)
        assert all(not item.cancelled() for item in state.tasks.values())
        service._dense_embeddings.embed.side_effect = lambda queries: tuple(
            (1.0, 0.5) for _ in queries
        )
        await service._prewarm_dense(scope.tenant_id, ("A", "B", "C"))
        assert await service._optimized_dense(scope.tenant_id, "A") == (1.0, 0.5)


@pytest.mark.asyncio
@pytest.mark.parametrize("ticks", [0, 1, 2, 3, 4, 5])
async def test_cancellation_before_or_during_factory_start_does_not_poison_cache(ticks):
    service, scope, _, _ = make_service(enabled=True)

    async def blocked_embed(queries):
        await asyncio.Future()

    service._dense_embeddings.embed.side_effect = blocked_embed
    async with execution_optimization_scope(scope.tenant_id, "run-cancel-start", enabled=True):
        before = asyncio.all_tasks()
        task = asyncio.create_task(service._prewarm_dense(scope.tenant_id, ("A", "B")))
        for _ in range(ticks):
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not (asyncio.all_tasks() - before)
        service._dense_embeddings.embed.side_effect = lambda queries: tuple(
            (1.0, 0.5) for _ in queries
        )
        await service._prewarm_dense(scope.tenant_id, ("A", "B"))


@pytest.mark.asyncio
async def test_cancelling_cache_waiter_does_not_cancel_another_prewarm_owner():
    service, scope, _, _ = make_service(enabled=True)
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked_embed(queries):
        started.set()
        await release.wait()
        return tuple((1.0, 0.5) for _ in queries)

    service._dense_embeddings.embed.side_effect = blocked_embed
    async with execution_optimization_scope(scope.tenant_id, "run-owners", enabled=True):
        owner = asyncio.create_task(service._prewarm_dense(scope.tenant_id, ("A", "B")))
        await asyncio.wait_for(started.wait(), timeout=2)
        waiter = asyncio.create_task(service._prewarm_dense(scope.tenant_id, ("A",)))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        await asyncio.wait_for(owner, timeout=2)
        assert await service._optimized_dense(scope.tenant_id, "A") == (1.0, 0.5)
    service._dense_embeddings.embed.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_tenant_scopes_never_share_vectors_or_exclusions():
    service, _, _, _ = make_service(enabled=True)
    arrived = 0
    ready = asyncio.Event()

    async def tenant_work(tenant):
        nonlocal arrived
        async with execution_optimization_scope(tenant, "same-execution-id", enabled=True):
            arrived += 1
            if arrived == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=2)
            await service._prewarm_dense(tenant, ("same-redacted-query",))
            await service._excluded_source_ids(tenant, ("same-document",), ())
            with pytest.raises(ResourceConflictError):
                await service._prewarm_dense(f"wrong-{tenant}", ("same-redacted-query",))

    await asyncio.gather(tenant_work("tenant-A"), tenant_work("tenant-B"))
    assert service._dense_embeddings.embed.await_count == 2
    calls = service._projection_repository.excluded_source_example_ids.await_args_list
    assert {call.args[0] for call in calls} == {"tenant-A", "tenant-B"}


@pytest.mark.asyncio
async def test_admission_and_source_records_remain_live_within_one_verification_batch():
    service, scope, version, _ = make_service(enabled=True)
    kwargs = dict(
        scope=scope, query="synthetic", dense_embedding=(0.1, 0.5), sparse_embedding=None,
        index_version=version, label_type=ExampleLabelType.CONFIRMED_CORRECT,
        template_fingerprint=None, not_before=None, current_run_id="current-run",
    )
    async with execution_optimization_scope(scope.tenant_id, "run-live", enabled=True):
        async with verification_batch(scope.tenant_id):
            assert (await service._retrieve_category(**kwargs)).results
            service._projection_repository.get_many.return_value[0].is_valid = False
            assert not (await service._retrieve_category(**kwargs)).results
            service._projection_repository.get_many.return_value[0].is_valid = True
            service._admissions.get_many.return_value[0].eligible_for_long_term_retrieval = False
            assert not (await service._retrieve_category(**kwargs)).results
    assert service._projection_repository.get_many.await_count == 3
    assert service._admissions.filter_approved_example_ids.await_count == 3
    assert service._admissions.get_many.await_count == 3
    assert service._pattern_source.resolve_pattern.await_count == 2


@pytest.mark.asyncio
async def test_valid_vectors_are_not_rounded_or_normalized_by_orchestration():
    service, scope, _, _ = make_service(enabled=True)
    vectors = ((0.123456789012345, 0.500000000000001), (0.123456789012346, 0.5))
    service._dense_embeddings.embed.side_effect = None
    service._dense_embeddings.embed.return_value = vectors
    async with execution_optimization_scope(scope.tenant_id, "run-numeric", enabled=True):
        await service._prewarm_dense(scope.tenant_id, ("A", "B"))
        assert await service._optimized_dense(scope.tenant_id, "A") == vectors[0]
        assert await service._optimized_dense(scope.tenant_id, "B") == vectors[1]
