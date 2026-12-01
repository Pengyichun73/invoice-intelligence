"""Structured Qwen layout proposals; no invoice field values are requested."""

import base64
import json
import logging
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from invoice_intelligence.application.ports.invoice_segmentation import InvoiceBoundaryProposalError
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.invoice_batch import InvoiceGroup, InvoiceRegion, validate_groups
from invoice_intelligence.infrastructure.qwen.client import QwenRemoteClient
from invoice_intelligence.infrastructure.qwen.redaction import QwenPayloadGuard

_LOGGER = logging.getLogger(__name__)


class _Region(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_number: int = Field(ge=1)
    left: float = Field(ge=0, le=1)
    top: float = Field(ge=0, le=1)
    right: float = Field(ge=0, le=1)
    bottom: float = Field(ge=0, le=1)


class _Group(BaseModel):
    model_config = ConfigDict(extra="forbid")
    regions: list[_Region] = Field(max_length=20)
    uncertain: bool


class _Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    groups: list[_Group] = Field(max_length=100)
    uncertain: bool


class QwenInvoiceSegmentationProvider:
    def __init__(self, client: QwenRemoteClient, guard: QwenPayloadGuard, model: str) -> None:
        self._client = client
        self._guard = guard
        self._model = model

    async def detect(
        self, images: tuple[VisionImage, ...]
    ) -> tuple[tuple[InvoiceGroup, ...], bool]:
        self._guard.validate_vision_images(images)
        content: list[dict] = [
            {
                "type": "text",
                "text": (
                    "Identify every distinct invoice, including multiple invoices on one page "
                    "and invoices continuing across pages. Return only page numbers, normalized "
                    "rectangles and grouping. Do not return invoice values, OCR text or names. "
                    "Cover each page. Mark uncertain whenever an invoice boundary or cross-page "
                    "grouping is not unambiguous. Never infer an invoice from historical data."
                ),
            }
        ]
        for image in images:
            encoded_image = base64.b64encode(image.content).decode("ascii")
            content.extend(
                (
                    {"type": "text", "text": f"Page {image.page_number}"},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{image.mime_type};base64,{encoded_image}"
                        },
                    },
                )
            )
        trace_id = uuid4().hex
        schema = _Proposal.model_json_schema()
        response = await self._client.create_chat(
            operation="invoice_segmentation",
            model=self._model,
            messages=(
                {
                    "role": "system",
                    "content": (
                        "Return exactly one JSON object matching the following schema. "
                        "The root object must contain groups and uncertain. Each group must "
                        "contain regions and uncertain. Each region must contain page_number, "
                        "left, top, right and bottom. Do not return a root array, a JSON-encoded "
                        "string, Markdown, explanations or invoice field values. Coordinates "
                        "are normalized to [0, 1], not pixels; left < right and top < bottom. "
                        "Regions must not overlap and must cover every supplied page. "
                        "Group regions together only when they belong to the same invoice. "
                        "Set uncertain to true when layout cannot be established reliably. "
                        "Schema: " + json.dumps(schema, separators=(",", ":"))
                    ),
                },
                {"role": "user", "content": content},
            ),
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "invoice_layout",
                    "strict": True,
                    "schema": schema,
                },
            },
            trace_id=trace_id,
        )
        choices = getattr(response, "choices", None)
        raw = getattr(getattr(choices[0], "message", None), "content", None) if choices else None
        if not isinstance(raw, str):
            raise InvoiceBoundaryProposalError("boundary_content_missing")
        try:
            proposal = _Proposal.model_validate_json(raw)
        except ValidationError as exc:
            _LOGGER.warning(
                "Invoice boundary response failed validation",
                extra={
                    "trace_id": trace_id,
                    "operation": "invoice_segmentation",
                    "failure_stage": "structured_response_validation",
                    "error_code": "boundary_schema_invalid",
                    "validation_errors": [
                        {"path": list(error["loc"]), "type": error["type"]}
                        for error in exc.errors(include_input=False, include_url=False)[:8]
                    ],
                },
            )
            raise InvoiceBoundaryProposalError("boundary_schema_invalid") from None
        try:
            groups = tuple(
                InvoiceGroup(
                    tuple(InvoiceRegion(**region.model_dump()) for region in group.regions)
                )
                for group in proposal.groups
            )
            validate_groups(groups, len(images))
        except ValueError:
            raise InvoiceBoundaryProposalError("boundary_geometry_invalid") from None
        return groups, proposal.uncertain or any(group.uncertain for group in proposal.groups)
