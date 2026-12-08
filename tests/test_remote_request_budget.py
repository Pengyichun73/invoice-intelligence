from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from openai import APITimeoutError

from invoice_intelligence.application.services.model_observability import (
    ModelCallRecorder,
    vision_request_identity,
)
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.extraction import VisionPromptContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.qwen.client import (
    QwenRemoteClient,
    QwenRemoteRequestError,
    QwenRemoteUnavailableError,
    QwenRequestBudget,
)
from invoice_intelligence.infrastructure.vision.openai import (
    OpenAIVisionExtractionProvider,
    _StructuredResponseError,
)


class Reservations:
    def __init__(self):
        self.counts = {}

    async def reserve_request(self, event, *, limit):
        count = self.counts.get(event.event_id, 0)
        if limit is not None and count >= limit:
            return None
        self.counts[event.event_id] = count + 1
        return count + 1

    async def save_events(self, events):
        pass

    async def save_decisions(self, events):
        pass


def client(recorder=None):
    return QwenRemoteClient(
        api_key="synthetic-not-a-real-key", compatible_base_url=None, rerank_base_url=None,
        timeout_seconds=1, max_retries=10, max_concurrency=2, requests_per_minute=1000,
        backoff_base_seconds=0.0001, backoff_max_seconds=0.0001,
        circuit_failure_threshold=100, circuit_recovery_seconds=1,
        audit_enabled=False, model_calls=recorder,
    )


@pytest.mark.asyncio
async def test_transport_and_format_recovery_share_three_sends():
    remote = client()
    budget = QwenRequestBudget(3, identity="logical-request")
    request = AsyncMock(side_effect=[
        APITimeoutError(request=httpx.Request("POST", "https://example.invalid")),
        SimpleNamespace(content="invalid-format"),
        SimpleNamespace(content="valid-format"),
    ])
    await remote._execute("vision_extraction", "mock", request, request_budget=budget)
    await remote._execute("vision_schema_retry", "mock", request, request_budget=budget)
    with pytest.raises(QwenRemoteUnavailableError):
        await remote._execute("vision_schema_retry", "mock", request, request_budget=budget)
    assert request.await_count == 3


@pytest.mark.asyncio
async def test_resume_preserves_count_beyond_three_and_tenants_are_isolated():
    repository = Reservations()
    request = AsyncMock(return_value=SimpleNamespace(content="invalid-format"))
    for _ in range(6):
        recorder = ModelCallRecorder(repository)
        async with recorder.bind("tenant-1", "extraction", "task-1"):
            await client(recorder)._execute(
                "vision_extraction", "mock", request, request_identity="logical-request",
            )
    recorder = ModelCallRecorder(repository)
    async with recorder.bind("tenant-1", "extraction", "task-1"):
        await client(recorder)._execute(
            "vision_extraction", "mock", request, request_identity="logical-request",
        )
    assert request.await_count == 7
    assert list(repository.counts.values()) == [7]
    async with recorder.bind("tenant-2", "extraction", "task-1"):
        await client(recorder)._execute(
            "vision_extraction", "mock", request, request_identity="logical-request",
        )
    assert request.await_count == 8
    assert sorted(repository.counts.values()) == [1, 7]


@pytest.mark.asyncio
async def test_no_trusted_scope_means_no_remote_send():
    recorder = ModelCallRecorder(Reservations())
    request = AsyncMock()
    with pytest.raises(QwenRemoteRequestError):
        await client(recorder)._execute("vision_extraction", "mock", request)
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_deterministic_failure_is_not_retried():
    request = AsyncMock(side_effect=ValueError("synthetic deterministic error"))
    with pytest.raises(QwenRemoteRequestError):
        await client()._execute("vision_extraction", "mock", request)
    assert request.await_count == 1


def test_all_field_location_requests_share_one_document_identity():
    first = VisionPromptContext(focus_field_paths=("invoice_number",))
    second = VisionPromptContext(focus_field_paths=("seller_name",))
    assert vision_request_identity("doc-1", InvoiceExtraction, first) == (
        vision_request_identity("doc-1", InvoiceExtraction, second)
    )
    assert vision_request_identity("doc-1", InvoiceExtraction, first) != (
        vision_request_identity("doc-2", InvoiceExtraction, first)
    )


@pytest.mark.asyncio
async def test_new_worker_task_and_review_resume_cannot_reset_run_budget():
    repository = Reservations()
    request = AsyncMock(return_value=SimpleNamespace(content="invalid-format"))
    for number, source_type in enumerate(("extraction", "extraction", "review_resume")):
        recorder = ModelCallRecorder(repository)
        async with recorder.bind(
            "tenant-1", source_type, f"task-{number}", run_id="stable-run",
        ):
            await client(recorder)._execute(
                "vision_extraction", "mock", request, request_identity="logical-request",
            )
    recorder = ModelCallRecorder(repository)
    async with recorder.bind("tenant-1", "extraction", "new-task", run_id="stable-run"):
        await client(recorder)._execute(
            "vision_extraction", "mock", request, request_identity="logical-request",
        )
    assert request.await_count == 4
    assert list(repository.counts.values()) == [4]


@pytest.mark.asyncio
async def test_unlimited_logical_counter_still_stops_at_configured_transport_retries():
    remote = client()
    budget = QwenRequestBudget()
    request = AsyncMock(side_effect=APITimeoutError(
        request=httpx.Request("POST", "https://example.invalid"),
    ))
    with pytest.raises(QwenRemoteUnavailableError):
        await remote._execute("vision_extraction", "mock", request, request_budget=budget)
    assert request.await_count == budget.used == 11
    assert budget.remaining is None


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_invalid_explicit_budget_rejected(limit):
    with pytest.raises(ValueError):
        QwenRequestBudget(limit)


@pytest.mark.asyncio
async def test_explicit_budget_above_three_is_supported():
    budget = QwenRequestBudget(5)
    request = AsyncMock(return_value="ok")
    for _ in range(5):
        assert await client()._execute("vision_extraction", "mock", request,
                                       request_budget=budget) == "ok"
    with pytest.raises(QwenRemoteUnavailableError):
        await client()._execute("vision_extraction", "mock", request, request_budget=budget)
    assert request.await_count == 5


@pytest.mark.asyncio
async def test_openai_transport_and_schema_retries_follow_separate_configured_bounds(monkeypatch):
    response = SimpleNamespace(output_text=None, output_parsed="synthetic")
    timeout = APITimeoutError(request=httpx.Request("POST", "https://example.invalid"))
    request = AsyncMock(side_effect=[timeout, response, timeout, response, response])
    monkeypatch.setattr("invoice_intelligence.infrastructure.vision.openai.AsyncOpenAI",
                        lambda **kwargs: SimpleNamespace(responses=SimpleNamespace(parse=request)))
    provider = OpenAIVisionExtractionProvider(
        api_key="synthetic", model="mock", timeout_seconds=1, max_retries=2,
        schema_max_retries=2, image_detail="auto", max_concurrency=1,
        requests_per_minute=1000, circuit_failure_threshold=100, circuit_recovery_seconds=1,
    )
    expected = SimpleNamespace(invoice="synthetic")
    monkeypatch.setattr(provider, "_parse_response", Mock(side_effect=[
        _StructuredResponseError(("content:invalid_json",)),
        _StructuredResponseError(("content:invalid_json",)), expected,
    ]))
    result = await provider.extract(
        (VisionImage(b"synthetic", "image/png", 1, 10, 10),),
        InvoiceExtraction, VisionPromptContext(), "synthetic-document",
    )
    assert result is expected
    assert request.await_count == 5
