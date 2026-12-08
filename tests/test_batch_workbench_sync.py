"""批次子票预览隔离及独立派发，不调用外部Provider。"""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.api.security import permission_for_request
from invoice_intelligence.application.errors import (
    BadRequestError,
    DocumentIntegrityError,
    ResourceNotFoundError,
)
from invoice_intelligence.application.services.authorization import Permission
from invoice_intelligence.application.services.invoice_batches import InvoiceBatchService
from invoice_intelligence.domain.document import DocumentProcessingLimits, VisionImage


def service():
    instance = object.__new__(InvoiceBatchService)
    instance._limits = DocumentProcessingLimits(10_000_000, 20, 200, 4096, 20_000_000)
    instance.get = AsyncMock(
        return_value={
            "items": [
                {
                    "item_id": "item-a",
                    "document_id": "child-a",
                    "derived_pages": [{"render_attempts": 2}],
                }
            ]
        }
    )
    instance._documents = SimpleNamespace(
        get_document=AsyncMock(
            return_value=SimpleNamespace(
                storage_uri="memory://child",
                mime_type="application/pdf",
                checksum=sha256(b"isolated-child").hexdigest(),
            )
        )
    )
    instance._storage = SimpleNamespace(read=AsyncMock(return_value=b"isolated-child"))
    instance._processor = SimpleNamespace(
        inspect=AsyncMock(return_value=SimpleNamespace(page_count=2)),
        to_vision_images=AsyncMock(
            return_value=(
                VisionImage(b"page-one", "image/png", 1, 100, 100),
                VisionImage(b"page-two", "image/png", 2, 100, 100),
            )
        ),
    )
    return instance


@pytest.mark.asyncio
async def test_child_preview_is_scoped_to_batch_tenant_and_selected_page():
    instance = service()
    image = await instance.preview_item_page("batch-a", "item-a", "tenant-a", 2)
    assert image.content == b"page-two"
    instance.get.assert_awaited_once_with("batch-a", "tenant-a")
    instance._documents.get_document.assert_awaited_once_with("child-a", "tenant-a")
    assert instance._processor.to_vision_images.call_args.args[2].pdf_render_dpi == 300
    assert (
        permission_for_request("GET", "/api/v1/invoice-batches/b/items/i/pages/2", "/api/v1")
        is Permission.DOCUMENT_READ
    )


@pytest.mark.asyncio
async def test_missing_child_invalid_page_and_changed_checksum_never_return_other_page():
    instance = service()
    with pytest.raises(ResourceNotFoundError):
        await instance.preview_item_page("batch-a", "other-item", "tenant-a", 1)
    instance._storage.read.assert_not_awaited()
    with pytest.raises(BadRequestError):
        await instance.preview_item_page("batch-a", "item-a", "tenant-a", 3)
    instance._storage.read.return_value = b"changed"
    with pytest.raises(DocumentIntegrityError):
        await instance.preview_item_page("batch-a", "item-a", "tenant-a", 1)


@pytest.mark.asyncio
async def test_one_dispatch_failure_does_not_prevent_other_item_using_single_workflow():
    instance = service()
    items = [
        {
            "item_id": f"item-{index}",
            "document_id": f"child-{index}",
            "run_id": None,
            "run_attempt": 1,
            "derived_pages": [],
        }
        for index in (1, 2)
    ]
    instance._repository = SimpleNamespace(
        prepare_items=AsyncMock(return_value=items),
        set_item=AsyncMock(),
    )
    instance.get.return_value = {"files": []}
    instance._extractor = SimpleNamespace(
        extract_document=AsyncMock(
            side_effect=[
                RuntimeError("isolated failure"),
                SimpleNamespace(identity=SimpleNamespace(run_id="run-2")),
            ]
        )
    )
    await instance._dispatch_batch("batch-a", "tenant-a")
    assert instance._extractor.extract_document.await_count == 2
    assert instance._extractor.extract_document.call_args.args == ("child-2", "tenant-a")
    instance._repository.set_item.assert_awaited_once_with(
        "item-2", "tenant-a", "child-2", "run-2", []
    )
    items[1]["run_id"] = "run-2"
    instance._extractor.extract_document.reset_mock(side_effect=True)
    instance._extractor.extract_document.return_value = SimpleNamespace(
        identity=SimpleNamespace(run_id="run-1")
    )
    await instance._dispatch_batch("batch-a", "tenant-a")
    assert instance._extractor.extract_document.await_count == 1
