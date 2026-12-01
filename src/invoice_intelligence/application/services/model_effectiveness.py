"""Read-only model operation facts; quality is reported by independent evaluations."""

from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from invoice_intelligence.application.errors import BadRequestError, ForbiddenError
from invoice_intelligence.application.ports.model_observability import ModelCallRepository
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


class ModelEffectivenessService:
    def __init__(self, repository: ModelCallRepository) -> None:
        self._repository = repository

    @staticmethod
    def _window(
        context: TrustedTenantContext, since: datetime | None,
        until: datetime | None,
    ) -> tuple[datetime, datetime]:
        if not context.permits(MemoryPermission.READ_EVALUATION):
            raise ForbiddenError("Model effectiveness read permission is required")
        end = until or datetime.now(UTC)
        start = since or end - timedelta(days=30)
        if (
            start.tzinfo is None or end.tzinfo is None or start >= end
            or end - start > timedelta(days=90)
            or end > datetime.now(UTC) + timedelta(minutes=1)
        ):
            raise BadRequestError("Model effectiveness window must be at most 90 days")
        return start, end

    async def overview(
        self, context: TrustedTenantContext, *, since: datetime | None = None,
        until: datetime | None = None, source_type: str | None = None,
        source_id: str | None = None,
        run_id: str | None = None, batch_id: str | None = None,
        model_version: str | None = None,
        outcome: str | None = None,
    ) -> dict[str, object]:
        start, end = self._window(context, since, until)
        groups = await self._repository.summarize(
            context.tenant_id, since=start, until=end,
            source_type=source_type, source_id=source_id, run_id=run_id,
            batch_id=batch_id,
            model_version=model_version, outcome=outcome,
        )
        return {"since": start, "until": end, "groups": groups}

    async def events(
        self, context: TrustedTenantContext, *, since: datetime | None = None,
        until: datetime | None = None, source_type: str | None = None,
        source_id: str | None = None, run_id: str | None = None,
        batch_id: str | None = None,
        operation: str | None = None, model_version: str | None = None,
        outcome: str | None = None, limit: int = 50, offset: int = 0,
    ) -> dict[str, object]:
        start, end = self._window(context, since, until)
        events = await self._repository.list_events(
            context.tenant_id, since=start, until=end,
            source_type=source_type, source_id=source_id, run_id=run_id,
            batch_id=batch_id,
            operation=operation, model_version=model_version, outcome=outcome,
            limit=limit, offset=offset,
        )
        return {"since": start, "until": end, "events": events,
                "has_more": len(events) == limit}

    async def decisions(
        self, context: TrustedTenantContext, *, since: datetime | None = None,
        until: datetime | None = None, run_id: str | None = None,
        batch_id: str | None = None,
        limit: int = 100,
    ) -> dict[str, object]:
        start, end = self._window(context, since, until)
        events = await self._repository.list_decisions(
            context.tenant_id, since=start, until=end,
            run_id=run_id, batch_id=batch_id, limit=limit,
        )
        links = await self._repository.links_for_events(
            context.tenant_id, tuple(event.event_id for event in events),
        )
        return {"since": start, "until": end, "decisions": tuple(
            {**{key: value for key, value in asdict(event).items() if key != "tenant_id"},
             "human_decisions": links.get(event.event_id, ())}
            for event in events
        )}
