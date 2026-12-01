"""发布级累计模型发送预算，与逻辑请求预算在同一数据库事务扣减。"""

from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.catalog_publication import catalog_publication_scope
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ExtractionRunRow,
    ExtractionWorkItemRow,
    IdempotencyRequestRow,
    ModelCallEventRow,
)


def _lock(session: Session, key: str) -> None:
    if session.get_bind().dialect.name == "postgresql":
        value = int(sha256(key.encode()).hexdigest()[:16], 16)
        session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": value if value < 2**63 else value - 2**64},
        )


def _row(session: Session, operation: str, key: str) -> IdempotencyRequestRow | None:
    return session.scalar(
        select(IdempotencyRequestRow).where(
            IdempotencyRequestRow.operation == operation,
            IdempotencyRequestRow.idempotency_key == key,
        )
    )


def register_budget(
    session: Session, tenant: str, run_id: str, publication_id: str, phase: str, limit: int,
    *, previous_run_id: str | None = None,
    retry_authorization: dict[str, object] | None = None,
) -> None:
    if (
        phase not in {"catalog", "memory"}
        or not 1 <= limit <= 64
        or len(publication_id) != 64
        or any(c not in "0123456789abcdef" for c in publication_id)
    ):
        raise ValueError("Invalid publication request budget")
    scope = catalog_publication_scope(tenant, "model-budget:" + publication_id)
    _lock(session, scope)
    mapping_scope = catalog_publication_scope(tenant, "model-budget-runs")
    mapping = _row(session, mapping_scope, run_id)
    expected = {"publication_id": publication_id, "limit": limit, "phase": phase}
    if previous_run_id is not None:
        expected["previous_run_id"] = previous_run_id
    if retry_authorization is not None:
        expected["retry_authorization"] = retry_authorization
    if mapping is not None:
        if mapping.response_json != expected:
            raise ResourceConflictError("Publication Run budget cannot be changed")
        return
    if session.scalar(
        select(ModelCallEventRow.event_id)
        .where(
            ModelCallEventRow.tenant_id == tenant,
            ModelCallEventRow.run_id == run_id,
        )
        .limit(1)
    ):
        raise ResourceConflictError("Cannot add publication budget after model activity")
    group = _row(session, scope, "total")
    now = datetime.now(UTC)
    if group is None:
        group = IdempotencyRequestRow(
            operation=scope,
            idempotency_key="total",
            request_hash=publication_id,
            resource_id=publication_id,
            status="completed",
            created_at=now,
            updated_at=now,
            response_json={"limit": limit, "reserved": 0, "runs": {}},
        )
        session.add(group)
    state = dict(group.response_json or {})
    runs = dict(state.get("runs", {}))
    if state.get("limit") != limit:
        raise ResourceConflictError("Publication cumulative budget or phase changed")
    history = dict(state.get("run_history", {}))
    phase_runs = list(history.get(phase, [runs[phase]] if phase in runs else []))
    permits = dict(state.get("retry_authorizations", {}))
    permit = permits.get(phase)
    manual = (retry_authorization is not None
              and retry_authorization.get("version") == "manual-validation-resubmission-v1")
    fresh = manual and retry_authorization.get("execution_mode") == "fresh"
    if manual:
        if (previous_run_id is None or retry_authorization.get("previous_run_id") != previous_run_id
                or not all(retry_authorization.get(key) for key in (
                    "actor_id", "reason", "previous_preview_reference", "submission_id",
                ))):
            raise ResourceConflictError("Manual validation submission authorization invalid")
        permit = dict(retry_authorization)
        permits[phase] = permit
    elif retry_authorization is not None:
        count = retry_authorization.get("additional_attempts")
        previous_permit = retry_authorization.get("previous_authorization")
        renewing = permit is not None and permit != retry_authorization
        base = previous_permit.get("max_attempts", 3) if isinstance(previous_permit, dict) else 3
        if (phase != "memory" or retry_authorization.get("version") != "explicit-text-retries-v1"
                or type(count) is not int or not 1 <= count <= 3
                or type(base) is not int or not 3 <= base <= 5
                or retry_authorization.get("max_attempts") != base + count or base + count > 6
                or previous_permit is not None and (
                    permit is None or not isinstance(previous_permit, dict)
                    or "previous_authorization" in previous_permit)
                or not retry_authorization.get("actor_id") or not retry_authorization.get("reason")
                or not retry_authorization.get("previous_preview_reference")
                or (permit is None and (len(phase_runs) != 3
                    or retry_authorization.get("previous_run_id") != previous_run_id))
                or (renewing and (previous_permit != permit or len(phase_runs) != base
                    or retry_authorization.get("previous_run_id") != previous_run_id))):
            raise ResourceConflictError("Publication recovery authorization changed")
        permit = dict(retry_authorization)
        permits[phase] = permit
    elif permit is not None:
        raise ResourceConflictError("Publication recovery authorization required")
    attempt_limit = float("inf") if manual else permit["max_attempts"] if permit is not None else 3
    if previous_run_id is not None:
        parent = session.scalar(select(ExtractionRunRow).where(
            ExtractionRunRow.tenant_id == tenant, ExtractionRunRow.run_id == previous_run_id,
        ).with_for_update())
        tasks = list(session.scalars(select(ExtractionWorkItemRow).where(
            ExtractionWorkItemRow.tenant_id == tenant,
            ExtractionWorkItemRow.run_id == previous_run_id,
        ).with_for_update()))
        tasks_ended = (bool(tasks) and all(
            item.status in {"done", "failed"} and item.claim_token is None
            and item.lease_expires_at is None for item in tasks
        )) if fresh else (len(tasks) == 1 and tasks[0].status in {"done", "failed"}
                          and tasks[0].claim_token is None and tasks[0].lease_expires_at is None)
        if (runs.get(phase) != previous_run_id or parent is None
                or parent.status not in (
                    {"completed", "failed", "pending_review"} if fresh else {"failed"}
                )
                or len(phase_runs) >= attempt_limit or run_id in phase_runs
                or not tasks_ended):
            raise ResourceConflictError("Publication recovery predecessor changed")
    elif phase in runs and runs[phase] != run_id:
        raise ResourceConflictError("Publication cumulative budget or phase changed")
    phase_runs.append(run_id)
    history[phase] = phase_runs
    runs[phase] = run_id
    group.response_json = {**state, "runs": runs, "run_history": history,
                           **({"retry_authorizations": permits} if permits else {})}
    session.add(
        IdempotencyRequestRow(
            operation=mapping_scope,
            idempotency_key=run_id,
            request_hash=publication_id,
            resource_id=publication_id,
            status="completed",
            created_at=now,
            updated_at=now,
            response_json=expected,
        )
    )


def budget_for_run(session: Session, tenant: str, run_id: str) -> dict[str, Any] | None:
    mapping = _row(session, catalog_publication_scope(tenant, "model-budget-runs"), run_id)
    if mapping is None:
        return None
    state = mapping.response_json or {}
    return {key: state[key] for key in ("publication_id", "limit", "phase")}


def publication_counter(
    session: Session, tenant: str, run_id: str | None
) -> tuple[IdempotencyRequestRow | None, bool]:
    """锁定累计计数；已持久化人工独立验收授权不执行累计上限。"""
    if run_id is None:
        return None, True
    mapping = _row(session, catalog_publication_scope(tenant, "model-budget-runs"), run_id)
    if mapping is None:
        return None, True
    state = mapping.response_json or {}
    scope = catalog_publication_scope(tenant, "model-budget:" + state["publication_id"])
    _lock(session, scope)
    group = _row(session, scope, "total")
    if (
        group is None
        or not group.response_json
        or group.response_json.get("limit") != state.get("limit")
    ):
        raise ResourceConflictError("Publication cumulative budget unavailable")
    authorization = state.get("retry_authorization") or {}
    independent = (authorization.get("version") == "manual-validation-resubmission-v1"
                   and authorization.get("execution_mode") == "fresh")
    return group, not independent


def budget_status(session: Session, tenant: str, publication_id: str) -> dict[str, Any] | None:
    group = _row(
        session, catalog_publication_scope(tenant, "model-budget:" + publication_id), "total"
    )
    if group is None:
        return None
    state = group.response_json or {}
    return {
        "limit": state["limit"],
        "reserved": state["reserved"],
        "remaining": max(0, state["limit"] - state["reserved"]),
        "runs": dict(state["runs"]),
        "run_history": dict(state.get("run_history", {})),
    }
