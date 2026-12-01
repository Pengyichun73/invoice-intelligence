"""只保存最终输出，复用现有对象存储及 PostgreSQL 生命周期。"""

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from invoice_intelligence.application.ports.file_storage import FileStorage
from invoice_intelligence.application.ports.model_response_artifacts import (
    ModelResponseArtifactReference,
)
from invoice_intelligence.application.ports.stored_objects import StoredObjectRepository
from invoice_intelligence.domain.storage import (
    ObjectKind,
    StorageWriteRequest,
    StoredObjectRecord,
    StoredObjectStatus,
)


class ModelResponseArtifactService:
    def __init__(
        self, storage: FileStorage, repository: StoredObjectRepository, retention_days: int,
    ) -> None:
        if retention_days <= 0:
            raise ValueError("Model response retention must be positive")
        self._storage = storage
        self._repository = repository
        self._retention_days = retention_days

    async def store_response(
        self, *, tenant_id: str, source_type: str, source_id: str,
        run_id: str | None, batch_id: str | None, trace_id: str | None,
        response_key: str, operation: str, provider: str, model: str,
        content: str | None, usage: Mapping[str, object] | None, request_id: str | None,
        execution_id: str | None = None, call_number: int = 0, attempt_number: int = 1,
    ) -> ModelResponseArtifactReference:
        if not tenant_id or not source_type or not source_id or not response_key:
            raise ValueError("Model response requires trusted scope")
        if content is not None and (
            not isinstance(content, str) or len(content) > 8 * 1024 * 1024
            or re.search(r"data:[^\s,]{0,128};base64,|[A-Za-z0-9+/]{1024,}={0,2}", content)
        ):
            raise ValueError("Model response content exceeds retention policy")
        counts = {
            key: value for key in (
                "prompt_tokens", "completion_tokens", "input_tokens", "output_tokens",
                "total_tokens",
            ) if type(value := (usage or {}).get(key)) is int and value >= 0
        }
        payload = {
            "schema_version": "model-response-v1", "tenant_id": tenant_id,
            "source_type": source_type, "source_id": source_id, "run_id": run_id,
            "batch_id": batch_id, "trace_id": trace_id, "operation": operation,
            "provider": provider, "model": model, "request_id": request_id,
            "content": content, "usage": counts,
            "execution_id": execution_id, "call_number": call_number,
            "attempt_number": attempt_number,
        }
        encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True,
                             separators=(",", ":")).encode("utf-8")
        if len(encoded) > 8 * 1024 * 1024:
            raise ValueError("Model response artifact exceeds bounds")
        checksum = sha256(encoded).hexdigest()
        object_id = str(uuid5(NAMESPACE_URL, f"model-response-v1:{tenant_id}:{response_key}"))
        metadata = await self._storage.save_object(StorageWriteRequest(
            object_id=object_id, tenant_id=tenant_id, kind=ObjectKind.DERIVED_TEXT,
            content=encoded, media_type="application/json", checksum=checksum,
            producer_version="model-response-v1",
        ))
        if metadata.checksum != checksum or metadata.size_bytes != len(encoded):
            raise ValueError("Model response storage checksum mismatch")
        await self._repository.register_available(StoredObjectRecord(
            object_id=object_id, tenant_id=tenant_id, parent_document_id=None,
            kind=ObjectKind.DERIVED_TEXT, storage_uri=metadata.storage_uri,
            checksum=checksum, media_type="application/json", size_bytes=len(encoded),
            status=StoredObjectStatus.AVAILABLE, revision=1,
            retention_until=datetime.now(UTC) + timedelta(days=self._retention_days),
        ))
        return ModelResponseArtifactReference(object_id, checksum)
