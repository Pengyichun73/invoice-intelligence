from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.api.routes.reviews import _detail
from invoice_intelligence.domain.extraction import ExtractionResult, PageQuality
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.review_tasks import ReviewTask, ReviewTaskStatus
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [False, True])
async def test_review_details_expose_only_saved_page_dimensions(saved):
    now = datetime.now(UTC)
    task = ReviewTask(
        "review",
        "tenant",
        "run",
        ReviewTaskStatus.PENDING_REVIEW,
        {"fields": []},
        1,
        0,
        None,
        None,
        None,
        1,
        now,
        now,
        None,
        None,
        None,
    )
    invoice = InvoiceExtraction.model_validate(
        {path: None for path in InvoiceExtraction.model_fields}
    )
    payload = (
        PydanticExtractionStateCodec().dump(
            ExtractionResult(
                invoice,
                (),
                (),
                page_quality=(PageQuality(1, 1000, 1400, 1.0),),
            )
        )
        if saved
        else None
    )
    service = SimpleNamespace(get_current_extraction=AsyncMock(return_value=payload))
    context = SimpleNamespace(actor_id="reviewer")
    response = await _detail(service, context, task)
    service.get_current_extraction.assert_awaited_once_with(context, task)
    assert [(page.width, page.height) for page in response.page_quality] == (
        [(1000, 1400)] if saved else []
    )
    assert response.current_invoice == (invoice if saved else None)
