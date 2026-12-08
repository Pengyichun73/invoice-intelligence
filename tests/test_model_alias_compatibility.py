"""明确授权的模型端点替代不修改历史快照或放宽其他运行时契约。"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.extraction_binding_context import (
    model_alias_runtime_versions_compatible,
)
from invoice_intelligence.application.services.isolated_extraction_binding import (
    IsolatedExtractionBindingService,
)

OLD = "qwen3.7-flash"
NEW = "qwen3.7-flash-2026-07-15"


@pytest.mark.parametrize("old,new", [(OLD, NEW), (NEW, OLD), (OLD, OLD), (NEW, NEW)])
@pytest.mark.parametrize("keys", [("vision_model",), ("matching_model",),
                                  ("vision_model", "matching_model")])
def test_only_named_alias_substitution_is_compatible(old, new, keys):
    published = {"vision_model": old, "matching_model": old, "schema_version": "5.0.0"}
    current = {**published, **dict.fromkeys(keys, new)}
    saved = deepcopy(published)
    assert model_alias_runtime_versions_compatible(published, current)
    assert published == saved


@pytest.mark.parametrize("change", [
    {"vision_model": "qwen3.8-max-0902"}, {"matching_model": "qwen3.7-flash-other"},
    {"schema_version": "other"}, {"prompt": "other"}, {"budget": "other"},
    {"vision_model": None},
])
def test_alias_substitution_does_not_hide_other_drift(change):
    published = {"vision_model": OLD, "matching_model": OLD, "schema_version": "5.0.0",
                 "prompt": "fixed", "budget": "fixed"}
    assert not model_alias_runtime_versions_compatible(
        published, {**published, "vision_model": NEW, "matching_model": NEW, **change},
    )


@pytest.mark.parametrize("published,current", [(None, {}), ({}, None), ({"a": "b"}, {})])
def test_invalid_or_missing_runtime_keys_are_rejected(published, current):
    assert not model_alias_runtime_versions_compatible(published, current)


@pytest.mark.asyncio
async def test_validation_snapshot_reuses_original_reference_after_alias_substitution():
    runtime = {"schema_version": "5.0.0", "vision_model": OLD, "matching_model": OLD}
    binding = {"tenant_id": "tenant", "purpose": "accuracy_validation",
               "validation_kind": "catalog", "catalog_validation_version": "catalog-validation-v1",
               "runtime_versions": runtime}
    preview = {"version": "catalog-validation-v1", "tenant_id": "tenant", "binding": binding}
    reference = {"object_id": "fixed", "checksum": "a" * 64}
    snapshot = {**binding, "validation_preview_reference": reference}
    saved = deepcopy(snapshot)
    artifacts = SimpleNamespace(load_pattern_acceptance=AsyncMock(return_value=preview))
    accuracy = SimpleNamespace(verify_pins=AsyncMock(), verify_catalog_preview_source=AsyncMock())
    service = IsolatedExtractionBindingService(
        artifacts, None, {}, (), {**runtime, "vision_model": NEW, "matching_model": NEW},
        accuracy_publication=accuracy,
    )
    await service.verify_catalog_snapshot("tenant", snapshot)
    assert snapshot == saved
    accuracy.verify_pins.assert_awaited_once_with("tenant", snapshot, kind="catalog")
    snapshot["runtime_versions"] = {**runtime, "schema_version": "other"}
    with pytest.raises(ResourceConflictError):
        await service.verify_catalog_snapshot("tenant", snapshot)
