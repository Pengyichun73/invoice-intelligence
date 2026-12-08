"""Worker单Run绑定与队列恢复不得依赖租户级目录切换。"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.isolated_extraction_binding import (
    IsolatedExtractionBindingService,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "tenant", "runtime", "preview", "checksum"])
async def test_worker_loads_immutable_catalog_snapshot(change):
    runtime = {"schema_version": "5.0.0", "model": "mock"}
    binding = {
        "tenant_id": "tenant", "purpose": "accuracy_validation", "validation_kind": "catalog",
        "catalog_validation_version": "catalog-validation-v1", "runtime_versions": runtime,
        "semantic_index_version": "new-index",
    }
    preview = {"version": "catalog-validation-v1", "tenant_id": "tenant", "binding": binding}
    reference = {"object_id": "preview", "checksum": "b" * 64}
    saved = {"run_id": "run", "document_id": "document", "document_checksum": "a" * 64,
             "binding": {**binding, "validation_preview_reference": reference}}
    saved = deepcopy(saved)
    if change == "tenant":
        saved["binding"]["tenant_id"] = "other"
    if change == "runtime":
        saved["binding"]["runtime_versions"]["model"] = "old"
    if change == "preview":
        preview = None
    if change == "checksum":
        saved["document_checksum"] = "changed"
    artifacts = SimpleNamespace(load_run_binding=AsyncMock(return_value=saved),
                                load_pattern_acceptance=AsyncMock(return_value=preview))
    accuracy = SimpleNamespace(
        verify_pins=AsyncMock(), verify_catalog_preview_source=AsyncMock(),
    )
    service = IsolatedExtractionBindingService(
        artifacts, None, {}, (), runtime, accuracy_publication=accuracy,
    )
    service.snapshot = AsyncMock(
        side_effect=AssertionError("Tenant configuration must not be read"),
    )
    if change != "none":
        with pytest.raises(ResourceConflictError):
            await service.load("tenant", "document", "run", "a" * 64)
        accuracy.verify_pins.assert_not_awaited()
        return
    loaded = await service.load("tenant", "document", "run", "a" * 64)
    assert loaded["semantic_index_version"] == "new-index"
    with isolated_binding_scope(loaded):
        await service.verify_current("tenant")
    assert accuracy.verify_pins.await_count == 2
    accuracy.verify_catalog_preview_source.assert_awaited()


@pytest.mark.asyncio
async def test_missing_catalog_marker_keeps_legacy_binding_contract():
    service = IsolatedExtractionBindingService(
        SimpleNamespace(load_run_binding=AsyncMock(return_value=None)), None, {}, (), {},
    )
    service.snapshot = AsyncMock(return_value=None)
    assert await service.load("tenant", "document", "run", "a" * 64) is None
    service.snapshot.assert_awaited_once_with("tenant")
