"""OpenAI Embeddings adapter isolated behind the application port."""

import math
import re
import time
from collections.abc import Sequence

from openai import AsyncOpenAI, OpenAIError

from invoice_intelligence.application.errors import CorrectionMemoryError
from invoice_intelligence.application.services.model_observability import ModelCallRecorder
from invoice_intelligence.infrastructure.remote.safety import (
    RemoteCallSafety,
    RemoteCircuitOpenError,
)

_INLINE_BINARY = re.compile(
    r"(?:data:(?:image|application/pdf)/[^;,]+;base64,|base64,)",
    re.IGNORECASE,
)
_MAX_EMBEDDING_TEXT_CHARS = 65_535


class OpenAIEmbeddingProvider:
    """Create deterministic-order float embeddings for correction-memory text."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        dimensions: int,
        timeout_seconds: float,
        max_retries: int,
        max_concurrency: int,
        requests_per_minute: int,
        circuit_failure_threshold: int,
        circuit_recovery_seconds: float,
        model_calls: ModelCallRecorder | None = None,
    ) -> None:
        if not model.strip():
            raise ValueError("Embedding model must not be empty")
        if dimensions <= 0:
            raise ValueError("Embedding dimensions must be greater than zero")
        self._model = model
        self._model_calls = model_calls
        self._dimensions = dimensions
        self._client = AsyncOpenAI(
            api_key=api_key,
            timeout=timeout_seconds,
            max_retries=max_retries,
        )
        self._remote_safety = RemoteCallSafety(
            max_concurrency=max_concurrency,
            requests_per_minute=requests_per_minute,
            circuit_failure_threshold=circuit_failure_threshold,
            circuit_recovery_seconds=circuit_recovery_seconds,
        )

    async def embed(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        if not texts:
            return ()
        if any(not text.strip() for text in texts):
            raise CorrectionMemoryError("Embedding input must not be empty")
        if any(len(text) > _MAX_EMBEDDING_TEXT_CHARS for text in texts):
            raise CorrectionMemoryError("Embedding input exceeds the configured text limit")
        if any(_INLINE_BINARY.search(text) for text in texts):
            raise CorrectionMemoryError("Embedding input contains prohibited inline binary data")
        call_number = self._model_calls.begin_call() if self._model_calls else 0
        started_at = time.monotonic()
        try:
            async with self._remote_safety.call(
                provider="openai",
                operation="dense_embedding",
                model=self._model,
            ):
                response = await self._client.embeddings.create(
                    model=self._model,
                    input=list(texts),
                    dimensions=self._dimensions,
                    encoding_format="float",
                )
        except RemoteCircuitOpenError as exc:
            self._record(call_number, "circuit_open", started_at)
            raise CorrectionMemoryError(
                "OpenAI correction-memory embedding circuit is open"
            ) from exc
        except OpenAIError as exc:
            self._record(call_number, "remote_error", started_at)
            raise CorrectionMemoryError("OpenAI correction-memory embedding failed") from exc
        self._record(call_number, "success", started_at, response)
        ordered = sorted(response.data, key=lambda item: item.index)
        if [item.index for item in ordered] != list(range(len(texts))):
            raise CorrectionMemoryError("Embedding response indexes are incomplete")
        embeddings = tuple(tuple(float(value) for value in item.embedding) for item in ordered)
        if any(len(vector) != self._dimensions for vector in embeddings):
            raise CorrectionMemoryError("Embedding response dimension does not match configuration")
        if any(not math.isfinite(value) for vector in embeddings for value in vector):
            raise CorrectionMemoryError("Embedding response contains a non-finite value")
        return embeddings

    def _record(
        self, call_number: int, outcome: str, started_at: float,
        response: object | None = None,
    ) -> None:
        if self._model_calls is None:
            return
        usage = getattr(response, "usage", None)
        self._model_calls.record(
            call_number=call_number, operation="dense_embedding", provider="openai",
            model_version=self._model, outcome=outcome,
            latency_ms=round((time.monotonic() - started_at) * 1000, 2),
            input_tokens=getattr(usage, "prompt_tokens", None),
            output_tokens=getattr(usage, "completion_tokens", None),
        )
