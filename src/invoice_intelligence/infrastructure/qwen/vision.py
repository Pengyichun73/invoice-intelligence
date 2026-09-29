"""Qwen OpenAI-compatible structured vision extraction adapter."""

import base64
import json
import logging
from collections.abc import Sequence
from dataclasses import replace
from io import BytesIO
from typing import Any, TypeVar
from uuid import uuid4

from httpx import RemoteProtocolError
from openai import APIConnectionError
from PIL import Image
from pydantic import BaseModel, ValidationError

from invoice_intelligence.application.errors import (
    VisionExtractionError,
    VisionProviderConfigurationError,
)
from invoice_intelligence.application.ports.prompt_registry import VisionPromptRegistry
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.extraction import (
    ExtractionAnomaly,
    ExtractionResult,
    VisionPromptContext,
)
from invoice_intelligence.infrastructure.qwen.client import (
    QwenRemoteAccessError,
    QwenRemoteClient,
    QwenRemoteError,
    QwenRemoteRequestError,
    QwenRemoteUnavailableError,
)
from invoice_intelligence.infrastructure.qwen.redaction import (
    QwenPayloadGuard,
    QwenPayloadPolicyError,
)
from invoice_intelligence.infrastructure.vision.structured import (
    build_extraction_result,
    build_qwen_response_format,
    build_vision_prompt_set,
    build_vision_response_model,
    compile_prompt_context_sections,
    render_untrusted_prompt_section,
    schema_retry_instruction,
    validation_error_diagnostics,
    vision_error_diagnostics,
)

InvoiceT = TypeVar("InvoiceT")
_LOGGER = logging.getLogger(__name__)
_MAX_SCHEMA_DIAGNOSTICS = 20
_MAX_VISION_INLINE_BYTES = 1_500_000
_RECOVERY_IMAGE_SIZE = (512, 768)


class _StructuredResponseError(Exception):
    """Internal response-contract failure containing only non-sensitive diagnostics."""

    def __init__(self, diagnostics: Sequence[str]) -> None:
        normalized = tuple(diagnostics[:_MAX_SCHEMA_DIAGNOSTICS])
        super().__init__("Qwen structured response validation failed")
        self.diagnostics = normalized


class QwenVisionExtractionProvider:
    """Extract current-image facts through Qwen JSON Schema output."""

    def __init__(
        self,
        *,
        client: QwenRemoteClient,
        payload_guard: QwenPayloadGuard,
        model: str,
        schema_max_retries: int,
        prompt_version: str = "invoice-vision-extraction-v4-field-notes",
        prompt_registry: VisionPromptRegistry | None = None,
    ) -> None:
        if not model.strip():
            raise ValueError("Qwen vision model must not be empty")
        if schema_max_retries < 0:
            raise ValueError("Qwen vision Schema retries must not be negative")
        self._client = client
        self._payload_guard = payload_guard
        self._model = model
        self._schema_max_retries = schema_max_retries
        self._prompt_set = build_vision_prompt_set(prompt_version)
        self._prompt_registry = prompt_registry

    async def extract(
        self,
        images: Sequence[VisionImage],
        output_schema: type[InvoiceT],
        prompt_context: VisionPromptContext,
        document_id: str,
    ) -> ExtractionResult[InvoiceT]:
        """Send transient page images and parse the exact supplied business Schema."""

        trace_id = uuid4().hex
        try:
            self._payload_guard.validate_vision_images(images)
            remote_images = self._prepare_remote_images(images)
            self._payload_guard.validate_vision_images(remote_images)
        except QwenPayloadPolicyError as exc:
            raise VisionProviderConfigurationError(
                str(exc),
                reason_code="vision.qwen.payload_policy",
                trace_id=trace_id,
            ) from exc
        response_model = build_vision_response_model(output_schema)
        response_format = build_qwen_response_format(output_schema)
        prompt_set = (
            await self._prompt_registry.resolve(
                self._prompt_set.prompt_version,
                self._prompt_set,
            )
            if self._prompt_registry is not None
            else self._prompt_set
        )
        user_content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    prompt_set.user_instruction
                ),
            }
        ]
        user_content.extend(self._image_prompt_parts(remote_images))

        user_content.append(
            {
                "type": "text",
                "text": "MANDATORY_BUSINESS_RULES\n" + prompt_set.mandatory_rules,
            }
        )

        prepared_context = self._payload_guard.prepare_vision_prompt_context(
            prompt_context
        )
        for section_name, serialized_examples in compile_prompt_context_sections(
            prepared_context
        ):
            self._payload_guard.validate_redacted_text(
                serialized_examples,
                field_name=section_name,
            )
            user_content.append(
                {
                    "type": "text",
                    "text": (
                        render_untrusted_prompt_section(
                            section_name,
                            serialized_examples,
                        )
                    ),
                }
            )
        max_attempts = self._schema_max_retries + 1
        last_error: _StructuredResponseError | None = None
        recovery_used = False
        for attempt in range(1, max_attempts + 1):
            attempt_content = list(user_content)
            if last_error is not None:
                attempt_content.append(
                    {
                        "type": "text",
                        "text": schema_retry_instruction(
                            last_error.diagnostics,
                            prompt_version=prompt_set.prompt_version,
                        ),
                    }
                )
            try:
                async def request(content: list[dict[str, Any]]) -> Any:
                    return await self._client.create_chat(
                        operation="vision_extraction",
                        model=self._model,
                        messages=(
                            {"role": "system", "content": prompt_set.system},
                            {"role": "user", "content": content},
                        ),
                        response_format=response_format,
                        trace_id=trace_id,
                    )

                try:
                    completion = await request(attempt_content)
                except QwenRemoteUnavailableError as exc:
                    if recovery_used or not self._is_protocol_disconnect(exc):
                        raise
                    try:
                        reduced = self._prepare_recovery_images(images)
                        if all(
                            reduced_image.width == image.width
                            and reduced_image.height == image.height
                            for reduced_image, image in zip(reduced, images, strict=True)
                        ):
                            raise exc
                        self._payload_guard.validate_vision_images(reduced)
                    except QwenPayloadPolicyError as policy_error:
                        raise VisionProviderConfigurationError(
                            str(policy_error),
                            reason_code="vision.qwen.payload_policy",
                            trace_id=trace_id,
                        ) from policy_error
                    recovery_used = True
                    _LOGGER.warning("qwen_vision_recovery_requested", extra={
                        "trace_id": trace_id,
                        "document_id": document_id,
                        "cause_type": "RemoteProtocolError",
                        "original_image_bytes": sum(len(image.content) for image in images),
                        "remote_image_bytes": sum(len(image.content) for image in reduced),
                        "remote_max_width": max(image.width for image in reduced),
                        "remote_max_height": max(image.height for image in reduced),
                    })
                    image_end = 1 + 2 * len(remote_images)
                    replacement = self._image_prompt_parts(reduced)
                    user_content[1:image_end] = replacement
                    attempt_content[1:image_end] = replacement
                    remote_images = reduced
                    completion = await request(attempt_content)
            except QwenRemoteError as exc:
                reason_code = self._remote_reason_code(exc)
                _LOGGER.warning(
                    "qwen_vision_request_failed",
                    extra={
                        "provider": "qwen",
                        "trace_id": trace_id,
                        "operation": "vision_extraction",
                        "model": self._model,
                        "outcome": reason_code,
                        "error_type": type(exc).__name__,
                        "document_id": document_id,
                    },
                )
                raise VisionExtractionError(
                    "Qwen vision extraction request failed",
                    reason_code=reason_code,
                    trace_id=trace_id,
                ) from exc
            try:
                result = self._parse_completion(
                    completion,
                    response_model,
                    remote_images,
                    document_id,
                )
                if recovery_used:
                    return self._restore_recovery_evidence(result, images, remote_images)
                return result
            except _StructuredResponseError as exc:
                last_error = exc
                exhausted = attempt >= max_attempts
                _LOGGER.warning(
                    "qwen_vision_schema_validation",
                    extra={
                        "provider": "qwen",
                        "trace_id": trace_id,
                        "operation": "vision_extraction",
                        "model": self._model,
                        "outcome": "exhausted" if exhausted else "retry",
                        "attempt": attempt,
                        "max_attempts": max_attempts,
                        "schema_diagnostics": list(exc.diagnostics),
                    },
                )
                if exhausted:
                    raise VisionExtractionError(
                        "Qwen structured output exhausted the Schema retry budget",
                        reason_code="vision.qwen.schema_retry_exhausted",
                        trace_id=trace_id,
                    ) from exc
        raise VisionExtractionError(
            "Qwen structured output exhausted the Schema retry budget",
            reason_code="vision.qwen.schema_retry_exhausted",
            trace_id=trace_id,
        )

    @staticmethod
    def _prepare_remote_images(images: Sequence[VisionImage]) -> tuple[VisionImage, ...]:
        def inline_size(items: Sequence[VisionImage]) -> int:
            return sum(
                len(f"data:{image.mime_type};base64,")
                + 4 * ((len(image.content) + 2) // 3)
                for image in items
            )

        original = tuple(images)
        if inline_size(original) <= _MAX_VISION_INLINE_BYTES:
            return original
        try:
            sources = []
            for image in original:
                with Image.open(BytesIO(image.content)) as source:
                    sources.append(source.convert("RGB"))
            for quality in (95, 90, 85):
                encoded = []
                for image, source in zip(original, sources, strict=True):
                    output = BytesIO()
                    source.save(output, format="JPEG", quality=quality,
                                subsampling=0, optimize=True)
                    encoded.append(VisionImage(
                        content=output.getvalue(), mime_type="image/jpeg",
                        page_number=image.page_number, width=image.width,
                        height=image.height,
                    ))
                if inline_size(encoded) <= _MAX_VISION_INLINE_BYTES:
                    return tuple(encoded)
        except (OSError, ValueError) as exc:
            raise QwenPayloadPolicyError("Qwen vision image cannot be encoded") from exc
        raise QwenPayloadPolicyError("Qwen vision payload exceeds the gateway size budget")

    @staticmethod
    def _image_prompt_parts(images: Sequence[VisionImage]) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        for image in images:
            encoded = base64.b64encode(image.content).decode("ascii")
            parts.extend((
                {"type": "text", "text": f"Document page {image.page_number}"},
                {"type": "image_url", "image_url": {
                    "url": f"data:{image.mime_type};base64,{encoded}",
                }},
            ))
        return parts

    @staticmethod
    def _is_protocol_disconnect(error: QwenRemoteUnavailableError) -> bool:
        connection_error = error.__cause__
        return (
            isinstance(connection_error, APIConnectionError)
            and isinstance(connection_error.__cause__, RemoteProtocolError)
        )

    @staticmethod
    def _prepare_recovery_images(images: Sequence[VisionImage]) -> tuple[VisionImage, ...]:
        reduced = []
        try:
            for image in images:
                with Image.open(BytesIO(image.content)) as source:
                    copy = source.convert("RGB")
                copy.thumbnail(_RECOVERY_IMAGE_SIZE, Image.Resampling.LANCZOS)
                output = BytesIO()
                copy.save(output, format="JPEG", quality=95,
                          subsampling=0, optimize=True)
                reduced.append(VisionImage(
                    content=output.getvalue(), mime_type="image/jpeg",
                    page_number=image.page_number, width=copy.width,
                    height=copy.height,
                ))
        except (OSError, ValueError) as exc:
            raise QwenPayloadPolicyError("Qwen recovery image cannot be encoded") from exc
        return tuple(reduced)

    @staticmethod
    def _restore_recovery_evidence(
        result: ExtractionResult[InvoiceT],
        original: Sequence[VisionImage],
        reduced: Sequence[VisionImage],
    ) -> ExtractionResult[InvoiceT]:
        dimensions = {
            image.page_number: (image.width, image.height, remote.width, remote.height)
            for image, remote in zip(original, reduced, strict=True)
        }
        bindings = []
        for evidence in result.field_binding_evidence:
            box = evidence.bounding_box
            observations = tuple(
                replace(item, distance=None)
                for item in evidence.context_observations
            )
            if box is None:
                bindings.append(replace(evidence, context_observations=observations))
                continue
            width, height, remote_width, remote_height = dimensions[evidence.page_number]
            if box[2] > remote_width or box[3] > remote_height:
                bindings.append(replace(
                    evidence, bounding_box=None, context_observations=observations,
                ))
                continue
            scaled = (
                round(box[0] * width / remote_width),
                round(box[1] * height / remote_height),
                round(box[2] * width / remote_width),
                round(box[3] * height / remote_height),
            )
            bindings.append(replace(
                evidence,
                bounding_box=scaled if scaled[2] > scaled[0]
                and scaled[3] > scaled[1] else None,
                context_observations=observations,
            ))
        review_paths = tuple(dict.fromkeys(
            evidence.field_path for evidence in result.field_evidence
        ))
        review_anomalies = tuple(
            ExtractionAnomaly(
                "vision_remote_downscaled",
                "远端视觉请求降采样恢复，需对照原件人工审核",
                field_path,
                None,
            )
            for field_path in review_paths or (None,)
        )
        return replace(
            result,
            field_binding_evidence=tuple(bindings),
            anomalies=(*result.anomalies, *review_anomalies),
        )

    @staticmethod
    def _remote_reason_code(error: QwenRemoteError) -> str:
        if isinstance(error, QwenRemoteAccessError):
            return "vision.qwen.access_denied"
        if isinstance(error, QwenRemoteRequestError):
            return "vision.qwen.request_rejected"
        if isinstance(error, QwenRemoteUnavailableError):
            return "vision.qwen.unavailable"
        return "vision.qwen.remote_error"

    @staticmethod
    def _parse_completion(
        completion: object,
        response_model: type[BaseModel],
        images: Sequence[VisionImage],
        document_id: str,
    ) -> ExtractionResult[InvoiceT]:
        choices = getattr(completion, "choices", None)
        content: str | None = None
        if choices:
            message = getattr(choices[0], "message", None)
            content = getattr(message, "content", None)
        if not isinstance(content, str) or not content.strip():
            raise _StructuredResponseError(("content:missing",))
        try:
            payload = json.loads(content)
        except (TypeError, ValueError) as exc:
            raise _StructuredResponseError(("content:invalid_json",)) from exc
        try:
            parsed = response_model.model_validate(payload)
        except ValidationError as exc:
            raise _StructuredResponseError(validation_error_diagnostics(exc)) from exc
        try:
            return build_extraction_result(
                parsed,
                images,
                document_id=document_id,
                provider_name="Qwen",
            )
        except VisionExtractionError as exc:
            raise _StructuredResponseError(vision_error_diagnostics(exc)) from exc
