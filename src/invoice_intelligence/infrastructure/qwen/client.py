"""Shared Qwen OpenAI-compatible client with bounded remote-call reliability."""

import asyncio
import json
import logging
import math
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from hashlib import sha256
from typing import Any, Literal, TypeVar, cast
from urllib.parse import urlsplit, urlunsplit

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    BadRequestError,
    DefaultAsyncHttpxClient,
    InternalServerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    UnprocessableEntityError,
)
from pydantic import BaseModel, ValidationError

from invoice_intelligence.application.ports.governance import (
    RemoteCallObservation,
    RetrievalTelemetryContext,
)
from invoice_intelligence.application.services.model_observability import ModelCallRecorder
from invoice_intelligence.diagnostics.remote_failure import remote_failure_kind
from invoice_intelligence.infrastructure.qwen.local_queue import (
    LocalRequestQueue,
    LocalRequestQueueFull,
    LocalRequestQueueTimeout,
)

T = TypeVar("T")

_LOGGER = logging.getLogger(__name__)


class QwenRemoteError(Exception):
    """Base failure that never contains a remote Prompt or payload."""


class QwenRemoteAccessError(QwenRemoteError):
    """Non-retryable authentication or authorization failure."""


class QwenRemoteRequestError(QwenRemoteError):
    """Non-retryable request or Schema failure."""


class QwenRemoteUnavailableError(QwenRemoteError):
    """Retryable remote failure exhausted the configured budget."""


class QwenRequestBudget:
    """记录逻辑请求发送次数，可显式指定有限预算。"""

    def __init__(self, limit: int | None = None, *, identity: str | None = None) -> None:
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("Qwen request budget must be a positive integer or None")
        self.limit = limit
        self.used = 0
        self.identity = identity

    @property
    def remaining(self) -> int | None:
        return None if self.limit is None else max(0, self.limit - self.used)

    def consume(self) -> bool:
        if self.remaining == 0:
            return False
        self.used += 1
        return True


class _RateLimiter:
    def __init__(self, requests_per_minute: int) -> None:
        self._capacity = float(requests_per_minute)
        self._tokens = float(requests_per_minute)
        self._refill_per_second = requests_per_minute / 60.0
        self._updated_at = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self._updated_at)
                self._tokens = min(
                    self._capacity,
                    self._tokens + elapsed * self._refill_per_second,
                )
                self._updated_at = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                wait_seconds = (1.0 - self._tokens) / self._refill_per_second
            await asyncio.sleep(wait_seconds)


class _CircuitBreaker:
    def __init__(self, failure_threshold: int, recovery_seconds: float) -> None:
        self._failure_threshold = failure_threshold
        self._recovery_seconds = recovery_seconds
        self._failure_count = 0
        self._open_until = 0.0
        self._lock = asyncio.Lock()

    async def before_request(self) -> None:
        async with self._lock:
            if time.monotonic() < self._open_until:
                raise QwenRemoteUnavailableError("Qwen remote circuit is open")
            if self._open_until:
                self._failure_count = 0
                self._open_until = 0.0

    async def record_success(self) -> None:
        async with self._lock:
            self._failure_count = 0
            self._open_until = 0.0

    async def record_transient_failure(self) -> None:
        async with self._lock:
            self._failure_count += 1
            if self._failure_count >= self._failure_threshold:
                self._open_until = time.monotonic() + self._recovery_seconds


class QwenRemoteClient:
    """Invoke officially documented compatible endpoints without leaking SDK types."""

    def __init__(
        self,
        *,
        api_key: str,
        compatible_base_url: str | None,
        rerank_base_url: str | None,
        timeout_seconds: float,
        max_retries: int,
        max_concurrency: int,
        requests_per_minute: int,
        backoff_base_seconds: float,
        backoff_max_seconds: float,
        circuit_failure_threshold: int,
        circuit_recovery_seconds: float,
        audit_enabled: bool,
        telemetry: RetrievalTelemetryContext | None = None,
        model_calls: ModelCallRecorder | None = None,
        model_costs_per_million: Mapping[str, tuple[float, float]] | None = None,
        chat_protocol: Literal["qwen", "openai_chat", "openai_responses"] = "qwen",
        reasoning_effort: Literal["none", "low", "medium", "high"] = "medium",
        local_queue_capacity: int = 32,
        local_queue_wait_seconds: float = 120,
        local_min_interval_seconds: float = 2,
    ) -> None:
        if not api_key.strip():
            raise ValueError("Qwen API key must not be empty")
        if max_retries < 0:
            raise ValueError("Qwen max_retries must not be negative")
        if max_concurrency <= 0 or requests_per_minute <= 0:
            raise ValueError("Qwen concurrency and rate limit must be greater than zero")
        if backoff_base_seconds <= 0 or backoff_max_seconds < backoff_base_seconds:
            raise ValueError("Qwen retry backoff configuration is invalid")
        if chat_protocol not in {"qwen", "openai_chat", "openai_responses"}:
            raise ValueError("Unsupported model transport protocol")
        if reasoning_effort not in {"none", "low", "medium", "high"}:
            raise ValueError("Unsupported model reasoning effort")
        if chat_protocol != "qwen" and compatible_base_url is not None:
            endpoint = urlsplit(compatible_base_url)
            if (
                endpoint.scheme not in {"http", "https"}
                or endpoint.hostname
                not in {
                    "localhost",
                    "127.0.0.1",
                    "::1",
                    "host.docker.internal",
                }
                or endpoint.username
                or endpoint.password
                or endpoint.query
                or endpoint.fragment
            ):
                raise ValueError("Local model credentials require a local model endpoint")
        self._compatible = (
            AsyncOpenAI(
                api_key=api_key,
                base_url=compatible_base_url,
                timeout=timeout_seconds,
                max_retries=0,
                http_client=DefaultAsyncHttpxClient(
                    trust_env=chat_protocol == "qwen",
                ),
            )
            if compatible_base_url is not None
            else None
        )
        self._rerank = (
            AsyncOpenAI(
                api_key=api_key,
                base_url=rerank_base_url,
                timeout=timeout_seconds,
                max_retries=0,
            )
            if rerank_base_url is not None
            else None
        )
        self._rerank_base_url = rerank_base_url
        self._max_retries = max_retries
        self._backoff_base_seconds = backoff_base_seconds
        self._backoff_max_seconds = backoff_max_seconds
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._rate_limiter = _RateLimiter(requests_per_minute)
        self._circuit = _CircuitBreaker(
            circuit_failure_threshold,
            circuit_recovery_seconds,
        )
        self._audit_enabled = audit_enabled
        self._chat_protocol = chat_protocol
        self._reasoning_effort = reasoning_effort
        self._provider_name = "qwen" if chat_protocol == "qwen" else "local_codex"
        self._local_queue = (
            LocalRequestQueue(
                capacity=local_queue_capacity,
                wait_seconds=local_queue_wait_seconds,
                min_interval_seconds=local_min_interval_seconds,
            )
            if chat_protocol != "qwen"
            else None
        )
        self._telemetry = telemetry
        self._model_calls = model_calls
        self._model_costs = dict(model_costs_per_million or {})
        if any(
            input_rate < 0 or output_rate < 0
            for input_rate, output_rate in self._model_costs.values()
        ):
            raise ValueError("Qwen model cost rates must not be negative")

    async def aclose(self) -> None:
        """Close provider clients owned by this composition root."""

        clients = tuple(client for client in (self._compatible, self._rerank) if client is not None)
        for client in clients:
            await client.close()

    @property
    def provider_name(self) -> str:
        return self._provider_name

    def diagnostic_context(self) -> dict[str, str | None]:
        """只返回可信 scope 与协议，不暴露客户端配置和凭据。"""
        return {
            **(self._model_calls.diagnostic_context() if self._model_calls else {}),
            "protocol": self._chat_protocol,
        }

    def _chat_options(self) -> dict[str, Any]:
        if self._chat_protocol == "qwen":
            return {"extra_body": {"enable_thinking": False}}
        return {"reasoning_effort": self._reasoning_effort, "store": False}

    def _chat_identity(self, operation: str, model: str, payload: object) -> str:
        if self._chat_protocol != "qwen":
            payload = (payload, self._chat_protocol, self._reasoning_effort)
        return self._identity(operation, model, payload)

    async def parse_chat(
        self,
        *,
        operation: str,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        response_format: type[BaseModel],
        request_budget: QwenRequestBudget | None = None,
    ) -> Any:
        """Call Chat Completions JSON Schema mode with thinking disabled."""

        client = self._compatible
        if client is None:
            raise QwenRemoteRequestError("Qwen compatible endpoint is not configured")
        if self._chat_protocol == "openai_responses":
            from invoice_intelligence.infrastructure.qwen.responses import (
                compatible_completion,
                responses_input,
            )

            async def request() -> Any:
                response = await client.responses.parse(
                    model=model,
                    input=cast(Any, responses_input(messages)),
                    text_format=response_format,
                    store=False,
                    reasoning={"effort": self._reasoning_effort},
                )
                return compatible_completion(response)

            return await self._execute(
                operation,
                model,
                request,
                request_identity=self._identity(
                    operation,
                    model,
                    (
                        messages,
                        response_format.__name__,
                        self._chat_protocol,
                        self._reasoning_effort,
                    ),
                ),
                request_budget=request_budget,
            )
        return await self._execute(
            operation,
            model,
            lambda: client.chat.completions.parse(
                model=model,
                messages=cast(Any, list(messages)),
                response_format=response_format,
                **self._chat_options(),
            ),
            request_identity=self._chat_identity(
                operation,
                model,
                (messages, response_format.__name__),
            ),
            request_budget=request_budget,
        )

    async def create_chat(
        self,
        *,
        operation: str,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        response_format: Mapping[str, Any],
        trace_id: str | None = None,
        request_budget: QwenRequestBudget | None = None,
    ) -> Any:
        """Call Chat Completions with a provider-compatible JSON Schema envelope."""

        client = self._compatible
        if client is None:
            raise QwenRemoteRequestError("Qwen compatible endpoint is not configured")
        if self._chat_protocol == "openai_responses":
            from invoice_intelligence.infrastructure.qwen.responses import (
                compatible_completion,
                responses_input,
            )

            if response_format.get("type") != "json_schema":
                raise QwenRemoteRequestError("Responses requires a JSON Schema contract")
            schema = response_format.get("json_schema")
            if not isinstance(schema, Mapping):
                raise QwenRemoteRequestError("Responses JSON Schema contract missing")

            async def request() -> Any:
                response = await client.responses.create(
                    model=model,
                    input=cast(Any, responses_input(messages)),
                    text=cast(Any, {"format": {"type": "json_schema", **dict(schema)}}),
                    store=False,
                    reasoning={"effort": self._reasoning_effort},
                )
                return compatible_completion(response)

            return await self._execute(
                operation,
                model,
                request,
                trace_id=trace_id,
                request_budget=request_budget,
                request_identity=self._identity(
                    operation,
                    model,
                    (
                        messages,
                        response_format,
                        self._chat_protocol,
                        self._reasoning_effort,
                    ),
                ),
            )
        return await self._execute(
            operation,
            model,
            lambda: client.chat.completions.create(
                model=model,
                messages=cast(Any, list(messages)),
                response_format=cast(Any, dict(response_format)),
                **self._chat_options(),
            ),
            trace_id=trace_id,
            request_budget=request_budget,
            request_identity=self._chat_identity(operation, model, (messages, response_format)),
        )

    async def create_embeddings(
        self,
        *,
        model: str,
        texts: Sequence[str],
        dimensions: int,
    ) -> Any:
        """Call the documented OpenAI-compatible Embeddings endpoint."""

        client = self._compatible
        if client is None:
            raise QwenRemoteRequestError("Qwen compatible endpoint is not configured")
        return await self._execute(
            "dense_embedding",
            model,
            lambda: client.embeddings.create(
                model=model,
                input=list(texts),
                dimensions=dimensions,
            ),
            request_shape={"input_count": len(texts), "dimensions": dimensions},
            request_identity=self._identity("dense_embedding", model, (texts, dimensions)),
        )

    async def rerank(self, *, model: str, body: Mapping[str, Any]) -> object:
        """Call the model-specific documented rerank endpoint."""

        client = self._rerank
        if client is None:
            raise QwenRemoteRequestError("Qwen rerank endpoint is not configured")
        path = "/reranks"
        if model == "qwen3.7-text-rerank":
            parsed = urlsplit(self._rerank_base_url or "")
            path = urlunsplit(
                (
                    parsed.scheme,
                    parsed.netloc,
                    "/api/v1/services/rerank/text-rerank/text-rerank",
                    "",
                    "",
                )
            )
        input_payload = body.get("input")
        parameters = body.get("parameters")
        documents = (
            input_payload.get("documents")
            if isinstance(input_payload, Mapping)
            else body.get("documents")
        )
        top_n = parameters.get("top_n") if isinstance(parameters, Mapping) else body.get("top_n")
        return await self._execute(
            "rerank",
            model,
            lambda: client.post(path, body=dict(body), cast_to=object),
            request_shape={
                "candidate_count": len(documents) if isinstance(documents, (list, tuple)) else 0,
                "top_n": top_n if isinstance(top_n, int) and not isinstance(top_n, bool) else 0,
            },
            request_identity=self._identity("rerank", model, body),
        )

    async def _execute(
        self,
        operation: str,
        model: str,
        request: Callable[[], Awaitable[T]],
        *,
        trace_id: str | None = None,
        request_shape: Mapping[str, int] | None = None,
        request_budget: QwenRequestBudget | None = None,
        request_identity: str | None = None,
    ) -> T:
        kwargs = {
            "trace_id": trace_id,
            "request_shape": request_shape,
            "request_budget": request_budget,
            "request_identity": request_identity,
        }
        if self._local_queue is None:
            return await self._execute_attempts(
                operation,
                model,
                request,
                trace_id=trace_id,
                request_shape=request_shape,
                request_budget=request_budget,
                request_identity=request_identity,
            )
        started = time.monotonic()
        try:
            async with self._local_queue.enter() as queue_wait_ms:
                self._queue_event(operation, model, "queue_acquired", queue_wait_ms, kwargs)
                return await self._execute_attempts(
                    operation,
                    model,
                    request,
                    trace_id=trace_id,
                    request_shape=request_shape,
                    request_budget=request_budget,
                    request_identity=request_identity,
                )
        except (LocalRequestQueueFull, LocalRequestQueueTimeout) as exc:
            outcome = "queue_full" if isinstance(exc, LocalRequestQueueFull) else "queue_timeout"
            self._queue_event(
                operation,
                model,
                outcome,
                round((time.monotonic() - started) * 1000, 2),
                kwargs,
            )
            raise QwenRemoteUnavailableError("Local model request was not sent") from exc

    def _queue_event(
        self,
        operation: str,
        model: str,
        outcome: str,
        queue_wait_ms: float,
        options: Mapping[str, Any],
    ) -> None:
        if not self._audit_enabled:
            return
        scope = self._model_calls.diagnostic_context() if self._model_calls else {}
        _LOGGER.info(
            "local_model_queue",
            extra={
                **scope,
                "trace_id": options.get("trace_id") or scope.get("trace_id"),
                "operation": operation,
                "model": model,
                "provider": self._provider_name,
                "outcome": outcome,
                "queue_wait_ms": queue_wait_ms,
                "request_sent": False,
                "failure_kind": outcome if outcome in {"queue_full", "queue_timeout"} else None,
            },
        )

    async def _execute_attempts(
        self,
        operation: str,
        model: str,
        request: Callable[[], Awaitable[T]],
        *,
        trace_id: str | None = None,
        request_shape: Mapping[str, int] | None = None,
        request_budget: QwenRequestBudget | None = None,
        request_identity: str | None = None,
    ) -> T:
        budget = request_budget or QwenRequestBudget()
        if budget.identity is None:
            budget.identity = request_identity or self._identity(operation, model, None)
        call_number = self._model_calls.begin_call() if self._model_calls else 0
        for attempt in range(self._max_retries + 1):
            circuit_started_at = time.monotonic()
            try:
                await self._circuit.before_request()
            except QwenRemoteUnavailableError as exc:
                self._audit(
                    operation,
                    model,
                    circuit_started_at,
                    "circuit_open",
                    exc,
                    trace_id=trace_id,
                    call_number=call_number,
                    attempt_number=attempt + 1,
                    request_shape=request_shape,
                )
                raise
            await self._rate_limiter.acquire()
            started_at = time.monotonic()
            if not budget.consume():
                _LOGGER.info(
                    "qwen_remote_budget_exhausted",
                    extra={
                        "trace_id": trace_id,
                        "operation": operation,
                        "model": model,
                        "request_attempts": budget.used,
                        "request_limit": budget.limit,
                    },
                )
                raise QwenRemoteUnavailableError("Qwen request budget exhausted")
            try:
                async with self._semaphore:
                    if self._model_calls is not None:
                        reserved = await self._model_calls.reserve_request(
                            budget.identity,
                            provider=self._provider_name,
                            model_version=model,
                        )
                        if reserved is None:
                            if budget.limit is not None:
                                budget.used = budget.limit
                            raise QwenRemoteRequestError("Qwen durable request budget exhausted")
                        budget.used = max(budget.used, reserved)
                    response = await request()
            except (AuthenticationError, PermissionDeniedError) as exc:
                self._audit(
                    operation,
                    model,
                    started_at,
                    "access_error",
                    exc,
                    trace_id=trace_id,
                    call_number=call_number,
                    attempt_number=attempt + 1,
                    request_shape=request_shape,
                )
                raise QwenRemoteAccessError("Qwen access was denied") from exc
            except (BadRequestError, NotFoundError, UnprocessableEntityError) as exc:
                self._audit(
                    operation,
                    model,
                    started_at,
                    "request_error",
                    exc,
                    trace_id=trace_id,
                    call_number=call_number,
                    attempt_number=attempt + 1,
                    request_shape=request_shape,
                )
                raise QwenRemoteRequestError("Qwen rejected the request") from exc
            except Exception as exc:
                if not self._is_transient(exc):
                    self._audit(
                        operation,
                        model,
                        started_at,
                        "request_error",
                        exc,
                        trace_id=trace_id,
                        call_number=call_number,
                        attempt_number=attempt + 1,
                        request_shape=request_shape,
                    )
                    raise QwenRemoteRequestError("Qwen request failed") from exc
                await self._circuit.record_transient_failure()
                self._audit(
                    operation,
                    model,
                    started_at,
                    "transient_error",
                    exc,
                    trace_id=trace_id,
                    call_number=call_number,
                    attempt_number=attempt + 1,
                    request_shape=request_shape,
                )
                if (
                    attempt >= self._max_retries
                    or (budget.remaining == 0)
                    or not self._retry_allowed(exc)
                ):
                    raise QwenRemoteUnavailableError(
                        "Qwen temporary failure exhausted retry budget"
                    ) from exc
                delay = self._retry_delay(exc, attempt)
                if delay is None:
                    raise QwenRemoteUnavailableError(
                        "Remote retry delay exceeds configured waiting limit"
                    ) from exc
                await asyncio.sleep(delay)
                continue
            await self._circuit.record_success()
            scope = self.diagnostic_context()
            _LOGGER.info(
                "model_http_response_completed",
                extra={
                    **scope,
                    "trace_id": trace_id or scope.get("trace_id"),
                    "stage": "transport",
                    "operation": operation,
                    "provider": self._provider_name,
                    "model": model,
                    "outcome": "response_received",
                    "request_sent": True,
                    "request_id": self._safe_request_id(self._request_id(response)),
                    "attempt_number": attempt + 1,
                },
            )
            if self._model_calls is not None:
                choices = getattr(response, "choices", None)
                if choices:
                    message = getattr(choices[0], "message", None)
                    content = getattr(message, "content", None)
                    usage = getattr(response, "usage", None)
                    # 白名单读取最终文本和计数，不序列化响应、推理或 headers。
                    counts = {
                        name: value
                        for name in (
                            "prompt_tokens",
                            "completion_tokens",
                            "input_tokens",
                            "output_tokens",
                            "total_tokens",
                        )
                        if type(
                            value := (
                                usage.get(name)
                                if isinstance(usage, Mapping)
                                else getattr(usage, name, None)
                            )
                        )
                        is int
                    }
                    await self._model_calls.retain_response(
                        operation=operation,
                        provider=self._provider_name,
                        model=getattr(response, "model", None) or model,
                        content=content if isinstance(content, str) else None,
                        usage=counts,
                        request_id=self._safe_request_id(self._request_id(response)),
                        call_number=call_number,
                        attempt_number=attempt + 1,
                        trace_id=trace_id,
                    )
            self._audit(
                operation,
                model,
                started_at,
                "success",
                response=response,
                trace_id=trace_id,
                call_number=call_number,
                attempt_number=attempt + 1,
                request_shape=request_shape,
            )
            return response
        raise QwenRemoteUnavailableError("Qwen request exhausted retry budget")

    def _retry_allowed(self, error: Exception) -> bool:
        if self._chat_protocol == "qwen":
            return True
        # 结果不明的超时和流中断不能自动重发；本地网关只接受明确的限流或过载。
        if not isinstance(error, APIStatusError):
            return False
        code = self._error_details(error).get("remote_error_code")
        if code in {"no_available_account", "upstream_stream_error"}:
            return False
        return error.status_code == 429 or (
            error.status_code == 503 and code == "server_is_overloaded"
        )

    def _retry_delay(self, error: Exception, attempt: int) -> float | None:
        delay = min(self._backoff_max_seconds, self._backoff_base_seconds * (2**attempt))
        if self._chat_protocol == "qwen":
            return delay
        delay = random.uniform(delay, min(self._backoff_max_seconds, delay * 1.25))
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", {})
        retry_after = headers.get("retry-after")
        if retry_after is not None:
            try:
                seconds = float(retry_after)
            except (ValueError, TypeError):
                try:
                    date = parsedate_to_datetime(retry_after)
                    if date.tzinfo is None:
                        date = date.replace(tzinfo=UTC)
                    seconds = (date - datetime.now(UTC)).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    seconds = 0.0
            if math.isfinite(seconds) and seconds > 0:
                if seconds > self._backoff_max_seconds:
                    return None
                delay = max(delay, seconds)
        return delay

    @staticmethod
    def _identity(operation: str, model: str, payload: object) -> str:
        encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, default=str)
        return sha256((operation + "\0" + model + "\0" + encoded).encode()).hexdigest()

    @staticmethod
    def _is_transient(error: Exception) -> bool:
        if isinstance(
            error,
            (APIConnectionError, APITimeoutError, InternalServerError, RateLimitError),
        ):
            return True
        if isinstance(error, APIStatusError):
            return error.status_code in {408, 409, 429} or error.status_code >= 500
        return False

    def _audit(
        self,
        operation: str,
        model: str,
        started_at: float,
        outcome: str,
        error: Exception | None = None,
        response: object | None = None,
        *,
        trace_id: str | None = None,
        call_number: int = 0,
        attempt_number: int = 1,
        request_shape: Mapping[str, int] | None = None,
    ) -> None:
        latency_ms = round((time.monotonic() - started_at) * 1000, 2)
        input_tokens, output_tokens = self._usage(response)
        estimated_cost = self._estimate_cost(model, input_tokens, output_tokens)
        if self._model_calls is not None:
            self._model_calls.record(
                call_number=call_number,
                operation=operation,
                provider=self._provider_name,
                model_version=model,
                outcome=outcome,
                latency_ms=latency_ms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost=estimated_cost,
            )
        if self._telemetry is not None:
            self._telemetry.record_remote_call(
                RemoteCallObservation(
                    operation=operation,
                    model=model,
                    outcome=outcome,
                    latency_ms=latency_ms,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    estimated_cost=estimated_cost,
                )
            )
        if not self._audit_enabled:
            return
        error_details = self._error_details(error)
        failure_kind = remote_failure_kind(
            {
                **error_details,
                "error_type": type(error).__name__ if error else None,
                "outcome": outcome,
            }
        )
        cause = error.__cause__ if error else None
        for _ in range(5):
            if cause is None or failure_kind not in {None, "connection_failure"}:
                break
            deeper = remote_failure_kind({"error_type": type(cause).__name__})
            if deeper is not None:
                failure_kind = deeper
            cause = cause.__cause__
        scope = self._model_calls.diagnostic_context() if self._model_calls else {}
        _LOGGER.info(
            "qwen_remote_request",
            extra={
                **scope,
                "job_id": scope.get("source_id")
                if scope.get("source_type") == "evaluation"
                else None,
                "provider": self._provider_name,
                "trace_id": trace_id or scope.get("trace_id"),
                "operation": operation,
                "model": model,
                "outcome": outcome,
                "latency_ms": latency_ms,
                "attempt_number": attempt_number,
                "max_attempts": self._max_retries + 1,
                "failure_kind": failure_kind,
                "request_sent": False if outcome == "circuit_open" else None,
                "endpoint_kind": (
                    "text_rerank"
                    if model == "qwen3.7-text-rerank"
                    else "legacy_rerank"
                    if operation == "rerank"
                    else "compatible"
                ),
                **(request_shape or {}),
                "request_id": self._safe_request_id(self._request_id(response)),
                "error_type": type(error).__name__ if error is not None else None,
                **error_details,
            },
        )

    @staticmethod
    def _error_details(error: Exception | None) -> dict[str, object]:
        """Extract bounded provider diagnostics without logging request payloads."""

        if error is None:
            return {}
        status_code = getattr(error, "status_code", None)
        body = getattr(error, "body", None)
        if isinstance(body, str):
            try:
                decoded = json.loads(body)
            except (TypeError, ValueError):
                decoded = None
            if isinstance(decoded, Mapping):
                body = decoded
        if isinstance(body, Mapping) and isinstance(body.get("error"), Mapping):
            body = body["error"]
        code = (
            QwenRemoteClient._safe_error_code(body.get("code"))
            if isinstance(body, Mapping)
            else None
        )
        error_type = (
            QwenRemoteClient._safe_error_code(body.get("type"))
            if isinstance(body, Mapping)
            else None
        )
        details: dict[str, object] = {}
        if isinstance(error, ValidationError):
            allowed = {
                "matches",
                "candidate_id",
                "field_path",
                "relation",
                "support_pattern_ids",
                "conflict_pattern_ids",
                "candidate_field_paths",
            }
            details["failure_stage"] = "structured_response_validation"
            errors = error.errors(include_input=False, include_context=False, include_url=False)
            details["validation_errors"] = [
                {
                    "path": [
                        v if isinstance(v, int) or v in allowed else "unknown"
                        for v in item["loc"][:8]
                    ],
                    "type": item["type"],
                }
                for item in errors[:8]
            ]
        if error.__cause__ is not None:
            details["cause_type"] = type(error.__cause__).__name__
        if isinstance(status_code, int) and 100 <= status_code <= 599:
            details["remote_status_code"] = status_code
        for name, value in (
            ("remote_error_code", code),
            ("remote_error_type", error_type),
        ):
            if value is not None:
                details[name] = value
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", None)
        if headers is not None:
            request_id = headers.get("x-request-id") or headers.get("request-id")
            if request_id:
                details["remote_request_id"] = QwenRemoteClient._safe_request_id(request_id)
        return details

    @staticmethod
    def _safe_error_code(value: object) -> str | None:
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,63}", value):
            return value
        return None

    @staticmethod
    def _safe_request_id(value: object) -> str | None:
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value):
            return value
        return None

    def _estimate_cost(
        self,
        model: str,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> float | None:
        rates = self._model_costs.get(model)
        if rates is None or (input_tokens is None and output_tokens is None):
            return None
        input_rate, output_rate = rates
        return ((input_tokens or 0) * input_rate + (output_tokens or 0) * output_rate) / 1_000_000

    @staticmethod
    def _usage(response: object | None) -> tuple[int | None, int | None]:
        if response is None:
            return None, None
        if isinstance(response, Mapping):
            usage = response.get("usage")
        else:
            usage = getattr(response, "usage", None)
        if usage is None:
            return None, None

        def value(*names: str) -> int | None:
            for name in names:
                if isinstance(usage, Mapping):
                    candidate = usage.get(name)
                else:
                    candidate = getattr(usage, name, None)
                if isinstance(candidate, int) and candidate >= 0:
                    return candidate
            return None

        return value("input_tokens", "prompt_tokens"), value(
            "output_tokens",
            "completion_tokens",
        )

    @staticmethod
    def _request_id(response: object | None) -> str | None:
        if response is None:
            return None
        if isinstance(response, Mapping):
            value = response.get("id") or response.get("request_id")
        else:
            value = (
                getattr(response, "_request_id", None)
                or getattr(response, "id", None)
                or getattr(response, "request_id", None)
            )
        return str(value) if value else None
