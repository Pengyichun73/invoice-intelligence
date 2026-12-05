"""Pillow and PyMuPDF document validation and image conversion."""

import asyncio
import math
import unicodedata
import warnings
from io import BytesIO
from pathlib import Path
from time import monotonic

import pymupdf
from PIL import Image, ImageEnhance, ImageOps, UnidentifiedImageError

from invoice_intelligence.application.errors import (
    DocumentPageLimitError,
    DocumentTooLargeError,
    EmptyDocumentError,
    InvalidDocumentError,
    UnsupportedMediaTypeError,
)
from invoice_intelligence.domain.document import (
    DocumentProcessingLimits,
    InspectedDocument,
    UploadDocument,
    VisionImage,
)
from invoice_intelligence.domain.invoice_batch import CroppedInvoice, InvoiceRegion
from invoice_intelligence.infrastructure.documents.quality import PillowImageQualityAnalyzer

_SUPPORTED_MIME_TYPES = frozenset(
    {"application/pdf", "image/jpeg", "image/png", "image/webp"}
)
_MIME_ALIASES = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
}
_MIME_BY_EXTENSION = {
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".webp": "image/webp",
}
_MIME_BY_PIL_FORMAT = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}
_MIN_TEXT_LAYER_CHARACTERS = 30


class PillowMuPdfDocumentProcessor:
    """Validate supported inputs and produce bounded PNG vision images."""

    async def inspect(
        self,
        document: UploadDocument,
        limits: DocumentProcessingLimits,
    ) -> InspectedDocument:
        """Validate the original document without retaining decoded content."""

        return await asyncio.to_thread(self._inspect_sync, document, limits)

    async def to_vision_images(
        self,
        content: bytes,
        inspected: InspectedDocument,
        limits: DocumentProcessingLimits,
    ) -> tuple[VisionImage, ...]:
        """Normalize an image or render each allowed PDF page to PNG."""

        return await asyncio.to_thread(
            self._to_vision_images_sync,
            content,
            inspected,
            limits,
        )

    async def crop_invoice(
        self, images: tuple[VisionImage, ...], regions: tuple[InvoiceRegion, ...],
    ) -> tuple[bytes, str, str]:
        return await asyncio.to_thread(self._crop_invoice_sync, images, regions)

    async def crop_invoice_from_source(
        self, content: bytes, inspected: InspectedDocument,
        regions: tuple[InvoiceRegion, ...], limits: DocumentProcessingLimits,
        min_width: int, min_height: int, min_clarity: float,
    ) -> CroppedInvoice:
        return await asyncio.to_thread(
            self._crop_invoice_from_source_sync, content, inspected, regions,
            limits, min_width, min_height, min_clarity,
        )

    @staticmethod
    def _crop_invoice_from_source_sync(
        content: bytes, inspected: InspectedDocument,
        regions: tuple[InvoiceRegion, ...], limits: DocumentProcessingLimits,
        min_width: int, min_height: int, min_clarity: float,
    ) -> CroppedInvoice:
        crops: list[Image.Image] = []
        sizes: list[tuple[int, int]] = []
        attempts: list[int] = []
        clarity_scores: list[float] = []
        total_pixels = 0
        if inspected.mime_type == "application/pdf":
            with pymupdf.open(stream=content, filetype="pdf") as document:
                for region in regions:
                    page = document.load_page(region.page_number - 1)
                    rect = page.rect
                    clip = pymupdf.Rect(
                        rect.x0 + region.left * rect.width,
                        rect.y0 + region.top * rect.height,
                        rect.x0 + region.right * rect.width,
                        rect.y0 + region.bottom * rect.height,
                    )
                    crop, used, spent, clarity = PillowMuPdfDocumentProcessor._render_invoice_clip(
                        page, clip, limits, min_width, min_height, min_clarity,
                        limits.max_total_rendered_pixels - total_pixels,
                    )
                    total_pixels += spent
                    crops.append(crop)
                    sizes.append(crop.size)
                    attempts.append(used)
                    clarity_scores.append(clarity)
        else:
            with Image.open(BytesIO(content)) as source:
                original = ImageOps.exif_transpose(source)
                original.load()
                for region in regions:
                    left = min(original.width - 1, round(region.left * original.width))
                    top = min(original.height - 1, round(region.top * original.height))
                    box = (
                        left, top,
                        max(left + 1, round(region.right * original.width)),
                        max(top + 1, round(region.bottom * original.height)),
                    )
                    crop = original.crop(box).convert("RGB")
                    sizes.append(crop.size)
                    crop.thumbnail(
                        (limits.max_image_dimension, limits.max_image_dimension),
                        Image.Resampling.LANCZOS,
                    )
                    crops.append(crop)
                    attempts.append(1)
                    buffer = BytesIO()
                    crop.save(buffer, format="PNG")
                    clarity_scores.append(PillowImageQualityAnalyzer._analyze_sync((
                        VisionImage(buffer.getvalue(), "image/png", 1, crop.width, crop.height),
                    ))[0].clarity_score)
        if not crops:
            raise InvalidDocumentError("Invoice has no source regions")
        output = BytesIO()
        if len(crops) == 1:
            crops[0].save(output, format="PNG", optimize=True)
            if output.tell() <= limits.max_upload_bytes:
                return CroppedInvoice(
                    output.getvalue(), "image/png", "invoice.png",
                    tuple(sizes), tuple(attempts), tuple(clarity_scores),
                )
            output = BytesIO()
            crops[0].save(output, format="JPEG", quality=95)
            if output.tell() > limits.max_upload_bytes:
                output = BytesIO()
                crops[0].save(output, format="JPEG", quality=90)
            return CroppedInvoice(
                output.getvalue(), "image/jpeg", "invoice.jpg",
                tuple(sizes), tuple(attempts), tuple(clarity_scores),
            )
        crops[0].save(
            output, format="PDF", save_all=True, append_images=crops[1:],
            resolution=300 if 2 in attempts else min(limits.pdf_render_dpi, 300),
        )
        return CroppedInvoice(
            output.getvalue(), "application/pdf", "invoice.pdf",
            tuple(sizes), tuple(attempts), tuple(clarity_scores),
        )

    @staticmethod
    def _render_invoice_clip(
        page: pymupdf.Page, clip: pymupdf.Rect, limits: DocumentProcessingLimits,
        min_width: int, min_height: int, min_clarity: float, remaining_pixels: int,
    ) -> tuple[Image.Image, int, int, float]:
        spent = 0
        chosen: Image.Image | None = None
        used = 0
        clarity = 0.0
        started = monotonic()
        base_dpi = min(limits.pdf_render_dpi, 300)
        for attempt, dpi in enumerate((base_dpi, 300), 1):
            if attempt == 2 and (dpi <= base_dpi or monotonic() - started > 10):
                break
            scale = min(
                dpi / 72.0,
                limits.max_image_dimension / clip.width,
                limits.max_image_dimension / clip.height,
                math.sqrt(limits.max_image_pixels / (clip.width * clip.height)),
            ) * 0.999
            width = max(1, math.ceil(clip.width * scale))
            height = max(1, math.ceil(clip.height * scale))
            if spent + width * height > remaining_pixels:
                if chosen is not None:
                    break
                raise InvalidDocumentError("Invoice clips exceed cumulative render pixel limit")
            pixmap = page.get_pixmap(
                matrix=pymupdf.Matrix(scale, scale), clip=clip,
                colorspace=pymupdf.csRGB, alpha=False,
            )
            if (pixmap.width > limits.max_image_dimension
                    or pixmap.height > limits.max_image_dimension
                    or pixmap.width * pixmap.height > limits.max_image_pixels
                    or spent + pixmap.width * pixmap.height > remaining_pixels):
                raise InvalidDocumentError("Invoice clip exceeds render pixel limits")
            spent += pixmap.width * pixmap.height
            used = attempt
            chosen = Image.open(BytesIO(pixmap.tobytes("png"))).convert("RGB")
            buffer = BytesIO()
            chosen.save(buffer, format="PNG")
            quality = PillowImageQualityAnalyzer._analyze_sync((
                VisionImage(buffer.getvalue(), "image/png", 1, chosen.width, chosen.height),
            ))[0]
            clarity = quality.clarity_score
            if (quality.width >= min_width and quality.height >= min_height
                    and quality.clarity_score >= min_clarity):
                return chosen, attempt, spent, clarity
        if chosen is None:
            raise InvalidDocumentError("Invoice clip could not be rendered")
        return chosen, used, spent, clarity

    @staticmethod
    def _crop_invoice_sync(
        images: tuple[VisionImage, ...], regions: tuple[InvoiceRegion, ...],
    ) -> tuple[bytes, str, str]:
        crops: list[Image.Image] = []
        for region in regions:
            source = images[region.page_number - 1]
            with Image.open(BytesIO(source.content)) as image:
                box = (
                    round(region.left * image.width), round(region.top * image.height),
                    round(region.right * image.width), round(region.bottom * image.height),
                )
                if box[2] - box[0] < 32 or box[3] - box[1] < 32:
                    raise ValueError("Invoice region is too small to extract")
                crops.append(image.crop(box).convert("RGB"))
        output = BytesIO()
        if len(crops) == 1:
            crops[0].save(output, format="PNG")
            return output.getvalue(), "image/png", "invoice.png"
        crops[0].save(output, format="PDF", save_all=True, append_images=crops[1:])
        return output.getvalue(), "application/pdf", "invoice.pdf"

    def _inspect_sync(
        self,
        document: UploadDocument,
        limits: DocumentProcessingLimits,
    ) -> InspectedDocument:
        content = document.content
        if not content:
            raise EmptyDocumentError("Uploaded document is empty")
        if len(content) > limits.max_upload_bytes:
            raise DocumentTooLargeError("Uploaded document exceeds the configured size limit")

        declared_mime = self._normalize_declared_mime(document.declared_mime_type)
        detected_mime = self._detect_mime(content)
        if detected_mime is None:
            raise UnsupportedMediaTypeError("File signature is not a supported image or PDF")
        if declared_mime != detected_mime:
            raise InvalidDocumentError("Declared MIME type does not match file content")

        self._validate_filename(document.filename, detected_mime)
        if detected_mime == "application/pdf":
            page_count = self._inspect_pdf(content, limits)
        else:
            self._inspect_image(content, detected_mime, limits)
            page_count = 1

        return InspectedDocument(
            mime_type=detected_mime,
            size_bytes=len(content),
            page_count=page_count,
        )

    @staticmethod
    def _normalize_declared_mime(value: str | None) -> str:
        if value is None:
            raise UnsupportedMediaTypeError("A supported Content-Type is required")
        normalized = value.partition(";")[0].strip().lower()
        normalized = _MIME_ALIASES.get(normalized, normalized)
        if normalized not in _SUPPORTED_MIME_TYPES:
            raise UnsupportedMediaTypeError("Declared MIME type is not supported")
        return normalized

    @staticmethod
    def _detect_mime(content: bytes) -> str | None:
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if content.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
            return "image/webp"
        if b"%PDF-" in content[:1024]:
            return "application/pdf"
        return None

    @staticmethod
    def _validate_filename(filename: str | None, detected_mime: str) -> None:
        if not filename:
            return
        suffix = Path(filename).suffix.lower()
        if not suffix:
            return
        extension_mime = _MIME_BY_EXTENSION.get(suffix)
        if extension_mime is None:
            raise UnsupportedMediaTypeError("Filename extension is not supported")
        if extension_mime != detected_mime:
            raise InvalidDocumentError("Filename extension does not match file content")

    @staticmethod
    def _inspect_image(
        content: bytes,
        expected_mime: str,
        limits: DocumentProcessingLimits,
    ) -> None:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(BytesIO(content)) as image:
                    actual_mime = _MIME_BY_PIL_FORMAT.get(image.format or "")
                    if actual_mime != expected_mime:
                        raise InvalidDocumentError(
                            "Image decoder format does not match file signature"
                        )
                    width, height = image.size
                    if width <= 0 or height <= 0:
                        raise InvalidDocumentError("Image dimensions are invalid")
                    if width * height > limits.max_image_pixels:
                        raise InvalidDocumentError("Image exceeds the configured pixel limit")
                    if getattr(image, "is_animated", False) or getattr(image, "n_frames", 1) != 1:
                        raise InvalidDocumentError("Animated images are not supported")
                    image.verify()
        except InvalidDocumentError:
            raise
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise InvalidDocumentError("Image exceeds safe decoder limits") from exc
        except (OSError, SyntaxError, UnidentifiedImageError, ValueError) as exc:
            raise InvalidDocumentError("Image is corrupt or cannot be decoded") from exc

    @staticmethod
    def _inspect_pdf(content: bytes, limits: DocumentProcessingLimits) -> int:
        try:
            with pymupdf.open(stream=content, filetype="pdf") as document:
                if document.needs_pass or document.is_encrypted:
                    raise InvalidDocumentError("Encrypted PDFs are not supported")
                if document.is_repaired:
                    raise InvalidDocumentError("PDF is damaged and required decoder repair")
                page_count = document.page_count
                if page_count <= 0:
                    raise InvalidDocumentError("PDF contains no pages")
                if page_count > limits.max_pdf_pages:
                    raise DocumentPageLimitError("PDF exceeds the configured page limit")
                for page_number in range(page_count):
                    page = document.load_page(page_number)
                    rect = page.rect
                    if (
                        not math.isfinite(rect.width)
                        or not math.isfinite(rect.height)
                        or rect.width <= 0
                        or rect.height <= 0
                    ):
                        raise InvalidDocumentError("PDF contains an invalid page geometry")
                return page_count
        except (DocumentPageLimitError, InvalidDocumentError):
            raise
        except Exception as exc:
            raise InvalidDocumentError("PDF is corrupt or cannot be decoded") from exc

    def _to_vision_images_sync(
        self,
        content: bytes,
        inspected: InspectedDocument,
        limits: DocumentProcessingLimits,
    ) -> tuple[VisionImage, ...]:
        if inspected.mime_type == "application/pdf":
            return self._render_pdf(content, inspected.page_count, limits)
        return (self._normalize_image(content, limits),)

    @staticmethod
    def _normalize_image(
        content: bytes,
        limits: DocumentProcessingLimits,
    ) -> VisionImage:
        try:
            with Image.open(BytesIO(content)) as source:
                source.load()
                oriented = ImageOps.exif_transpose(source)
                if oriented.mode in {"RGBA", "LA"} or "transparency" in oriented.info:
                    rgba = oriented.convert("RGBA")
                    background = Image.new("RGBA", rgba.size, "white")
                    normalized = Image.alpha_composite(background, rgba).convert("RGB")
                else:
                    normalized = oriented.convert("RGB")
                if limits.image_preprocessing_enabled:
                    normalized = PillowMuPdfDocumentProcessor._enhance_image(
                        normalized,
                        limits,
                    )
                normalized.thumbnail(
                    (limits.max_image_dimension, limits.max_image_dimension),
                    Image.Resampling.LANCZOS,
                )
                output = BytesIO()
                normalized.save(output, format="PNG", optimize=True)
                width, height = normalized.size
        except (OSError, SyntaxError, UnidentifiedImageError, ValueError) as exc:
            raise InvalidDocumentError("Image became unreadable during normalization") from exc

        return VisionImage(
            content=output.getvalue(),
            mime_type="image/png",
            page_number=1,
            width=width,
            height=height,
        )

    @staticmethod
    def _enhance_image(image: Image.Image, limits: DocumentProcessingLimits) -> Image.Image:
        """Apply bounded, deterministic enhancement without removing color evidence."""

        grayscale = ImageOps.grayscale(image)
        extrema = grayscale.getextrema()
        dynamic_range = extrema[1] - extrema[0]
        enhanced = image
        if dynamic_range < 180:
            enhanced = ImageOps.autocontrast(enhanced, cutoff=1)
        enhanced = ImageEnhance.Contrast(enhanced).enhance(
            limits.image_preprocessing_contrast
        )
        enhanced = ImageEnhance.Sharpness(enhanced).enhance(
            limits.image_preprocessing_sharpness
        )
        return enhanced

    @staticmethod
    def _render_pdf(
        content: bytes,
        expected_page_count: int,
        limits: DocumentProcessingLimits,
    ) -> tuple[VisionImage, ...]:
        rendered: list[VisionImage] = []
        total_rendered_pixels = 0
        try:
            with pymupdf.open(stream=content, filetype="pdf") as document:
                if document.page_count != expected_page_count:
                    raise InvalidDocumentError("PDF page count changed during processing")
                for index in range(expected_page_count):
                    page = document.load_page(index)
                    text_layer = PillowMuPdfDocumentProcessor._pdf_text_layer(page)
                    rect = page.rect
                    area = rect.width * rect.height
                    scale = min(
                        limits.pdf_render_dpi / 72.0,
                        limits.max_image_dimension / rect.width,
                        limits.max_image_dimension / rect.height,
                        math.sqrt(limits.max_image_pixels / area),
                    ) * 0.999
                    if not math.isfinite(scale) or scale <= 0:
                        raise InvalidDocumentError("PDF page cannot be rendered within limits")
                    estimated_pixels = max(1, math.ceil(rect.width * scale)) * max(
                        1,
                        math.ceil(rect.height * scale),
                    )
                    if (
                        total_rendered_pixels + estimated_pixels
                        > limits.max_total_rendered_pixels
                    ):
                        raise InvalidDocumentError(
                            "PDF exceeds the configured cumulative render pixel limit"
                        )
                    pixmap = page.get_pixmap(
                        matrix=pymupdf.Matrix(scale, scale),
                        colorspace=pymupdf.csRGB,
                        alpha=False,
                    )
                    if (
                        pixmap.width > limits.max_image_dimension
                        or pixmap.height > limits.max_image_dimension
                        or pixmap.width * pixmap.height > limits.max_image_pixels
                    ):
                        raise InvalidDocumentError(
                            "Rendered PDF page exceeds configured image limits"
                        )
                    total_rendered_pixels += pixmap.width * pixmap.height
                    if total_rendered_pixels > limits.max_total_rendered_pixels:
                        raise InvalidDocumentError(
                            "PDF exceeds the configured cumulative render pixel limit"
                        )
                    rendered_image = Image.open(BytesIO(pixmap.tobytes("png"))).convert("RGB")
                    if limits.image_preprocessing_enabled:
                        rendered_image = PillowMuPdfDocumentProcessor._enhance_image(
                            rendered_image,
                            limits,
                        )
                    output = BytesIO()
                    rendered_image.save(output, format="PNG", optimize=True)
                    rendered.append(
                        VisionImage(
                            content=output.getvalue(),
                            mime_type="image/png",
                            page_number=index + 1,
                            width=pixmap.width,
                            height=pixmap.height,
                            text_layer=text_layer,
                        )
                    )
        except InvalidDocumentError:
            raise
        except Exception as exc:
            raise InvalidDocumentError("PDF failed during page rendering") from exc
        return tuple(rendered)

    @staticmethod
    def _pdf_text_layer(page: pymupdf.Page) -> str | None:
        """Return bounded text only when the embedded layer is useful."""
        try:
            text = page.get_text("text", sort=True).replace("\x00", "").strip()
        except Exception:
            return None
        meaningful = sum(character.isalnum() for character in text)
        if meaningful < _MIN_TEXT_LAYER_CHARACTERS:
            return None
        normalized = unicodedata.normalize("NFKC", text)
        # 保留换行供标签/值关联；限制单页文本，避免异常PDF放大状态。
        return normalized[:200_000]
