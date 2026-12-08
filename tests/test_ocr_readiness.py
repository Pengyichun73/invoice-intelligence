"""OCR 就绪只读检查；不可用不阻断视觉提取。"""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
from invoice_intelligence.domain.document import DocumentProcessingLimits, DocumentReference
from invoice_intelligence.domain.extraction import ExtractionResult
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.ocr.paddlex_http import PaddleXOCRHttpAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ready", "missing", "malformed", "oversize", "offline"])
async def test_readiness_uses_only_bounded_contract_get(mode):
    calls = []

    def respond(request):
        calls.append(request)
        assert request.method == "GET"
        assert request.url.path == "/openapi.json"
        assert request.content == b""
        if mode == "offline":
            raise httpx.ConnectError("stub", request=request)
        if mode == "malformed":
            return httpx.Response(200, content=b"invalid")
        if mode == "oversize":
            return httpx.Response(200, content=b" " * 131073)
        payload = {"paths": {"/ocr": {"post": {}}}} if mode == "ready" else {}
        return httpx.Response(200, json=payload)

    adapter = PaddleXOCRHttpAdapter()
    await adapter._client.aclose()
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        assert await adapter.check_ready() is (mode == "ready")
        assert len(calls) == 1
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("marker,version", [
    ("catalog_validation_version", "catalog-validation-v1"),
    ("memory_validation_version", "memory-validation-v1"),
])
async def test_catalog_worker_continues_when_ocr_unavailable(marker, version):
    invoice = InvoiceExtraction.model_validate(
        {name: None for name in InvoiceExtraction.model_fields}
    )
    provider = SimpleNamespace(extract=AsyncMock(return_value=ExtractionResult(invoice, (), ())))
    readiness = SimpleNamespace(check_ready=AsyncMock(return_value=False))
    service = VisionExtractionService(
        file_storage=SimpleNamespace(read=AsyncMock(return_value=b"synthetic")),
        document_processor=SimpleNamespace(
            inspect=AsyncMock(return_value=SimpleNamespace(mime_type="image/png", page_count=1)),
            to_vision_images=AsyncMock(return_value=()),
        ),
        provider=provider,
        image_quality_analyzer=SimpleNamespace(analyze=AsyncMock(return_value=())),
        limits=DocumentProcessingLimits(1024, 1, 300, 2048, 4_000_000),
        field_semantic_catalog=SimpleNamespace(prompt_catalog=AsyncMock(return_value=())),
        correction_scope_resolver=SimpleNamespace(current_facts=lambda value: None),
        schema_version="5.0.0",
        ocr_readiness=readiness,
    )
    binding = {"tenant_id": "tenant", marker: version}
    with isolated_binding_scope(binding):
        result = await service.extract(
            DocumentReference("doc", "memory://doc", "image/png", sha256(b"synthetic").hexdigest()),
            InvoiceExtraction, "tenant",
        )
    provider.extract.assert_awaited_once()
    readiness.check_ready.assert_not_awaited()
    assert result.invoice is invoice
