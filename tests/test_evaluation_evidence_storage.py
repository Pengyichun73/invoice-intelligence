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


@pytest.mark.asyncio
async def test_ocr_artifact_preserves_current_geometry_and_source():
    from invoice_intelligence.domain.extraction import (
        OCRProviderStatus,
        RawOCRObservation,
        RawOCRResult,
    )

    storage = SimpleNamespace(save_object=AsyncMock(return_value=StorageObjectMetadata(
        "memory://ocr", ObjectKind.DERIVED_TEXT, "application/json", 1, "a" * 64,
    )))
    repository = SimpleNamespace(register_available=AsyncMock())
    service = DocumentArtifactService(storage, repository, 30, 30)
    item = RawOCRObservation(
        source_id="synthetic", provider_name="stub", provider_version="1", model_version="1",
        page_number=1, observed_text="12.00", normalized_text="12.00",
        bounding_box=(10, 20, 30, 40), source_reference="subinvoice-a", provider_score=0.9,
    )
    await service.store_ocr("tenant-a", "document", (
        RawOCRResult(status=OCRProviderStatus.AVAILABLE, observations=(item,)),
    ), "synthetic-generation")
    request = storage.save_object.call_args.args[0]
    evidence = json.loads(request.content)["results"][0]["observations"][0]
    assert evidence["bounding_box"] == [10, 20, 30, 40]
    assert evidence["source_reference"] == "subinvoice-a"
    assert evidence["provider_score"] == 0.9
    assert request.tenant_id == "tenant-a"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["baseline", "result"])
@pytest.mark.parametrize("failure", [None, "expired", "deleted", "tenant", "document", "checksum"])
async def test_baseline_loading_checks_scope_lifecycle_and_bytes(failure, stage):
    content = b'{"synthetic":true}'
    checksum = sha256(content).hexdigest()
    record = StoredObjectRecord(
        object_id="object", tenant_id="tenant-a", parent_document_id="document",
        kind=ObjectKind.DERIVED_TEXT, storage_uri="memory://object", checksum=checksum,
        media_type="application/json", size_bytes=len(content),
        status=StoredObjectStatus.AVAILABLE, revision=1,
        retention_until=datetime.now(UTC) + timedelta(days=1),
    )
    if failure == "expired":
        record = replace(record, retention_until=datetime.now(UTC) - timedelta(seconds=1))
    elif failure == "deleted":
        record = replace(record, status=StoredObjectStatus.DELETED)
    elif failure == "tenant":
        record = replace(record, tenant_id="tenant-b")
    elif failure == "document":
        record = replace(record, parent_document_id="other")
    storage = SimpleNamespace(
        head=AsyncMock(return_value=StorageObjectMetadata(
            record.storage_uri, record.kind, record.media_type, len(content), checksum,
        )),
        read=AsyncMock(return_value=b"changed" if failure == "checksum" else content),
    )
    repository = SimpleNamespace(get=AsyncMock(return_value=record))
    service = DocumentArtifactService(storage, repository, 30, 30)
    if failure:
        with pytest.raises(ResourceConflictError):
            await service.load_evaluation_evidence(
                tenant_id="tenant-a", document_id="document", job_id="job", stage=stage,
            )
    else:
        payload, reference = await service.load_evaluation_evidence(
            tenant_id="tenant-a", document_id="document", job_id="job", stage=stage,
        )
        assert payload == {"synthetic": True}
        assert reference["checksum"] == checksum


@pytest.mark.asyncio
async def test_sqlalchemy_artifact_lookup_is_tenant_scoped(tmp_path):
    from sqlalchemy import create_engine

    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        Base,
        StoredObjectRow,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_stored_objects import (
        SQLAlchemyStoredObjectRepository,
    )
    engine = create_engine(f"sqlite:///{tmp_path / 'objects.db'}")
    Base.metadata.create_all(engine, tables=[StoredObjectRow.__table__])
    repository = SQLAlchemyStoredObjectRepository(engine)
    record = StoredObjectRecord(
        object_id="object", tenant_id="tenant-a", parent_document_id="document",
        kind=ObjectKind.DERIVED_TEXT, storage_uri="memory://object", checksum="a" * 64,
        media_type="application/json", size_bytes=2,
        status=StoredObjectStatus.AVAILABLE, revision=1,
    )
    try:
        await repository.register_available(record)
        assert await repository.get("tenant-a", "object") is not None
        assert await repository.get("tenant-b", "object") is None
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_evidence_objects_are_tenant_scoped_and_separate_baseline_from_result():
    requests = []

    async def save_object(request):
        requests.append(request)
        return StorageObjectMetadata(
            f"memory://{request.tenant_id}/{request.object_id}", request.kind,
            request.media_type, len(request.content), request.checksum,
        )

    storage = SimpleNamespace(save_object=AsyncMock(side_effect=save_object))
    repository = SimpleNamespace(register_available=AsyncMock())
    service = DocumentArtifactService(storage, repository, 30, 30)
    payload = {"document_checksum": "a" * 64, "vision": {"synthetic": "TEST"}}
    baseline = await service.store_evaluation_evidence(
        tenant_id="tenant-a", document_id="document", job_id="job", payload=payload,
        stage="baseline",
    )
    result = await service.store_evaluation_evidence(
        tenant_id="tenant-a", document_id="document", job_id="job", payload=payload,
    )
    other = await service.store_evaluation_evidence(
        tenant_id="tenant-b", document_id="document", job_id="job", payload=payload,
    )
    assert len({item.object_id for item in requests}) == 3
    assert baseline["storage_uri"] != result["storage_uri"] != other["storage_uri"]
    assert "TEST" not in repr(baseline)
    for request in requests:
        assert request.kind is ObjectKind.DERIVED_TEXT
        assert sha256(request.content).hexdigest() == request.checksum
        assert json.loads(request.content) == payload
    assert repository.register_available.await_count == 3


@pytest.mark.asyncio
async def test_evidence_limit_fails_before_storage():
    storage = SimpleNamespace(save_object=AsyncMock())
    repository = SimpleNamespace(register_available=AsyncMock())
    service = DocumentArtifactService(storage, repository, 30, 30)
    with pytest.raises(ValueError, match="bound"):
        await service.store_evaluation_evidence(
            tenant_id="tenant", document_id="document", job_id="job",
            payload={"oversized": "x" * (8 * 1024 * 1024)},
        )
    storage.save_object.assert_not_awaited()


def test_controlled_evaluation_codec_preserves_raw_ocr_without_changing_graph_codec():
    from invoice_intelligence.application.services.document_artifacts import (
        evaluation_extraction_payload,
    )
    from invoice_intelligence.domain.extraction import ExtractionResult, RawOCRObservation
    from invoice_intelligence.domain.invoice import InvoiceExtraction
    from invoice_intelligence.infrastructure.serialization.pydantic import (
        PydanticExtractionStateCodec,
    )

    observation = RawOCRObservation(
        source_id="source", provider_name="mock", provider_version="1", model_version="1",
        page_number=1, observed_text="SYNTHETIC", normalized_text="SYNTHETIC",
        bounding_box=(1, 1, 20, 20), provider_score=1.0, source_reference="page-1",
    )
    result = ExtractionResult(
        InvoiceExtraction.model_validate({path: None for path in InvoiceExtraction.model_fields}),
        (), (), raw_ocr_observations=(observation,),
    )
    codec = PydanticExtractionStateCodec()
    assert codec.dump(result)["raw_ocr_observations"] == []
    payload = evaluation_extraction_payload(codec, result)
    restored = codec.load(json.loads(json.dumps(payload)), InvoiceExtraction)
    assert restored.raw_ocr_observations == result.raw_ocr_observations
    assert codec.dump(result)["raw_ocr_observations"] == []
