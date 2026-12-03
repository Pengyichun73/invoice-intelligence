"""硅基流动文本向量与重排适配；不传输图片或记录请求正文。"""

import asyncio
import math
import time
from collections.abc import Sequence
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from invoice_intelligence.application.errors import CorrectionMemoryError, RemoteInferenceError
from invoice_intelligence.application.ports.field_semantics import FieldSemanticRerankCandidate
from invoice_intelligence.application.services.model_observability import ModelCallRecorder
from invoice_intelligence.domain.examples import ExampleCandidate
from invoice_intelligence.infrastructure.remote.safety import (
    RemoteCallSafety,
    RemoteCircuitOpenError,
)


class _Vector(BaseModel):
    index: int = Field(strict=True, ge=0)
    embedding: list[float]


class _Embeddings(BaseModel):
    model: str
    data: list[_Vector]


class _Rank(BaseModel):
    model_config = ConfigDict(extra="ignore")
    index: int = Field(strict=True, ge=0)
    relevance_score: float


class _Ranking(BaseModel):
    id: str
    results: list[_Rank]


class SiliconFlowProvider:
    """实现既有 DenseEmbedding、Reranking 与 FieldSemanticReranking Ports。"""

    def __init__(
        self, *, api_key: str, base_url: str, embedding_model: str, rerank_model: str,
        dimensions: int = 1024, batch_size: int = 10, max_documents: int = 64,
        instruction: str = "Retrieve semantically similar text.", timeout_seconds: float = 30,
        max_retries: int = 2, max_concurrency: int = 2, requests_per_minute: int = 60,
        model_calls: ModelCallRecorder | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        endpoint = urlsplit(base_url)
        if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username
                or endpoint.password or endpoint.query or endpoint.fragment):
            raise ValueError("SiliconFlow requires an HTTPS endpoint without credentials")
        if not api_key.strip() or not embedding_model.strip() or not rerank_model.strip():
            raise ValueError("SiliconFlow credentials and models are required")
        if dimensions != 1024 or not 1 <= batch_size <= 64 or not 1 <= max_documents <= 500:
            raise ValueError("SiliconFlow dimensions or batch limits are invalid")
        if not 0 <= max_retries <= 5 or timeout_seconds <= 0 or not instruction.strip():
            raise ValueError("SiliconFlow request limits are invalid")
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/", timeout=timeout_seconds,
            headers={"Authorization": "Bearer " + api_key}, transport=transport,
            follow_redirects=False,
        )
        self._safety = RemoteCallSafety(
            max_concurrency=max_concurrency, requests_per_minute=requests_per_minute,
            circuit_failure_threshold=5, circuit_recovery_seconds=30,
        )
        self._embedding_model = embedding_model
        self._rerank_model = rerank_model
        self._dimensions = dimensions
        self._batch_size = batch_size
        self._max_documents = max_documents
        self._instruction = instruction
        self._max_retries = max_retries
        self._model_calls = model_calls

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _text(text: str) -> str:
        if (not text.strip() or len(text) > 65_535
                or any(marker in text.casefold() for marker in (
                    "base64,", "data:image", "data:application/pdf",
                ))):
            raise ValueError("SiliconFlow requires bounded, pre-redacted text")
        return text

    async def _post(self, operation: str, model: str, body: dict[str, object]) -> object:
        call_number = self._model_calls.begin_call() if self._model_calls else 0
        for attempt in range(self._max_retries + 1):
            started = time.monotonic()
            try:
                async with self._safety.call(
                    provider="siliconflow", operation=operation, model=model,
                ):
                    response = await self._client.post(
                        "embeddings" if operation == "dense_embedding" else "rerank", json=body,
                    )
                    response.raise_for_status()
                    payload: object = response.json()
                self._record(call_number, operation, model, "success", started)
                return payload
            except (httpx.HTTPError, ValueError, RemoteCircuitOpenError) as error:
                self._record(call_number, operation, model, "remote_error", started)
                retryable = isinstance(error, (httpx.TimeoutException, httpx.NetworkError)) or (
                    isinstance(error, httpx.HTTPStatusError)
                    and (error.response.status_code == 429 or error.response.status_code >= 500)
                )
                if not retryable or attempt == self._max_retries:
                    raise RemoteInferenceError("SiliconFlow request failed") from None
                await asyncio.sleep(min(0.5 * 2 ** attempt, 4))
        raise RemoteInferenceError("SiliconFlow request failed")

    def _record(
        self, call_number: int, operation: str, model: str, outcome: str, started: float,
    ) -> None:
        if self._model_calls:
            self._model_calls.record(
                call_number=call_number, operation=operation, provider="siliconflow",
                model_version=model, outcome=outcome,
                latency_ms=round((time.monotonic() - started) * 1000, 2),
            )

    async def embed(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        try:
            documents = [self._text(text) for text in texts]
            vectors = []
            for offset in range(0, len(documents), self._batch_size):
                batch = documents[offset:offset + self._batch_size]
                payload = await self._post("dense_embedding", self._embedding_model, {
                    "model": self._embedding_model, "input": batch,
                    "dimensions": self._dimensions, "encoding_format": "float",
                })
                parsed = _Embeddings.model_validate(payload)
                ordered = sorted(parsed.data, key=lambda item: item.index)
                if (parsed.model != self._embedding_model
                        or [item.index for item in ordered] != list(range(len(batch)))):
                    raise ValueError("Embedding model or indexes mismatch")
                for item in ordered:
                    if len(item.embedding) != self._dimensions or any(
                        not math.isfinite(value) for value in item.embedding
                    ):
                        raise ValueError("Embedding dimensions or values mismatch")
                    vectors.append(tuple(item.embedding))
            return tuple(vectors)
        except (ValueError, ValidationError, RemoteInferenceError):
            raise CorrectionMemoryError(
                "SiliconFlow embedding failed validation or request"
            ) from None

    async def rerank(
        self, redacted_query_text: str, candidates: Sequence[ExampleCandidate], limit: int,
    ) -> tuple[tuple[str, float], ...]:
        return await self._rerank(redacted_query_text, tuple(
            (item.example_id, item.redacted_index_text) for item in candidates
        ), limit)

    async def rerank_field_semantics(
        self, redacted_query_text: str,
        candidates: Sequence[FieldSemanticRerankCandidate], limit: int,
    ) -> tuple[tuple[str, float], ...]:
        return await self._rerank(redacted_query_text, tuple(
            (item.candidate_id, item.redacted_content) for item in candidates
        ), limit)

    async def _rerank(
        self, query: str, candidates: tuple[tuple[str, str], ...], limit: int,
    ) -> tuple[tuple[str, float], ...]:
        try:
            if limit <= 0 or len(candidates) > self._max_documents:
                raise ValueError("Invalid rerank limits")
            if not candidates:
                return ()
            identifiers = [identifier for identifier, _ in candidates]
            if len(set(identifiers)) != len(identifiers):
                raise ValueError("Duplicate candidates")
            top_n = min(limit, len(candidates))
            payload = await self._post("rerank", self._rerank_model, {
                "model": self._rerank_model, "query": self._text(query),
                "documents": [self._text(text) for _, text in candidates],
                "instruction": self._instruction, "top_n": top_n, "return_documents": False,
            })
            parsed = _Ranking.model_validate(payload)
            indexes = [item.index for item in parsed.results]
            if (len(indexes) != top_n or len(set(indexes)) != len(indexes)
                    or any(index >= len(candidates) for index in indexes)
                    or any(not math.isfinite(item.relevance_score) for item in parsed.results)):
                raise ValueError("Invalid rerank results")
            return tuple((identifiers[item.index], item.relevance_score) for item in parsed.results)
        except (ValueError, ValidationError):
            raise RemoteInferenceError("SiliconFlow rerank response or input is invalid") from None
