"""冻结当前图片证据前核对权限和标注快照。"""

import json
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

import pytest

from invoice_intelligence.application.errors import (
    ForbiddenError,
    ResourceConflictError,
    ResourceNotFoundError,
    UnprocessableEntityError,
)
from invoice_intelligence.application.ports.memory_gold import (
    GoldAnnotationFact,
    GoldCaseFact,
)
from invoice_intelligence.application.services.memory_gold import MemoryGoldService
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction

VERSIONS = {
    "schema_version": "4.0.0", "model_version": "model-a",
    "prompt_version": "prompt-a", "catalog_version": "catalog-a",
    "index_version": "",
}
DOCUMENT = DocumentReference("doc-1", "isolated://doc-1", "image/png", "a" * 64)


class _Documents:
    async def get_document(self, document_id, tenant_id):
        return DOCUMENT if (document_id, tenant_id) == ("doc-1", "tenant-a") else None


class _Objects:
    def __init__(self):
        self.content = {}

    async def put(self, tenant_id, content, checksum):
        assert tenant_id == "tenant-a"
        assert sha256(content).hexdigest() == checksum
        ref = f"isolated://{checksum}"
        self.content[ref] = content
        return ref

    async def get(self, tenant_id, object_ref, checksum):
        content = self.content[object_ref]
        assert tenant_id == "tenant-a" and sha256(content).hexdigest() == checksum
        return content


class _Repository:
    def __init__(self):
        self.case = None

    async def get_case(self, tenant_id, document_id):
        return self.case if tenant_id == "tenant-a" and document_id == "doc-1" else None

    async def add_annotation(
        self, tenant_id, document_id, document_checksum, template_group,
        versions, actor_id, object_ref, checksum,
    ):
        assert tenant_id == "tenant-a"
        if self.case is None:
            self.case = GoldCaseFact(
                document_id, document_checksum, template_group, versions, "open",
                (), None, None, None, None, None,
            )
        slot = "first" if not self.case.annotations else "second"
        self.case = replace(self.case, annotations=(*self.case.annotations,
            GoldAnnotationFact(actor_id, slot, object_ref, checksum, datetime.now(UTC))))
        return self.case

    async def freeze(
        self, tenant_id, document_id, expected_checksums,
        adjudicator_id, field_choices, gold_ref, gold_checksum,
    ):
        assert tenant_id == "tenant-a"
        assert tuple(item.checksum for item in self.case.annotations) == expected_checksums
        self.case = replace(
            self.case, status="frozen", adjudicator_id=adjudicator_id,
            field_choices=field_choices, gold_ref=gold_ref,
            gold_checksum=gold_checksum, frozen_at=datetime.now(UTC),
        )
        return self.case


def _context(actor: str, permission: MemoryPermission) -> TrustedTenantContext:
    return TrustedTenantContext(
        "tenant-a", actor, frozenset({permission, MemoryPermission.READ_EVALUATION}),
    )


def _fields(value: str):
    fields = {path: {"state": "absent", "value": None}
              for path in InvoiceExtraction.model_fields}
    fields["invoice_number"] = {
        "state": "present", "value": value,
        "page_number": 1, "bounding_box": [0, 0, 0.5, 0.5],
        "observed_text": value,
    }
    return fields


@pytest.mark.asyncio
@pytest.mark.parametrize("path,value,reason", [
    ("bookkeeping_datetime", "2026/02/30", "date_format"),
    ("invoice_total_tax_price", "synthetic-invalid-amount", "decimal_parsing"),
    ("po_number", None, "state_value_conflict"),
])
async def test_gold_invalid_values_report_only_field_and_reason(path, value, reason):
    service = MemoryGoldService(_Documents(), _Repository(), _Objects())
    fields = _fields("SYNTHETIC")
    fields[path] = {"state": "present", "value": value, "page_number": 1,
                    "bounding_box": [0.1, 0.1, 0.2, 0.2], "observed_text": "synthetic"}
    with pytest.raises(UnprocessableEntityError) as caught:
        await service.submit(_context("reviewer-a", MemoryPermission.READ_EVALUATION),
                             "doc-1", "group", {**VERSIONS, "schema_version": "5.0.0"}, fields)
    assert str(caught.value) == f"Gold field validation failed:{path}:{reason}"
    if value is not None:
        assert value not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["2026-08-10", "2026/08/10", "2028/02/29"])
async def test_gold_schema5_accepts_both_dates_as_calendar_days(value):
    service = MemoryGoldService(_Documents(), _Repository(), _Objects())
    fields = _fields("SYNTHETIC")
    for path in ("invoice_date", "bookkeeping_datetime"):
        fields[path] = {"state": "present", "value": value, "page_number": 1,
                        "bounding_box": [0.1, 0.1, 0.2, 0.2], "observed_text": "2026/08/10"}
    result = await service.submit(_context("reviewer-a", MemoryPermission.READ_EVALUATION),
                                  "doc-1", "group", {**VERSIONS, "schema_version": "5.0.0"}, fields)
    assert result["status"] == "open"
    stored = next(iter(service._objects.content.values()))
    saved = json.loads(stored)
    for path in ("invoice_date", "bookkeeping_datetime"):
        assert saved[path]["value"] == value.replace("/", "-")
        assert saved[path]["observed_text"] == fields[path]["observed_text"]
        assert fields[path]["value"] == value


@pytest.mark.asyncio
async def test_schema5_date_revision_is_draft_and_keeps_legacy_gold():
    from unittest.mock import AsyncMock

    source = {"versions": {**VERSIONS}, "gold_checksum": "b"*64,
              "document_checksum": DOCUMENT.checksum, "fields": _fields("SYNTHETIC")}
    source["fields"]["bookkeeping_datetime"] = {
        "state": "present", "value": None, "observed_text": "2028/02/29",
        "page_number": 1, "bounding_box": [0.1, 0.1, 0.2, 0.2],
    }
    original = json.dumps(source, sort_keys=True)
    documents = _Documents()
    content = b"synthetic original"
    source_document = replace(DOCUMENT, checksum=sha256(content).hexdigest())
    source["document_checksum"] = source_document.checksum
    original = json.dumps(source, sort_keys=True)
    documents.get_document = AsyncMock(side_effect=[source_document, None])
    documents.save_document = AsyncMock()
    repository = _Repository()
    repository.get_case = AsyncMock(return_value=None)
    storage = AsyncMock()
    storage.read.return_value = content
    storage.save.return_value = "isolated://new-gold-original"
    service = MemoryGoldService(documents, repository, _Objects(), storage=storage)
    service.frozen_detail = AsyncMock(return_value=source)
    service.submit = AsyncMock()
    result = await service.draft_calendar_day_version(
        _context("reviewer-a", MemoryPermission.ADJUDICATE_GOLD), "doc-1",
        {**VERSIONS, "schema_version": "5.0.0"},
    )
    assert result["gold_status"] == "open" and result["gold_document_id"] != "doc-1"
    assert service.submit.await_args.args[4]["bookkeeping_datetime"]["value"] == "2028-02-29"
    assert json.dumps(source, sort_keys=True) == original
    assert documents.save_document.await_args.args[0].storage_uri != DOCUMENT.storage_uri
    storage.save.assert_awaited_once()


@pytest.mark.asyncio
async def test_schema5_gold_rejects_corrupted_original_before_copying():
    from unittest.mock import AsyncMock

    documents = _Documents()
    documents.save_document = AsyncMock()
    storage = AsyncMock()
    storage.read.return_value = b"corrupted"
    service = MemoryGoldService(documents, _Repository(), _Objects(), storage=storage)
    fields = _fields("SYNTHETIC")
    fields["bookkeeping_datetime"] = {"state": "present", "observed_text": "2028/02/29"}
    service.frozen_detail = AsyncMock(return_value={
        "versions": VERSIONS, "gold_checksum": "b" * 64, "fields": fields,
    })
    with pytest.raises(ResourceConflictError, match="source checksum changed"):
        await service.draft_calendar_day_version(
            _context("reviewer-a", MemoryPermission.ADJUDICATE_GOLD), "doc-1",
            {**VERSIONS, "schema_version": "5.0.0"},
        )
    storage.save.assert_not_awaited()
    documents.save_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_authorized_freeze_checks_snapshot_without_exposing_values() -> None:
    objects = _Objects()
    service = MemoryGoldService(_Documents(), _Repository(), objects)
    await service.submit(
        _context("reviewer-a", MemoryPermission.SUBMIT_GOLD),
        "doc-1", "group-a", VERSIONS, _fields("A-001"),
    )
    await service.submit(
        _context("reviewer-b", MemoryPermission.SUBMIT_GOLD),
        "doc-1", "group-a", VERSIONS, _fields("B-002"),
    )
    with pytest.raises(ForbiddenError):
        await service.adjudicate(
            _context("reviewer-b", MemoryPermission.READ_EVALUATION),
            "doc-1", {"invoice_number": "first"},
            DOCUMENT.checksum, [item.checksum for item in service._repository.case.annotations],
        )
    with pytest.raises(ResourceConflictError, match="annotations changed"):
        await service.adjudicate(
            _context("reviewer-c", MemoryPermission.ADJUDICATE_GOLD),
            "doc-1", {"invoice_number": "first"},
            DOCUMENT.checksum, ["stale"],
        )
    result = await service.adjudicate(
        _context("reviewer-c", MemoryPermission.ADJUDICATE_GOLD),
        "doc-1", {"invoice_number": "first"},
        DOCUMENT.checksum, [item.checksum for item in service._repository.case.annotations],
    )
    assert result["status"] == "frozen"
    assert result["adjudicator_id"] == "reviewer-c"
    assert "A-001" not in str(result) and "B-002" not in str(result)
    frozen = json.loads(objects.content[f"isolated://{result['gold_checksum']}"])
    assert frozen["fields"]["invoice_number"]["value"] == "A-001"


@pytest.mark.asyncio
async def test_cross_tenant_document_is_hidden() -> None:
    service = MemoryGoldService(_Documents(), _Repository(), _Objects())
    context = TrustedTenantContext(
        "tenant-b", "reviewer-a",
        frozenset({MemoryPermission.SUBMIT_GOLD, MemoryPermission.READ_EVALUATION}),
    )
    with pytest.raises(ResourceNotFoundError):
        await service.submit(context, "doc-1", "group-a", VERSIONS, _fields("A-001"))


class _RevisionDocuments:
    async def get_document(self, document_id, tenant_id):
        if tenant_id != "tenant-a" or document_id not in {"doc-1", "doc-2", "other"}:
            return None
        return replace(DOCUMENT, document_id=document_id,
                       checksum="b" * 64 if document_id == "other" else DOCUMENT.checksum)


class _RevisionRepository:
    def __init__(self):
        self.items = {}

    async def get_case(self, tenant_id, document_id):
        item = self.items.get(document_id)
        return item.case if item is not None and tenant_id == "tenant-a" else None

    async def add_annotation(self, tenant_id, document_id, *args):
        item = self.items.setdefault(document_id, _Repository())
        return await item.add_annotation(tenant_id, document_id, *args)

    async def freeze(self, tenant_id, document_id, *args):
        return await self.items[document_id].freeze(tenant_id, document_id, *args)


async def _revision_service():
    repository = _RevisionRepository()
    service = MemoryGoldService(_RevisionDocuments(), repository, _Objects())
    context = _context("reviewer-a", MemoryPermission.ADJUDICATE_GOLD)
    fact = await service.submit(context, "doc-1", "group-a", VERSIONS, _fields("A-001"))
    frozen = await service.adjudicate(context, "doc-1", {}, DOCUMENT.checksum,
                                     [repository.items["doc-1"].case.annotations[0].checksum])
    assert fact["status"] == "open"
    return service, context, frozen


@pytest.mark.asyncio
async def test_revision_is_pending_and_preserves_frozen_source() -> None:
    service, context, frozen = await _revision_service()
    draft = await service.draft_revision(context, "doc-1", "doc-2",
                                        frozen["gold_checksum"], "invoice_number", "A-002")
    assert draft["status"] == "open" and draft["gold_checksum"] is None
    assert draft["annotation_count"] == 1
    assert "doc-1" in draft["template_group"]
    assert await service.frozen_detail(context, "doc-1") == {
        **frozen, "fields": _fields("A-001"),
    }
    comparison = await service.comparison(context, "doc-2")
    assert comparison["first_fields"]["invoice_number"]["value"] == "A-002"


@pytest.mark.asyncio
@pytest.mark.parametrize("target,checksum", [("doc-1", None), ("other", None),
                                              ("doc-2", "c" * 64)])
async def test_revision_rejects_rewrite_different_source_and_stale_gold(target, checksum) -> None:
    service, context, frozen = await _revision_service()
    with pytest.raises(ResourceConflictError):
        await service.draft_revision(context, "doc-1", target,
                                     checksum or frozen["gold_checksum"], "invoice_number", "A-002")


@pytest.mark.asyncio
async def test_revision_requires_authorized_adjudicator_and_hides_other_tenant() -> None:
    service, context, frozen = await _revision_service()
    with pytest.raises(ForbiddenError):
        await service.draft_revision(_context("viewer", MemoryPermission.READ_EVALUATION),
                                     "doc-1", "doc-2", frozen["gold_checksum"],
                                     "invoice_number", "A-002")
    with pytest.raises(ResourceNotFoundError):
        await service.draft_revision(replace(context, tenant_id="tenant-b"), "doc-1", "doc-2",
                                     frozen["gold_checksum"], "invoice_number", "A-002")
