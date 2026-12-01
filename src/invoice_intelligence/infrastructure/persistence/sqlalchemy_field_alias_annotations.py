"""Tenant-scoped alias annotation facts and bounded suggestion queue."""

import asyncio
from datetime import UTC, datetime, timedelta
from secrets import token_hex
from typing import Any

from sqlalchemy import Engine, and_, or_, select
from sqlalchemy.orm import Session, sessionmaker

from invoice_intelligence.application.errors import ResourceConflictError, ResourceNotFoundError
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    DocumentRow,
    ExtractionRunRow,
    FieldAliasAnnotationRow,
    FieldAliasCandidateRow,
    FieldAliasSuggestionJobRow,
)


class SQLAlchemyFieldAliasAnnotationRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
        self._postgres = engine.dialect.name == "postgresql"

    async def has_promoted_annotation(self, tenant_id: str, catalog_version: str) -> bool:
        return await asyncio.to_thread(self._has_promoted_annotation, tenant_id, catalog_version)

    def _has_promoted_annotation(self, tenant_id: str, catalog_version: str) -> bool:
        with self._sessions() as session:
            return (
                session.scalar(
                    select(FieldAliasAnnotationRow.annotation_id)
                    .join(
                        FieldAliasCandidateRow,
                        FieldAliasCandidateRow.candidate_id == FieldAliasAnnotationRow.candidate_id,
                    )
                    .where(
                        FieldAliasAnnotationRow.tenant_id == tenant_id,
                        FieldAliasCandidateRow.tenant_id == tenant_id,
                        FieldAliasCandidateRow.status == "approved",
                        FieldAliasCandidateRow.promoted_catalog_version == catalog_version,
                    )
                    .limit(1)
                )
                is not None
            )

    async def sources(
        self, tenant_id: str, offset: int, limit: int
    ) -> tuple[list[dict[str, Any]], bool]:
        return await asyncio.to_thread(self._sources, tenant_id, offset, limit)

    def _sources(
        self, tenant_id: str, offset: int, limit: int
    ) -> tuple[list[dict[str, Any]], bool]:
        with self._sessions() as session:
            rows = session.execute(
                select(ExtractionRunRow, DocumentRow.mime_type)
                .join(
                    DocumentRow,
                    and_(
                        DocumentRow.document_id == ExtractionRunRow.document_id,
                        DocumentRow.tenant_id == ExtractionRunRow.tenant_id,
                        DocumentRow.storage_status == "available",
                    ),
                )
                .where(ExtractionRunRow.tenant_id == tenant_id)
                .order_by(ExtractionRunRow.created_at.desc(), ExtractionRunRow.run_id.desc())
                .offset(offset)
                .limit(limit + 1)
            ).all()
            return (
                [
                    {
                        "run_id": run.run_id,
                        "document_id": run.document_id,
                        "status": run.status,
                        "created_at": run.created_at,
                        "mime_type": mime,
                    }
                    for run, mime in rows[:limit]
                ],
                len(rows) > limit,
            )

    async def save_annotation(self, values: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._save_annotation, values)

    def _save_annotation(self, values: dict[str, Any]) -> dict[str, Any]:
        with self._sessions.begin() as session:
            row = session.get(FieldAliasAnnotationRow, values["annotation_id"])
            if row is None:
                row = FieldAliasAnnotationRow(**values)
                session.add(row)
                session.flush()
            elif row.tenant_id != values["tenant_id"]:
                raise ResourceNotFoundError("Annotation was not found")
            elif any(
                getattr(row, key) != values[key]
                for key in (
                    "run_id",
                    "document_id",
                    "page_number",
                    "observed_label",
                    "canonical_field_path",
                    "reviewer_id",
                    "reason",
                    "document_checksum",
                )
            ):
                raise ResourceConflictError("Annotation identity was reused with different content")
            return self._annotation(row)

    async def annotations(self, tenant_id: str, run_id: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._annotations, tenant_id, run_id)

    async def annotation(self, tenant_id: str, run_id: str, annotation_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._annotation_sync, tenant_id, run_id, annotation_id)

    def _annotation_sync(self, tenant_id: str, run_id: str, annotation_id: str) -> dict[str, Any]:
        with self._sessions() as session:
            row = session.scalar(
                select(FieldAliasAnnotationRow).where(
                    FieldAliasAnnotationRow.tenant_id == tenant_id,
                    FieldAliasAnnotationRow.run_id == run_id,
                    FieldAliasAnnotationRow.annotation_id == annotation_id,
                )
            )
            if row is None:
                raise ResourceNotFoundError("Annotation was not found")
            return self._annotation(row)

    def _annotations(self, tenant_id: str, run_id: str) -> list[dict[str, Any]]:
        with self._sessions() as session:
            rows = session.scalars(
                select(FieldAliasAnnotationRow)
                .where(
                    FieldAliasAnnotationRow.tenant_id == tenant_id,
                    FieldAliasAnnotationRow.run_id == run_id,
                )
                .order_by(FieldAliasAnnotationRow.created_at.desc())
                .limit(100)
            ).all()
            return [self._annotation(row) for row in rows]

    @staticmethod
    def _annotation(row: FieldAliasAnnotationRow) -> dict[str, Any]:
        return {
            key: getattr(row, key)
            for key in (
                "annotation_id",
                "run_id",
                "document_id",
                "page_number",
                "box_json",
                "observed_label",
                "canonical_field_path",
                "reason",
                "reviewer_id",
                "candidate_id",
                "created_at",
            )
        }

    async def enqueue(self, values: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._enqueue, values)

    def _enqueue(self, values: dict[str, Any]) -> dict[str, Any]:
        with self._sessions.begin() as session:
            row = session.get(FieldAliasSuggestionJobRow, values["job_id"])
            if row is None:
                row = FieldAliasSuggestionJobRow(**values)
                session.add(row)
                session.flush()
            elif row.tenant_id != values["tenant_id"]:
                raise ResourceNotFoundError("Suggestion job was not found")
            elif row.status == "failed":
                row.status = "pending"
                row.failure_code = None
                row.attempt_count = 0
                row.updated_at = datetime.now(UTC)
            return self._job(row)

    async def get_job(self, tenant_id: str, job_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._get_job, tenant_id, job_id)

    def _get_job(self, tenant_id: str, job_id: str) -> dict[str, Any]:
        with self._sessions() as session:
            row = session.scalar(
                select(FieldAliasSuggestionJobRow).where(
                    FieldAliasSuggestionJobRow.job_id == job_id,
                    FieldAliasSuggestionJobRow.tenant_id == tenant_id,
                )
            )
            if row is None:
                raise ResourceNotFoundError("Suggestion job was not found")
            return self._job(row)

    async def claim(self) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._claim)

    def _claim(self) -> dict[str, Any] | None:
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            exhausted = session.scalars(
                select(FieldAliasSuggestionJobRow)
                .where(
                    FieldAliasSuggestionJobRow.status == "processing",
                    FieldAliasSuggestionJobRow.lease_expires_at <= now,
                    FieldAliasSuggestionJobRow.attempt_count >= 3,
                )
                .with_for_update(skip_locked=self._postgres)
            ).all()
            for item in exhausted:
                item.status = "failed"
                item.failure_code = "suggestion.lease_exhausted"
                item.lease_token = item.lease_expires_at = None
                item.updated_at = now
            query = (
                select(FieldAliasSuggestionJobRow)
                .where(
                    or_(
                        FieldAliasSuggestionJobRow.status == "pending",
                        and_(
                            FieldAliasSuggestionJobRow.status == "processing",
                            FieldAliasSuggestionJobRow.lease_expires_at <= now,
                        ),
                    ),
                    FieldAliasSuggestionJobRow.attempt_count < 3,
                )
                .order_by(FieldAliasSuggestionJobRow.created_at)
                .limit(1)
            )
            if self._postgres:
                query = query.with_for_update(skip_locked=True)
            row = session.scalar(query)
            if row is None:
                return None
            row.status = "processing"
            row.attempt_count += 1
            row.lease_token = token_hex(32)
            row.lease_expires_at = now + timedelta(minutes=10)
            row.updated_at = now
            session.flush()
            return self._job(row)

    async def finish(
        self, job: dict[str, Any], suggestions: list[dict[str, Any]], model_version: str
    ) -> None:
        await asyncio.to_thread(self._finish, job, suggestions, model_version)

    def _finish(
        self, job: dict[str, Any], suggestions: list[dict[str, Any]], model_version: str
    ) -> None:
        with self._sessions.begin() as session:
            row = session.scalar(
                select(FieldAliasSuggestionJobRow)
                .where(
                    FieldAliasSuggestionJobRow.job_id == job["job_id"],
                    FieldAliasSuggestionJobRow.tenant_id == job["tenant_id"],
                    FieldAliasSuggestionJobRow.status == "processing",
                    FieldAliasSuggestionJobRow.lease_token == job["lease_token"],
                    FieldAliasSuggestionJobRow.lease_expires_at > datetime.now(UTC),
                )
                .with_for_update()
            )
            if row is None:
                return
            row.suggestions_json = suggestions
            row.model_version = model_version
            row.status = "completed"
            row.lease_token = row.lease_expires_at = None
            row.updated_at = datetime.now(UTC)

    async def fail(self, job: dict[str, Any], code: str) -> None:
        await asyncio.to_thread(self._fail, job, code)

    def _fail(self, job: dict[str, Any], code: str) -> None:
        with self._sessions.begin() as session:
            row = session.scalar(
                select(FieldAliasSuggestionJobRow)
                .where(
                    FieldAliasSuggestionJobRow.job_id == job["job_id"],
                    FieldAliasSuggestionJobRow.tenant_id == job["tenant_id"],
                    FieldAliasSuggestionJobRow.status == "processing",
                    FieldAliasSuggestionJobRow.lease_token == job["lease_token"],
                )
                .with_for_update()
            )
            if row is None:
                return
            row.status = "failed" if row.attempt_count >= 3 else "pending"
            row.failure_code = code[:128]
            row.lease_token = row.lease_expires_at = None
            row.updated_at = datetime.now(UTC)

    @staticmethod
    def _job(row: FieldAliasSuggestionJobRow) -> dict[str, Any]:
        return {
            key: getattr(row, key)
            for key in (
                "job_id",
                "tenant_id",
                "run_id",
                "document_id",
                "status",
                "suggestions_json",
                "model_version",
                "failure_code",
                "attempt_count",
                "lease_token",
                "created_at",
                "updated_at",
            )
        }
