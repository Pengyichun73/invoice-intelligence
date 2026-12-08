from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from openai import APIConnectionError, APIStatusError, APITimeoutError

from invoice_intelligence.application.errors import VisionExtractionError
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.extraction import VisionPromptContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.qwen.client import (
    QwenRemoteClient,
    QwenRemoteUnavailableError,
    QwenRequestBudget,
)
from invoice_intelligence.infrastructure.qwen.vision import (
    QwenVisionExtractionProvider,
    _StructuredResponseError,
)


def client():
    return QwenRemoteClient(
        api_key="synthetic-key",
        compatible_base_url=None,
        rerank_base_url=None,
        timeout_seconds=1,
        max_retries=2,
        max_concurrency=1,
        requests_per_minute=1000,
        backoff_base_seconds=2,
        backoff_max_seconds=30,
        circuit_failure_threshold=5,
        circuit_recovery_seconds=1,
        audit_enabled=False,
        chat_protocol="openai_chat",
    )


@pytest.mark.asyncio
async def test_vision_schema_recovery_can_send_four_times(monkeypatch):
    remote = SimpleNamespace(
        provider_name="local_codex",
        create_chat=AsyncMock(return_value="mock"),
    )
    guard = SimpleNamespace(
        validate_vision_images=lambda images: None,
        prepare_vision_prompt_context=lambda context: context,
        validate_redacted_text=lambda text, **kwargs: None,
    )
    provider = QwenVisionExtractionProvider(
        client=remote,
        payload_guard=guard,
        model="synthetic",
        schema_max_retries=3,
    )
    monkeypatch.setattr(provider, "_prepare_remote_images", lambda images: images)
    expected = SimpleNamespace(invoice="synthetic")
    monkeypatch.setattr(
        provider,
        "_parse_completion",
        Mock(
            side_effect=[
                _StructuredResponseError(("content:invalid_json",)),
                _StructuredResponseError(("content:invalid_json",)),
                _StructuredResponseError(("content:invalid_json",)),
                expected,
            ]
        ),
    )
    result = await provider.extract(
        (VisionImage(b"synthetic", "image/png", 1, 1000, 1000),),
        InvoiceExtraction,
        VisionPromptContext(),
        "synthetic-document",
    )
    assert result is expected
    assert remote.create_chat.await_count == 4
    assert remote.create_chat.await_args.kwargs["request_budget"].limit is None


def failure(code="server_is_overloaded", status=503, retry_after=None):
    response = httpx.Response(
        status,
        request=httpx.Request("POST", "http://localhost:11341/v1/chat/completions"),
        headers={"Retry-After": retry_after} if retry_after is not None else {},
    )
    return APIStatusError("synthetic", response=response, body={"error": {"code": code}})


@pytest.mark.asyncio
@pytest.mark.parametrize("max_retries", [0, 2])
@pytest.mark.parametrize("limit", [None, 1])
async def test_default_budget_still_has_finite_client_attempts(monkeypatch, max_retries, limit):
    monkeypatch.setattr(
        "invoice_intelligence.infrastructure.qwen.client.asyncio.sleep", AsyncMock()
    )
    remote = client()
    remote._max_retries = max_retries
    budget = QwenRequestBudget(limit, identity="synthetic-review")
    identities = []

    async def request():
        identities.append(budget.identity)
        raise failure()

    with pytest.raises(QwenRemoteUnavailableError):
        await remote._execute("review", "synthetic", request, request_budget=budget)
    expected = max_retries + 1 if limit is None else min(limit, max_retries + 1)
    assert budget.used == len(identities) == expected
    assert identities == ["synthetic-review"] * expected


@pytest.mark.asyncio
async def test_overload_recovers_with_shared_budget_and_retry_after(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr("invoice_intelligence.infrastructure.qwen.client.asyncio.sleep", sleep)
    request = AsyncMock(side_effect=[failure(retry_after="5"), failure(), "ok"])
    budget = QwenRequestBudget(3)
    assert await client()._execute("synthetic", "synthetic", request, request_budget=budget) == "ok"
    assert request.await_count == budget.used == 3
    assert sleep.await_args_list[0].args[0] == 5
    assert 4 <= sleep.await_args_list[1].args[0] <= 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        failure("no_available_account"),
        failure("upstream_stream_error", 502),
        failure("unknown", 503),
        APITimeoutError(request=httpx.Request("POST", "http://localhost")),
        APIConnectionError(request=httpx.Request("POST", "http://localhost")),
    ],
)
async def test_local_unknown_outcome_and_routing_failure_never_resend(error):
    request = AsyncMock(side_effect=error)
    with pytest.raises(QwenRemoteUnavailableError):
        await client()._execute("synthetic", "synthetic", request)
    assert request.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_overload_never_exceeds_budget(monkeypatch, limit):
    monkeypatch.setattr(
        "invoice_intelligence.infrastructure.qwen.client.asyncio.sleep", AsyncMock()
    )
    request = AsyncMock(side_effect=failure())
    budget = QwenRequestBudget(limit)
    with pytest.raises(QwenRemoteUnavailableError):
        await client()._execute("synthetic", "synthetic", request, request_budget=budget)
    assert request.await_count == budget.used == limit


@pytest.mark.asyncio
async def test_long_retry_after_stops_instead_of_retrying_early():
    request = AsyncMock(side_effect=failure(retry_after="120"))
    with pytest.raises(QwenRemoteUnavailableError):
        await client()._execute("synthetic", "synthetic", request)
    assert request.await_count == 1


@pytest.mark.parametrize("header", ["invalid", "NaN", "Infinity", "-5"])
def test_invalid_retry_after_uses_bounded_backoff(header):
    assert 2 <= client()._retry_delay(failure(retry_after=header), 0) <= 2.5


def test_http_date_retry_after_and_rate_limit():
    service = client()
    header = format_datetime(datetime.now(UTC) + timedelta(seconds=15), usegmt=True)
    assert 13 <= service._retry_delay(failure(retry_after=header), 0) <= 15
    assert service._retry_allowed(failure("rate_limit_exceeded", 429))


@pytest.mark.asyncio
async def test_vision_does_not_resize_and_resend_unknown_local_disconnect(monkeypatch):
    connection = APIConnectionError(request=httpx.Request("POST", "http://localhost"))
    connection.__cause__ = httpx.RemoteProtocolError("synthetic disconnect")
    error = QwenRemoteUnavailableError("synthetic unavailable")
    error.__cause__ = connection
    remote = SimpleNamespace(
        provider_name="local_codex",
        create_chat=AsyncMock(side_effect=error),
    )
    guard = SimpleNamespace(
        validate_vision_images=lambda images: None,
        prepare_vision_prompt_context=lambda context: context,
        validate_redacted_text=lambda text, **kwargs: None,
    )
    provider = QwenVisionExtractionProvider(
        client=remote,
        payload_guard=guard,
        model="synthetic",
        schema_max_retries=0,
    )
    monkeypatch.setattr(provider, "_prepare_remote_images", lambda images: images)
    recovery = Mock(side_effect=AssertionError("Unexpected resend"))
    monkeypatch.setattr(provider, "_prepare_recovery_images", recovery)
    with pytest.raises(VisionExtractionError) as captured:
        await provider.extract(
            (VisionImage(b"synthetic", "image/png", 1, 1000, 1000),),
            InvoiceExtraction,
            VisionPromptContext(),
            "synthetic-document",
        )
    assert captured.value.reason_code == "vision.remote.unavailable"
    remote.create_chat.assert_awaited_once()
    recovery.assert_not_called()
