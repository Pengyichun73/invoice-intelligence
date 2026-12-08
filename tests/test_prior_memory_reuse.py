from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_field_patterns import source

from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
from invoice_intelligence.domain.storage import ObjectKind, StoredObjectRecord, StoredObjectStatus


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "same_run",
        "approval_late",
        "review_late",
        "source_late",
        "result_late",
        "source_incomplete",
        "missing_run",
    ],
)
async def test_prior_memory_must_predate_current_run(failure):
    provider, example, _ = source()
    now = datetime.now(UTC)
    earlier = now - timedelta(minutes=1)
    example = replace(example, created_at=earlier)
    current = SimpleNamespace(created_at=now)
    previous = SimpleNamespace(
        created_at=earlier,
        identity=SimpleNamespace(document_id=example.document_id),
        status=SimpleNamespace(value="completed"),
    )
    result = SimpleNamespace(created_at=earlier, document_id=example.document_id)
    approved = earlier
    run_id = "new-run"
    if failure == "same_run":
        run_id = example.run_id
    elif failure == "approval_late":
        approved = now
    elif failure == "review_late":
        example = replace(example, created_at=now, last_seen_at=now)
    elif failure == "source_late":
        previous.created_at = now
    elif failure == "result_late":
        result.created_at = now
    elif failure == "source_incomplete":
        previous.status.value = "running"
    elif failure == "missing_run":
        current = None
    provider._queries.get_run = AsyncMock(side_effect=[current, previous])
    provider._queries.get_result = AsyncMock(return_value=result)
    assert await provider.precedes_run(example, run_id, approved) is (failure is None)
    if failure != "same_run":
        provider._queries.get_run.assert_any_await(run_id, example.tenant_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "tenant", "expired", "checksum", "deleted"])
async def test_acceptance_object_is_tenant_scoped_and_integrity_checked(failure):
    from hashlib import sha256

    content = b'{"passed":true}'
    digest = sha256(content).hexdigest()
    record = StoredObjectRecord(
        object_id="object",
        tenant_id="tenant-a",
        parent_document_id="document",
        kind=ObjectKind.DERIVED_TEXT,
        storage_uri="memory://object",
        checksum=digest,
        media_type="application/json",
        size_bytes=len(content),
        status=StoredObjectStatus.AVAILABLE,
        revision=1,
        retention_until=datetime.now(UTC) + timedelta(days=1),
    )
    if failure == "tenant":
        record = replace(record, tenant_id="tenant-b")
    elif failure == "expired":
        record = replace(record, retention_until=datetime.now(UTC) - timedelta(seconds=1))
    elif failure == "deleted":
        record = replace(record, status=StoredObjectStatus.DELETED)
    storage = SimpleNamespace(
        read=AsyncMock(return_value=b"changed" if failure == "checksum" else content)
    )
    repository = SimpleNamespace(get=AsyncMock(return_value=record))
    service = DocumentArtifactService(storage, repository, 30, 30)
    outcome = await service.load_pattern_acceptance("tenant-a", "object", digest)
    assert outcome == ({"passed": True} if failure is None else None)
    repository.get.assert_awaited_once_with("tenant-a", "object")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "tenant",
        "policy",
        "schema",
        "model",
        "prompt",
        "catalog",
        "index",
        "errors",
        "empty",
        "bool_count",
        "partial",
        "missing",
    ],
)
async def test_production_apply_requires_current_functional_acceptance(failure):
    service = object.__new__(VisionExtractionService)
    service._pattern_validation_tenants = ("isolated-tenant",)
    service._pattern_release_objects = {"tenant-a": ("object", "checksum")}
    service._schema_version = "4.0.0"
    service._runtime_model_version = "model"
    service._runtime_prompt_version = "prompt"
    payload = dict(
        tenant_id="tenant-a",
        policy_version="current-evidence-alias-support-v1",
        schema_version="4.0.0",
        model_version="model",
        prompt_version="prompt",
        catalog_version="catalog",
        index_version="index",
        passed=True,
        eligible_fields=2,
        incorrect_auto_passes=0,
        all_eligible_reused=True,
    )
    versions = {
        "tenant": "tenant_id",
        "policy": "policy_version",
        "schema": "schema_version",
        "model": "model_version",
        "prompt": "prompt_version",
        "catalog": "catalog_version",
        "index": "index_version",
    }
    if failure in versions:
        payload[versions[failure]] = "wrong"
    elif failure == "errors":
        payload["incorrect_auto_passes"] = 1
    elif failure in {"empty", "bool_count"}:
        payload["eligible_fields"] = 0 if failure == "empty" else True
    elif failure == "partial":
        payload["all_eligible_reused"] = False
    service._artifact_service = SimpleNamespace(
        load_pattern_acceptance=AsyncMock(return_value=None if failure == "missing" else payload)
    )
    service._example_index_repository = SimpleNamespace(
        get_active_version=AsyncMock(return_value=SimpleNamespace(value="index"))
    )
    context = SimpleNamespace(
        field_semantic_catalog=SimpleNamespace(catalog_version=SimpleNamespace(value="catalog"))
    )
    assert await service._pattern_apply_gate_passed("tenant-a", context) is (failure is None)
    assert not await service._pattern_apply_gate_passed("other-tenant", context)
    assert await service._pattern_apply_gate_passed("isolated-tenant", context)
