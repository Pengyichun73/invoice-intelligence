"""SQLAlchemy object lifecycle queue."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from sqlalchemy import Engine, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from invoice_intelligence.application.errors import WorkflowPersistenceError
from invoice_intelligence.domain.storage import ObjectKind, StoredObjectRecord, StoredObjectStatus
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    IdempotencyRequestRow,
    StoredObjectRow,
)


class SQLAlchemyStoredObjectRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)

    async def register_available(self, record: StoredObjectRecord) -> None:
        await asyncio.to_thread(self._register_available, record)

    async def retain_publication_evidence(
        self, tenant_id: str, records: tuple[StoredObjectRecord, ...],
        reference: dict[str, str], actor_id: str, reason: str,
    ) -> None:
        if not records or not actor_id.strip() or not reason.strip():
            raise ValueError("Publication evidence retention requires audit context")
        await asyncio.to_thread(
            self._retain_publication_evidence, tenant_id, records, reference, actor_id, reason,
        )

    def _retain_publication_evidence(
        self, tenant_id: str, records: tuple[StoredObjectRecord, ...],
        reference: dict[str, str], actor_id: str, reason: str,
    ) -> None:
        now = datetime.now(UTC)
        operation = "publication-retention:" + sha256(tenant_id.encode()).hexdigest()
        request_hash = sha256(json.dumps(
            [(item.object_id, item.checksum, item.revision) for item in records],
            sort_keys=True,
        ).encode()).hexdigest()
        with self._sessions.begin() as session:
            audit_key = reference["checksum"] + ":" + request_hash
            if session.scalar(select(IdempotencyRequestRow.id).where(
                IdempotencyRequestRow.operation == operation,
                IdempotencyRequestRow.idempotency_key == audit_key,
            )):
                return
            changes = []
            for expected in sorted(records, key=lambda item: item.object_id):
                row = session.scalar(select(StoredObjectRow).where(
                    StoredObjectRow.tenant_id == tenant_id,
                    StoredObjectRow.object_id == expected.object_id,
                ).with_for_update())
                if (row is None or expected.tenant_id != tenant_id
                        or row.revision != expected.revision or row.checksum != expected.checksum
                        or row.storage_uri != expected.storage_uri
                        or row.size_bytes != expected.size_bytes
                        or row.object_kind != expected.kind.value
                        or row.media_type != expected.media_type
                        or row.status not in {"available", "delete_pending"}
                        or row.worker_id is not None or row.lease_expires_at is not None
                        or row.delete_after is not None or row.deleted_at is not None):
                    raise WorkflowPersistenceError(
                        "Publication evidence retention snapshot changed"
                    )
                expiry = row.retention_until
                if expiry is not None and expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=UTC)
                if row.status == "delete_pending" and (expiry is None or expiry > now):
                    raise WorkflowPersistenceError(
                        "Publication evidence has an explicit deletion request"
                    )
                changes.append({
                    "object_id": row.object_id, "checksum": row.checksum,
                    "previous_revision": row.revision, "previous_status": row.status,
                    "previous_retention_until": (row.retention_until.isoformat()
                                                 if row.retention_until else None),
                })
                row.status = StoredObjectStatus.AVAILABLE.value
                row.retention_until = datetime.max.replace(tzinfo=UTC)
                row.revision += 1
                row.updated_at = now
                row.next_attempt_at = None
            session.add(IdempotencyRequestRow(
                operation=operation, idempotency_key=audit_key, request_hash=request_hash,
                resource_id=reference["object_id"], status="completed",
                response_json={
                    "version": "publication-evidence-retention-v1", "tenant_id": tenant_id,
                    "actor_id": actor_id, "reason": reason, "reference": reference,
                    "objects": changes,
                }, created_at=now, updated_at=now,
            ))

    async def list_for_document(
        self, tenant_id: str, document_id: str, *, limit: int, created_before: datetime,
    ) -> tuple[StoredObjectRecord, ...]:
        if not 1 <= limit <= 64:
            raise ValueError("Invalid artifact listing bound")

        def read() -> tuple[StoredObjectRecord, ...]:
            with self._sessions() as session:
                rows = session.scalars(select(StoredObjectRow).where(
                    StoredObjectRow.tenant_id == tenant_id,
                    StoredObjectRow.parent_document_id == document_id,
                    StoredObjectRow.object_kind == ObjectKind.DERIVED_TEXT.value,
                    StoredObjectRow.created_at <= created_before,
                ).order_by(StoredObjectRow.created_at.desc()).limit(limit)).all()
                return tuple(self._to_domain(row) for row in rows)

        return await asyncio.to_thread(read)

    async def get(self, tenant_id: str, object_id: str) -> StoredObjectRecord | None:
        def read() -> StoredObjectRecord | None:
            with self._sessions() as session:
                row = session.scalar(select(StoredObjectRow).where(
                    StoredObjectRow.tenant_id == tenant_id,
                    StoredObjectRow.object_id == object_id,
                ))
                return self._to_domain(row) if row is not None else None

        return await asyncio.to_thread(read)

    def _register_available(self, record: StoredObjectRecord) -> None:
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            existing = session.get(StoredObjectRow, record.object_id)
            if existing is not None:
                if (
                    existing.tenant_id != record.tenant_id
                    or existing.storage_uri != record.storage_uri
                    or existing.checksum != record.checksum
                ):
                    raise WorkflowPersistenceError(
                        "Artifact object id is bound to different immutable metadata"
                    )
                return
            session.add(
                StoredObjectRow(
                    object_id=record.object_id,
                    tenant_id=record.tenant_id,
                    parent_document_id=record.parent_document_id,
                    object_kind=record.kind.value,
                    stable_key=record.storage_uri,
                    storage_uri=record.storage_uri,
                    checksum=record.checksum,
                    media_type=record.media_type,
                    size_bytes=record.size_bytes,
                    status=StoredObjectStatus.AVAILABLE.value,
                    revision=1,
                    retention_until=record.retention_until,
                    attempt_count=0,
                    created_at=now,
                    updated_at=now,
                )
            )

    async def claim_deletions(
        self, worker_id: str, limit: int, lease_seconds: int
    ) -> tuple[StoredObjectRecord, ...]:
        return await asyncio.to_thread(self._claim, worker_id, limit, lease_seconds)

    def _claim(
        self, worker_id: str, limit: int, lease_seconds: int
    ) -> tuple[StoredObjectRecord, ...]:
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            session.execute(
                update(StoredObjectRow)
                .where(
                    StoredObjectRow.status == StoredObjectStatus.AVAILABLE.value,
                    StoredObjectRow.retention_until.is_not(None),
                    StoredObjectRow.retention_until <= now,
                )
                .values(
                    status=StoredObjectStatus.DELETE_PENDING.value,
                    revision=StoredObjectRow.revision + 1,
                )
            )
            rows = tuple(
                session.scalars(
                    select(StoredObjectRow)
                    .where(
                        or_(
                            StoredObjectRow.status == StoredObjectStatus.DELETE_PENDING.value,
                            (
                                (StoredObjectRow.status == StoredObjectStatus.DELETING.value)
                                & (StoredObjectRow.lease_expires_at < now)
                            ),
                        ),
                        or_(
                            StoredObjectRow.next_attempt_at.is_(None),
                            StoredObjectRow.next_attempt_at <= now,
                        ),
                    )
                    .order_by(StoredObjectRow.updated_at, StoredObjectRow.object_id)
                    .with_for_update(skip_locked=True)
                    .limit(limit)
                )
            )
            claimed: list[StoredObjectRecord] = []
            for row in rows:
                row.status = StoredObjectStatus.DELETING.value
                row.worker_id = worker_id
                row.lease_expires_at = now + timedelta(seconds=lease_seconds)
                row.attempt_count += 1
                row.revision += 1
                row.updated_at = now
                claimed.append(self._to_domain(row))
            return tuple(claimed)

    async def mark_deleted(self, object_id: str, worker_id: str, revision: int) -> None:
        await asyncio.to_thread(self._complete, object_id, worker_id, revision, True, None, False)

    async def mark_failure(
        self, object_id: str, worker_id: str, revision: int, error_code: str, retryable: bool
    ) -> None:
        await asyncio.to_thread(
            self._complete, object_id, worker_id, revision, False, error_code, retryable
        )

    def _complete(
        self,
        object_id: str,
        worker_id: str,
        revision: int,
        deleted: bool,
        error_code: str | None,
        retryable: bool,
    ) -> None:
        now = datetime.now(UTC)
        values: dict[str, object] = {
            "status": (
                StoredObjectStatus.DELETED.value
                if deleted
                else (
                    StoredObjectStatus.DELETE_PENDING.value
                    if retryable
                    else StoredObjectStatus.FAILED.value
                )
            ),
            "worker_id": None,
            "lease_expires_at": None,
            "updated_at": now,
            "revision": revision + 1,
            "last_error_code": error_code,
            "last_error_at": now if error_code else None,
            "deleted_at": now if deleted else None,
        }
        if retryable:
            values["next_attempt_at"] = now + timedelta(seconds=30)
        with self._sessions.begin() as session:
            result = session.execute(
                update(StoredObjectRow)
                .where(
                    StoredObjectRow.object_id == object_id,
                    StoredObjectRow.worker_id == worker_id,
                    StoredObjectRow.revision == revision,
                    StoredObjectRow.status == StoredObjectStatus.DELETING.value,
                )
                .values(**values)
            )
            if result.rowcount != 1:
                raise WorkflowPersistenceError("Stored object lifecycle claim is stale")

    @staticmethod
    def _to_domain(row: StoredObjectRow) -> StoredObjectRecord:
        return StoredObjectRecord(
            object_id=row.object_id,
            tenant_id=row.tenant_id,
            parent_document_id=row.parent_document_id,
            kind=ObjectKind(row.object_kind),
            storage_uri=row.storage_uri,
            checksum=row.checksum,
            media_type=row.media_type,
            size_bytes=row.size_bytes,
            status=StoredObjectStatus(row.status),
            revision=row.revision,
            retention_until=row.retention_until,
            delete_after=row.delete_after,
        )
