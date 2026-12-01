"""PostgreSQL source of truth for authorized gold annotation facts."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import Engine, and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from invoice_intelligence.application.errors import (
    ResourceConflictError,
    ResourceNotFoundError,
)
from invoice_intelligence.application.ports.memory_gold import (
    GoldAnnotationFact,
    GoldCaseFact,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    DocumentRow,
    MemoryGoldAnnotationRow,
    MemoryGoldCaseRow,
)


class SQLAlchemyMemoryGoldRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)

    async def list_sources(
        self, tenant_id: str, offset: int, limit: int,
        run_id: str | None, document_id: str | None,
        created_from: datetime | None, created_to: datetime | None,
        gold_status: str | None = None, template_group: str | None = None,
    ) -> tuple[list[dict[str, object]], bool]:
        return await asyncio.to_thread(
            self._list_sources_sync, tenant_id, offset, limit,
            run_id, document_id, created_from, created_to, gold_status, template_group,
        )

    async def list_frozen_groups(self, tenant_id: str) -> list[dict[str, object]]:
        return await asyncio.to_thread(self._list_frozen_groups_sync, tenant_id)

    def _list_frozen_groups_sync(self, tenant_id: str) -> list[dict[str, object]]:
        with self._sessions() as session:
            rows = session.execute(
                select(MemoryGoldCaseRow.template_group, func.count())
                .join(DocumentRow, DocumentRow.document_id == MemoryGoldCaseRow.document_id)
                .where(MemoryGoldCaseRow.tenant_id == tenant_id,
                       MemoryGoldCaseRow.status == "frozen",
                       DocumentRow.tenant_id == tenant_id,
                       DocumentRow.storage_status == "available")
                .group_by(MemoryGoldCaseRow.template_group)
                .order_by(MemoryGoldCaseRow.template_group)
            ).all()
            return [{"template_group": name, "count": count} for name, count in rows]

    def _list_sources_sync(
        self, tenant_id: str, offset: int, limit: int,
        run_id: str | None, document_id: str | None,
        created_from: datetime | None, created_to: datetime | None,
        gold_status: str | None, template_group: str | None,
    ) -> tuple[list[dict[str, object]], bool]:
        from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
            ExtractionRunRow,
        )

        with self._sessions() as session:
            query = (
                select(ExtractionRunRow, DocumentRow, MemoryGoldCaseRow)
                .select_from(DocumentRow)
                .outerjoin(ExtractionRunRow, and_(
                    ExtractionRunRow.document_id == DocumentRow.document_id,
                    ExtractionRunRow.tenant_id == tenant_id,
                ))
                .outerjoin(
                    MemoryGoldCaseRow,
                    and_(MemoryGoldCaseRow.document_id == DocumentRow.document_id,
                         MemoryGoldCaseRow.tenant_id == tenant_id),
                )
                .where(or_(ExtractionRunRow.run_id.is_not(None),
                           MemoryGoldCaseRow.document_id.is_not(None)),
                       DocumentRow.tenant_id == tenant_id,
                       DocumentRow.storage_status == "available")
            )
            if run_id:
                query = query.where(ExtractionRunRow.run_id == run_id)
            if document_id:
                query = query.where(DocumentRow.document_id == document_id)
            if gold_status == "frozen":
                query = query.where(MemoryGoldCaseRow.status == "frozen")
            if template_group:
                query = query.where(MemoryGoldCaseRow.template_group == template_group)
            if created_from:
                query = query.where(func.coalesce(
                    ExtractionRunRow.created_at, DocumentRow.created_at,
                ) >= created_from)
            if created_to:
                query = query.where(func.coalesce(
                    ExtractionRunRow.created_at, DocumentRow.created_at,
                ) < created_to)
            rows = session.execute(query.order_by(
                func.coalesce(ExtractionRunRow.created_at, DocumentRow.created_at).desc(),
                DocumentRow.document_id.desc(),
                ExtractionRunRow.run_id.desc(),
            ).offset(offset).limit(limit + 1)).all()
            return ([{
                "run_id": run.run_id if run else None, "document_id": document.document_id,
                "created_at": run.created_at if run else document.created_at,
                "run_status": run.status if run else "not_extracted",
                "gold_status": case.status if case else "unannotated",
                "template_group": case.template_group if case else None,
                "annotation_count": (
                    len(self._annotations(session, tenant_id, document.document_id))
                    if case else 0
                ),
            } for run, document, case in rows[:limit]], len(rows) > limit)

    async def get_case(self, tenant_id: str, document_id: str) -> GoldCaseFact | None:
        return await asyncio.to_thread(self._get_case_sync, tenant_id, document_id)

    async def add_annotation(
        self, tenant_id: str, document_id: str, document_checksum: str,
        template_group: str, versions: dict[str, str], actor_id: str,
        object_ref: str, checksum: str,
    ) -> GoldCaseFact:
        return await asyncio.to_thread(
            self._add_sync, tenant_id, document_id, document_checksum,
            template_group, versions, actor_id, object_ref, checksum,
        )

    async def add_draft_revision(
        self, tenant_id: str, source_document_id: str, annotation_checksums: tuple[str, ...],
        document_id: str, document_checksum: str, template_group: str,
        versions: dict[str, str], actor_id: str, object_ref: str, checksum: str,
    ) -> GoldCaseFact:
        if source_document_id == document_id or len(annotation_checksums) not in {1, 2}:
            raise ResourceConflictError("Gold revision source snapshot is invalid")
        return await asyncio.to_thread(
            self._add_sync, tenant_id, document_id, document_checksum,
            template_group, versions, actor_id, object_ref, checksum,
            (source_document_id, annotation_checksums),
        )

    async def freeze(
        self, tenant_id: str, document_id: str,
        expected_checksums: tuple[str] | tuple[str, str],
        adjudicator_id: str, field_choices: dict[str, str],
        gold_ref: str, gold_checksum: str,
    ) -> GoldCaseFact:
        return await asyncio.to_thread(
            self._freeze_sync, tenant_id, document_id, expected_checksums,
            adjudicator_id, field_choices, gold_ref, gold_checksum,
        )

    def _get_case_sync(self, tenant_id: str, document_id: str) -> GoldCaseFact | None:
        with self._sessions() as session:
            row = session.scalar(select(MemoryGoldCaseRow).where(
                MemoryGoldCaseRow.tenant_id == tenant_id,
                MemoryGoldCaseRow.document_id == document_id,
            ))
            return self._to_fact(session, row) if row is not None else None

    def _add_sync(
        self, tenant_id: str, document_id: str, document_checksum: str,
        template_group: str, versions: dict[str, str], actor_id: str,
        object_ref: str, checksum: str,
        revision_source: tuple[str, tuple[str, ...]] | None = None,
    ) -> GoldCaseFact:
        try:
            with self._sessions.begin() as session:
                if revision_source is not None:
                    source_id, expected = revision_source
                    source_document = session.scalar(select(DocumentRow).where(
                        DocumentRow.tenant_id == tenant_id,
                        DocumentRow.document_id == source_id,
                    ).with_for_update())
                    source = session.scalar(select(MemoryGoldCaseRow).where(
                        MemoryGoldCaseRow.tenant_id == tenant_id,
                        MemoryGoldCaseRow.document_id == source_id,
                    ).with_for_update())
                    if source_document is None or source is None:
                        raise ResourceNotFoundError("Gold revision source was not found")
                    if source.status != "open":
                        raise ResourceConflictError("Gold revision source is frozen")
                    if (source_document.storage_status != "available"
                            or source_document.checksum != document_checksum
                            or source.document_checksum != document_checksum
                            or source.versions_json != versions
                            or tuple(a.checksum for a in self._annotations(
                                session, tenant_id, source_id,
                            ))
                            != expected):
                        raise ResourceConflictError("Gold revision source snapshot changed")
                document = session.scalar(select(DocumentRow).where(
                    DocumentRow.tenant_id == tenant_id,
                    DocumentRow.document_id == document_id,
                ).with_for_update())
                if document is None:
                    raise ResourceNotFoundError("Document was not found")
                if document.checksum != document_checksum:
                    raise ResourceConflictError("Source document checksum changed")
                if document.storage_status != "available":
                    raise ResourceConflictError("Gold original is unavailable")
                row = session.scalar(select(MemoryGoldCaseRow).where(
                    MemoryGoldCaseRow.tenant_id == tenant_id,
                    MemoryGoldCaseRow.document_id == document_id,
                ).with_for_update())
                if row is None:
                    row = MemoryGoldCaseRow(
                        tenant_id=tenant_id, document_id=document_id,
                        document_checksum=document_checksum, template_group=template_group,
                        versions_json=dict(versions), status="open", gold_ref=None,
                        gold_checksum=None, adjudicator_id=None,
                        field_choices_json=None,
                        created_at=datetime.now(UTC), frozen_at=None,
                    )
                    session.add(row)
                    session.flush()
                annotations = self._annotations(session, tenant_id, document_id)
                previous = next((item for item in annotations if item.actor_id == actor_id), None)
                if (revision_source is not None and previous is not None
                        and previous.checksum == checksum and row.versions_json == versions
                        and row.template_group == template_group
                        and row.document_checksum == document_checksum):
                    return self._to_fact(session, row)
                if row.status != "open" or row.template_group != template_group or (
                    row.versions_json != versions or row.document_checksum != document_checksum
                ):
                    raise ResourceConflictError("Gold case binding is fixed")
                if previous is not None:
                    if previous.checksum != checksum:
                        raise ResourceConflictError(
                            "Annotator already submitted different evidence"
                        )
                    return self._to_fact(session, row)
                if len(annotations) >= 2:
                    raise ResourceConflictError("Gold case already has two annotators")
                session.add(MemoryGoldAnnotationRow(
                    annotation_id=str(uuid4()), tenant_id=tenant_id,
                    document_id=document_id, slot="first" if not annotations else "second",
                    actor_id=actor_id, object_ref=object_ref, checksum=checksum,
                    created_at=datetime.now(UTC),
                ))
                session.flush()
                return self._to_fact(session, row)
        except IntegrityError as exc:
            raise ResourceConflictError("Concurrent annotation changed the case") from exc

    def _freeze_sync(
        self, tenant_id: str, document_id: str,
        expected_checksums: tuple[str] | tuple[str, str],
        adjudicator_id: str, field_choices: dict[str, str],
        gold_ref: str, gold_checksum: str,
    ) -> GoldCaseFact:
        with self._sessions.begin() as session:
            row = session.scalar(select(MemoryGoldCaseRow).where(
                MemoryGoldCaseRow.tenant_id == tenant_id,
                MemoryGoldCaseRow.document_id == document_id,
            ).with_for_update())
            if row is None:
                raise ResourceNotFoundError("Gold case was not found")
            annotations = self._annotations(session, tenant_id, document_id)
            if row.status != "open" or len(annotations) not in {1, 2} or (
                tuple(item.checksum for item in annotations) != expected_checksums
            ):
                raise ResourceConflictError("Gold case changed before freeze")
            row.status = "frozen"
            row.gold_ref = gold_ref
            row.gold_checksum = gold_checksum
            row.adjudicator_id = adjudicator_id
            row.field_choices_json = dict(field_choices)
            row.frozen_at = datetime.now(UTC)
            session.flush()
            return self._to_fact(session, row)

    @staticmethod
    def _annotations(
        session: Session, tenant_id: str, document_id: str
    ) -> tuple[MemoryGoldAnnotationRow, ...]:
        return tuple(session.scalars(select(MemoryGoldAnnotationRow).where(
            MemoryGoldAnnotationRow.tenant_id == tenant_id,
            MemoryGoldAnnotationRow.document_id == document_id,
        ).order_by(MemoryGoldAnnotationRow.slot)))

    @classmethod
    def _to_fact(cls, session: Session, row: MemoryGoldCaseRow) -> GoldCaseFact:
        return GoldCaseFact(
            document_id=row.document_id, document_checksum=row.document_checksum,
            template_group=row.template_group, versions=dict(row.versions_json),
            status=row.status, annotations=tuple(
                GoldAnnotationFact(
                    actor_id=item.actor_id, slot=item.slot,
                    object_ref=item.object_ref, checksum=item.checksum,
                    created_at=item.created_at,
                )
                for item in cls._annotations(session, row.tenant_id, row.document_id)
            ),
            gold_ref=row.gold_ref, gold_checksum=row.gold_checksum,
            adjudicator_id=row.adjudicator_id,
            field_choices=(dict(row.field_choices_json)
                           if row.field_choices_json is not None else None),
            frozen_at=row.frozen_at,
        )
