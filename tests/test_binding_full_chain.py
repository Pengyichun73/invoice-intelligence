"""Schema 5完整bind隔离回归；目录及评分真实执行，外部I/O均为可计数替身。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import APITimeoutError

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.field_label_matching import FieldLabelMatchSuggestion
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldSemanticBindingPolicy,
    FieldSemanticBindingRequest,
    FieldSemanticBindingService,
)
from invoice_intelligence.application.services.field_semantic_catalog import FieldSemanticCatalog
from invoice_intelligence.application.services.model_observability import ModelCallRecorder
from invoice_intelligence.domain.examples import (
    IndexVersion,
    ModelVersion,
    RetrievalRecallSource,
    RetrievalScore,
)
from invoice_intelligence.domain.field_semantics import (
    FieldAlias,
    FieldAliasStatus,
    FieldBindingEvidence,
    FieldBindingStatus,
    FieldContextAnchor,
    FieldContextObservation,
    FieldContextRelation,
    FieldSemanticCatalogVersion,
    FieldSemanticIndexDocument,
    FieldSemanticIndexVersionRecord,
    FieldValueAssociation,
    RetrievedFieldSemantic,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.corrections.scopes import PydanticCorrectionScopeResolver
from invoice_intelligence.infrastructure.qwen.client import QwenRequestBudget
from tests.test_remote_request_budget import Reservations, client

LABEL = "当前单据识别码"
CONTEXT = "票据区"
NOW = datetime(2026, 12, 8, tzinfo=UTC)


class BindingHarness:
    def __init__(self):
        self.targets = {"tenant-a": "invoice_number", "tenant-b": "voucher_number"}
        self.versions = {
            tenant: FieldSemanticCatalogVersion(f"{tenant}-v1") for tenant in self.targets
        }
        self.aliases = []
        for tenant, target in self.targets.items():
            anchor = FieldContextAnchor(
                f"{tenant}-anchor", CONTEXT, CONTEXT, FieldContextRelation.FOLLOWING, 20
            )
            self.aliases.append(
                FieldAlias(
                    f"{tenant}-alias",
                    tenant,
                    "5.0.0",
                    "InvoiceExtraction",
                    target,
                    LABEL,
                    LABEL,
                    False,
                    (anchor,),
                    self.versions[tenant],
                    FieldAliasStatus.APPROVED,
                    "synthetic-actor",
                    NOW,
                    "synthetic-reviewer",
                    NOW,
                    "synthetic mapping",
                )
            )
        self.alias_repo = SimpleNamespace(
            get_active_catalog_version=AsyncMock(
                side_effect=lambda tenant, schema: self.versions[tenant]
            ),
            is_catalog_version_valid=AsyncMock(return_value=True),
            list_approved_aliases=AsyncMock(side_effect=self.approved_aliases),
        )
        self.reader = PydanticCorrectionScopeResolver(
            vendor_feature_fields=(), template_feature_fields=()
        )
        self.catalog = FieldSemanticCatalog(
            schema_reader=self.reader,
            alias_repository=self.alias_repo,
            output_schema=InvoiceExtraction,
            schema_version="5.0.0",
            base_catalog_version=FieldSemanticCatalogVersion("base"),
        )
        self.indices = {tenant: self.index(tenant) for tenant in self.targets}
        self.projections = SimpleNamespace(
            get_active_version=AsyncMock(side_effect=lambda tenant, schema: self.indices[tenant]),
        )
        self.dense = SimpleNamespace(embed=AsyncMock(return_value=((1.0, 0.0),)))
        self.sparse = SimpleNamespace(embed=AsyncMock(return_value=(((1, 0.8),),)))
        self.store = SimpleNamespace(hybrid_search=AsyncMock(side_effect=self.search))
        self.reranker = SimpleNamespace(rerank_field_semantics=AsyncMock(side_effect=self.rerank))
        self.model = SimpleNamespace(suggest=AsyncMock(side_effect=self.suggest))
        self.learning = SimpleNamespace(record_human_mapping=AsyncMock())
        # 沿用已有定向夹具的权重与门禁，不修改生产配置。
        self.policy = FieldSemanticBindingPolicy(
            4,
            4,
            "weighted",
            1.0,
            0.0,
            0.2,
            0.9,
            0.15,
            0.1,
            0.4,
            0.2,
            0.2,
            0.0,
            0.0,
            0.2,
            True,
            "synthetic",
        )
        self.service = FieldSemanticBindingService(
            catalog=self.catalog,
            projection_repository=self.projections,
            index_store=self.store,
            dense_embedding_provider=self.dense,
            sparse_embedding_provider=self.sparse,
            reranking_provider=self.reranker,
            alias_learning_service=self.learning,
            query_facts_resolver=self.reader,
            policy=self.policy,
            schema_version="5.0.0",
            label_matching_provider=self.model,
            label_matching_mode="apply",
            label_matching_min_score=0.5,
            label_matching_min_margin=0.1,
        )

    def index(self, tenant):
        return FieldSemanticIndexVersionRecord(
            tenant,
            IndexVersion(f"{tenant}-index-v1"),
            "5.0.0",
            self.versions[tenant],
            ModelVersion("synthetic-dense"),
            None,
            True,
            True,
            0,
            0,
            18,
            0,
            0,
            NOW,
        )

    async def approved_aliases(self, tenant, schema, version, **filters):
        return tuple(
            alias
            for alias in self.aliases
            if alias.tenant_id == tenant
            and alias.catalog_version == version
            and alias.schema_version == schema
            and alias.eligible_for_binding
            and alias.canonical_field_path in filters["canonical_field_paths"]
        )

    async def search(self, scope, query, dense, sparse, version, options):
        definitions = self.reader.read_field_semantics(
            InvoiceExtraction, scope.schema_version, scope.catalog_version
        )
        paths = tuple(
            dict.fromkeys(
                (self.targets[scope.tenant_id], "invoice_number", "po_number", "voucher_number")
            )
        )
        rows = []
        for rank, path in enumerate(paths, 1):
            definition = next(item for item in definitions if item.canonical_field_path == path)
            document = FieldSemanticIndexDocument(
                f"{scope.tenant_id}-{path}",
                scope,
                path,
                definition.display_name,
                definition.description,
                definition.value_type,
                (LABEL,) if rank == 1 else (),
                (),
                (CONTEXT,) if rank == 1 else (),
                "synthetic field",
                "synthetic field",
                version,
                f"{scope.tenant_id}-fingerprint",
            )
            rows.append(
                RetrievedFieldSemantic(
                    document,
                    RetrievalScore(0.9, None, 0.9, None),
                    rank,
                    (RetrievalRecallSource.DENSE,),
                )
            )
        return tuple(rows)

    async def rerank(self, query, candidates, limit):
        return tuple(
            (item.candidate_id, 0.95 if rank == 0 else 0.1) for rank, item in enumerate(candidates)
        )

    async def suggest(self, **kwargs):
        target = next(
            item.field_path for item in kwargs["options"] if LABEL in item.approved_aliases
        )
        return FieldLabelMatchSuggestion(
            "equivalent", (target,), "synthetic-model", "synthetic-prompt"
        )

    def request(self, tenant="tenant-a", **changes):
        target = self.targets[tenant]
        evidence = FieldBindingEvidence(
            f"{tenant}-evidence",
            f"{tenant}-document",
            1,
            "synthetic-page",
            LABEL,
            LABEL,
            (CONTEXT,),
            "string",
            (0, 0, 50, 20),
            current_value_text="SYN-A",
            current_value_box=(60, 0, 120, 20),
            current_value_source="ocr:adjacent",
            current_value_unique=True,
            context_observations=(
                FieldContextObservation(CONTEXT, CONTEXT, FieldContextRelation.FOLLOWING, 5),
            ),
            association_verified=True,
            association_candidates=(
                FieldValueAssociation(
                    target,
                    (60, 0, 120, 20),
                    "SYN-A",
                    "synthetic-scope",
                    "adjacent",
                    0.9,
                ),
            ),
        )
        return FieldSemanticBindingRequest(
            tenant, "InvoiceExtraction", "5.0.0", replace(evidence, **changes)
        )


@pytest.mark.asyncio
async def test_full_bind_two_tenants_do_not_share_candidates_or_decisions():
    h = BindingHarness()
    results = await asyncio.gather(*(h.service.bind(h.request(tenant)) for tenant in h.targets))
    for tenant, decision in zip(h.targets, results, strict=True):
        assert decision.status is FieldBindingStatus.ACCEPTED
        assert decision.selected_canonical_field_path == h.targets[tenant]
        assert decision.catalog_version == h.versions[tenant]
        assert decision.index_version == h.indices[tenant].index_version
        assert {item.canonical_field_path for item in decision.candidates} == {
            "invoice_number",
            "po_number",
            "voucher_number",
        }
        assert {alias for item in decision.candidates for alias in item.matched_alias_ids} <= {
            f"{tenant}-alias"
        }
    assert h.reranker.rerank_field_semantics.await_count == 2
    assert h.model.suggest.await_count == 2
    assert h.dense.embed.await_count == 2
    assert {call.args[0].tenant_id for call in h.store.hybrid_search.await_args_list} == set(
        h.targets
    )
    h.learning.record_human_mapping.assert_not_awaited()


@pytest.mark.asyncio
async def test_foreign_active_index_is_rejected_before_provider_access():
    h = BindingHarness()
    h.indices["tenant-a"] = replace(h.indices["tenant-a"], tenant_id="tenant-b")
    with pytest.raises(ResourceConflictError, match="tenant"):
        await h.service.bind(h.request())
    h.dense.embed.assert_not_awaited()
    h.model.suggest.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("matching_context", [True, False])
async def test_same_label_uses_own_tenant_context_without_borrowing_foreign_anchor(
    matching_context,
):
    h = BindingHarness()
    anchor = replace(h.aliases[1].context_anchors[0], text="凭证区", normalized_text="凭证区")
    h.aliases[1] = replace(h.aliases[1], context_anchors=(anchor,))
    context = "凭证区" if matching_context else CONTEXT
    # 无独立验证关联时，必须满足该租户自己的批准上下文，不能借A的锚点。
    request = h.request(
        "tenant-b",
        nearby_text=(context,),
        association_verified=False,
        context_observations=(
            FieldContextObservation(context, context, FieldContextRelation.FOLLOWING, 5),
        ),
    )
    result = await h.service.bind(request)
    assert (result.status is FieldBindingStatus.ACCEPTED) is matching_context
    assert all("tenant-a-alias" not in item.matched_alias_ids for item in result.candidates)
    if matching_context:
        assert result.selected_canonical_field_path == "voucher_number"
    else:
        assert any(
            "field_binding.required_alias_context_missing" in item.rule_failures
            for item in result.candidates
            if item.canonical_field_path == "voucher_number"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["same", "catalog", "index", "policy", "provider", "definition", "order"]
)
async def test_next_bind_reloads_versions_and_never_reuses_another_invocation(change):
    h = BindingHarness()
    first = await h.service.bind(h.request())
    assert first.status is FieldBindingStatus.ACCEPTED
    previous_provider = h.reranker
    if change == "catalog":
        h.versions["tenant-a"] = FieldSemanticCatalogVersion("tenant-a-v2")
        h.aliases = [
            replace(alias, catalog_version=h.versions["tenant-a"])
            if alias.tenant_id == "tenant-a"
            else alias
            for alias in h.aliases
        ]
        h.indices["tenant-a"] = replace(
            h.indices["tenant-a"], catalog_version=h.versions["tenant-a"]
        )
    elif change == "index":
        h.indices["tenant-a"] = replace(
            h.indices["tenant-a"], index_version=IndexVersion("tenant-a-index-v2")
        )
    elif change == "policy":
        h.service._policy = replace(h.policy, version="synthetic-v2")
    elif change == "provider":
        h.service._reranker = SimpleNamespace(
            rerank_field_semantics=AsyncMock(side_effect=h.rerank)
        )
    elif change == "definition":
        original = h.reader.read_field_semantics
        h.reader.read_field_semantics = lambda *args: tuple(
            replace(item, description=item.description + " synthetic-version-two")
            for item in original(*args)
        )
    elif change == "order":

        async def reversed_search(*args):
            rows = await h.search(*args)
            return tuple(replace(row, rank=rank) for rank, row in enumerate(reversed(rows), 1))

        h.store.hybrid_search.side_effect = reversed_search
    result = await h.service.bind(h.request())
    assert result.catalog_version == h.versions["tenant-a"]
    assert result.index_version == h.indices["tenant-a"].index_version
    assert result.policy_version.startswith(h.service._policy.version)
    assert h.dense.embed.await_count == 2
    assert h.model.suggest.await_count == 2
    if change == "provider":
        assert previous_provider.rerank_field_semantics.await_count == 1
        assert h.service._reranker.rerank_field_semantics.await_count == 1
    elif change == "order":
        assert h.reranker.rerank_field_semantics.await_count == 3
        assert result.status is not FieldBindingStatus.ACCEPTED
    else:
        assert h.reranker.rerank_field_semantics.await_count == 2
        assert result.status is FieldBindingStatus.ACCEPTED


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["tenant", "schema", "catalog", "index", "path"])
async def test_retrieval_scope_corruption_falls_back_without_model_or_rerank(fault):
    h = BindingHarness()

    async def bad_search(*args):
        rows = await h.search(*args)
        document = rows[0].document
        if fault == "index":
            document = replace(document, index_version=IndexVersion("foreign-index"))
        elif fault == "path":
            document = replace(document, canonical_field_path="unknown_field")
        else:
            key, value = {
                "tenant": ("tenant_id", "tenant-b"),
                "schema": ("schema_version", "4.0.0"),
                "catalog": ("catalog_version", FieldSemanticCatalogVersion("other")),
            }[fault]
            document = replace(document, scope=replace(document.scope, **{key: value}))
        return (replace(rows[0], document=document), *rows[1:])

    h.store.hybrid_search.side_effect = bad_search
    result = await h.service.bind(h.request())
    assert result.status is not FieldBindingStatus.ACCEPTED
    assert "field_binding.retrieval_unavailable" in result.reason_codes
    h.model.suggest.assert_not_awaited()
    h.reranker.rerank_field_semantics.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [(), (("invoice_number", 0.95),)])
async def test_partial_rerank_is_not_complete_reuse_and_missing_scores_are_not_invented(response):
    h = BindingHarness()
    h.reranker.rerank_field_semantics.side_effect = None
    h.reranker.rerank_field_semantics.return_value = response
    result = await h.service.bind(h.request())
    assert h.reranker.rerank_field_semantics.await_count == 2
    for candidate in result.candidates:
        if candidate.canonical_field_path not in {path for path, score in response}:
            assert candidate.retrieval_score.rerank is None
            assert candidate.rerank_rank_score == 0
    assert (result.status is FieldBindingStatus.ACCEPTED) is bool(response)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["retrieval", "model"])
@pytest.mark.parametrize(
    "response",
    [
        (("unknown", 0.9),),
        (("invoice_number", 0.9), ("invoice_number", 0.8)),
        (("invoice_number", float("nan")),),
        (("invoice_number", float("inf")),),
    ],
)
async def test_invalid_rerank_full_bind_fails_safe_and_next_bind_recovers(phase, response):
    h = BindingHarness()
    responses = [response] if phase == "retrieval" else [(("invoice_number", 0.95),), response]
    h.reranker.rerank_field_semantics.side_effect = responses
    failed = await h.service.bind(h.request())
    assert failed.status is not FieldBindingStatus.ACCEPTED
    expected = (
        "field_binding.retrieval_unavailable"
        if phase == "retrieval"
        else "field_binding.model_unavailable"
    )
    assert expected in failed.reason_codes
    assert h.model.suggest.await_count == (0 if phase == "retrieval" else 1)
    h.reranker.rerank_field_semantics.side_effect = h.rerank
    recovered = await h.service.bind(h.request())
    assert recovered.status is FieldBindingStatus.ACCEPTED
    assert h.reranker.rerank_field_semantics.await_count == len(responses) + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gate",
    [
        "negative_alias",
        "negative_context",
        "missing_context",
        "type",
        "position",
        "model_competition",
        "alias_competition",
    ],
)
async def test_high_rerank_never_bypasses_current_hard_gates(gate):
    h = BindingHarness()
    request = h.request()
    if gate == "negative_alias":
        h.aliases.append(replace(h.aliases[0], alias_id="negative", is_negative=True))
    elif gate == "negative_context":
        negative = FieldContextAnchor(
            "negative-anchor", "禁用区", "禁用区", FieldContextRelation.FOLLOWING, 20, True
        )
        h.aliases[0] = replace(
            h.aliases[0], context_anchors=(*h.aliases[0].context_anchors, negative)
        )
        request = h.request(
            context_observations=(
                *request.evidence.context_observations,
                FieldContextObservation("禁用区", "禁用区", FieldContextRelation.FOLLOWING, 5),
            )
        )
    elif gate == "missing_context":
        request = h.request(nearby_text=(), context_observations=())
    elif gate == "type":
        request = h.request(observed_value_type="decimal")
    elif gate == "position":
        request = h.request(
            bounding_box=None,
            current_value_box=None,
            association_verified=False,
            current_value_unique=False,
        )
    elif gate == "model_competition":
        h.model.suggest.side_effect = None
        h.model.suggest.return_value = FieldLabelMatchSuggestion(
            "ambiguous",
            ("invoice_number", "po_number"),
            "synthetic-model",
            "synthetic-prompt",
        )
    else:
        h.aliases.append(
            replace(h.aliases[0], alias_id="competing", canonical_field_path="po_number")
        )
    result = await h.service.bind(request)
    assert result.status is not FieldBindingStatus.ACCEPTED
    assert result.selected_canonical_field_path is None
    if gate == "alias_competition":
        assert "field_binding.compact_label_conflict" in result.reason_codes
        h.model.suggest.assert_not_awaited()
        h.reranker.rerank_field_semantics.assert_not_awaited()
    else:
        assert "field_binding.model_unavailable" not in result.reason_codes
    h.learning.record_human_mapping.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["dense", "sparse", "rerank", "suggest"])
async def test_cancellation_at_provider_boundary_propagates_without_followup_or_cache(phase):
    h = BindingHarness()
    entered = asyncio.Event()
    released = asyncio.Event()
    methods = {
        "dense": h.dense.embed,
        "sparse": h.sparse.embed,
        "rerank": h.reranker.rerank_field_semantics,
        "suggest": h.model.suggest,
    }
    method = methods[phase]
    original = method.side_effect

    async def blocked(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    method.side_effect = blocked
    task = asyncio.create_task(h.service.bind(h.request()))
    await asyncio.wait_for(entered.wait(), 1)
    counts = [item.await_count for item in methods.values()]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert released.is_set()
    assert [item.await_count for item in methods.values()] == counts
    method.side_effect = original
    result = await h.service.bind(h.request())
    assert result.status is FieldBindingStatus.ACCEPTED
    assert method.await_count == counts[list(methods).index(phase)] + 1


@pytest.mark.asyncio
async def test_cancel_one_interleaved_tenant_does_not_cancel_or_poison_the_other():
    h = BindingHarness()
    entered = asyncio.Event()

    async def interleaved(query, candidates, limit):
        if candidates[0].candidate_id == "invoice_number":
            entered.set()
            await asyncio.Event().wait()
        return await h.rerank(query, candidates, limit)

    h.reranker.rerank_field_semantics.side_effect = interleaved
    cancelled = asyncio.create_task(h.service.bind(h.request("tenant-a")))
    await asyncio.wait_for(entered.wait(), 1)
    result = await asyncio.wait_for(h.service.bind(h.request("tenant-b")), 1)
    assert result.selected_canonical_field_path == "voucher_number"
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert h.model.suggest.await_count == 1
    h.reranker.rerank_field_semantics.side_effect = h.rerank
    assert (
        await h.service.bind(h.request("tenant-a"))
    ).selected_canonical_field_path == "invoice_number"


@pytest.mark.asyncio
async def test_pinned_index_foreign_tenant_is_rejected_before_provider_access():
    h = BindingHarness()
    h.projections.get_version = AsyncMock(
        return_value=replace(h.indices["tenant-a"], tenant_id="tenant-b")
    )
    with isolated_binding_scope(
        {
            "tenant_id": "tenant-a",
            "catalog_version": "tenant-a-v1",
            "semantic_index_version": "tenant-a-index-v1",
        }
    ):
        with pytest.raises(ResourceConflictError, match="tenant"):
            await h.service.bind(h.request())
    h.dense.embed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["request_schema", "index_schema", "foreign_alias", "pending_alias"]
)
async def test_invalid_schema_or_catalog_source_never_reaches_provider(fault):
    h = BindingHarness()
    request = h.request()
    if fault == "request_schema":
        request = replace(request, schema_version="4.0.0")
    elif fault == "index_schema":
        h.indices["tenant-a"] = replace(h.indices["tenant-a"], schema_version="4.0.0")
    else:
        alias = (
            h.aliases[1]
            if fault == "foreign_alias"
            else replace(
                h.aliases[0],
                status=FieldAliasStatus.PENDING,
                reviewed_by=None,
                reviewed_at=None,
                review_reason=None,
            )
        )
        h.alias_repo.list_approved_aliases.side_effect = None
        h.alias_repo.list_approved_aliases.return_value = (alias,)
    if fault == "index_schema":
        result = await h.service.bind(request)
        assert "field_binding.index_scope_mismatch" in result.reason_codes
        assert result.status is not FieldBindingStatus.ACCEPTED
    else:
        with pytest.raises(ValueError):
            await h.service.bind(request)
    h.dense.embed.assert_not_awaited()
    h.model.suggest.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["catalog", "schema", "not_ready", "missing"])
async def test_pinned_version_mismatch_cannot_fall_back_to_other_active_index(fault):
    h = BindingHarness()
    current = h.indices["tenant-a"]
    selected = {
        "catalog": replace(current, catalog_version=FieldSemanticCatalogVersion("other")),
        "schema": replace(current, schema_version="4.0.0"),
        "not_ready": replace(current, pending_count=1),
        "missing": None,
    }[fault]
    h.projections.get_version = AsyncMock(return_value=selected)
    with isolated_binding_scope(
        {
            "tenant_id": "tenant-a",
            "catalog_version": "tenant-a-v1",
            "semantic_index_version": "tenant-a-index-v1",
        }
    ):
        with pytest.raises(ResourceConflictError):
            await h.service.bind(h.request())
    h.projections.get_active_version.assert_not_awaited()
    h.dense.embed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["once", "exhausted"])
async def test_full_bind_real_retry_controller_preserves_budget_identity_and_tenant_scope(failure):
    h = BindingHarness()
    reservations = Reservations()
    recorder = ModelCallRecorder(reservations)
    remote = client(recorder)
    budgets = {
        tenant: QwenRequestBudget(2, identity="synthetic-field-rerank") for tenant in h.targets
    }
    sends = 0
    allow_success = False

    async def rerank(query, candidates, limit):
        tenant = "tenant-a" if candidates[0].candidate_id == "invoice_number" else "tenant-b"

        async def transport():
            nonlocal sends
            sends += 1
            if not allow_success and (failure == "exhausted" or sends == 1):
                raise APITimeoutError(request=httpx.Request("POST", "https://synthetic.invalid"))
            return await h.rerank(query, candidates, limit)

        return await remote._execute(
            "field_rerank", "synthetic", transport, request_budget=budgets[tenant]
        )

    h.reranker.rerank_field_semantics.side_effect = rerank
    async with recorder.bind("tenant-a", "extraction", "synthetic-task", run_id="synthetic-run"):
        result = await h.service.bind(h.request())
        assert (result.status is FieldBindingStatus.ACCEPTED) is (failure == "once")
        assert sends == 2 and budgets["tenant-a"].used == 2
        model_calls = h.model.suggest.await_count
        # 同一显式预算耗尽后再进入bind，也不能重置发送次数。
        result = await h.service.bind(h.request())
        assert result.status is not FieldBindingStatus.ACCEPTED
        assert sends == 2 and h.model.suggest.await_count == model_calls
    allow_success = True
    async with recorder.bind("tenant-b", "extraction", "synthetic-task", run_id="synthetic-run"):
        result = await h.service.bind(h.request("tenant-b"))
        assert result.status is FieldBindingStatus.ACCEPTED
    assert sends == 3
    assert sorted(reservations.counts.values()) == [1, 2]
