"""OpenAI Responses API structured vision extraction adapter."""

import base64
import logging
import time
from collections.abc import Sequence
from typing import Any, Literal, TypeVar
from uuid import uuid4

from openai import APIConnectionError, APIStatusError, AsyncOpenAI, OpenAIError
from pydantic import BaseModel, ValidationError

from invoice_intelligence.application.errors import VisionExtractionError
from invoice_intelligence.application.ports.prompt_registry import VisionPromptRegistry
from invoice_intelligence.application.services.extraction_binding_context import (
    bound_vision_prompt_version,
)
from invoice_intelligence.application.services.model_observability import (
    ModelCallRecorder,
    vision_request_identity,
)
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.extraction import ExtractionResult, VisionPromptContext
from invoice_intelligence.infrastructure.remote.safety import (
    RemoteCallSafety,
    RemoteCircuitOpenError,
)
from invoice_intelligence.infrastructure.vision.structured import (
    KEYED_EVIDENCE_PROMPT_VERSION,
    REGION_REREAD_RULES,
    PromptDataSection,
    build_extraction_result,
    build_vision_prompt_set,
    build_vision_response_model,
    compile_prompt_context_sections,
    load_vision_response_json,
    render_untrusted_prompt_section,
    schema_retry_instruction,
    validation_error_diagnostics,
    vision_error_diagnostics,
)

InvoiceT = TypeVar("InvoiceT")
_LOGGER = logging.getLogger(__name__)
_MAX_SCHEMA_DIAGNOSTICS = 20


class _StructuredResponseError(Exception):
    """Internal response-contract failure containing only safe diagnostics."""

    def __init__(self, diagnostics: Sequence[str]) -> None:
        normalized = tuple(diagnostics[:_MAX_SCHEMA_DIAGNOSTICS])
        super().__init__("OpenAI structured response validation failed")
        self.diagnostics = normalized


class OpenAIVisionExtractionProvider:
    """Use official Responses Structured Outputs with a supplied Pydantic schema."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: float,
        max_retries: int,
        schema_max_retries: int,
        image_detail: Literal["auto", "high", "low", "original"],
        max_concurrency: int,
        requests_per_minute: int,
        circuit_failure_threshold: int,
        circuit_recovery_seconds: float,
        prompt_version: str = "invoice-vision-extraction-v4-date-only",
        prompt_registry: VisionPromptRegistry | None = None,
        model_calls: ModelCallRecorder | None = None,
    ) -> None:
        if schema_max_retries < 0:
            raise ValueError("OpenAI vision Schema retries must not be negative")
        if max_retries < 0:
            raise ValueError("OpenAI vision retries must not be negative")
        self._model = model
        self._image_detail = image_detail
        self._schema_max_retries = schema_max_retries
        self._max_retries = max_retries
        self._prompt_set = build_vision_prompt_set(prompt_version)
        self._prompt_registry = prompt_registry
        self._model_calls = model_calls
        self._client = AsyncOpenAI(
            api_key=api_key,
            timeout=timeout_seconds,
            max_retries=0,
        )
        self._remote_safety = RemoteCallSafety(
            max_concurrency=max_concurrency,
            requests_per_minute=requests_per_minute,
            circuit_failure_threshold=circuit_failure_threshold,
            circuit_recovery_seconds=circuit_recovery_seconds,
        )

    async def extract(
        self,
        images: Sequence[VisionImage],
        output_schema: type[InvoiceT],
        prompt_context: VisionPromptContext,
        document_id: str,
    ) -> ExtractionResult[InvoiceT]:
        """Parse one or more images into the exact caller-supplied schema."""

        if not images:
            raise VisionExtractionError("At least one vision image is required")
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
        response_model = build_vision_response_model(
            output_schema,
            keyed_evidence=prompt_set.prompt_version == KEYED_EVIDENCE_PROMPT_VERSION,
        )
        image_content: list[dict[str, Any]] = []
        for image in images:
            if image.mime_type not in {"image/jpeg", "image/png", "image/webp"}:
                raise VisionExtractionError("Provider received an unsupported image MIME type")
            encoded = base64.b64encode(image.content).decode("ascii")
            image_content.append(
                {
                    "type": "input_text",
                    "text": f"Document page {image.page_number}",
                }
            )
            image_content.append(
                {
                    "type": "input_image",
                    "image_url": f"data:{image.mime_type};base64,{encoded}",
                    "detail": self._image_detail,
                }
            )

        sections = compile_prompt_context_sections(prompt_context)
        context_content = [
            {
                "type": "input_text",
                "text": render_untrusted_prompt_section(section_name, payload),
            }
            for section_name, payload in sections
        ]
        user_content: list[dict[str, Any]] = [
            {"type": "input_text", "text": prompt_set.user_instruction},
            *image_content,
            {
                "type": "input_text",
                "text": "MANDATORY_BUSINESS_RULES\n" + prompt_set.mandatory_rules,
            },
            *context_content,
        ]
        if any(name is PromptDataSection.CURRENT_REGION_HINT for name, _ in sections):
            user_content.append({
                "type": "input_text",
                "text": "REGION_REREAD_RULES\nVERSION=current-region-v1\n"
                + REGION_REREAD_RULES,
            })
        diagnostic_scope = self._model_calls.diagnostic_context() if self._model_calls else {}
        trace_id = diagnostic_scope.get("trace_id") or uuid4().hex
        call_number = self._model_calls.begin_call() if self._model_calls else 0
        max_attempts = self._schema_max_retries + self._max_retries + 1
        identity = vision_request_identity(document_id, output_schema, prompt_context)
        schema_failures = 0
        transport_failures = 0
        last_error: _StructuredResponseError | None = None
        for attempt in range(1, max_attempts + 1):
            started_at = time.monotonic()
            attempt_content = list(user_content)
            if last_error is not None:
                attempt_content.append(
                    {
                        "type": "input_text",
                        "text": schema_retry_instruction(
                            last_error.diagnostics,
                            prompt_version=prompt_set.prompt_version,
                        ),
                    }
                )
            request_input: Any = [
                {
                    "role": "system",
                    "content": [{"type": "input_text", "text": prompt_set.system}],
                },
                {"role": "user", "content": attempt_content},
            ]
            try:
                async with self._remote_safety.call(
                    provider="openai",
                    operation="vision_extraction",
                    model=self._model,
                ):
                    if self._model_calls is not None:
                        reserved = await self._model_calls.reserve_request(
                            identity, provider="openai", model_version=self._model,
                        )
                        if reserved is None:
                            raise VisionExtractionError(
                                "OpenAI durable request budget exhausted",
                                reason_code="vision.remote.request_budget_exhausted",
                                trace_id=trace_id,
                            )
                    response = await self._client.responses.parse(
                        model=self._model,
                        input=request_input,
                        text_format=response_model,
                        store=False,
                    )
            except RemoteCircuitOpenError as exc:
                self._record_call(call_number, "circuit_open", started_at)
                raise VisionExtractionError(
                    "OpenAI vision extraction is temporarily unavailable",
                    reason_code="vision.remote.circuit_open",
                    trace_id=trace_id,
                ) from exc
            except ValidationError as exc:
                self._record_call(call_number, "schema_error", started_at)
                last_error = _StructuredResponseError(
                    validation_error_diagnostics(exc)
                )
            except OpenAIError as exc:
                self._record_call(call_number, "remote_error", started_at)
                transport_failures += 1
                transient = isinstance(exc, APIConnectionError) or (
                    isinstance(exc, APIStatusError)
                    and (exc.status_code in {408, 429} or exc.status_code >= 500)
                )
                if (transient and transport_failures <= self._max_retries
                        and attempt < max_attempts):
                    continue
                raise VisionExtractionError(
                    "OpenAI vision extraction request failed",
                    reason_code="vision.remote.error",
                    trace_id=trace_id,
                ) from exc
            else:
                if self._model_calls is not None:
                    usage = getattr(response, "usage", None)
                    await self._model_calls.retain_response(
                        operation="vision_extraction", provider="openai", model=self._model,
                        content=getattr(response, "output_text", None),
                        usage={
                            "input_tokens": getattr(usage, "input_tokens", None),
                            "output_tokens": getattr(usage, "output_tokens", None),
                        },
                        request_id=getattr(response, "_request_id", None),
                        call_number=call_number, attempt_number=attempt, trace_id=trace_id,
                    )
                try:
                    raw_text = getattr(response, "output_text", None)
                    if isinstance(raw_text, str) and raw_text.strip():
                        try:
                            load_vision_response_json(raw_text)
                        except ValueError as exc:
                            raise _StructuredResponseError(("content:invalid_json",)) from exc
                    result: ExtractionResult[InvoiceT] = self._parse_response(
                        response.output_parsed,
                        images,
                        document_id,
                    )
                    self._record_call(call_number, "success", started_at, response)
                    return result
                except _StructuredResponseError as exc:
                    self._record_call(call_number, "schema_error", started_at, response)
                    last_error = exc

            if last_error is None:
                raise RuntimeError("OpenAI Schema retry state was not initialized")
            schema_failures += 1
            exhausted = attempt >= max_attempts or schema_failures > self._schema_max_retries
            _LOGGER.warning(
                "vision_response_validation_failed",
                extra={
                    **diagnostic_scope,
                    "provider": "openai",
                    "trace_id": trace_id,
                    "operation": "vision_extraction",
                    "model": self._model,
                    "outcome": "exhausted" if exhausted else "retry",
                    "attempt": attempt,
                    "max_attempts": max_attempts,
                    "schema_diagnostics": list(last_error.diagnostics),
                    "failure_stage": "structured_response_validation",
                    "retry_exhausted": exhausted,
                    "response_contract_valid": False,
                },
            )
            if exhausted:
                raise VisionExtractionError(
                    "OpenAI structured output exhausted the Schema retry budget",
                    reason_code="vision.response.contract_invalid",
                    trace_id=trace_id,
                ) from last_error
        raise VisionExtractionError(
            "OpenAI structured output exhausted the Schema retry budget",
            reason_code="vision.response.contract_invalid",
            trace_id=trace_id,
        )

    def _record_call(
        self, call_number: int, outcome: str, started_at: float,
        response: object | None = None,
    ) -> None:
        if self._model_calls is None:
            return
        usage = getattr(response, "usage", None)
        self._model_calls.record(
            call_number=call_number, operation="vision_extraction", provider="openai",
            model_version=self._model, outcome=outcome,
            latency_ms=round((time.monotonic() - started_at) * 1000, 2),
            input_tokens=getattr(usage, "input_tokens", None),
            output_tokens=getattr(usage, "output_tokens", None),
        )

    @staticmethod
    def _parse_response(
        parsed: BaseModel | None,
        images: Sequence[VisionImage],
        document_id: str,
    ) -> ExtractionResult[InvoiceT]:
        if parsed is None:
            raise _StructuredResponseError(("content:missing",))
        try:
            return build_extraction_result(
                parsed,
                images,
                document_id=document_id,
                provider_name="OpenAI",
            )
        except VisionExtractionError as exc:
            raise _StructuredResponseError(vision_error_diagnostics(exc)) from exc
