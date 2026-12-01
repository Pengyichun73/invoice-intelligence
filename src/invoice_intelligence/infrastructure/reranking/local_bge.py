"""Bounded internal HTTP adapter for the local BGE reranker."""

import math
from collections.abc import Callable, Mapping, Sequence

import httpx
from pydantic import BaseModel, ConfigDict

from invoice_intelligence.application.errors import RemoteInferenceError
from invoice_intelligence.application.ports.field_semantics import FieldSemanticRerankCandidate
from invoice_intelligence.domain.examples import ExampleCandidate


class _RerankResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scores: list[float]


class LocalBGERerankingProvider:
    def __init__(
        self, *, base_url: str, max_documents: int,
        trace_headers: Callable[[], Mapping[str, str]] | None = None,
    ) -> None:
        self._url = f"{base_url.rstrip('/')}/rerank"
        self._max_documents = max_documents
        self._trace_headers = trace_headers or (lambda: {})

    async def rerank(
        self, redacted_query_text: str, candidates: Sequence[ExampleCandidate], limit: int,
    ) -> tuple[tuple[str, float], ...]:
        return await self._rerank(
            redacted_query_text,
            tuple((item.example_id, item.redacted_index_text) for item in candidates),
            limit,
        )

    async def rerank_field_semantics(
        self, redacted_query_text: str,
        candidates: Sequence[FieldSemanticRerankCandidate], limit: int,
    ) -> tuple[tuple[str, float], ...]:
        return await self._rerank(
            redacted_query_text,
            tuple((item.candidate_id, item.redacted_content) for item in candidates),
            limit,
        )

    async def _rerank(
        self, query: str, candidates: tuple[tuple[str, str], ...], limit: int,
    ) -> tuple[tuple[str, float], ...]:
        if not 1 <= limit <= self._max_documents or len(candidates) > self._max_documents:
            raise RemoteInferenceError("Local rerank candidate limit exceeded")
        if not candidates:
            return ()
        ids = tuple(identifier for identifier, _ in candidates)
        documents = tuple(text for _, text in candidates)
        if len(ids) != len(set(ids)) or not query.strip() or len(query) > 65_535 or any(
            not text.strip() or len(text) > 65_535 or "base64," in text.casefold()
            for text in documents
        ):
            raise RemoteInferenceError("Local rerank input is invalid")
        try:
            async with httpx.AsyncClient(timeout=180.0) as client:
                response = await client.post(
                    self._url, json={"query": query, "documents": documents},
                    headers=self._trace_headers(),
                )
                response.raise_for_status()
                parsed = _RerankResponse.model_validate(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            raise RemoteInferenceError("Local rerank service is unavailable") from exc
        scores = parsed.scores
        if len(scores) != len(ids) or any(not math.isfinite(score) for score in scores):
            raise RemoteInferenceError("Local rerank scores are invalid")
        return tuple(sorted(zip(ids, scores), key=lambda item: item[1], reverse=True)[:limit])
