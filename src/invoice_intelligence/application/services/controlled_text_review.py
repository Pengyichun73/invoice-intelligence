"""同一 Run 的文本复核只领取一次；不确定的发送结果保守降级。"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.business_persistence import (
    IdempotencyRepository,
    IdempotencyStatus,
)
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.workflow import ExtractionStateCodec
from invoice_intelligence.application.services.document_artifacts import (
    evaluation_extraction_payload,
)
from invoice_intelligence.application.services.text_review_observation import note_text_review
from invoice_intelligence.domain.extraction import ExtractionAnomaly, ExtractionResult
from invoice_intelligence.domain.temporal import CALENDAR_DAY_POLICY_VERSION
from invoice_intelligence.domain.value_normalization import NORMALIZATION_VERSION

POLICY_VERSION = "controlled-text-review-v2"


class ControlledTextReviewService:
    def __init__(
        self,
        repository: IdempotencyRepository,
        codec: ExtractionStateCodec,
        documents: DocumentReferenceRepository,
    ) -> None:
        self._repository = repository
        self._codec = codec
        self._documents = documents

    async def execute[InvoiceT](
        self,
        *,
        tenant_id: str,
        run_id: str,
        document_id: str,
        checksum: str,
        baseline: ExtractionResult[InvoiceT],
        output_schema: type[InvoiceT],
        policy_snapshot: dict[str, object],
        execute: Callable[[], Awaitable[ExtractionResult[InvoiceT]]],
    ) -> ExtractionResult[InvoiceT]:
        document = await self._documents.get_document(document_id, tenant_id)
        if (
            document is None
            or document.checksum != checksum
            or document.storage_status != "available"
            or document.retention_until is not None
            and document.retention_until <= datetime.now(UTC)
        ):
            raise ResourceConflictError("Text review source unavailable")
        operation = "text-review:" + sha256(tenant_id.encode()).hexdigest()
        key = sha256(run_id.encode()).hexdigest()
        snapshot = {
            "version": POLICY_VERSION,
            "calendar_day_policy": CALENDAR_DAY_POLICY_VERSION,
            "normalization": NORMALIZATION_VERSION,
            "tenant_id": tenant_id,
            "run_id": run_id,
            "document_id": document_id,
            "checksum": checksum,
            "policy": policy_snapshot,
            "baseline": evaluation_extraction_payload(self._codec, baseline),
        }
        request_hash = sha256(
            json.dumps(
                snapshot, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode()
        ).hexdigest()
        existing = await self._repository.get_idempotency(operation, key)
        owner = str(uuid4())
        record = existing or await self._repository.claim_idempotency(
            operation,
            key,
            request_hash,
            owner,
        )
        if record.request_hash != request_hash:
            raise ResourceConflictError("Text review input snapshot changed")
        if record.status is IdempotencyStatus.COMPLETED and record.response_payload is not None:
            restored = self._codec.load(record.response_payload, output_schema)
            note_text_review("saved_review_reused")
            return replace(restored, raw_ocr_observations=baseline.raw_ocr_observations)
        if existing is not None or record.resource_id != owner:
            note_text_review("previous_execution_unconfirmed")
            return replace(
                baseline,
                anomalies=(
                    *baseline.anomalies,
                    ExtractionAnomaly(
                        "text_review.execution_unconfirmed",
                        "复核执行结果未确认，保留基线并等待人工核对。",
                        None,
                        None,
                    ),
                ),
            )
        # 发送前登记身份；即使进程在保存响应前崩溃，也不自动再次发送。
        result = await execute()
        result = replace(
            result,
            current_evidence_reviews=tuple(
                replace(
                    review,
                    input_snapshot_checksum=request_hash,
                    normalization_version=NORMALIZATION_VERSION,
                    trigger_reason=("field_summary_review" if not review.version.endswith("v1")
                                    else "current_candidates_unresolved"),
                )
                for review in result.current_evidence_reviews
            ),
        )
        await self._repository.complete_idempotency(
            operation,
            key,
            request_hash,
            self._codec.dump(result),
        )
        return result
