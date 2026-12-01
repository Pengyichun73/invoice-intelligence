"""PostgreSQL fact store for bounded, tenant-scoped model call events."""

import asyncio
from datetime import datetime

from sqlalchemy import Engine, case, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from invoice_intelligence.application.ports.model_observability import (
    ModelCallEvent,
    ModelDecisionEvent,
    ModelHumanDecisionLink,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ModelCallEventRow,
    ModelDecisionEventRow,
    ModelHumanDecisionLinkRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_publication_budget import (
    budget_for_run,
    budget_status,
    publication_counter,
    register_budget,
)


class SQLAlchemyModelCallRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)

    async def publication_budget_for_run(
        self, tenant_id: str, run_id: str
    ) -> dict[str, object] | None:
        def read() -> dict[str, object] | None:
            with self._sessions() as session:
                return budget_for_run(session, tenant_id, run_id)

        return await asyncio.to_thread(read)

    async def register_publication_budget(
        self,
        tenant_id: str,
        run_id: str,
        publication_id: str,
        phase: str,
        limit: int,
        *,
        previous_run_id: str | None = None,
        retry_authorization: dict[str, object] | None = None,
    ) -> None:
        def register() -> None:
            with self._sessions.begin() as session:
                register_budget(
                    session,
                    tenant_id,
                    run_id,
                    publication_id,
                    phase,
                    limit,
                    previous_run_id=previous_run_id,
                    retry_authorization=retry_authorization,
                )

        await asyncio.to_thread(register)

    async def publication_budget_status(
        self, tenant_id: str, publication_id: str
    ) -> dict[str, object] | None:
        def read() -> dict[str, object] | None:
            with self._sessions() as session:
                return budget_status(session, tenant_id, publication_id)

        return await asyncio.to_thread(read)

    async def reserve_request(
        self,
        event: ModelCallEvent,
        *,
        limit: int | None,
    ) -> int | None:
        if (
            limit is not None
            and (type(limit) is not int or limit < 1)
            or event.operation != "request_budget"
        ):
            raise ValueError("Invalid remote request reservation")
        return await asyncio.to_thread(self._reserve_sync, event, limit)

    def _reserve_sync(self, event: ModelCallEvent, limit: int | None) -> int | None:
        with self._sessions.begin() as session:
            if session.get_bind().dialect.name != "postgresql":
                raise ValueError("Durable request budget requires PostgreSQL")
            return self._reserve_in_session(session, event, limit)

    def _reserve_in_session(
        self,
        session: Session,
        event: ModelCallEvent,
        limit: int | None,
    ) -> int | None:
        group, enforce_total_limit = publication_counter(session, event.tenant_id, event.run_id)
        total = dict(group.response_json or {}) if group is not None else {}
        if group is not None and enforce_total_limit and total["reserved"] >= total["limit"]:
            return None
        # 固定顺序：发布累计锁 → 逻辑请求锁，避免两个验收阶段交叉死锁。
        if session.get_bind().dialect.name == "postgresql":
            lock_id = int(event.event_id[:16], 16)
            if lock_id >= 2**63:
                lock_id -= 2**64
            session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})
        row = session.get(ModelCallEventRow, event.event_id)
        if row is not None:
            if row.tenant_id != event.tenant_id or row.operation != "request_budget":
                raise ValueError("Request reservation scope mismatch")
            if limit is not None and row.attempt_number >= limit:
                return None
            if group is not None:
                group.response_json = {**total, "reserved": total["reserved"] + 1}
            row.attempt_number += 1
            row.occurred_at = event.occurred_at
            return row.attempt_number
        payload = vars_for_event(event)
        if group is not None:
            group.response_json = {**total, "reserved": total["reserved"] + 1}
        payload["attempt_number"] = 1
        session.add(ModelCallEventRow(**payload))
        return 1

    async def save_events(self, events: tuple[ModelCallEvent, ...]) -> None:
        if events:
            await asyncio.to_thread(self._save_sync, events)

    def _save_sync(self, events: tuple[ModelCallEvent, ...]) -> None:
        with self._sessions.begin() as session:
            for event in events:
                statement = insert(ModelCallEventRow).values(**vars_for_event(event))
                session.execute(statement.on_conflict_do_nothing(index_elements=["event_id"]))

    async def save_decisions(self, events: tuple[ModelDecisionEvent, ...]) -> None:
        if events:
            await asyncio.to_thread(self._save_decisions_sync, events)

    def _save_decisions_sync(self, events: tuple[ModelDecisionEvent, ...]) -> None:
        with self._sessions.begin() as session:
            for event in events:
                payload = vars_for_event(event)
                payload["blocker_codes"] = list(event.blocker_codes)
                statement = insert(ModelDecisionEventRow).values(**payload)
                session.execute(statement.on_conflict_do_nothing(index_elements=["event_id"]))

    async def link_human_decision(
        self,
        tenant_id: str,
        *,
        operation: str,
        proposal_id: str,
        run_id: str | None,
        batch_id: str | None,
        source_id: str | None,
        fact_type: str,
        fact_id: str,
        outcome: str,
        revision: int | None,
        decided_at: datetime,
    ) -> bool:
        return await asyncio.to_thread(
            self._link_human_sync,
            tenant_id,
            operation,
            proposal_id,
            run_id,
            batch_id,
            source_id,
            fact_type,
            fact_id,
            outcome,
            revision,
            decided_at,
        )

    def _link_human_sync(
        self,
        tenant_id: str,
        operation: str,
        proposal_id: str,
        run_id: str | None,
        batch_id: str | None,
        source_id: str | None,
        fact_type: str,
        fact_id: str,
        outcome: str,
        revision: int | None,
        decided_at: datetime,
    ) -> bool:
        with self._sessions.begin() as session:
            query = select(ModelDecisionEventRow).where(
                ModelDecisionEventRow.tenant_id == tenant_id,
                ModelDecisionEventRow.operation == operation,
                ModelDecisionEventRow.proposal_id == proposal_id,
            )
            if run_id is not None:
                query = query.where(ModelDecisionEventRow.run_id == run_id)
            if batch_id is not None:
                query = query.where(ModelDecisionEventRow.batch_id == batch_id)
            if source_id is not None:
                query = query.where(ModelDecisionEventRow.source_id == source_id)
            proposals = session.scalars(query.limit(2)).all()
            if not proposals:
                return False
            if len(proposals) != 1:
                raise ValueError("Model proposal identity is ambiguous")
            proposal = proposals[0]
            key = (tenant_id, fact_type, fact_id)
            existing = session.get(ModelHumanDecisionLinkRow, key)
            if existing is not None:
                if (existing.model_event_id, existing.outcome, existing.revision) != (
                    proposal.event_id,
                    outcome,
                    revision,
                ):
                    raise ValueError("Human fact link conflicts with persisted fact")
                return True
            session.add(
                ModelHumanDecisionLinkRow(
                    tenant_id=tenant_id,
                    fact_type=fact_type,
                    fact_id=fact_id,
                    model_event_id=proposal.event_id,
                    outcome=outcome,
                    revision=revision,
                    decided_at=decided_at,
                )
            )
            return True

    async def links_for_events(
        self,
        tenant_id: str,
        event_ids: tuple[str, ...],
    ) -> dict[str, tuple[ModelHumanDecisionLink, ...]]:
        return await asyncio.to_thread(self._links_sync, tenant_id, event_ids)

    def _links_sync(
        self,
        tenant_id: str,
        event_ids: tuple[str, ...],
    ) -> dict[str, tuple[ModelHumanDecisionLink, ...]]:
        if not event_ids:
            return {}
        with self._sessions() as session:
            rows = session.scalars(
                select(ModelHumanDecisionLinkRow)
                .where(
                    ModelHumanDecisionLinkRow.tenant_id == tenant_id,
                    ModelHumanDecisionLinkRow.model_event_id.in_(event_ids),
                )
                .order_by(ModelHumanDecisionLinkRow.decided_at)
            ).all()
            linked: dict[str, list[ModelHumanDecisionLink]] = {}
            for row in rows:
                linked.setdefault(row.model_event_id, []).append(
                    ModelHumanDecisionLink(
                        model_event_id=row.model_event_id,
                        fact_type=row.fact_type,
                        fact_id=row.fact_id,
                        outcome=row.outcome,
                        revision=row.revision,
                        decided_at=row.decided_at,
                    )
                )
            return {key: tuple(value) for key, value in linked.items()}

    async def list_decisions(
        self,
        tenant_id: str,
        *,
        since: datetime,
        until: datetime,
        run_id: str | None,
        batch_id: str | None,
        limit: int,
    ) -> tuple[ModelDecisionEvent, ...]:
        return await asyncio.to_thread(
            self._list_decisions_sync,
            tenant_id,
            since,
            until,
            run_id,
            batch_id,
            limit,
        )

    def _list_decisions_sync(
        self,
        tenant_id: str,
        since: datetime,
        until: datetime,
        run_id: str | None,
        batch_id: str | None,
        limit: int,
    ) -> tuple[ModelDecisionEvent, ...]:
        with self._sessions() as session:
            statement = select(ModelDecisionEventRow).where(
                ModelDecisionEventRow.tenant_id == tenant_id,
                ModelDecisionEventRow.occurred_at >= since,
                ModelDecisionEventRow.occurred_at < until,
            )
            if run_id is not None:
                statement = statement.where(ModelDecisionEventRow.run_id == run_id)
            if batch_id is not None:
                statement = statement.where(ModelDecisionEventRow.batch_id == batch_id)
            rows = session.scalars(
                statement.order_by(
                    ModelDecisionEventRow.occurred_at.desc(),
                    ModelDecisionEventRow.event_id.desc(),
                ).limit(limit)
            ).all()
            return tuple(
                ModelDecisionEvent(
                    event_id=row.event_id,
                    tenant_id=row.tenant_id,
                    source_type=row.source_type,
                    source_id=row.source_id,
                    batch_id=row.batch_id,
                    run_id=row.run_id,
                    operation=row.operation,
                    proposal_id=row.proposal_id,
                    evidence_id=row.evidence_id,
                    field_path=row.field_path,
                    outcome=row.outcome,
                    candidate_count=row.candidate_count,
                    blocker_codes=tuple(row.blocker_codes),
                    occurred_at=row.occurred_at,
                )
                for row in rows
            )

    async def list_events(
        self,
        tenant_id: str,
        *,
        since: datetime,
        until: datetime,
        source_type: str | None,
        source_id: str | None,
        run_id: str | None,
        batch_id: str | None,
        operation: str | None,
        model_version: str | None,
        outcome: str | None,
        limit: int,
        offset: int,
    ) -> tuple[ModelCallEvent, ...]:
        return await asyncio.to_thread(
            self._list_sync,
            tenant_id,
            since,
            until,
            source_type,
            source_id,
            run_id,
            batch_id,
            operation,
            model_version,
            outcome,
            limit,
            offset,
        )

    def _list_sync(
        self,
        tenant_id: str,
        since: datetime,
        until: datetime,
        source_type: str | None,
        source_id: str | None,
        run_id: str | None,
        batch_id: str | None,
        operation: str | None,
        model_version: str | None,
        outcome: str | None,
        limit: int,
        offset: int,
    ) -> tuple[ModelCallEvent, ...]:
        with self._sessions() as session:
            statement = select(ModelCallEventRow).where(
                ModelCallEventRow.operation != "request_budget",
                ModelCallEventRow.tenant_id == tenant_id,
                ModelCallEventRow.occurred_at >= since,
                ModelCallEventRow.occurred_at < until,
            )
            for column, value in (
                (ModelCallEventRow.source_type, source_type),
                (ModelCallEventRow.source_id, source_id),
                (ModelCallEventRow.run_id, run_id),
                (ModelCallEventRow.batch_id, batch_id),
                (ModelCallEventRow.operation, operation),
                (ModelCallEventRow.model_version, model_version),
                (ModelCallEventRow.outcome, outcome),
            ):
                if value is not None:
                    statement = statement.where(column == value)
            rows = session.scalars(
                statement.order_by(
                    ModelCallEventRow.occurred_at.desc(),
                    ModelCallEventRow.event_id.desc(),
                )
                .limit(limit)
                .offset(offset)
            ).all()
            return tuple(
                ModelCallEvent(
                    **{
                        column.name: getattr(row, column.name)
                        for column in ModelCallEventRow.__table__.columns
                    }
                )
                for row in rows
            )

    async def summarize(
        self,
        tenant_id: str,
        *,
        since: datetime,
        until: datetime,
        source_type: str | None,
        source_id: str | None,
        run_id: str | None,
        batch_id: str | None,
        model_version: str | None,
        outcome: str | None,
    ) -> tuple[dict[str, object], ...]:
        return await asyncio.to_thread(
            self._summarize_sync,
            tenant_id,
            since,
            until,
            source_type,
            source_id,
            run_id,
            batch_id,
            model_version,
            outcome,
        )

    def _summarize_sync(
        self,
        tenant_id: str,
        since: datetime,
        until: datetime,
        source_type: str | None,
        source_id: str | None,
        run_id: str | None,
        batch_id: str | None,
        model_version: str | None,
        outcome: str | None,
    ) -> tuple[dict[str, object], ...]:
        row = ModelCallEventRow
        logical = func.concat(row.source_type, ":", row.source_id, ":", row.call_number)
        statement = select(
            row.source_type,
            row.operation,
            row.provider,
            row.model_version,
            func.count(row.event_id),
            func.count(func.distinct(logical)),
            func.sum(case((row.outcome == "success", 1), else_=0)),
            func.avg(row.latency_ms),
            func.sum(row.input_tokens),
            func.sum(row.output_tokens),
            func.sum(row.estimated_cost),
            func.count(row.input_tokens),
            func.count(row.estimated_cost),
        ).where(
            row.operation != "request_budget",
            row.tenant_id == tenant_id,
            row.occurred_at >= since,
            row.occurred_at < until,
        )
        if source_type is not None:
            statement = statement.where(row.source_type == source_type)
        if source_id is not None:
            statement = statement.where(row.source_id == source_id)
        if run_id is not None:
            statement = statement.where(row.run_id == run_id)
        if batch_id is not None:
            statement = statement.where(row.batch_id == batch_id)
        if model_version is not None:
            statement = statement.where(row.model_version == model_version)
        if outcome is not None:
            statement = statement.where(row.outcome == outcome)
        statement = statement.group_by(
            row.source_type,
            row.operation,
            row.provider,
            row.model_version,
        ).order_by(func.count(row.event_id).desc())
        with self._sessions() as session:
            return tuple(
                {
                    "source_type": item[0],
                    "operation": item[1],
                    "provider": item[2],
                    "model_version": item[3],
                    "attempt_count": item[4],
                    "logical_call_count": item[5],
                    "success_attempt_count": item[6],
                    "average_latency_ms": float(item[7]),
                    "input_tokens": item[8],
                    "output_tokens": item[9],
                    "estimated_cost": item[10],
                    "known_token_attempt_count": item[11],
                    "known_cost_attempt_count": item[12],
                }
                for item in session.execute(statement).all()
            )


def vars_for_event(event: ModelCallEvent | ModelDecisionEvent) -> dict[str, object]:
    return {name: getattr(event, name) for name in event.__dataclass_fields__}
