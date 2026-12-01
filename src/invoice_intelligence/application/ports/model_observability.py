"""Tenant-scoped, content-free model invocation facts."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ModelCallEvent:
    event_id: str
    tenant_id: str
    source_type: str
    source_id: str
    batch_id: str | None
    run_id: str | None
    trace_id: str | None
    operation: str
    provider: str
    model_version: str
    execution_id: str
    call_number: int
    attempt_number: int
    outcome: str
    latency_ms: float
    input_tokens: int | None
    output_tokens: int | None
    estimated_cost: float | None
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class ModelDecisionEvent:
    event_id: str
    tenant_id: str
    source_type: str
    source_id: str
    batch_id: str | None
    run_id: str | None
    operation: str
    proposal_id: str | None
    evidence_id: str | None
    field_path: str | None
    outcome: str
    candidate_count: int
    blocker_codes: tuple[str, ...]
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class ModelHumanDecisionLink:
    model_event_id: str
    fact_type: str
    fact_id: str
    outcome: str
    revision: int | None
    decided_at: datetime


class ModelCallRepository(Protocol):
    async def publication_budget_for_run(
        self, tenant_id: str, run_id: str,
    ) -> dict[str, object] | None: ...

    async def register_publication_budget(
        self, tenant_id: str, run_id: str, publication_id: str, phase: str, limit: int,
        *, previous_run_id: str | None = None,
        retry_authorization: dict[str, object] | None = None,
    ) -> None: ...

    async def publication_budget_status(
        self, tenant_id: str, publication_id: str,
    ) -> dict[str, object] | None: ...

    async def reserve_request(
        self, event: ModelCallEvent, *, limit: int | None,
    ) -> int | None: ...

    async def save_events(self, events: tuple[ModelCallEvent, ...]) -> None: ...

    async def save_decisions(self, events: tuple[ModelDecisionEvent, ...]) -> None: ...

    async def link_human_decision(
        self, tenant_id: str, *, operation: str, proposal_id: str,
        run_id: str | None, batch_id: str | None, source_id: str | None,
        fact_type: str, fact_id: str, outcome: str,
        revision: int | None, decided_at: datetime,
    ) -> bool: ...

    async def links_for_events(
        self, tenant_id: str, event_ids: tuple[str, ...],
    ) -> dict[str, tuple[ModelHumanDecisionLink, ...]]: ...

    async def list_decisions(
        self, tenant_id: str, *, since: datetime, until: datetime,
        run_id: str | None, batch_id: str | None, limit: int,
    ) -> tuple[ModelDecisionEvent, ...]: ...

    async def list_events(
        self, tenant_id: str, *, since: datetime, until: datetime,
        source_type: str | None, source_id: str | None, run_id: str | None,
        batch_id: str | None,
        operation: str | None, model_version: str | None, outcome: str | None,
        limit: int, offset: int,
    ) -> tuple[ModelCallEvent, ...]: ...

    async def summarize(
        self, tenant_id: str, *, since: datetime, until: datetime,
        source_type: str | None, source_id: str | None, run_id: str | None,
        batch_id: str | None,
        model_version: str | None, outcome: str | None,
    ) -> tuple[dict[str, object], ...]: ...
