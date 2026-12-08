from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_reviewed_source_artifacts import memory_service

from invoice_intelligence.application.errors import ResourceConflictError, WorkflowIdentityError
from invoice_intelligence.application.services.extraction_binding_context import (
    current_isolated_binding,
    isolated_binding_scope,
)
from invoice_intelligence.application.services.isolated_extraction_binding import (
    IsolatedExtractionBindingService,
)
from invoice_intelligence.workflow.runner import InvoiceWorkflowRunner


def fixture():
    artifacts, records, contents = memory_service()
    bindings = {
        "isolated": {
            "index_version": "index",
            "catalog_version": "approved",
            "manifest_checksum": "a" * 64,
            "projection_checksum": "b" * 64,
        }
    }
    artifacts.load_pattern_index_manifest = AsyncMock(
        return_value=(
            {"projection_checksum": "b" * 64},
            "c" * 64,
        )
    )
    manifests = SimpleNamespace(
        require_ready=AsyncMock(
            return_value=SimpleNamespace(
                version="approved",
                manifest_checksum="a" * 64,
            )
        )
    )
    service = IsolatedExtractionBindingService(
        artifacts,
        manifests,
        bindings,
        ("isolated",),
        {"schema_version": "4.0.0", "model": "mock"},
    )
    return service, bindings, records, contents


@pytest.mark.asyncio
@pytest.mark.parametrize("targets", [None, "", "unknown", "is_seal,is_seal", "is_seal"])
async def test_formal_memory_validation_targets_checked_before_preflight(targets):
    service, _, _, _ = fixture()
    service._accuracy_bindings = {"formal": {} if targets is None else {
        "validation_targets": targets,
    }}
    service._accuracy_publication = SimpleNamespace(verify_pins=AsyncMock())
    if targets == "is_seal":
        snapshot = await service.snapshot("formal")
        assert snapshot["purpose"] == "accuracy_validation"
        service._accuracy_publication.verify_pins.assert_awaited_once()
    else:
        with pytest.raises(ResourceConflictError, match="targets invalid"):
            await service.snapshot("formal")
        service._accuracy_publication.verify_pins.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_semantic_runtime_rejects_missing_pin_before_manifest_read():
    service, _, _, _ = fixture()
    service._runtime_versions["strategy"] = "fixed-isolated-extraction-v5-full-semantics"
    with pytest.raises(ResourceConflictError, match="semantic index configuration missing"):
        await service.snapshot("isolated")
    service._manifests.require_ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_snapshot_is_immutable_restorable_and_tenant_scoped():
    service, bindings, records, contents = fixture()
    snapshot = await service.snapshot("isolated")
    await service.store("isolated", "document", "run", "d" * 64, snapshot)
    await service.store("isolated", "document", "run", "d" * 64, snapshot)
    service._artifacts._storage.save_object.assert_awaited_once()
    assert await service.load("isolated", "document", "run", "d" * 64) == snapshot
    with isolated_binding_scope(snapshot):
        await service.verify_current("isolated")
        with pytest.raises(ResourceConflictError):
            current_isolated_binding("formal")
    assert current_isolated_binding("formal") is None
    assert await service.snapshot("formal") is None
    assert await service.load("formal", "document", "run", "d" * 64) is None
    assert len(records) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["config", "removed", "checksum", "expired", "damaged", "missing"]
)
async def test_resume_failures_do_not_fallback_or_send(failure):
    service, bindings, records, contents = fixture()
    snapshot = await service.snapshot("isolated")
    await service.store("isolated", "document", "run", "d" * 64, snapshot)
    checksum = "d" * 64
    record = next(iter(records.values()))
    if failure == "config":
        bindings["isolated"]["catalog_version"] = "changed"
    elif failure == "removed":
        bindings.clear()
    elif failure == "checksum":
        checksum = "e" * 64
    elif failure == "expired":
        records[record.object_id] = replace(
            record, retention_until=datetime.now(UTC) - timedelta(days=1)
        )
    elif failure == "damaged":
        contents[record.storage_uri] = b"damaged"
    else:
        records.clear()
    with pytest.raises(ResourceConflictError):
        await service.load("isolated", "document", "run", checksum)


@pytest.mark.asyncio
async def test_pinned_versions_affect_fingerprint_and_recovery_checkpoint():
    service, *_ = fixture()
    snapshot = await service.snapshot("isolated")
    changed = deepcopy(snapshot)
    changed["catalog_version"] = "changed"
    assert service.fingerprint("doc", snapshot) != service.fingerprint("doc", changed)
    with isolated_binding_scope(snapshot):
        InvoiceWorkflowRunner._ensure_binding(
            {"tenant_id": "isolated", "isolated_binding": snapshot}
        )
        with pytest.raises(WorkflowIdentityError):
            InvoiceWorkflowRunner._ensure_binding(
                {"tenant_id": "isolated", "isolated_binding": changed}
            )


def test_formal_tenant_cannot_be_configured_for_isolated_apply():
    with pytest.raises(ValueError):
        IsolatedExtractionBindingService(None, None, {"formal": {}}, ("isolated",), {})


@pytest.mark.asyncio
async def test_projection_change_and_unsealed_index_block_preflight():
    service, bindings, *_ = fixture()
    service._manifests.require_ready.side_effect = ResourceConflictError("not sealed")
    with pytest.raises(ResourceConflictError):
        await service.snapshot("isolated")
    service._manifests.require_ready.side_effect = None
    service._artifacts.load_pattern_index_manifest.return_value = (
        {"projection_checksum": "f" * 64},
        "c" * 64,
    )
    with pytest.raises(ResourceConflictError):
        await service.snapshot("isolated")


@pytest.mark.asyncio
async def test_saved_baseline_and_memory_are_distinct_immutable_artifacts():
    service, _, records, _ = fixture()
    with isolated_binding_scope(await service.snapshot("isolated")):
        baseline = await service.save_stage("isolated", "document", "run", "baseline", {"stub": 1})
        memory = await service.save_stage("isolated", "document", "run", "memory", {"stub": 2})
        assert baseline["object_id"] != memory["object_id"]
        with pytest.raises(ResourceConflictError):
            await service.save_stage("isolated", "document", "run", "baseline", {"stub": 3})
    assert len(records) == 2


@pytest.mark.asyncio
async def test_fixed_catalog_binding_requires_pinned_semantic_index():
    from invoice_intelligence.application.services.field_semantic_binding import (
        FieldSemanticBindingRequest,
    )
    from tests.test_pattern_requalification import setup_binding

    service, link, definitions, _ = setup_binding()
    service._projections = SimpleNamespace(get_active_version=AsyncMock())
    service._index_store = SimpleNamespace(hybrid_search=AsyncMock())
    with isolated_binding_scope({"tenant_id": "tenant", "catalog_version": "synthetic"}):
        with pytest.raises(ResourceConflictError, match="semantic index missing"):
            await service.bind(
                FieldSemanticBindingRequest("tenant", "InvoiceExtraction", "4.0.0", link),
            )
    service._projections.get_active_version.assert_not_awaited()
    service._index_store.hybrid_search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("digest", ["d" * 64, None, "e" * 64])
async def test_fixed_semantic_digest_checked_before_run(digest):
    service, bindings, *_ = fixture()
    bindings["isolated"].update(semantic_index_version="semantic", semantic_checksum="d" * 64)
    service._semantic_projection = SimpleNamespace(
        verified_index_digest=AsyncMock(return_value=digest)
    )
    if digest == "d" * 64:
        snapshot = await service.snapshot("isolated")
        assert snapshot["semantic_index_version"] == "semantic"
    else:
        with pytest.raises(ResourceConflictError, match="semantic index changed"):
            await service.snapshot("isolated")


@pytest.mark.asyncio
@pytest.mark.parametrize("rerank_score, accepted", [(0.9, True), (-0.1, False)])
async def test_fixed_exact_schema_label_uses_retrieval_and_scoring(rerank_score, accepted):
    from invoice_intelligence.application.services.field_semantic_binding import (
        FieldSemanticBindingRequest,
    )
    from invoice_intelligence.domain.examples import IndexVersion
    from invoice_intelligence.domain.field_semantics import FieldBindingStatus
    from tests.test_pattern_requalification import setup_binding

    service, link, definitions, _ = setup_binding()
    record = SimpleNamespace(
        tenant_id="tenant",
        ready_for_activation=True,
        is_valid=True,
        schema_version="4.0.0",
        catalog_version=definitions[0].catalog_version,
        index_version=IndexVersion("pinned"),
    )
    service._projections = SimpleNamespace(
        get_version=AsyncMock(return_value=record), get_active_version=AsyncMock()
    )
    service._embed_dense = AsyncMock(return_value=(0.1,))
    service._embed_sparse = AsyncMock(return_value=None)
    service._index_store = SimpleNamespace(hybrid_search=AsyncMock(return_value=()))
    service._retrieved_by_path = lambda *_: {"invoice_number": SimpleNamespace(
        score=SimpleNamespace(dense=0.9, sparse=None, fusion=0.9, rerank=None),
    )}
    service._reranker.rerank_field_semantics.return_value = (("invoice_number", rerank_score),)
    service._label_matching_provider = None
    snapshot = {
        "tenant_id": "tenant",
        "catalog_version": "synthetic",
        "semantic_index_version": "pinned",
    }
    with isolated_binding_scope(snapshot):
        decision = await service.bind(
            FieldSemanticBindingRequest("tenant", "InvoiceExtraction", "4.0.0", link)
        )
    assert (decision.status is FieldBindingStatus.ACCEPTED) is accepted
    assert decision.index_version.value == "pinned"
    service._index_store.hybrid_search.assert_awaited_once()
    service._reranker.rerank_field_semantics.assert_awaited_once()
    service._projections.get_active_version.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "damaged", "expired", "cross_tenant", "run"])
async def test_stage_read_restores_only_intact_current_scope(failure):
    service, _, records, contents = fixture()
    snapshot = await service.snapshot("isolated")
    with isolated_binding_scope(snapshot):
        ref = await service.save_stage(
            "isolated",
            "document",
            "run",
            "baseline",
            {"raw_ocr_observations": []},
        )
        record = records[ref["object_id"]]
        if failure == "damaged":
            contents[record.storage_uri] = b"damaged"
        elif failure == "expired":
            records[record.object_id] = replace(
                record,
                retention_until=datetime.now(UTC) - timedelta(days=1),
            )
        if failure is None:
            assert await service.load_stage("isolated", "document", "run", "baseline") == {
                "raw_ocr_observations": [],
            }
        else:
            with pytest.raises(ResourceConflictError):
                await service.load_stage(
                    "other" if failure == "cross_tenant" else "isolated",
                    "document",
                    "other" if failure == "run" else "run",
                    "baseline",
                )


@pytest.mark.asyncio
async def test_fixed_catalog_rescoring_without_semantic_index_uses_verified_pattern():
    from invoice_intelligence.application.services.field_semantic_binding import (
        FieldSemanticBindingRequest,
    )
    from invoice_intelligence.domain.field_semantics import FieldBindingStatus
    from tests.test_pattern_requalification import setup_binding

    service, link, _, _ = setup_binding()
    link = replace(link, binding_decision=replace(link.binding_decision, index_version=None))
    request = FieldSemanticBindingRequest("tenant", "InvoiceExtraction", "4.0.0", link)
    with isolated_binding_scope({"tenant_id": "tenant", "catalog_version": "synthetic"}):
        decision = await service.rebind_verified_patterns(request, ("invoice_number",))
        assert decision.status is FieldBindingStatus.ACCEPTED
        assert decision.index_version is None
    with isolated_binding_scope({"tenant_id": "tenant", "catalog_version": "different"}):
        with pytest.raises(ValueError, match="catalog differs"):
            await service.rebind_verified_patterns(request, ("invoice_number",))
    with pytest.raises(ValueError, match="current catalog"):
        await service.rebind_verified_patterns(request, ("invoice_number",))
