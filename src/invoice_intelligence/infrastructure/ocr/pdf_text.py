"""Bounded embedded PDF text as an optional OCR-like auxiliary source."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence

from invoice_intelligence.application.ports.validation import RawOCRProvider
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.extraction import (
    OCRProviderStatus,
    RawOCRObservation,
    RawOCRResult,
)

_MAX_LINES = 400
_MAX_LINE_CHARACTERS = 2_000


class PdfTextLayerOCRProvider(RawOCRProvider):
    """Supply PDF text lines without pretending they are visual OCR evidence."""

    provider_name = "pdf_text_layer"

    async def observe_raw(self, images: Sequence[VisionImage]) -> RawOCRResult:
        observations: list[RawOCRObservation] = []
        for image in images:
            if not image.text_layer:
                continue
            lines = [
                line.strip()[:_MAX_LINE_CHARACTERS]
                for line in image.text_layer.splitlines()
                if line.strip()
            ]
            if not lines:
                continue
            for ordinal, line in enumerate(lines[:_MAX_LINES], start=1):
                normalized = unicodedata.normalize("NFKC", line)
                observations.append(
                    RawOCRObservation(
                        source_id=f"pdf-text:{image.page_number}:{ordinal}",
                        provider_name=self.provider_name,
                        provider_version="pdf-text-layer-v1",
                        model_version="embedded-pdf-text",
                        page_number=image.page_number,
                        observed_text=line,
                        normalized_text=" ".join(normalized.split()),
                        # 文本层没有像素定位，禁止构造坐标参与视觉关联。
                        bounding_box=None,
                        provider_score=None,
                        source_reference=f"pdf-text#page:{image.page_number}:line:{ordinal}",
                    )
                )
        if not observations:
            return RawOCRResult(
                status=OCRProviderStatus.UNAVAILABLE,
                anomalies=("pdf_text_layer_unavailable",),
            )
        return RawOCRResult(
            status=OCRProviderStatus.AVAILABLE,
            observations=tuple(observations),
        )
