import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.domain.storage import (
    ObjectKind,
    StorageObjectMetadata,
    StoredObjectRecord,
    StoredObjectStatus,
)


def ocr_read_service():
    content = b'{"results":[]}'
    record = StoredObjectRecord(
        "ocr",
        "tenant",
        "document",
        ObjectKind.DERIVED_TEXT,
        "memory://ocr",
        sha256(content).hexdigest(),
        "application/json",
        len(content),
        StoredObjectStatus.AVAILABLE,
        1,
        datetime.now(UTC) + timedelta(days=1),
    )
    storage = SimpleNamespace(
        head=AsyncMock(
            return_value=StorageObjectMetadata(
                record.storage_uri,
                record.kind,
                record.media_type,
                len(content),
                record.checksum,
            )
        ),
        read=AsyncMock(return_value=content),
    )
    repository = SimpleNamespace(list_for_document=AsyncMock(return_value=(record,)))
    return DocumentArtifactService(storage, repository, 30, 30), record


@pytest.mark.asyncio
async def test_ocr_read_scope_shares_concurrent_content_but_reloads_current_records():
    service, record = ocr_read_service()

    async def load():
        return await service.load_saved_ocr("tenant", "document", created_before=datetime.now(UTC))

    with service.saved_ocr_read_scope():
        await asyncio.gather(load(), load(), load())
        assert service._storage.read.await_count == 1
        assert service._repository.list_for_document.await_count == 3
        service._repository.list_for_document.return_value = (replace(record, revision=2),)
        await load()
        assert service._storage.read.await_count == 2
        service._repository.list_for_document.return_value = (
            replace(record, retention_until=datetime.now(UTC) - timedelta(seconds=1)),
        )
        assert await load() == ((), ())
    service._repository.list_for_document.return_value = (record,)
    with service.saved_ocr_read_scope():
        await load()
    assert service._storage.read.await_count == 3


@pytest.mark.asyncio
async def test_ocr_scope_does_not_reuse_other_tenant_or_corrupt_content():
    service, record = ocr_read_service()
    with service.saved_ocr_read_scope():
        await service.load_saved_ocr("tenant", "document", created_before=datetime.now(UTC))
        with pytest.raises(ResourceConflictError, match="scope"):
            await service.load_saved_ocr("other", "document", created_before=datetime.now(UTC))
    service._storage.read.return_value = b"damaged"
    with service.saved_ocr_read_scope():
        for _ in range(2):
            with pytest.raises(ResourceConflictError, match="integrity"):
                await service.load_saved_ocr("tenant", "document", created_before=datetime.now(UTC))
    assert service._storage.read.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_ocr_read_scope_has_content_budget(enabled):
    from invoice_intelligence.application.services.execution_optimization import (
        execution_optimization_scope,
    )

    service, record = ocr_read_service()
    async with execution_optimization_scope("tenant", "run", enabled=enabled):
        with service.saved_ocr_read_scope():
            scope = service._ocr_read_scope.get()
            scope.reserved_bytes = 32 * 1024 * 1024
            await service._read_artifact_content(record)
            await service._read_artifact_content(record)
            assert not scope.tasks
    assert service._storage.read.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,reads", [(False, 131), (True, 129)])
async def test_enabled_content_scope_retains_more_small_objects_with_same_byte_budget(
    enabled,
    reads,
):
    from invoice_intelligence.application.services.execution_optimization import (
        execution_optimization_scope,
    )

    service, record = ocr_read_service()
    records = [
        replace(record, object_id=f"ocr-{index}", storage_uri=f"memory://ocr-{index}")
        for index in range(129)
    ]
    async with execution_optimization_scope("tenant", "run", enabled=enabled):
        with service.saved_ocr_read_scope():
            for item in records:
                await service._read_artifact_content(item)
            for _ in range(2):
                await service._read_artifact_content(records[-1])
            assert service._ocr_read_scope.get().reserved_bytes <= 32 * 1024 * 1024
    assert service._storage.read.await_count == reads


@pytest.mark.asyncio
async def test_ocr_scan_reads_shared_json_without_mutating_it():
    from unittest.mock import patch

    from invoice_intelligence.application.services.execution_optimization import (
        execution_optimization_scope,
    )

    service, record = ocr_read_service()
    payload = {
        "results": [
            {
                "observations": [
                    {
                        "source_id": "source",
                        "provider_name": "mock",
                        "provider_version": "1",
                        "model_version": "1",
                        "page_number": 1,
                        "observed_text": "SYNTHETIC",
                        "normalized_text": "SYNTHETIC",
                        "bounding_box": [1, 2, 3, 4],
                        "provider_score": None,
                    }
                ]
            }
        ]
    }
    content = json.dumps(payload).encode()
    record = replace(record, checksum=sha256(content).hexdigest(), size_bytes=len(content))
    service._repository.list_for_document.return_value = (record,)
    service._storage.read.return_value = content
    service._storage.head.return_value = StorageObjectMetadata(
        record.storage_uri,
        record.kind,
        record.media_type,
        len(content),
        record.checksum,
    )
    async with execution_optimization_scope("tenant", "run", enabled=True):
        with (
            service.saved_ocr_read_scope(),
            patch(
                "invoice_intelligence.application.services.document_artifacts._copy_json",
                side_effect=AssertionError("OCR scan does not need a JSON copy"),
            ),
        ):
            first = await service.load_saved_ocr(
                "tenant",
                "document",
                created_before=datetime.now(UTC),
            )
            second = await service.load_saved_ocr(
                "tenant",
                "document",
                created_before=datetime.now(UTC),
            )
            assert first == second
            assert first[0][0].bounding_box == (1, 2, 3, 4)
            cached = await service._parse_verified_json(record, content, read_only=True)
            assert cached == payload
            assert service._repository.list_for_document.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,reads", [(False, 2), (True, 1)])
async def test_source_payload_reuses_verified_parse_when_byte_cache_is_full(enabled, reads):
    from invoice_intelligence.application.services.execution_optimization import (
        execution_optimization_scope,
    )

    service, record = ocr_read_service()
    content = b'{"scope":{"revision":1},"result":{"items":[1]}}'
    record = replace(record, checksum=sha256(content).hexdigest(), size_bytes=len(content))
    service._repository.get = AsyncMock(return_value=record)
    service._storage.read.return_value = content
    async with execution_optimization_scope("tenant", "run", enabled=enabled):
        with service.saved_ocr_read_scope():
            service._ocr_read_scope.get().reserved_bytes = 32 * 1024 * 1024
            first = await service.load_source_revalidation("tenant", "document", "key")
            first["result"]["items"].append(2)
            second = await service.load_source_revalidation("tenant", "document", "key")
            assert second["result"]["items"] == [1]
            assert service._storage.read.await_count == reads
            assert service._repository.get.await_count == 2
            service._repository.get.return_value = replace(
                record, status=StoredObjectStatus.DELETED
            )
            with pytest.raises(ResourceConflictError, match="unavailable"):
                await service.load_source_revalidation("tenant", "document", "key")
            service._repository.get.return_value = replace(record, checksum="b" * 64)
            for _ in range(2):
                with pytest.raises(ResourceConflictError, match="damaged"):
                    await service.load_source_revalidation("tenant", "document", "key")
            assert service._storage.read.await_count == reads + 2


@pytest.mark.asyncio
async def test_scope_shares_immutable_json_but_rechecks_expiry_and_checksum():
    service, record = ocr_read_service()
    service._repository.get = AsyncMock(return_value=record)

    async def load():
        return await service.load_pattern_acceptance("tenant", record.object_id, record.checksum)

    with service.saved_ocr_read_scope():
        assert await load() == {"results": []}
        assert await load() == {"results": []}
        assert service._storage.read.await_count == 1
        assert service._repository.get.await_count == 2
        service._repository.get.return_value = replace(record, checksum="b" * 64)
        assert await load() is None
    service._repository.get.return_value = record
    service._storage.read.return_value = b"damaged"
    assert await load() is None


def memory_service():
    records, contents = {}, {}

    async def save(request):
        uri = "memory://" + request.object_id
        contents[uri] = request.content
        return StorageObjectMetadata(
            uri, request.kind, request.media_type, len(request.content), request.checksum
        )

    async def register(record):
        records[record.object_id] = record

    async def get(tenant, object_id):
        record = records.get(object_id)
        return record if record is not None and record.tenant_id == tenant else None

    storage = SimpleNamespace(
        save_object=AsyncMock(side_effect=save),
        read=AsyncMock(side_effect=lambda uri: contents[uri]),
    )
    repository = SimpleNamespace(
        get=AsyncMock(side_effect=get), register_available=AsyncMock(side_effect=register)
    )
    return DocumentArtifactService(storage, repository, 30, 30), records, contents


@pytest.mark.asyncio
async def test_large_source_report_has_separate_bound_and_remains_immutable():
    service, records, contents = memory_service()
    payload = {
        "version": "index-source-report-v1",
        "tenant_id": "tenant",
        "index_version": "index",
        "items": [{"example_id": f"example-{i}", "reason_codes": ["x" * 300]} for i in range(250)],
    }
    first = await service.store_index_source_report("tenant", "document", "index", payload)
    assert records[first["object_id"]].size_bytes > 65_536
    assert await service.store_index_source_report("tenant", "document", "index", payload) == first
    loaded = await service.load_index_source_report("tenant", "index")
    assert loaded["items"] == payload["items"]
    assert await service.load_index_source_report("other", "index") is None
    assert (
        await service.load_pattern_acceptance("tenant", first["object_id"], first["checksum"])
        is None
    )
    with pytest.raises(ResourceConflictError):
        await service.store_index_source_report(
            "tenant", "document", "index", {**payload, "items": []}
        )
    with pytest.raises(ResourceConflictError, match="exceeds bounds"):
        await service.store_index_source_report(
            "tenant", "document", "too-large", {"data": "x" * (1024 * 1024)}
        )


@pytest.mark.asyncio
async def test_source_revision_keeps_legacy_and_separates_revalidation_scopes():
    service, records, contents = memory_service()
    original = {
        "version": "source_evidence_revision_v2",
        "tenant_id": "tenant",
        "document_id": "document",
        "example_id": "example",
        "admission_revision": 1,
        "validation_catalog_version": "old",
        "reason": "1",
    }
    legacy = await service.store_source_evidence_revision(
        "tenant", "document", "example", "old", original
    )
    original_content = contents[records[legacy["object_id"]].storage_uri]
    current = {
        **original,
        "validation_catalog_version": "current",
        "revalidation_scope_checksum": "a" * 64,
    }
    first = await service.store_source_evidence_revision(
        "tenant", "document", "example", "new", current
    )
    assert first != legacy
    assert (
        await service.store_source_evidence_revision(
            "tenant", "document", "example", "new", current
        )
        == first
    )
    loaded = await service.load_latest_source_evidence_revision(
        "tenant", "document", "example", admission_revision=1, revalidation_scope_checksum="a" * 64
    )
    assert loaded["artifact_reference"] == {
        "object_id": first["object_id"],
        "checksum": first["checksum"],
    }
    assert loaded["validation_catalog_version"] == "current"
    old = await service.load_latest_source_evidence_revision(
        "tenant", "document", "example", admission_revision=1
    )
    assert old["validation_catalog_version"] == "old"
    assert contents[records[legacy["object_id"]].storage_uri] == original_content
    assert (
        await service.load_latest_source_evidence_revision(
            "other",
            "document",
            "example",
            admission_revision=1,
            revalidation_scope_checksum="a" * 64,
        )
        is None
    )
    with pytest.raises(ResourceConflictError):
        await service.store_source_evidence_revision(
            "tenant", "document", "example", "changed", {**current, "reason": "changed"}
        )
    next_scope = await service.store_source_evidence_revision(
        "tenant",
        "document",
        "example",
        "next",
        {**current, "revalidation_scope_checksum": "b" * 64},
    )
    assert next_scope["object_id"] not in {legacy["object_id"], first["object_id"]}


@pytest.mark.asyncio
async def test_validation_object_is_immutable_idempotent_and_tenant_scoped():
    service, records, contents = memory_service()
    payload = {"verified": True, "version": "reviewed_source_validation_v1"}
    first = await service.store_reviewed_source_validation("tenant", "document", "a" * 64, payload)
    second = await service.store_reviewed_source_validation("tenant", "document", "a" * 64, payload)
    assert first == second
    loaded = await service.load_reviewed_source_validation("tenant", "document", "a" * 64)
    assert loaded == {
        **payload,
        "artifact_reference": {
            "object_id": first["object_id"],
            "checksum": first["checksum"],
        },
    }
    assert await service.load_reviewed_source_validation("other", "document", "a" * 64) is None
    service._storage.save_object.assert_awaited_once()
    assert (
        await service.load_pattern_acceptance("other", first["object_id"], first["checksum"])
        is None
    )
    with pytest.raises(ResourceConflictError):
        await service.store_reviewed_source_validation(
            "tenant",
            "document",
            "a" * 64,
            {**payload, "verified": False},
        )
    record = records[first["object_id"]]
    contents[record.storage_uri] = b"damaged"
    with pytest.raises(ResourceConflictError):
        await service.store_reviewed_source_validation("tenant", "document", "a" * 64, payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "checksum", "tenant", "document", "expired", "invalid"])
async def test_saved_ocr_requires_real_scoped_intact_unexpired_artifacts(failure):
    content = json.dumps(
        {
            "results": [
                {
                    "observations": [
                        {
                            "source_id": "stub",
                            "provider_name": "stub",
                            "provider_version": "1",
                            "model_version": "1",
                            "page_number": 1,
                            "observed_text": "SYNTHETIC",
                            "normalized_text": "SYNTHETIC",
                            "bounding_box": [1, 1, 10, 10],
                            "provider_score": 0.9,
                            "source_reference": "subinvoice-a",
                            "anomalies": [],
                        }
                    ]
                }
            ]
        }
    ).encode()
    if failure == "invalid":
        content = b'{"results":[{"observations":[{"page_number":1}]}]}'
    checksum = sha256(content).hexdigest()
    record = StoredObjectRecord(
        "ocr-object",
        "tenant",
        "document",
        ObjectKind.DERIVED_TEXT,
        "memory://ocr",
        checksum,
        "application/json",
        len(content),
        StoredObjectStatus.AVAILABLE,
        1,
        datetime.now(UTC) + timedelta(days=1),
    )
    if failure in {"tenant", "document"}:
        record = replace(
            record, **{"tenant_id" if failure == "tenant" else "parent_document_id": "other"}
        )
    if failure == "expired":
        record = replace(record, retention_until=datetime.now(UTC) - timedelta(days=1))
    storage = SimpleNamespace(
        head=AsyncMock(
            return_value=StorageObjectMetadata(
                record.storage_uri,
                record.kind,
                record.media_type,
                record.size_bytes,
                record.checksum,
            )
        ),
        read=AsyncMock(return_value=b"damaged" if failure == "checksum" else content),
    )
    repository = SimpleNamespace(list_for_document=AsyncMock(return_value=(record,)))
    service = DocumentArtifactService(storage, repository, 30, 30)
    if failure in {"checksum", "tenant", "document", "invalid"}:
        with pytest.raises(ResourceConflictError):
            await service.load_saved_ocr("tenant", "document", created_before=datetime.now(UTC))
    else:
        observations, refs = await service.load_saved_ocr(
            "tenant",
            "document",
            created_before=datetime.now(UTC),
        )
        assert len(observations) == (0 if failure == "expired" else 1)
        if observations:
            assert observations[0].bounding_box == (1, 1, 10, 10)
            assert refs[0]["checksum"] == checksum
