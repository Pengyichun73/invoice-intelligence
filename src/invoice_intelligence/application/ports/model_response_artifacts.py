"""最终模型响应的受控留存边界。"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ModelResponseArtifactReference:
    object_id: str
    checksum: str


class ModelResponseArtifactStore(Protocol):
    async def store_response(
        self, *, tenant_id: str, source_type: str, source_id: str,
        run_id: str | None, batch_id: str | None, trace_id: str | None,
        response_key: str, operation: str, provider: str, model: str,
        content: str | None, usage: Mapping[str, object] | None, request_id: str | None,
        execution_id: str | None = None, call_number: int = 0, attempt_number: int = 1,
    ) -> ModelResponseArtifactReference: ...
