"""Qwen OpenAI-compatible structured vision extraction adapter."""

import base64
import json
import logging
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import date
from io import BytesIO
from typing import Any, TypeVar, cast, get_args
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
from invoice_intelligence.application.services.extraction_binding_context import (
    bound_vision_prompt_version,
)
from invoice_intelligence.application.services.model_observability import vision_request_identity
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
    QwenRequestBudget,
)
from invoice_intelligence.infrastructure.qwen.redaction import (
    QwenPayloadGuard,
    QwenPayloadPolicyError,
)
from invoice_intelligence.infrastructure.vision.structured import (
    KEYED_EVIDENCE_PROMPT_VERSION,
    REGION_REREAD_RULES,
    PromptDataSection,
    build_extraction_result,
    build_qwen_response_format,
    build_vision_prompt_set,
    build_vision_response_model,
    compile_prompt_context_sections,
    load_vision_response_json,
    normalize_evidence_payload,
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
        prompt_version: str = "invoice-vision-extraction-v4-date-only",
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

        context_provider = getattr(self._client, "diagnostic_context", None)
        diagnostic_scope = context_provider() if callable(context_provider) else {}
        if not isinstance(diagnostic_scope, dict):
            diagnostic_scope = {}
        trace_id = diagnostic_scope.get("trace_id") or uuid4().hex
        try:
            self._payload_guard.validate_vision_images(images)
            remote_images = self._prepare_remote_images(images)
            self._payload_guard.validate_vision_images(remote_images)
        except QwenPayloadPolicyError as exc:
            raise VisionProviderConfigurationError(
                str(exc),
                reason_code="vision.input.payload_policy",
                trace_id=trace_id,
            ) from exc
        fixed_prompt_set = build_vision_prompt_set(
            bound_vision_prompt_version(self._prompt_set.prompt_version),
        )
        prompt_set = (
            await self._prompt_registry.resolve(
                fixed_prompt_set.prompt_version,
                fixed_prompt_set,
            )
            if self._prompt_registry is not None
            else fixed_prompt_set
        )
        keyed = prompt_set.prompt_version == KEYED_EVIDENCE_PROMPT_VERSION
        response_model = build_vision_response_model(output_schema, keyed_evidence=keyed)
        response_format = build_qwen_response_format(output_schema, keyed_evidence=keyed)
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
        sections = compile_prompt_context_sections(prepared_context)
        if any(name is PromptDataSection.CURRENT_REGION_HINT for name, _ in sections):
            user_content.append({
                "type": "text",
                "text": "REGION_REREAD_RULES\nVERSION=current-region-v1\n"
                + REGION_REREAD_RULES,
            })
        for section_name, serialized_examples in sections:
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
        request_budget = QwenRequestBudget(
            identity=vision_request_identity(document_id, output_schema, prompt_context),
        )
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
                        request_budget=request_budget,
                    )

                try:
                    completion = await request(attempt_content)
                except QwenRemoteUnavailableError as exc:
                    if (
                        recovery_used or request_budget.remaining == 0
                        or getattr(self._client, "provider_name", "qwen") == "local_codex"
                        or not self._is_protocol_disconnect(exc)
                    ):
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
                            reason_code="vision.input.payload_policy",
                            trace_id=trace_id,
                        ) from policy_error
                    recovery_used = True
                    _LOGGER.warning("qwen_vision_recovery_requested", extra={
                        **diagnostic_scope,
                        "trace_id": trace_id,
                        "document_id": document_id,
                        "request_attempts": request_budget.used,
                        "request_limit": request_budget.limit,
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
                        **diagnostic_scope,
                        "provider": getattr(self._client, "provider_name", "qwen"),
                        "trace_id": trace_id,
                        "operation": "vision_extraction",
                        "model": self._model,
                        "outcome": reason_code,
                        "error_type": type(exc).__name__,
                        "document_id": document_id,
                        "request_attempts": request_budget.used,
                        "request_limit": request_budget.limit,
                        "image_count": len(remote_images),
                        "image_dimensions": tuple(
                            (image.width, image.height) for image in remote_images
                        ),
                        "image_byte_lengths": tuple(
                            len(image.content) for image in remote_images
                        ),
                        "response_format_type": response_format.get("type"),
                        "response_schema_bytes": len(json.dumps(response_format)),
                        "prompt_section_count": len(user_content) - 2 * len(remote_images) - 2,
                    },
                )
                raise VisionExtractionError(
                    "Vision extraction request failed",
                    reason_code=reason_code,
                    trace_id=trace_id,
                ) from exc
            try:
                result: ExtractionResult[InvoiceT] = self._parse_completion(
                    completion,
                    response_model,
                    cast(type[BaseModel], output_schema),
                    remote_images,
                    document_id,
                )
                _LOGGER.info("vision_response_validated", extra={
                    **diagnostic_scope,
                    "provider": getattr(self._client, "provider_name", "qwen"),
                    "model": self._model,
                    "failure_stage": "response_validation",
                    "response_contract_valid": True,
                    "trace_id": trace_id,
                    "document_id": document_id,
                    "request_attempts": request_budget.used,
                    "request_limit": request_budget.limit,
                    "schema_attempt": attempt,
                    "recovery_used": recovery_used,
                })
                if recovery_used:
                    return self._restore_recovery_evidence(result, images, remote_images)
                return result
            except _StructuredResponseError as exc:
                last_error = exc
                exhausted = attempt >= max_attempts or request_budget.remaining == 0
                _LOGGER.warning(
                    "vision_response_validation_failed",
                    extra={
                        **diagnostic_scope,
                        "provider": getattr(self._client, "provider_name", "qwen"),
                        "trace_id": trace_id,
                        "operation": "vision_extraction",
                        "model": self._model,
                        "outcome": "exhausted" if exhausted else "retry",
                        "attempt": attempt,
                        "max_attempts": max_attempts,
                        "request_attempts": request_budget.used,
                        "request_limit": request_budget.limit,
                        "schema_diagnostics": list(exc.diagnostics),
                        "failure_stage": "structured_response_validation",
                        "retry_exhausted": exhausted,
                        "response_contract_valid": False,
                    },
                )
                if exhausted:
                    raise VisionExtractionError(
                        "Vision response failed contract validation",
                        reason_code="vision.response.contract_invalid",
                        trace_id=trace_id,
                    ) from exc
        raise VisionExtractionError(
            "Vision response failed contract validation",
            reason_code="vision.response.contract_invalid",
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
                for image, converted in zip(original, sources, strict=True):
                    output = BytesIO()
                    converted.save(output, format="JPEG", quality=quality,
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
            return "vision.remote.access_denied"
        if isinstance(error, QwenRemoteRequestError):
            return "vision.remote.request_rejected"
        if isinstance(error, QwenRemoteUnavailableError):
            return "vision.remote.unavailable"
        return "vision.remote.error"

    @staticmethod
    def _parse_completion(
        completion: object,
        response_model: type[BaseModel],
        output_schema: type[BaseModel],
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
            payload = normalize_evidence_payload(load_vision_response_json(content))
        except (TypeError, ValueError) as exc:
            raise _StructuredResponseError(("content:invalid_json",)) from exc
        try:
            parsed = response_model.model_validate(payload)
        except ValidationError as exc:
            sanitized = _sanitize_qwen_type_errors(payload, exc, output_schema)
            if sanitized is None:
                raise _StructuredResponseError(validation_error_diagnostics(exc)) from exc
            try:
                parsed = response_model.model_validate(sanitized)
            except ValidationError as remaining:
                raise _StructuredResponseError(
                    validation_error_diagnostics(remaining)
                ) from remaining
        try:
            return build_extraction_result(
                parsed,
                images,
                document_id=document_id,
                provider_name="Qwen",
            )
        except VisionExtractionError as exc:
            raise _StructuredResponseError(vision_error_diagnostics(exc)) from exc


def _sanitize_qwen_type_errors(
    payload: object, error: ValidationError, output_schema: type[BaseModel],
) -> dict[str, Any] | None:
    """降级不可信的辅助内容；无法确定的业务字段留空并交由人工审核。"""
    if not isinstance(payload, dict):
        return None
    sanitized = deepcopy(payload)
    invoice = sanitized.get("invoice")
    evidence = sanitized.get("evidence")
    bindings = sanitized.get("field_binding_evidence")
    if (
        not isinstance(invoice, dict)
        or not isinstance(evidence, list)
        or not isinstance(bindings, list)
    ):
        return None
    downgraded_fields: set[str] = set()
    auxiliary_fields: set[str] = set()
    for issue in error.errors():
        location = issue["loc"]
        kind = issue["type"]
        if len(location) == 2 and location[0] == "invoice":
            field = location[1]
            if not isinstance(field, str):
                return None
            schema_field = output_schema.model_fields.get(field)
            if schema_field is None or type(None) not in get_args(schema_field.annotation):
                return None
            if kind == "string_type" and str in get_args(schema_field.annotation):
                pass
            elif date in get_args(schema_field.annotation) and kind in {
                "date_from_datetime_inexact", "date_from_datetime_parsing", "date_parsing",
            }:
                pass
            else:
                return None
            invoice[field] = None
            downgraded_fields.add(field)
        elif (
            len(location) == 4 and location[0] == "evidence"
            and location[2] == "candidate_values" and kind == "string_type"
        ):
            index = location[1]
            if (
                not isinstance(index, int) or index >= len(evidence)
                or not isinstance(evidence[index], dict)
            ):
                return None
            values = evidence[index].get("candidate_values")
            if not isinstance(values, list):
                return None
            evidence[index]["candidate_values"] = [
                value for value in values if isinstance(value, str) or type(value) in (int, float)
            ]
            evidence[index]["ambiguous"] = True
            if not evidence[index]["candidate_values"]:
                evidence[index]["readability"] = "unreadable"
                field = evidence[index].get("field_path")
                if isinstance(field, str):
                    invoice_field = field.removeprefix("invoice.")
                    if invoice_field in output_schema.model_fields:
                        invoice[invoice_field] = None
                        downgraded_fields.add(invoice_field)
        elif (
            len(location) == 4 and location[0] == "evidence"
            and location[2] == "validation_signals" and kind == "string_type"
        ):
            index = location[1]
            if (
                not isinstance(index, int) or index >= len(evidence)
                or not isinstance(evidence[index], dict)
            ):
                return None
            signals = evidence[index].get("validation_signals")
            if not isinstance(signals, list):
                return None
            evidence[index]["validation_signals"] = [
                value for value in signals if isinstance(value, str)
            ]
            evidence[index]["ambiguous"] = True
            field = evidence[index].get("field_path")
            normalized_field = field.removeprefix("invoice.") if isinstance(field, str) else None
            if normalized_field in output_schema.model_fields:
                auxiliary_fields.add(normalized_field)
        elif (
            len(location) == 4 and location[0] == "field_binding_evidence"
            and location[2] == "nearby_text" and kind == "string_type"
        ):
            index = location[1]
            if (
                not isinstance(index, int) or index >= len(bindings)
                or not isinstance(bindings[index], dict)
            ):
                return None
            values = bindings[index].get("nearby_text")
            if not isinstance(values, list):
                return None
            bindings[index]["nearby_text"] = [
                value for value in values if isinstance(value, str) or type(value) in (int, float)
            ]
        elif (
            len(location) == 3 and location[0] == "field_binding_evidence"
            and location[2] == "nearby_text" and kind == "too_long"
        ):
            index = location[1]
            if (
                not isinstance(index, int) or index >= len(bindings)
                or not isinstance(bindings[index], dict)
                or not isinstance(bindings[index].get("nearby_text"), list)
            ):
                return None
            bindings[index]["nearby_text"] = []
            bindings[index]["observed_value_type"] = None
        elif (
            len(location) >= 4 and location[0] == "field_binding_evidence"
            and location[2] == "context_observations"
        ):
            index = location[1]
            if (
                not isinstance(index, int) or index >= len(bindings)
                or not isinstance(bindings[index], dict)
            ):
                return None
            bindings[index]["context_observations"] = []
        else:
            return None
    for item in evidence:
        if not isinstance(item, dict):
            return None
        evidence_field = item.get("field_path")
        if (isinstance(evidence_field, str)
                and evidence_field.removeprefix("invoice.") in downgraded_fields):
            item["ambiguous"] = True
    if downgraded_fields or auxiliary_fields:
        anomalies = sanitized.get("anomalies")
        if not isinstance(anomalies, list):
            return None
        anomalies.extend({
            "code": "vision_provider_type_mismatch",
            "message": "模型输出类型无效，字段需人工核对",
            "field_path": field,
            "page_number": None,
        } for field in sorted(downgraded_fields))
        anomalies.extend({
            "code": "vision_provider_auxiliary_evidence_invalid",
            "message": "模型辅助证据类型无效，字段需人工核对",
            "field_path": field,
            "page_number": None,
        } for field in sorted(auxiliary_fields))
    return sanitized
