"""正式提取快照失败不能静默入队，也不能继承验收身份。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.extraction_workflow import ExtractionWorkflowService
from invoice_intelligence.application.services.isolated_extraction_binding import (
    IsolatedExtractionBindingService,
)


def service_for_release():
    binding = {
        "tenant_id": "tenant",
        "index_version": "case",
        "catalog_version": "catalog",
        "manifest_checksum": "a" * 64,
        "projection_checksum": "b" * 64,
        "semantic_index_version": "semantics",
        "semantic_checksum": "c" * 64,
        "runtime_versions": {"schema_version": "5.0.0"},
        "purpose": "accuracy_validation",
        "memory_validation_version": "memory-validation-v1",
        "validation_kind": "memory",
        "validation_preview_reference": {"object_id": "preview"},
        "validation_recovery": {"reuse_baseline": True},
        "validation_targets": "buyer_name",
    }
    accuracy = SimpleNamespace(require_record=AsyncMock(return_value={"binding": binding}))
    artifacts = SimpleNamespace(load_run_binding=AsyncMock())
    service = IsolatedExtractionBindingService(
        artifacts,
        None,
        {},
        (),
        binding["runtime_versions"],
        accuracy_publication=accuracy,
        release_objects={"tenant": ("release", "d" * 64)},
    )
    return service, artifacts, accuracy


@pytest.mark.asyncio
async def test_released_snapshot_loads_as_production_not_validation():
    service, artifacts, accuracy = service_for_release()
    snapshot = await service.snapshot("tenant")
    assert snapshot["purpose"] == "released_memory"
    assert snapshot["semantic_index_version"] == "semantics"
    assert not any(key.startswith("validation_") for key in snapshot)
    assert "memory_validation_version" not in snapshot
    accuracy.require_record.assert_awaited_once_with(
        "tenant",
        {"object_id": "release", "checksum": "d" * 64},
        "memory",
        require_active=True,
        allow_released_model_migration=True,
    )
    artifacts.load_run_binding.return_value = {
        "run_id": "run",
        "document_id": "document",
        "document_checksum": "e" * 64,
        "binding": snapshot,
    }
    assert await service.load("tenant", "document", "run", "e" * 64) == snapshot
    with isolated_binding_scope(snapshot):
        await service.verify_current("tenant")
    assert accuracy.require_record.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ResourceConflictError("invalid release"), TimeoutError()])
async def test_release_failure_propagates_instead_of_unbound_snapshot(failure):
    service, _, accuracy = service_for_release()
    accuracy.require_record.side_effect = failure
    with pytest.raises(type(failure)):
        await service.snapshot("tenant")


@pytest.mark.asyncio
async def test_release_verifier_missing_does_not_fallback():
    service, _, _ = service_for_release()
    service._accuracy_publication = None
    with pytest.raises(ResourceConflictError, match="verifier unavailable"):
        await service.snapshot("tenant")


@pytest.mark.asyncio
async def test_invalid_release_stops_before_run_creation_or_enqueue():
    bindings, _, accuracy = service_for_release()
    accuracy.require_record.side_effect = ResourceConflictError("invalid release")
    repository = SimpleNamespace(
        get_document=AsyncMock(
            return_value=SimpleNamespace(
                document_id="document",
                checksum="e" * 64,
            )
        )
    )
    queue = SimpleNamespace(enqueue_start=AsyncMock())
    service = ExtractionWorkflowService(
        None,
        repository,
        repository,
        repository,
        extraction_queue=queue,
        isolated_bindings=bindings,
    )
    with pytest.raises(ResourceConflictError):
        await service.extract_document("document", "tenant")
    queue.enqueue_start.assert_not_awaited()
