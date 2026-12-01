"""Bounded internal HTTP adapter for the local BGE embedding service."""

import math
from collections.abc import Callable, Mapping, Sequence

import httpx
from pydantic import BaseModel, ConfigDict

from invoice_intelligence.application.errors import CorrectionMemoryError


class _EmbedResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vectors: list[list[float]]


class LocalBGEEmbeddingProvider:
    DIMENSIONS = 1024

    def __init__(
        self, *, base_url: str,
        trace_headers: Callable[[], Mapping[str, str]] | None = None,
    ) -> None:
        self._url = f"{base_url.rstrip('/')}/embed"
        self._trace_headers = trace_headers or (lambda: {})

    async def embed(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        if not texts:
            return ()
        if len(texts) > 64 or any(
            not text.strip() or len(text) > 65_535 or "base64," in text.casefold()
            for text in texts
        ):
            raise CorrectionMemoryError("Local embedding input is invalid")
        try:
            async with httpx.AsyncClient(timeout=180.0) as client:
                response = await client.post(
                    self._url, json={"texts": list(texts)}, headers=self._trace_headers(),
                )
                response.raise_for_status()
                parsed = _EmbedResponse.model_validate(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            raise CorrectionMemoryError("Local embedding service is unavailable") from exc
        vectors = tuple(tuple(float(value) for value in row) for row in parsed.vectors)
        if len(vectors) != len(texts) or any(
            len(row) != self.DIMENSIONS or any(not math.isfinite(value) for value in row)
            for row in vectors
        ):
            raise CorrectionMemoryError("Local embedding output is invalid")
        return vectors
