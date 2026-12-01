"""PostgreSQL-owned object lifecycle boundary."""

from datetime import datetime
from typing import Protocol

from invoice_intelligence.domain.storage import StoredObjectRecord


class StoredObjectRepository(Protocol):
    async def get(self, tenant_id: str, object_id: str) -> StoredObjectRecord | None: ...

    async def list_for_document(
        self, tenant_id: str, document_id: str, *, limit: int, created_before: datetime,
    ) -> tuple[StoredObjectRecord, ...]: ...

    async def register_available(self, record: StoredObjectRecord) -> None: ...

    async def retain_publication_evidence(
        self, tenant_id: str, records: tuple[StoredObjectRecord, ...],
        reference: dict[str, str], actor_id: str, reason: str,
    ) -> None: ...

    async def claim_deletions(
        self, worker_id: str, limit: int, lease_seconds: int
    ) -> tuple[StoredObjectRecord, ...]: ...

    async def mark_deleted(self, object_id: str, worker_id: str, revision: int) -> None: ...

    async def mark_failure(
        self,
        object_id: str,
        worker_id: str,
        revision: int,
        error_code: str,
        retryable: bool,
    ) -> None: ...
