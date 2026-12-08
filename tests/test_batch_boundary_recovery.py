"""边界格式失败不重复调用，旧批次显式人工恢复并保留失败事实。"""

import json
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import ResourceConflictError, ResourceNotFoundError
from invoice_intelligence.application.ports.invoice_segmentation import InvoiceBoundaryProposalError
from invoice_intelligence.application.services.invoice_batches import InvoiceBatchService
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.infrastructure.persistence.sqlalchemy_invoice_batches import (
    SQLAlchemyInvoiceBatchRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    DocumentRow,
    ExtractionRunRow,
    IdempotencyRequestRow,
    InvoiceBatchFileRow,
    InvoiceBatchItemRow,
    InvoiceBatchRow,
    MemoryGovernanceAuditRow,
    StoredObjectRow,
)
from invoice_intelligence.infrastructure.qwen.invoice_segmentation import (
    QwenInvoiceSegmentationProvider,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw,code",
    [
        ('{"groups":[]}', "boundary_schema_invalid"),
        ("not json", "boundary_schema_invalid"),
        ("[]", "boundary_schema_invalid"),
        ("null", "boundary_schema_invalid"),
        ('"{\\"groups\\":[],\\"uncertain\\":false}"', "boundary_schema_invalid"),
        ('{"groups":[],"uncertain":false}', "boundary_geometry_invalid"),
        (None, "boundary_content_missing"),
    ],
)
async def test_invalid_response_is_typed_and_never_resubmitted(raw, code):
    client = SimpleNamespace(
        create_chat=AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=raw))],
            )
        )
    )
    provider = QwenInvoiceSegmentationProvider(client, Mock(), "stub")
    with pytest.raises(InvoiceBoundaryProposalError) as error:
        await provider.detect((VisionImage(b"synthetic", "image/png", 1, 100, 100),))
    assert error.value.code == code
    assert client.create_chat.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_geometry", [False, True])
async def test_explicit_layout_contract_preserves_geometry_validation(invalid_geometry):
    region = dict(page_number=1, left=0.1, top=0.1, right=0.9, bottom=0.9)
    regions = [region, region] if invalid_geometry else [region]
    raw = json.dumps(dict(groups=[dict(regions=regions, uncertain=False)], uncertain=False))
    client = SimpleNamespace(create_chat=AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=raw))],
    )))
    provider = QwenInvoiceSegmentationProvider(client, Mock(), "stub")
    images = (VisionImage(b"synthetic", "image/png", 1, 100, 100),)
    if invalid_geometry:
        with pytest.raises(InvoiceBoundaryProposalError) as error:
            await provider.detect(images)
        assert error.value.code == "boundary_geometry_invalid"
    else:
        groups, uncertain = await provider.detect(images)
        assert len(groups) == 1
        assert groups[0].regions[0].left == 0.1
        assert uncertain is False
    request = client.create_chat.call_args.kwargs
    prompt_schema = json.loads(request["messages"][0]["content"].split("Schema: ", 1)[1])
    assert prompt_schema == request["response_format"]["json_schema"]["schema"]
    assert prompt_schema["type"] == "object"
    assert client.create_chat.await_count == 1


@pytest.mark.asyncio
async def test_invalid_proposal_moves_to_manual_review_without_ocr_or_extraction():
    service = object.__new__(InvoiceBatchService)
    service._detector = SimpleNamespace(
        detect=AsyncMock(side_effect=InvoiceBoundaryProposalError("boundary_schema_invalid"))
    )
    service._documents = SimpleNamespace(
        get_document=AsyncMock(
            return_value=SimpleNamespace(storage_uri="memory://source", mime_type="image/png")
        )
    )
    service._storage = SimpleNamespace(read=AsyncMock(return_value=b"synthetic"))
    service._limits = object()
    service._processor = SimpleNamespace(
        inspect=AsyncMock(return_value=SimpleNamespace(page_count=2)),
        to_vision_images=AsyncMock(return_value=()),
    )
    service._raw_ocr = SimpleNamespace(observe_raw=AsyncMock())
    service._repository = SimpleNamespace(propose=AsyncMock())
    claim = dict(document_id="document-a", tenant_id="tenant-a")
    await service.process_claim(claim)
    service._repository.propose.assert_awaited_once_with(
        claim, 2, [], True, "boundary_schema_invalid"
    )
    service._raw_ocr.observe_raw.assert_not_awaited()


@pytest.fixture
def repository():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(
        engine,
        tables=[
            row.__table__
            for row in (
                StoredObjectRow,
                DocumentRow,
                ExtractionRunRow,
                IdempotencyRequestRow,
                InvoiceBatchRow,
                InvoiceBatchFileRow,
                InvoiceBatchItemRow,
                MemoryGovernanceAuditRow,
            )
        ],
    )
    now = datetime.now(UTC)
    with Session(engine) as session:
        session.add(
            InvoiceBatchRow(
                batch_id="batch-a",
                tenant_id="tenant-a",
                created_by="actor-a",
                idempotency_hash="hash",
                status="failed",
                revision=4,
                created_at=now,
                updated_at=now,
            )
        )
        for index in range(2):
            session.add(
                DocumentRow(
                    document_id=f"doc-{index}",
                    tenant_id="tenant-a",
                    storage_uri=f"memory://{index}",
                    mime_type="image/png",
                    checksum="hash",
                    storage_status="available",
                    created_at=now,
                )
            )
            session.add(
                InvoiceBatchFileRow(
                    file_id=f"file-{index}",
                    batch_id="batch-a",
                    tenant_id="tenant-a",
                    document_id=f"doc-{index}",
                    ordinal=index + 1,
                    status="failed" if index == 0 else "queued",
                    revision=1,
                    attempt_count=3 if index == 0 else 0,
                    error_code="ValidationError" if index == 0 else None,
                    created_at=now,
                    updated_at=now,
                )
            )
        session.commit()
    yield SQLAlchemyInvoiceBatchRepository(engine), engine
    engine.dispose()


@pytest.mark.asyncio
async def test_manual_recovery_preserves_attempts_errors_and_stops_claims(repository):
    repo, engine = repository
    await repo.prepare_manual_boundaries(
        "batch-a", "tenant-a", 4, {"file-0": 1, "file-1": 2}, "actor-a"
    )
    batch = await repo.get("batch-a", "tenant-a")
    assert batch["status"] == "needs_boundary_review"
    assert all(file["status"] == "needs_review" and not file["groups"] for file in batch["files"])
    assert await repo.claim() is None
    with Session(engine) as session:
        failed = session.get(InvoiceBatchFileRow, "file-0")
        assert (failed.attempt_count, failed.error_code) == (3, "ValidationError")
        audit = session.scalar(select(MemoryGovernanceAuditRow))
        assert audit.reviewer_id == "actor-a"
        assert audit.resource_version == "4"
    with pytest.raises(ResourceConflictError):
        await repo.prepare_manual_boundaries(
            "batch-a", "tenant-a", 4, {"file-0": 1, "file-1": 2}, "actor-a"
        )


@pytest.mark.asyncio
async def test_cross_tenant_stale_or_missing_files_cannot_recover(repository):
    repo, _ = repository
    for tenant, revision, pages, error in (
        ("tenant-b", 4, {"file-0": 1, "file-1": 2}, ResourceNotFoundError),
        ("tenant-a", 3, {"file-0": 1, "file-1": 2}, ResourceConflictError),
        ("tenant-a", 4, {"file-0": 1}, ResourceConflictError),
    ):
        with pytest.raises(error):
            await repo.prepare_manual_boundaries("batch-a", tenant, revision, pages, "actor-a")
    assert (await repo.get("batch-a", "tenant-a"))["status"] == "failed"


@pytest.mark.asyncio
async def test_manual_prepare_only_inspects_saved_files_and_calls_repository():
    service = object.__new__(InvoiceBatchService)
    service.get = AsyncMock(
        return_value={
            "status": "failed",
            "revision": 4,
            "items": [],
            "files": [{"file_id": "file-a", "document_id": "doc-a"}],
        }
    )
    service._documents = SimpleNamespace(
        get_document=AsyncMock(
            return_value=SimpleNamespace(
                storage_uri="memory://source",
                mime_type="image/png",
                checksum=sha256(b"synthetic").hexdigest(),
            )
        )
    )
    service._storage = SimpleNamespace(read=AsyncMock(return_value=b"synthetic"))
    service._limits = object()
    service._processor = SimpleNamespace(
        inspect=AsyncMock(return_value=SimpleNamespace(page_count=1))
    )
    service._repository = SimpleNamespace(prepare_manual_boundaries=AsyncMock())
    await service.prepare_manual_boundaries("batch-a", "tenant-a", 4, "actor-a")
    service._repository.prepare_manual_boundaries.assert_awaited_once_with(
        "batch-a",
        "tenant-a",
        4,
        {"file-a": 1},
        "actor-a",
    )
