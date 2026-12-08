"""集中发布使用 SQLite 幂等事实与 Mock Provider，不读取业务原件。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import (
    ForbiddenError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from invoice_intelligence.application.ports.field_semantics import (
    CatalogAliasSource,
    CatalogVersionSummary,
)
from invoice_intelligence.application.services.catalog_publication import (
    CatalogPublicationService,
)
from invoice_intelligence.domain.examples import IndexVersion, ModelVersion
from invoice_intelligence.domain.field_semantics import (
    FieldAlias,
    FieldAliasStatus,
    FieldSemanticCatalogVersion,
)
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.infrastructure.persistence.sqlalchemy_catalog_runtime import (
    ROLES,
    SQLAlchemyCatalogPublicationRuntime,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    IdempotencyRequestRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec

NOW = datetime(2026, 10, 19, tzinfo=UTC)


@pytest.mark.asyncio
async def test_governance_field_only_cold_start_has_no_gold_or_paid_stages(harness):
    h = harness
    h.service._releases = {}
    h.learning.list_catalog_versions.return_value = tuple(
        replace(c, is_active=False, active_index_version=None)
        for c in h.learning.list_catalog_versions.return_value
    )
    h.service._index_models = h.indexes["old-semantic"]
    verifier = SimpleNamespace(
        issue_governance=AsyncMock(return_value=h.target_ref),
        require_record=AsyncMock(return_value={"validation_mode": "governance"}),
    )
    h.service._release_verifier = verifier
    context = replace(
        h.context,
        permissions=frozenset(
            {
                MemoryPermission.READ,
                MemoryPermission.GOVERN_FIELD_ALIAS,
                MemoryPermission.REBUILD_INDEX,
            }
        ),
    )
    preview = await h.service.preview(
        context, ("pending",), validation_mode="governance", release_scope="field_only"
    )
    created = await h.service.create(
        context,
        ("pending",),
        preview["digest"],
        "synthetic",
        "new-mode",
        validation_mode="governance",
        release_scope="field_only",
    )
    identity = created["publication_id"]
    await h.service.prepare(context, identity)
    checked = await h.service.governance_check(context, identity, preview["digest"], "check-key")
    assert checked["status"] == "waiting_switch"
    assert checked["validation_mode"] == "governance"
    assert checked["release_scope"] == "field_only"
    assert checked["accuracy_status"] == "not_run"
    assert checked["release_reference"] == h.target_ref
    await h.service.governance_check(context, identity, preview["digest"], "check-key")
    verifier.issue_governance.assert_awaited_once()
    h.validation.preview.assert_not_awaited()
    h.validation.start.assert_not_awaited()
    with pytest.raises(ResourceConflictError):
        await h.service.governance_check(context, identity, "changed", "check-key")


@pytest.mark.asyncio
async def test_field_only_preview_cannot_turn_off_an_active_case_pair(harness):
    h = harness
    preview = await h.service.preview(
        h.context, ("pending",), validation_mode="governance", release_scope="field_only"
    )
    assert "field_only_cannot_disable_active_case_memory" in preview["conflicts"]
    with pytest.raises(ResourceConflictError):
        await h.service.create(
            h.context,
            ("pending",),
            preview["digest"],
            "synthetic",
            "blocked",
            validation_mode="governance",
            release_scope="field_only",
        )


@pytest.mark.asyncio
async def test_add_cases_reuses_unchanged_published_field_index(harness):
    h = harness
    h.indexes["old-semantic"].ready_for_activation = True
    h.accuracy.require_record.side_effect = None
    h.accuracy.require_record.return_value = {
        "binding": {
            "catalog_version": "active",
            "semantic_index_version": "old-semantic",
            "index_version": None,
        }
    }
    h.learning.preview_catalog_merge.return_value = SimpleNamespace(
        digest="d" * 64,
        sources=h.learning.publication_sources.return_value[:1],
        effective_sources=h.learning.publication_sources.return_value[:1],
        projected_alias_count=1,
        conflicts=(),
    )
    preview = await h.service.preview(
        h.context, ("active",), validation_mode="governance", release_scope="paired"
    )
    created = await h.service.create(
        h.context,
        ("active",),
        preview["digest"],
        "add cases",
        "add",
        validation_mode="governance",
        release_scope="paired",
    )
    state = await h.service.prepare(h.context, created["publication_id"])
    assert state["stages"]["prepare"]["index_version"] == "old-semantic"
    h.learning.merge_approved_catalogs.assert_not_awaited()
    h.semantics.register_index_version.assert_not_awaited()


@pytest.mark.asyncio
async def test_governance_pair_prepares_revalidates_projects_and_checks_without_gold(harness):
    h = harness
    counts = SimpleNamespace(
        indexed=1,
        pending=0,
        processing=0,
        failed=0,
        invalidated=0,
        as_dict=lambda: {"indexed": 1, "total": 1},
    )
    old = SimpleNamespace(
        is_valid=True,
        schema_version="5.0.0",
        dense_model_version=ModelVersion("mock-dense"),
        sparse_model_version=None,
        rerank_model_version=None,
        prompt_version="mock-prompt",
        projection_counts=counts,
    )
    h.service._patterns = SimpleNamespace(
        get_index_governance=AsyncMock(return_value=old),
        register_index_version=AsyncMock(),
        prepare_sources=AsyncMock(return_value={"eligible_count": 1}),
        project_pending=AsyncMock(),
        verify_index_version=AsyncMock(return_value=True),
    )
    h.service._manifests = SimpleNamespace(
        register=AsyncMock(),
        is_sealed=AsyncMock(return_value=True),
        require_ready=AsyncMock(
            return_value=SimpleNamespace(version="candidate", manifest_checksum="m" * 64)
        ),
        source_report=AsyncMock(
            return_value={"items": [{"example_id": "old-member", "status": "eligible"}]}
        ),
    )
    h.service._source_revalidation = SimpleNamespace(preview_publication=AsyncMock())

    async def prepare_sources(*args, **kwargs):
        await kwargs["revalidate_source"](SimpleNamespace(example_id="old-member"))
        return {"eligible_count": 1}

    h.service._patterns.prepare_sources.side_effect = prepare_sources
    h.service._release_verifier = SimpleNamespace(
        require_record=h.accuracy.require_record,
        issue_governance=AsyncMock(return_value=h.target_ref),
        ready_manifest=AsyncMock(return_value=({"projection_checksum": "p" * 64}, "ready")),
    )
    preview = await h.service.preview(h.context, ("pending",), validation_mode="governance")
    created = await h.service.create(
        h.context,
        ("pending",),
        preview["digest"],
        "synthetic",
        "pair",
        validation_mode="governance",
    )
    identity = created["publication_id"]
    assert (await h.service.prepare(h.context, identity))["status"] == "catalog_issued"
    await h.service.prepare_cases(h.context, identity)
    await h.service.project_cases(h.context, identity)
    assert (await h.service.governance_check(h.context, identity, preview["digest"], "check"))[
        "status"
    ] == "waiting_switch"
    h.service._source_revalidation.preview_publication.assert_awaited_once()
    publication = h.service._source_revalidation.preview_publication.await_args.args[2]
    assert set(publication) == {
        "tenant_id",
        "schema_version",
        "catalog_version",
        "semantic_index_version",
        "semantic_checksum",
    }
    assert h.service._manifests.register.await_args.args[1] is None
    h.validation.preview.assert_not_awaited()
    h.validation.start.assert_not_awaited()


@pytest.fixture
def harness():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    IdempotencyRequestRow.__table__.create(engine)
    repository = SQLAlchemyBusinessRepository(engine, PydanticExtractionStateCodec())
    context = TrustedTenantContext("tenant", "operator", frozenset(MemoryPermission))
    old_alias = FieldAlias(
        alias_id="old-alias",
        tenant_id="tenant",
        schema_version="5.0.0",
        document_type="InvoiceExtraction",
        canonical_field_path="attribute_1",
        alias_text="供应商编号",
        normalized_alias="供应商编号",
        is_negative=False,
        context_anchors=(),
        catalog_version=FieldSemanticCatalogVersion("active"),
        status=FieldAliasStatus.APPROVED,
        submitted_by="operator",
        submitted_at=NOW,
        reviewed_by="operator",
        reviewed_at=NOW,
        review_reason="synthetic",
    )
    new_alias = replace(
        old_alias,
        alias_id="new-alias",
        alias_text="供应商代码",
        normalized_alias="供应商代码",
        catalog_version=FieldSemanticCatalogVersion("pending"),
    )
    catalogs = (
        CatalogVersionSummary("active", True, True, 1, NOW, active_index_version="old-semantic"),
        CatalogVersionSummary("pending", False, True, 1, NOW),
    )
    sources = (
        CatalogAliasSource(old_alias, "old-decision"),
        CatalogAliasSource(new_alias, "new-decision"),
    )
    learning = SimpleNamespace(
        list_catalog_versions=AsyncMock(return_value=catalogs),
        publication_definitions=AsyncMock(
            return_value=(SimpleNamespace(aliases=(old_alias,), negative_aliases=()),)
        ),
        publication_sources=AsyncMock(return_value=sources),
        preview_catalog_merge=AsyncMock(
            return_value=SimpleNamespace(
                digest="d" * 64,
                sources=sources,
                effective_sources=sources,
                projected_alias_count=2,
                conflicts=(),
            )
        ),
        merge_approved_catalogs=AsyncMock(
            return_value=SimpleNamespace(catalog_version="candidate")
        ),
        discard_unused_catalog=AsyncMock(return_value=True),
    )
    model = SimpleNamespace(
        index_version=IndexVersion("old-semantic"),
        is_valid=True,
        is_active=True,
        catalog_version=FieldSemanticCatalogVersion("active"),
        dense_model_version=ModelVersion("mock-dense"),
        sparse_model_version=None,
        schema_version="5.0.0",
    )
    indexes = {"old-semantic": model}

    async def register(tenant, version, schema, catalog, dense, sparse):
        indexes[version.value] = SimpleNamespace(
            index_version=version,
            catalog_version=catalog,
            dense_model_version=dense,
            sparse_model_version=sparse,
            schema_version=schema,
            is_valid=True,
            is_active=False,
            ready_for_activation=True,
        )

    semantics = SimpleNamespace(
        get_index_version=AsyncMock(side_effect=lambda tenant, version: indexes.get(version.value)),
        list_index_versions=AsyncMock(
            side_effect=lambda tenant: tuple(IndexVersion(v) for v in indexes)
        ),
        register_index_version=AsyncMock(side_effect=register),
        verified_index_digest=AsyncMock(return_value="e" * 64),
        project_pending=AsyncMock(),
    )
    old_ref = {"object_id": "old", "checksum": "a" * 64}
    target_ref = {"object_id": "target", "checksum": "b" * 64}
    preview_ref = {"object_id": "preview", "checksum": "c" * 64}
    binding = {
        "catalog_version": "active",
        "semantic_index_version": "old-semantic",
        "index_version": "old-case",
    }

    async def require(tenant, reference, kind, **kwargs):
        if reference == old_ref:
            return {"binding": dict(binding)}
        candidate = next((index for key, index in indexes.items() if key != "old-semantic"), None)
        return {
            "binding": {
                "catalog_version": "candidate",
                "semantic_index_version": candidate.index_version.value if candidate else "missing",
                "index_version": "new-case",
                "paired_catalog_acceptance": {"object_id": "signed"},
            }
        }

    accuracy = SimpleNamespace(
        require_record=AsyncMock(side_effect=require),
        describe_record=AsyncMock(side_effect=require),
        runtime_versions={
            "schema_version": "5.0.0",
            "vision_model": "mock-vision",
            "matching_model": "mock-text",
        },
    )
    validation_state = {
        "status": "ready",
        "preview_reference": preview_ref,
        "run_id": None,
        "checks": [],
        "gold": {"document_id": "synthetic"},
        "targets": ["attribute_1"],
    }

    async def start(*args, **kwargs):
        validation_state.update(status="running", run_id="run_synthetic")
        return dict(validation_state)

    validation = SimpleNamespace(
        preview=AsyncMock(side_effect=lambda *args: dict(validation_state)),
        status=AsyncMock(side_effect=lambda *args: dict(validation_state)),
        read_status=AsyncMock(side_effect=lambda *args: dict(validation_state)),
        start=AsyncMock(side_effect=start),
    )

    async def activate_pair(*args, **kwargs):
        candidate = next(item for key, item in indexes.items() if key != "old-semantic")
        learning.list_catalog_versions.return_value = (
            replace(catalogs[0], is_active=False),
            catalogs[1],
            CatalogVersionSummary(
                "candidate",
                True,
                True,
                2,
                NOW,
                active_index_version=candidate.index_version.value,
            ),
        )
        learning.publication_definitions.return_value = (
            SimpleNamespace(aliases=(old_alias, new_alias), negative_aliases=()),
        )

    async def rollback_pair(*args, **kwargs):
        learning.list_catalog_versions.return_value = catalogs
        learning.publication_definitions.return_value = (
            SimpleNamespace(aliases=(old_alias,), negative_aliases=()),
        )

    paired = SimpleNamespace(
        activate=AsyncMock(side_effect=activate_pair),
        rollback=AsyncMock(side_effect=rollback_pair),
    )
    service = CatalogPublicationService(
        learning=learning,
        semantics=semantics,
        accuracy=accuracy,
        validation=validation,
        paired=paired,
        idempotency=repository,
        release_objects={"tenant": ("old", "a" * 64)},
        cost_limits={
            "validation_runs": 1,
            "vision_requests_per_operation": 3,
            "text_requests_per_operation": 3,
        },
    )
    yield SimpleNamespace(
        engine=engine,
        service=service,
        context=context,
        learning=learning,
        semantics=semantics,
        repository=repository,
        accuracy=accuracy,
        indexes=indexes,
        validation=validation,
        validation_state=validation_state,
        paired=paired,
        old_ref=old_ref,
        target_ref=target_ref,
        preview_ref=preview_ref,
        old_alias=old_alias,
        new_alias=new_alias,
    )
    repository.close()
    engine.dispose()


async def create(h):
    preview = await h.service.preview(h.context, ("pending",))
    result = await h.service.create(
        h.context, ("pending",), preview["digest"], "synthetic", "request-key"
    )
    return result["publication_id"]


def configure_display(h):
    h.accuracy.describe_record = AsyncMock(
        return_value={
            "binding": {
                "catalog_version": "active",
                "semantic_index_version": "old-semantic",
                "index_version": "old-case",
            }
        }
    )
    h.service._patterns = SimpleNamespace(
        get_index_governance=AsyncMock(
            return_value=SimpleNamespace(is_active=True, is_valid=True, schema_version="5.0.0"),
        )
    )


@pytest.mark.asyncio
async def test_display_overview_reads_pair_metadata_without_source_authorization(harness):
    h = harness
    configure_display(h)
    result = await h.service.read_overview(h.context)
    assert result["release_status"] == "consistent"
    assert result["source_eligibility_rechecked"] is False
    h.accuracy.require_record.assert_not_awaited()
    h.semantics.verified_index_digest.assert_not_awaited()
    h.service._patterns.get_index_governance.return_value.is_valid = False
    result = await h.service.read_overview(h.context)
    assert result["release_status"] == "mismatch"
    assert all(a["publication_status"] != "released" for a in result["alias_publication"])


@pytest.mark.asyncio
async def test_display_snapshot_uses_sqlite_stages_without_revalidation(harness):
    h = harness
    identity = await create(h)
    configure_display(h)
    h.accuracy.require_record.reset_mock()
    h.service._verify = AsyncMock(side_effect=AssertionError("read must not authorize"))
    result = await h.service.read_status(h.context, identity)
    assert result["status"] == "snapshot"
    assert result["verification_scope"] == "saved_metadata"
    assert result["manual_resubmission_unlimited"] is True
    h.accuracy.require_record.assert_not_awaited()
    h.validation.start.assert_not_awaited()
    h.service._verify.assert_not_awaited()
    with pytest.raises(AssertionError, match="must not authorize"):
        await h.service.status(h.context, identity)


@pytest.mark.asyncio
async def test_display_preparation_in_progress_does_not_fall_back(harness):
    h = harness
    identity = await create(h)
    configure_display(h)
    h.accuracy.require_record.reset_mock()
    await h.repository.claim_idempotency(
        h.service._scope(h.context, identity + ":case_prepare_v2"),
        "stage",
        "fixed",
        "case",
    )
    result = await h.service.read_status(h.context, identity)
    assert result["status"] == "in_progress_or_unknown"
    assert result["reason_code"] == "case_prepare_v2_inspect_saved_state"
    h.accuracy.require_record.assert_not_awaited()


async def prepare(h):
    identity = await create(h)
    await h.service.prepare(h.context, identity)
    return identity


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["prepare", "validation_preview", "confirm_cost"])
async def test_preparation_and_enqueue_responses_do_not_repeat_source_scan(harness, operation):
    h = harness
    identity = await create(h)
    if operation != "prepare":
        await h.service.prepare(h.context, identity)
    if operation == "confirm_cost":
        await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))
    h.service._verify = AsyncMock()
    h.service.status = AsyncMock(side_effect=AssertionError("response must not rescan sources"))
    h.service.read_status = AsyncMock(return_value={"status": "saved_progress"})
    if operation == "prepare":
        result = await h.service.prepare(h.context, identity)
    elif operation == "validation_preview":
        result = await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))
    else:
        result = await h.service.confirm_cost(h.context, identity, h.preview_ref, "confirmed")
        await h.service.confirm_cost(h.context, identity, h.preview_ref, "confirmed")
        h.validation.start.assert_awaited_once()
    assert result == {"status": "saved_progress"}
    assert h.service._verify.await_count == (2 if operation == "confirm_cost" else 1)
    h.service.status.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["catalog", "memory"])
async def test_issue_preserves_gates_and_idempotency_without_response_rescan(harness, kind):
    h = harness
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))
    if kind == "memory":
        h.service._memory_validation = h.validation
        await h.service._stage(
            h.context,
            identity,
            "case_prepare",
            identity,
            AsyncMock(return_value={"index_version": "new-case"}),
        )
        await h.service._stage(
            h.context,
            identity,
            "memory_validation",
            identity,
            AsyncMock(
                return_value={
                    "preview_reference": h.preview_ref,
                    "gold": {"document_id": "gold"},
                    "targets": ["attribute_1"],
                }
            ),
        )
    h.validation_state.update(status="ready_to_issue", run_id="synthetic-run")
    h.validation.issue = AsyncMock(return_value=h.target_ref)
    h.service._verify = AsyncMock()
    h.service.status = AsyncMock(side_effect=AssertionError("response must not rescan sources"))
    h.service.read_status = AsyncMock(return_value={"status": "saved_progress"})
    for _ in range(2):
        assert await h.service.issue(h.context, identity, kind=kind) == {"status": "saved_progress"}
    h.validation.issue.assert_awaited_once()
    assert h.validation.status.await_count >= 2
    assert h.service._verify.await_count == (4 if kind == "memory" else 2)
    h.service.status.assert_not_awaited()
    if kind == "memory":
        assert await h.service._result(h.context, identity, "acceptance") is not None
    h.service._verify.side_effect = ResourceConflictError("source changed")
    with pytest.raises(ResourceConflictError, match="source changed"):
        await h.service.issue(h.context, identity, kind=kind)
    h.validation.issue.assert_awaited_once()


@pytest.mark.asyncio
async def test_issue_does_not_authorize_from_display_state(harness):
    h = harness
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))
    h.validation_state.update(status="awaiting_issue_check", run_id="synthetic-run")
    h.validation.issue = AsyncMock()
    with pytest.raises(ResourceConflictError, match="Passing validation required"):
        await h.service.issue(h.context, identity)
    h.validation.issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_preserves_active_rules_and_only_counts_new_rules(harness):
    h = harness
    result = await h.service.preview(h.context, ("pending",))
    assert result["source_versions"] == ["active", "pending"]
    assert len(result["added"]) == len(result["retained"]) == 1
    assert result["removed"] == []
    assert result["rule_count"] == 2
    assert result["previous"]["release_status"] == "consistent"
    h.validation.start.assert_not_awaited()
    h.learning.merge_approved_catalogs.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_checks_sources_once_and_returns_saved_status_without_rescanning(harness):
    h = harness
    configure_display(h)
    preview = await h.service.preview(h.context, ("pending",))
    h.accuracy.require_record.reset_mock()
    h.learning.preview_catalog_merge.reset_mock()
    result = await h.service.create(
        h.context,
        ("pending",),
        preview["digest"],
        "synthetic",
        "request-key",
    )
    assert result["status"] == "snapshot"
    assert result["verification_scope"] == "saved_metadata"
    assert result["source_eligibility_rechecked"] is False
    assert h.accuracy.require_record.await_count == 1
    assert h.learning.preview_catalog_merge.await_count == 1
    h.accuracy.require_record.reset_mock()
    repeated = await h.service.create(
        h.context,
        ("pending",),
        preview["digest"],
        "synthetic",
        "request-key",
    )
    assert repeated["publication_id"] == result["publication_id"]
    h.accuracy.require_record.assert_not_awaited()
    assert h.learning.preview_catalog_merge.await_count == 1
    h.validation.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_latest_request_uses_current_models_without_copying_old_stages(harness):
    h = harness
    old_id = await prepare(h)
    old = await h.service._load(h.context, old_id)
    h.accuracy.runtime_versions = {
        **h.accuracy.runtime_versions,
        "vision_model": "new-vision",
        "matching_model": "new-text",
    }
    preview = await h.service.preview_latest(h.context)
    result = await h.service.create(
        h.context,
        tuple(preview["source_versions"]),
        preview["digest"],
        "fresh",
        "fresh-key",
    )
    assert result["publication_id"] != old_id
    assert result["status"] == "snapshot"
    assert not any(result["stages"].values())
    assert result["snapshot"]["preview"]["runtime_versions"]["matching_model"] == "new-text"
    assert await h.service._load(h.context, old_id) == old
    h.validation.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_case_recovery_cannot_bypass_publication_snapshot(harness):
    h = harness
    identity = await create(h)
    h.service._patterns = SimpleNamespace(preview_failed_recovery=AsyncMock())
    h.accuracy.runtime_versions["vision_model"] = "different"
    with pytest.raises(ResourceConflictError, match="snapshot"):
        await h.service.preview_case_recovery(h.context, identity)
    h.service._patterns.preview_failed_recovery.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["mismatch", "failed", "missing_source", "conflict", "removed"])
async def test_invalid_preview_cannot_create_or_prepare(harness, mode):
    h = harness
    if mode == "mismatch":
        h.accuracy.require_record.side_effect = ResourceConflictError("synthetic")
    if mode == "failed":
        h.accuracy.require_record.side_effect = RuntimeError("synthetic")
    if mode == "missing_source":
        with pytest.raises(ResourceNotFoundError):
            await h.service.preview(h.context, ("other-tenant-version",))
        return
    if mode == "conflict":
        h.learning.preview_catalog_merge.return_value.conflicts = ("context_anchor_conflict",)
    if mode == "removed":
        h.learning.preview_catalog_merge.return_value.effective_sources = (
            CatalogAliasSource(h.new_alias, "decision"),
        )
    preview = await h.service.preview(h.context, ("pending",))
    with pytest.raises(ResourceConflictError):
        await h.service.create(h.context, ("pending",), preview["digest"], "synthetic", "key")
    h.learning.merge_approved_catalogs.assert_not_awaited()


@pytest.mark.asyncio
async def test_snapshot_and_prepare_reuse_after_recovery_and_never_enqueue(harness):
    h = harness
    identity = await prepare(h)
    assert await create(h) == identity
    await h.service.prepare(h.context, identity)
    h.learning.merge_approved_catalogs.assert_awaited_once()
    h.semantics.register_index_version.assert_awaited_once()
    h.validation.start.assert_not_awaited()
    h.paired.activate.assert_not_awaited()
    assert len(h.service._scope(h.context, identity + ":validation")) <= 128
    assert len(await h.service.list_publications(h.context)) == 1


@pytest.mark.asyncio
async def test_no_effective_changes_do_not_create_a_publication(harness):
    h = harness
    h.learning.preview_catalog_merge.return_value.effective_sources = (
        CatalogAliasSource(h.old_alias, "decision"),
    )
    preview = await h.service.preview(h.context, ("pending",))
    assert not preview["has_changes"]
    with pytest.raises(ResourceConflictError):
        await h.service.create(h.context, ("pending",), preview["digest"], "synthetic", "key")
    assert await h.service.list_publications(h.context) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["prepare", "project", "validation"])
async def test_source_drift_blocks_each_stage(harness, stage):
    h = harness
    identity = await prepare(h)
    h.learning.preview_catalog_merge.return_value.digest = "f" * 64
    with pytest.raises(ResourceConflictError):
        if stage == "validation":
            await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))
        else:
            await getattr(h.service, stage)(h.context, identity)
    h.validation.start.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["catalog", "memory"])
async def test_projection_checks_before_write_without_rescanning_response(harness, kind):
    h = harness
    identity = await prepare(h)
    calls = []

    async def verify(*args):
        calls.append("verify")

    async def project(*args, **kwargs):
        if kind == "memory":
            from invoice_intelligence.application.services.extraction_binding_context import (
                current_isolated_binding,
            )

            assert (
                current_isolated_binding(h.context.tenant_id)["semantic_index_version"]
                == (await h.service._result(h.context, identity, "prepare"))["index_version"]
            )
        calls.append("project")

    async def read(*args):
        calls.append("read")
        return {"status": "saved_progress"}

    h.service._verify = AsyncMock(side_effect=verify)
    h.service.read_status = AsyncMock(side_effect=read)
    h.service.status = AsyncMock(side_effect=AssertionError("response must not rescan sources"))
    if kind == "memory":
        catalog = await h.service._result(h.context, identity, "prepare")
        await h.service._stage(
            h.context,
            identity,
            "case_prepare_v2",
            identity,
            AsyncMock(
                return_value={
                    "index_version": "new-case",
                    "catalog_version": catalog["catalog_version"],
                }
            ),
        )
        await h.service._stage(
            h.context,
            identity,
            "catalog_issue",
            identity,
            AsyncMock(return_value={"acceptance_reference": h.target_ref}),
        )
        h.accuracy.require_record.side_effect = None
        h.accuracy.require_record.return_value = {
            "binding": {
                "tenant_id": h.context.tenant_id,
                "catalog_version": catalog["catalog_version"],
                "semantic_index_version": catalog["index_version"],
            }
        }
        h.service._patterns = SimpleNamespace(project_pending=AsyncMock(side_effect=project))
        action, provider = h.service.project_cases, h.service._patterns
    else:
        h.semantics.project_pending.side_effect = project
        action, provider = h.service.project, h.semantics
    assert await action(h.context, identity) == {"status": "saved_progress"}
    assert calls == ["verify", "project", "read"]
    assert provider.project_pending.await_count == 1
    assert provider.project_pending.await_args.kwargs["limit"] == 32
    if kind == "memory":
        from invoice_intelligence.application.services.extraction_binding_context import (
            current_isolated_binding,
        )

        assert current_isolated_binding(h.context.tenant_id) is None
        h.accuracy.require_record.return_value["binding"]["tenant_id"] = "other-tenant"
        with pytest.raises(ResourceConflictError, match="binding changed"):
            await action(h.context, identity)
        assert provider.project_pending.await_count == 1
    h.service._verify.side_effect = ResourceConflictError("source changed")
    with pytest.raises(ResourceConflictError):
        await action(h.context, identity)
    assert provider.project_pending.await_count == 1
    h.validation.start.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [None, "model", "schema", "prompt", "source", "budget"])
async def test_model_alias_migration_preserves_snapshot_and_all_other_pins(harness, drift):
    h = harness
    h.accuracy.runtime_versions.update(
        vision_model="qwen3.7-flash",
        matching_model="qwen3.7-flash",
        prompt="fixed",
    )
    identity = await create(h)
    snapshot = await h.service._load(h.context, identity)
    from copy import deepcopy

    original = deepcopy(snapshot)
    h.accuracy.runtime_versions.update(
        vision_model="qwen3.7-flash-2026-07-15",
        matching_model="qwen3.7-flash-2026-07-15",
    )
    if drift == "model":
        h.accuracy.runtime_versions["vision_model"] = "other-model"
    elif drift == "schema":
        h.accuracy.runtime_versions["schema_version"] = "other-schema"
    elif drift == "prompt":
        h.accuracy.runtime_versions["prompt"] = "other-prompt"
    elif drift == "source":
        h.learning.preview_catalog_merge.return_value.digest = "f" * 64
    elif drift == "budget":
        h.service._cost_limits = {**h.service._cost_limits, "publication_total_requests": 25}
    if drift is None:
        await h.service._verify(h.context, snapshot)
    else:
        with pytest.raises(ResourceConflictError):
            await h.service._verify(h.context, snapshot)
    assert await h.service._load(h.context, identity) == original
    h.validation.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_explicit_cost_confirmation_enqueues_once(harness):
    h = harness
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))
    h.validation.start.assert_not_awaited()
    for _ in range(2):
        await h.service.status(h.context, identity)
    await h.service.confirm_cost(h.context, identity, h.preview_ref, "cost confirmed")
    await h.service.confirm_cost(h.context, identity, h.preview_ref, "cost confirmed")
    h.validation.start.assert_awaited_once()


@pytest.mark.asyncio
async def test_explicit_confirmation_resumes_only_proven_missing_run(harness):
    h = harness
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))
    h.validation.start.side_effect = ResourceConflictError("before enqueue")
    with pytest.raises(ResourceConflictError):
        await h.service.confirm_cost(h.context, identity, h.preview_ref, "authorized")
    h.validation_state.update(
        status="ready", run_id="reserved", run_status=None, failure_code="enqueue_incomplete"
    )
    h.validation.start.side_effect = None
    h.validation.start.return_value = {"run_id": "reserved"}
    await h.service.confirm_cost(h.context, identity, h.preview_ref, "authorized resume")
    assert h.validation.start.await_count == 2
    assert (await h.service._result(h.context, identity, "cost"))["recovered_enqueue"]
    await h.service.confirm_cost(h.context, identity, h.preview_ref, "same resume")
    assert h.validation.start.await_count == 2


@pytest.mark.asyncio
async def test_recovery_appends_preview_and_cost_without_overwriting_first_attempt(harness):
    h = harness
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "synthetic", ("attribute_1",))
    await h.service.confirm_cost(h.context, identity, h.preview_ref, "first authorized")
    original = await h.service._result(h.context, identity, "cost")
    h.validation_state.update(status="failed", new_attempt_allowed=True)
    recovered_ref = {"object_id": "second", "checksum": "d" * 64}

    async def new_attempt(*args):
        h.validation_state.update(
            status="ready",
            run_id=None,
            attempt_number=2,
            preview_reference=recovered_ref,
            previous_run_id="run_synthetic",
            previous_preview_reference=h.preview_ref,
        )
        return dict(h.validation_state)

    h.validation.new_attempt_preview = AsyncMock(side_effect=new_attempt)
    h.validation.read_status = h.validation.status
    candidate = next(item for key, item in h.indexes.items() if key != "old-semantic")
    candidate.ready_for_activation = True
    await h.service.recovery_preview(h.context, identity, "run_synthetic", h.preview_ref)
    await h.service.recovery_preview(h.context, identity, "run_synthetic", h.preview_ref)
    h.validation.new_attempt_preview.assert_awaited_once()
    h.validation.start.assert_awaited_once()
    assert await h.service._result(h.context, identity, "cost") is None
    await h.service.confirm_cost(h.context, identity, recovered_ref, "recovery authorized")
    await h.service.confirm_cost(h.context, identity, recovered_ref, "recovery authorized")
    assert h.validation.start.await_count == 2
    assert h.validation.start.await_args.kwargs["publication_budget"]["publication_id"] == identity
    row = await h.repository.get_idempotency(
        h.service._scope(h.context, identity + ":cost"), "stage"
    )
    assert row.response_payload == original
    assert (await h.service._result(h.context, identity, "validation"))["attempt_number"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh", [False, True])
async def test_manual_submission_creates_new_run_once_without_separate_recovery_preview(
    harness, fresh
):
    h = harness
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "synthetic", ("attribute_1",))
    await h.service.confirm_cost(h.context, identity, h.preview_ref, "first")
    h.validation_state.update(status="failed", new_attempt_allowed=False)
    reference = {"object_id": "manual", "checksum": "d" * 64}

    async def prepare_manual(*args, **kwargs):
        assert kwargs == {
            "manual_submission": "f" * 32,
            "reason": "manual",
            **({"fresh_execution": True} if fresh else {}),
        }
        h.validation_state.update(status="ready", attempt_number=2, preview_reference=reference)
        return dict(h.validation_state)

    h.validation.new_attempt_preview = AsyncMock(side_effect=prepare_manual)
    for _ in range(2):
        await h.service.confirm_cost(
            h.context,
            identity,
            h.preview_ref,
            "manual",
            resubmission_id="f" * 32,
            **({"fresh_execution": True} if fresh else {}),
        )
    h.validation.new_attempt_preview.assert_awaited_once()
    assert h.validation.start.await_count == 2
    assert (await h.service._result(h.context, identity, "validation"))[
        "preview_reference"
    ] == reference
    for number in range(3, 10):
        h.validation_state.update(status="failed", new_attempt_allowed=False)

        async def next_attempt(*args, **kwargs):
            h.validation_state.update(
                status="ready",
                attempt_number=number,
                preview_reference={"object_id": str(number), "checksum": f"{number:064x}"},
            )
            return dict(h.validation_state)

        h.validation.new_attempt_preview.side_effect = next_attempt
        await h.service.confirm_cost(
            h.context, identity, h.preview_ref, "manual", resubmission_id=f"{number:032x}"
        )
    assert h.validation.start.await_count == 9
    assert (await h.service._result(h.context, identity, "validation"))["attempt_number"] == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["running", "not_allowed", "wrong_run", "wrong_ref", "exhausted"])
async def test_recovery_rejects_unverified_predecessor_without_sending(harness, mode):
    h = harness
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "synthetic", ("attribute_1",))
    h.validation_state.update(status="failed", run_id="previous", new_attempt_allowed=True)
    if mode == "running":
        h.validation_state["status"] = "running"
    if mode == "not_allowed":
        h.validation_state["new_attempt_allowed"] = False
    if mode == "exhausted":
        h.service._result = AsyncMock(
            side_effect=lambda context, pid, name: (
                {**h.validation_state, "attempt_number": 3}
                if name == "validation"
                else {"index_version": "candidate"}
                if name == "prepare"
                else None
            )
        )
    with pytest.raises(ResourceConflictError):
        await h.service.recovery_preview(
            h.context,
            identity,
            "wrong" if mode == "wrong_run" else "previous",
            {"object_id": "wrong", "checksum": "f" * 64} if mode == "wrong_ref" else h.preview_ref,
        )
    h.validation.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_cost_result_does_not_send_again(harness):
    h = harness
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))
    h.validation.start.side_effect = TimeoutError("synthetic")
    with pytest.raises(TimeoutError):
        await h.service.confirm_cost(h.context, identity, h.preview_ref, "confirmed")
    result = await h.service.confirm_cost(h.context, identity, h.preview_ref, "confirmed")
    assert result["status"] == "in_progress_or_unknown"
    h.validation.start.assert_awaited_once()


@pytest.mark.asyncio
async def test_cross_tenant_and_insufficient_permissions_do_not_mutate(harness):
    h = harness
    identity = await create(h)
    other = replace(h.context, tenant_id="other")
    with pytest.raises(ResourceNotFoundError):
        await h.service.status(other, identity)
    reader = replace(h.context, permissions=frozenset({MemoryPermission.READ}))
    with pytest.raises(ForbiddenError):
        await h.service.prepare(reader, identity)
    with pytest.raises(ForbiddenError):
        await h.service.confirm_cost(reader, identity, h.preview_ref, "confirmed")


@pytest.mark.asyncio
async def test_same_key_with_changed_input_is_rejected(harness):
    h = harness
    identity = await create(h)
    with pytest.raises(ResourceConflictError):
        await h.service.create(h.context, ("pending",), "a" * 64, "changed", "request-key")
    assert (await h.service.status(h.context, identity))["status"] == "snapshot"


@pytest.mark.asyncio
async def test_activation_without_trusted_runtime_is_blocked(harness):
    h = harness
    identity = await prepare(h)
    await h.service.attach_acceptance(h.context, identity, h.target_ref)
    with pytest.raises(ResourceConflictError):
        await h.service.activate(h.context, identity)
    h.paired.activate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "not_paused", "in_flight", "sync", "rollback"])
async def test_trusted_runtime_switch_and_compensation(harness, failure):
    h = harness
    identity = await prepare(h)
    await h.service.attach_acceptance(h.context, identity, h.target_ref)
    runtime_state = {
        "paused": True,
        "in_flight": 0,
        "services_consistent": True,
        "release_reference": h.old_ref,
    }
    if failure == "not_paused":
        runtime_state["paused"] = False
    if failure == "in_flight":
        runtime_state["in_flight"] = 1

    async def switch(tenant, reference, key):
        if failure in {"sync", "rollback"} and reference == h.target_ref:
            raise RuntimeError("synthetic sync failure")
        runtime_state["release_reference"] = reference

    runtime = SimpleNamespace(
        inspect=AsyncMock(side_effect=lambda *args: dict(runtime_state)),
        set_release_reference=AsyncMock(side_effect=switch),
    )
    h.service._runtime = runtime
    # 运维能力是否装配不属于业务输入，快照不因该能力变化而漂移。
    old_overview = h.service.overview

    async def stable_overview(context):
        result = await old_overview(context)
        result["runtime_available"] = False
        return result

    h.service.overview = stable_overview
    if failure == "rollback":
        h.paired.rollback.side_effect = RuntimeError("synthetic rollback failure")
    if failure:
        with pytest.raises((ResourceConflictError, RuntimeError)):
            await h.service.activate(h.context, identity)
        assert (await h.service.status(h.context, identity))["status"] != "completed"
        if failure in {"not_paused", "in_flight"}:
            h.paired.activate.assert_not_awaited()
        else:
            h.paired.rollback.assert_awaited_once()
    else:
        result = await h.service.activate(h.context, identity)
        assert result["status"] == "completed"
        assert result["overview"]["release_status"] == "consistent"
        assert result["overview"]["release_reference"] == h.target_ref
        assert result["overview"]["active_catalog_version"] == "candidate"
        await h.service.activate(h.context, identity)
        h.paired.activate.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_stage_claim_is_not_stolen(harness):
    h = harness
    identity = await create(h)
    await h.repository.claim_idempotency(
        h.service._scope(h.context, identity + ":prepare"), "stage", identity, "other-owner"
    )
    with pytest.raises(ResourceConflictError):
        await h.service.prepare(h.context, identity)
    h.learning.merge_approved_catalogs.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_case_revision_does_not_expose_superseded_preparation(harness):
    h = harness
    identity = await create(h)
    await h.service._stage(
        h.context,
        identity,
        "case_prepare",
        identity,
        AsyncMock(return_value={"index_version": "old-draft"}),
    )
    await h.repository.claim_idempotency(
        h.service._scope(h.context, identity + ":case_prepare_v2"),
        "stage",
        identity,
        "live-owner",
    )
    assert await h.service._result(h.context, identity, "case_prepare") is None


@pytest.mark.asyncio
async def test_local_case_preparation_cancellation_releases_only_its_owner(harness):
    h = harness
    identity = await create(h)
    entered = asyncio.Event()

    async def prepare_action():
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        h.service._stage(
            h.context,
            identity,
            "case_prepare_v2",
            identity,
            prepare_action,
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    operation = h.service._scope(h.context, identity + ":case_prepare_v2")
    assert await h.repository.get_idempotency(operation, "stage") is None
    action = AsyncMock(return_value={"index_version": "candidate"})
    result = await h.service._stage(
        h.context,
        identity,
        "case_prepare_v2",
        identity,
        action,
    )
    assert result["index_version"] == "candidate"
    action.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("projection_changed", [False, True])
async def test_case_revision_replays_previous_members_without_overwriting_old_stage(
    harness,
    projection_changed,
):
    from invoice_intelligence.application.services.execution_optimization import (
        ExecutionOptimizationService,
        optimization_enabled,
        verify_in_batch,
    )
    from invoice_intelligence.application.services.extraction_binding_context import (
        current_isolated_binding,
    )

    h = harness
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))
    h.validation_state.update(status="ready_to_issue", run_id="run_catalog")
    h.validation.issue = AsyncMock(return_value={"object_id": "signed", "checksum": "f" * 64})
    await h.service.issue(h.context, identity)
    await h.service._stage(
        h.context,
        identity,
        "case_prepare",
        identity,
        AsyncMock(return_value={"index_version": "old-draft"}),
    )
    original_require = h.accuracy.require_record.side_effect

    async def require(*args, **kwargs):
        result = await original_require(*args, **kwargs)
        if args[1] != h.old_ref:
            result["binding"].update(tenant_id="tenant", semantic_checksum="b" * 64)
        return result

    h.accuracy.require_record.side_effect = require
    h.service._source_revalidation = SimpleNamespace(preview_publication=AsyncMock())
    h.service._execution_optimization = ExecutionOptimizationService(enabled=True)
    h.service.status = AsyncMock(side_effect=AssertionError("response must not rescan"))
    h.service.read_status = AsyncMock(return_value={"status": "saved_progress"})
    verify = AsyncMock(side_effect=["fixed", "changed" if projection_changed else "fixed"])

    async def sources(tenant, version, schema, *, revalidate_source):
        assert current_isolated_binding(tenant)["semantic_checksum"] == "b" * 64
        assert optimization_enabled(tenant)
        for _ in range(4):
            assert await verify_in_batch(tenant, ("projection", tenant), verify) == "fixed"
        await revalidate_source(SimpleNamespace(example_id="prior"))
        await revalidate_source(SimpleNamespace(example_id="other"))
        return {"eligible_count": 1, "excluded_count": 1}

    h.service._patterns = SimpleNamespace(
        get_index_governance=AsyncMock(
            return_value=SimpleNamespace(
                is_valid=True,
                schema_version="5.0.0",
                dense_model_version=ModelVersion("dense"),
                sparse_model_version=None,
                rerank_model_version=ModelVersion("rerank"),
                prompt_version=ModelVersion("prompt"),
            )
        ),
        register_index_version=AsyncMock(),
        prepare_sources=AsyncMock(side_effect=sources),
        verify_index_version=AsyncMock(return_value=True),
    )
    h.service._manifests = SimpleNamespace(
        register=AsyncMock(),
        source_report=AsyncMock(
            return_value={
                "items": [
                    {"example_id": "prior", "status": "eligible"},
                    {"example_id": "other", "status": "excluded"},
                ]
            }
        ),
    )
    if projection_changed:
        with pytest.raises(ResourceConflictError, match="projection changed"):
            await h.service.prepare_cases(h.context, identity)
        assert await h.service._result(h.context, identity, "case_prepare_v2") is None
        assert not optimization_enabled("tenant")
        assert verify.await_count == 2
        h.service.read_status.assert_not_awaited()
        return
    assert await h.service.prepare_cases(h.context, identity) == {"status": "saved_progress"}
    await h.service.prepare_cases(h.context, identity)
    assert verify.await_count == 2
    assert not optimization_enabled("tenant")
    assert h.service.read_status.await_count == 2
    h.service.status.assert_not_awaited()
    h.service._source_revalidation.preview_publication.assert_awaited_once()
    h.service._patterns.prepare_sources.assert_awaited_once()
    assert current_isolated_binding("tenant") is None
    revised = await h.service._result(h.context, identity, "case_prepare")
    assert revised["index_version"].endswith("-v2")
    saved = await h.repository.get_idempotency(
        h.service._scope(h.context, identity + ":case_prepare"), "stage"
    )
    assert saved.response_payload["index_version"] == "old-draft"


@pytest.mark.asyncio
async def test_full_pair_validation_uses_separate_cost_authorization_and_no_repeat(harness):
    h = harness
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))
    catalog_ref = {"object_id": "catalog-signed", "checksum": "f" * 64}
    h.validation_state.update(status="ready_to_issue", run_id="run_catalog")
    h.validation.issue = AsyncMock(return_value=catalog_ref)
    await h.service.issue(h.context, identity)
    old = SimpleNamespace(
        is_valid=True,
        schema_version="5.0.0",
        projection_counts=SimpleNamespace(
            indexed=1,
            pending=0,
            processing=0,
            failed=0,
            invalidated=0,
            as_dict=lambda: {
                "indexed": 1,
                "pending": 0,
                "processing": 0,
                "failed": 0,
                "invalidated": 0,
            },
        ),
        dense_model_version=ModelVersion("dense"),
        sparse_model_version=None,
        rerank_model_version=ModelVersion("rerank"),
        prompt_version=ModelVersion("prompt"),
    )
    h.service._patterns = SimpleNamespace(
        get_index_governance=AsyncMock(return_value=old),
        register_index_version=AsyncMock(),
        prepare_sources=AsyncMock(
            return_value={
                "eligible_count": 1,
                "excluded_count": 1,
                "items": [{"status": "excluded", "reason_codes": ["source_unverified"]}],
            }
        ),
        verify_index_version=AsyncMock(return_value=True),
        project_pending=AsyncMock(),
    )
    h.service._manifests = SimpleNamespace(
        register=AsyncMock(), is_sealed=AsyncMock(return_value=True)
    )
    result = await h.service.prepare_cases(h.context, identity)
    assert result["status"] == "case_index_ready"
    await h.service.prepare_cases(h.context, identity)
    h.service._patterns.prepare_sources.assert_awaited_once()
    assert h.service._patterns.register_index_version.await_args.kwargs == {
        "schedule_existing": False
    }
    memory_ref = {"object_id": "memory-preview", "checksum": "9" * 64}
    state = {
        "status": "ready",
        "preview_reference": memory_ref,
        "run_id": None,
        "gold": {"document_id": "gold"},
        "targets": ["attribute_1"],
    }

    async def start(*args, **kwargs):
        state.update(status="running", run_id="run_memory")
        return dict(state)

    memory = SimpleNamespace(
        preview=AsyncMock(side_effect=lambda *args, **kw: dict(state)),
        status=AsyncMock(side_effect=lambda *args: dict(state)),
        read_status=AsyncMock(side_effect=lambda *args: dict(state)),
        start=AsyncMock(side_effect=start),
        issue=AsyncMock(return_value=h.target_ref),
    )
    h.service._memory_validation = memory
    await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",), kind="memory")
    assert memory.preview.await_args.kwargs == {"catalog_acceptance": catalog_ref}
    memory.start.assert_not_awaited()
    await h.service.confirm_cost(h.context, identity, memory_ref, "pair cost", kind="memory")
    await h.service.confirm_cost(h.context, identity, memory_ref, "pair cost", kind="memory")
    memory.start.assert_awaited_once()
    h.validation.start.assert_not_awaited()
    state.update(status="ready_to_issue")
    result = await h.service.issue(h.context, identity, kind="memory")
    assert result["status"] == "waiting_switch"
    assert result["stages"]["acceptance"]["acceptance_reference"] == h.target_ref
    h.paired.activate.assert_not_awaited()


@pytest.mark.asyncio
async def test_recover_unknown_model_send_only_reads_registered_run(harness):
    h = harness
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))

    async def fail_after_enqueue(*args, **kwargs):
        h.validation_state.update(status="running", run_id="run_persisted")
        raise TimeoutError("synthetic")

    h.validation.start.side_effect = fail_after_enqueue
    with pytest.raises(TimeoutError):
        await h.service.confirm_cost(h.context, identity, h.preview_ref, "confirmed")
    result = await h.service.recover(h.context, identity)
    assert result["stages"]["cost"]["run_id"] == "run_persisted"
    assert result["status"] == "validation"
    await h.service.confirm_cost(h.context, identity, h.preview_ref, "confirmed")
    h.validation.start.assert_awaited_once()


@pytest.mark.asyncio
async def test_unverified_provider_budget_cannot_start_validation(harness):
    h = harness
    h.service._cost_limits = None
    identity = await prepare(h)
    await h.service.validation_preview(h.context, identity, "gold", ("attribute_1",))
    with pytest.raises(ResourceConflictError):
        await h.service.confirm_cost(h.context, identity, h.preview_ref, "confirmed")
    h.validation.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_activation_state_is_rechecked_after_completion(harness):
    h = harness
    identity = await prepare(h)
    await h.service.attach_acceptance(h.context, identity, h.target_ref)
    current = {
        "paused": True,
        "in_flight": 0,
        "services_consistent": True,
        "release_reference": h.old_ref,
    }

    async def switch(tenant, reference, key):
        current["release_reference"] = reference

    h.service._runtime = SimpleNamespace(
        inspect=AsyncMock(side_effect=lambda *args: dict(current)),
        set_release_reference=AsyncMock(side_effect=switch),
    )
    assert (await h.service.activate(h.context, identity))["status"] == "completed"
    current["release_reference"] = h.old_ref
    assert (await h.service.status(h.context, identity))["status"] == "publication_changed"


@pytest.mark.asyncio
async def test_runtime_read_failure_cannot_fall_back_to_old_authorization(harness):
    h = harness
    h.service._runtime = SimpleNamespace(inspect=AsyncMock(side_effect=TimeoutError("synthetic")))
    state = await h.service.overview(h.context)
    assert state["release_status"] == "check_failed"
    assert state["release_reference"] is None
    assert all(rule["publication_status"] != "released" for rule in state["alias_publication"])


@pytest.mark.asyncio
async def test_completed_switch_with_stale_database_binding_is_not_completed(harness):
    h = harness
    identity = await prepare(h)
    await h.service.attach_acceptance(h.context, identity, h.target_ref)
    runtime_state = {
        "paused": True,
        "in_flight": 0,
        "services_consistent": True,
        "release_reference": h.old_ref,
    }

    async def switch(tenant, reference, key):
        runtime_state["release_reference"] = reference

    h.service._runtime = SimpleNamespace(
        inspect=AsyncMock(side_effect=lambda *args: dict(runtime_state)),
        set_release_reference=AsyncMock(side_effect=switch),
    )
    # 模拟签发事实可读，但数据库活动目录没有随切换更新。
    h.paired.activate.side_effect = None
    with pytest.raises(ResourceConflictError, match="binding mismatch"):
        await h.service.activate(h.context, identity)
    h.paired.rollback.assert_awaited_once()
    assert runtime_state["release_reference"] == h.old_ref
    assert (await h.service.status(h.context, identity))["status"] != "completed"


async def controlled_publication(h):
    Base.metadata.create_all(h.engine)
    runtime = SQLAlchemyCatalogPublicationRuntime(
        h.engine, {"tenant": ("old", "a" * 64)}, {"policy": "synthetic"}
    )
    for role in ROLES:
        await runtime.heartbeat(role)
    h.service._runtime = runtime
    identity = await prepare(h)
    await h.service.attach_acceptance(h.context, identity, h.target_ref)
    return identity, runtime


@pytest.mark.asyncio
async def test_shared_runtime_switch_and_resume_are_idempotent(harness):
    h = harness
    identity, runtime = await controlled_publication(h)
    assert (await h.service.activate(h.context, identity))["status"] == "completed"
    assert await runtime.resolve_release("tenant") == ("target", "b" * 64)
    assert (await runtime.inspect("tenant"))["paused"] is False
    assert (await h.service.recover(h.context, identity))["status"] == "completed"
    await h.service.activate(h.context, identity)
    h.paired.activate.assert_awaited_once()
    h.validation.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_switch_recovers_old_combination_without_repeating(harness):
    h = harness
    identity, runtime = await controlled_publication(h)
    h.paired.activate.side_effect = RuntimeError("synthetic failure")
    with pytest.raises(RuntimeError):
        await h.service.activate(h.context, identity)
    assert (await runtime.inspect("tenant"))["paused"] is True
    result = await h.service.recover(h.context, identity)
    assert result["status"] == "rolled_back"
    assert (await runtime.inspect("tenant"))["paused"] is False
    assert await runtime.resolve_release("tenant") == ("old", "a" * 64)
    await h.service.recover(h.context, identity)
    h.paired.activate.assert_awaited_once()


@pytest.mark.asyncio
async def test_explicit_switch_retry_preserves_rollback_and_reuses_signed_acceptance(harness):
    h = harness
    identity, runtime = await controlled_publication(h)
    activate_pair = h.paired.activate.side_effect
    h.paired.activate.side_effect = RuntimeError("synthetic failure")
    with pytest.raises(RuntimeError):
        await h.service.activate(h.context, identity)
    assert (await h.service.recover(h.context, identity))["status"] == "rolled_back"
    operation = h.service._scope(h.context, identity + ":activate")
    original = (await h.repository.get_idempotency(operation, "stage")).response_payload
    h.paired.activate.side_effect = activate_pair
    assert (await h.service.activate(h.context, identity))["status"] == "completed"
    assert (await h.repository.get_idempotency(operation, "stage")).response_payload == original
    assert h.paired.activate.await_args.kwargs == {"attempt_id": "activate_attempt_2"}
    assert await runtime.resolve_release("tenant") == ("target", "b" * 64)
    assert (await runtime.inspect("tenant"))["paused"] is False
    await h.service.activate(h.context, identity)
    assert h.paired.activate.await_count == 2
    h.validation.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_old_rollback_proof_cannot_complete_unknown_next_switch(harness):
    h = harness
    identity, runtime = await controlled_publication(h)
    h.paired.activate.side_effect = RuntimeError("synthetic failure")
    with pytest.raises(RuntimeError):
        await h.service.activate(h.context, identity)
    await h.service.recover(h.context, identity)
    await runtime.pause("tenant", identity)
    await h.repository.claim_idempotency(
        h.service._scope(h.context, identity + ":activate_attempt_2"),
        "stage",
        "hash",
        "owner",
    )
    assert (await h.service.recover(h.context, identity))["status"] == "in_progress_or_unknown"
    assert (await runtime.inspect("tenant"))["paused"] is True


@pytest.mark.asyncio
async def test_unknown_live_switch_cannot_be_finished_by_observing_old_reference(harness):
    h = harness
    identity, runtime = await controlled_publication(h)
    await runtime.pause("tenant", identity)
    await h.repository.claim_idempotency(
        h.service._scope(h.context, identity + ":activate"), "stage", "hash", "owner"
    )
    result = await h.service.recover(h.context, identity)
    assert result["status"] == "in_progress_or_unknown"
    assert (await runtime.inspect("tenant"))["paused"] is True
    h.paired.activate.assert_not_awaited()


@pytest.mark.asyncio
async def test_resume_failure_only_recovers_admission_not_switch(harness):
    h = harness
    identity, runtime = await controlled_publication(h)
    resume = runtime.resume
    runtime.resume = AsyncMock(side_effect=TimeoutError("synthetic"))
    with pytest.raises(TimeoutError):
        await h.service.activate(h.context, identity)
    assert (await h.service.status(h.context, identity))["status"] == "waiting_resume"
    runtime.resume = resume
    assert (await h.service.recover(h.context, identity))["status"] == "completed"
    h.paired.activate.assert_awaited_once()
