"""独立Gold修订保留来源，并以事务快照防止并发覆盖。"""

import json
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import (
    ForbiddenError,
    ResourceConflictError,
    ResourceNotFoundError,
    UnprocessableEntityError,
)
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.application.services.memory_gold import MemoryGoldService
from invoice_intelligence.domain.document import DocumentReference, InspectedDocument
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.storage import StorageObjectMetadata
from invoice_intelligence.infrastructure.persistence.sqlalchemy_memory_gold import (
    SQLAlchemyMemoryGoldRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    MemoryGoldCaseRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_stored_objects import (
    SQLAlchemyStoredObjectRepository,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec

SOURCE = "00000000-0000-0000-0000-000000000001"
VERSIONS = {"schema_version": "5.0.0", "catalog_version": "catalog5",
            "model_version": "mock-model", "prompt_version": "mock-prompt", "index_version": ""}


class Storage:
    def __init__(self):
        self.contents = {}

    async def save(self, document_id, content, mime_type):
        uri = f"memory://original/{document_id}"
        if uri in self.contents:
            assert self.contents[uri] == content
        self.contents[uri] = content
        return uri

    async def read(self, uri):
        return self.contents[uri]

    async def save_object(self, request):
        uri = f"memory://derived/{request.object_id}"
        if uri in self.contents:
            assert self.contents[uri] == request.content
        self.contents[uri] = request.content
        return StorageObjectMetadata(uri, request.kind, request.media_type,
                                     len(request.content), request.checksum)


class GoldObjects:
    def __init__(self):
        self.contents = {}

    async def put(self, tenant, content, checksum):
        assert sha256(content).hexdigest() == checksum
        ref = f"private://{tenant}/{checksum}"
        self.contents[ref] = content
        return ref

    async def get(self, tenant, ref, checksum):
        assert ref.startswith(f"private://{tenant}/")
        content = self.contents[ref]
        assert sha256(content).hexdigest() == checksum
        return content


def present(value):
    return {"state": "present", "value": value, "page_number": 1,
            "bounding_box": [0.1, 0.1, 0.2, 0.2], "observed_text": "synthetic"}


@pytest_asyncio.fixture
async def gold_setup():
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    storage = Storage()
    raw = b"synthetic original"
    uri = await storage.save(SOURCE, raw, "image/png")
    document = DocumentReference(SOURCE, uri, "image/png", sha256(raw).hexdigest(), len(raw))
    documents = SQLAlchemyBusinessRepository(engine, PydanticExtractionStateCodec())
    await documents.save_document(document, "tenant-a")
    repository = SQLAlchemyMemoryGoldRepository(engine)
    objects = GoldObjects()
    artifacts = DocumentArtifactService(storage, SQLAlchemyStoredObjectRepository(engine), 30, 30)
    processor = SimpleNamespace(
        inspect=AsyncMock(return_value=InspectedDocument("image/png", len(raw), 1)),
    )
    service = MemoryGoldService(documents, repository, objects, storage, processor,
                                SimpleNamespace(), artifacts=artifacts)
    context = TrustedTenantContext("tenant-a", "admin", frozenset({
        MemoryPermission.READ_EVALUATION, MemoryPermission.ADJUDICATE_GOLD,
    }))
    fields = {path: {"state": "absent", "value": None} for path in InvoiceExtraction.model_fields}
    fields["invoice_number"] = present("0001")
    await service.submit(context, SOURCE, "source-group", VERSIONS, fields)
    source = await repository.get_case("tenant-a", SOURCE)
    yield SimpleNamespace(engine=engine, service=service, repository=repository,
                          documents=documents,
                          storage=storage, objects=objects, context=context, fields=fields,
                          source=source, document=document)
    engine.dispose()


async def revise(setup, fields=None, checksums=None):
    return await setup.service.draft_open_revision(
        setup.context, SOURCE, setup.document.checksum,
        checksums or [a.checksum for a in setup.source.annotations], fields or setup.fields,
    )


@pytest.mark.asyncio
async def test_complete_revision_is_idempotent_and_preserves_original(gold_setup):
    s = gold_setup
    revised = {**s.fields, "invoice_number": {
        **present("0002"), "bounding_box": [0.3, 0.4, 0.5, 0.6], "observed_text": "changed",
    }, "bookkeeping_datetime": present("2026/08/10"), "po_number": present("00009"),
        "seller_name": {"state": "unreadable", "value": None}}
    result = await revise(s, revised)
    replay = await revise(s, {**revised, "bookkeeping_datetime": present("2026-08-10")})
    assert result == replay and result["document_id"] != SOURCE
    assert result["status"] == "open" and result["annotation_count"] == 1
    assert result["annotator_ids"] == [s.context.actor_id]
    assert await s.repository.get_case("tenant-a", SOURCE) == s.source
    target = await s.documents.get_document(result["document_id"], "tenant-a")
    assert target.checksum == s.document.checksum and target.storage_uri != s.document.storage_uri
    comparison = await s.service.comparison(s.context, result["document_id"])
    assert comparison["first_fields"]["invoice_number"]["value"] == "0002"
    assert comparison["first_fields"]["invoice_number"]["bounding_box"] == [0.3, 0.4, 0.5, 0.6]
    assert comparison["first_fields"]["invoice_number"]["observed_text"] == "changed"
    assert comparison["first_fields"]["seller_name"] == {"state": "unreadable", "value": None}
    assert comparison["first_fields"]["bookkeeping_datetime"]["value"] == "2026-08-10"
    assert comparison["second_fields"] is None
    await s.service.verify_revision_source(s.context, result["document_id"], SOURCE)
    frozen = await s.service.adjudicate(s.context, result["document_id"], {},
                                       s.document.checksum, comparison["annotation_checksums"])
    assert frozen["status"] == "frozen"
    await s.service.verify_revision_source(s.context, result["document_id"], SOURCE)
    assert (await revise(s, revised))["document_id"] == result["document_id"]


@pytest.mark.asyncio
async def test_second_source_annotation_requires_current_ordered_snapshot(gold_setup):
    s = gold_setup
    await s.service.submit(replace(s.context, actor_id="other-reviewer"), SOURCE, "source-group",
                           VERSIONS, {**s.fields, "invoice_number": present("0003")})
    with pytest.raises(ResourceConflictError, match="snapshot changed"):
        await revise(s)
    current = await s.repository.get_case("tenant-a", SOURCE)
    expected = [a.checksum for a in current.annotations]
    result = await revise(s, {**s.fields, "invoice_number": present("0004")}, expected)
    assert result["annotation_count"] == 1 and result["annotator_ids"] == ["admin"]
    with pytest.raises(ResourceConflictError, match="snapshot changed"):
        await revise(s, checksums=list(reversed(expected)))


@pytest.mark.asyncio
async def test_revision_rejects_cross_tenant_permission_and_invalid_fields(gold_setup):
    s = gold_setup
    with pytest.raises(ResourceNotFoundError):
        await s.service.draft_open_revision(replace(s.context, tenant_id="tenant-b"), SOURCE,
            s.document.checksum, [s.source.annotations[0].checksum], s.fields)
    with pytest.raises(ForbiddenError):
        await s.service.draft_open_revision(replace(s.context, permissions=frozenset()), SOURCE,
            s.document.checksum, [s.source.annotations[0].checksum], s.fields)
    with pytest.raises(UnprocessableEntityError):
        await revise(s, {**s.fields, "invoice_date": present("2026/02/30")})
    with pytest.raises(UnprocessableEntityError):
        await revise(s, {"invoice_number": present("0002")})
    with Session(s.engine) as session:
        assert len(session.scalars(select(MemoryGoldCaseRow)).all()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["freeze", "annotation", "versions"])
async def test_repository_rechecks_source_inside_target_transaction(gold_setup, change):
    s = gold_setup
    original = s.repository.add_draft_revision

    async def concurrent_change(*args):
        if change == "freeze":
            await s.service.adjudicate(s.context, SOURCE, {}, s.document.checksum,
                                       [s.source.annotations[0].checksum])
        elif change == "annotation":
            await s.service.submit(replace(s.context, actor_id="second"), SOURCE, "source-group",
                                   VERSIONS, {**s.fields, "invoice_number": present("0003")})
        else:
            with Session(s.engine) as session, session.begin():
                row = session.get(MemoryGoldCaseRow, SOURCE)
                row.versions_json = {**VERSIONS, "catalog_version": "changed"}
        return await original(*args)

    s.repository.add_draft_revision = concurrent_change
    with pytest.raises(ResourceConflictError):
        await revise(s, {**s.fields, "invoice_number": present("0002")})
    with Session(s.engine) as session:
        assert len(session.scalars(select(MemoryGoldCaseRow)).all()) == 1


@pytest.mark.asyncio
async def test_missing_or_tampered_lineage_cannot_authorize_publication(gold_setup):
    s = gold_setup
    result = await revise(s, {**s.fields, "invoice_number": present("0002")})
    with pytest.raises(ResourceConflictError):
        await s.service.verify_revision_source(s.context, result["document_id"], "unknown")
    reference = result["revision_reference"]
    uri = f"memory://derived/{reference['object_id']}"
    snapshot = json.loads(s.storage.contents[uri])
    snapshot["source_document_id"] = "unknown"
    s.storage.contents[uri] = json.dumps(snapshot).encode()
    with pytest.raises(ResourceConflictError):
        await s.service.verify_revision_source(s.context, result["document_id"], SOURCE)


@pytest.mark.asyncio
async def test_revision_api_contract_and_trusted_identity(gold_setup):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from invoice_intelligence.api.dependencies import (
        get_memory_gold_service,
        get_trusted_tenant_context,
    )
    from invoice_intelligence.api.errors import install_exception_handlers
    from invoice_intelligence.api.routes.memory_gold import router

    s = gold_setup
    app = FastAPI()
    app.include_router(router)
    install_exception_handlers(app)
    app.dependency_overrides[get_memory_gold_service] = lambda: s.service
    app.dependency_overrides[get_trusted_tenant_context] = lambda: s.context
    body = {"document_checksum": s.document.checksum,
            "annotation_checksums": [s.source.annotations[0].checksum],
            "fields": {**s.fields, "invoice_number": present("0002")}}
    path = f"/memory/gold/{SOURCE}/draft-revisions"
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        for name, value in (("tenant_id", "tenant-b"), ("actor_id", "other"),
                            ("versions", VERSIONS)):
            assert (await client.post(path, json={**body, name: value})).status_code == 422
        invalid = await client.post(path, json={**body, "fields": {}})
        assert invalid.status_code == 422
        result = await client.post(path, json=body)
        assert result.status_code == 200
        assert result.json()["source_document_id"] == SOURCE
        assert result.json()["annotator_ids"] == [s.context.actor_id]
        assert (await client.post(path, json=body)).json() == result.json()
        conflict = await client.post(path, json={**body, "annotation_checksums": ["f" * 64]})
        assert conflict.status_code == 409
        app.dependency_overrides[get_trusted_tenant_context] = lambda: replace(
            s.context, tenant_id="tenant-b",
        )
        assert (await client.post(path, json=body)).status_code == 404
        app.dependency_overrides[get_trusted_tenant_context] = lambda: replace(
            s.context, permissions=frozenset(),
        )
        assert (await client.post(path, json=body)).status_code == 403


@pytest.mark.asyncio
async def test_revision_rejects_invalid_box_and_changed_original(gold_setup):
    s = gold_setup
    for invalid in ({**present("0002"), "bounding_box": [0.2, 0.1, 0.1, 0.2]},
                    {**present("0002"), "page_number": 2},
                    {**present("0002"), "observed_text": ""}):
        with pytest.raises(UnprocessableEntityError):
            await revise(s, {**s.fields, "invoice_number": invalid})
    s.storage.contents[s.document.storage_uri] = b"changed original"
    with pytest.raises(ResourceConflictError, match="checksum changed"):
        await revise(s)
