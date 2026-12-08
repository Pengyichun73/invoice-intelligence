"""授权后的单次修复复验；旧Run与阶段只读，使用SQLite和Mock。"""

import asyncio
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError, ResourceNotFoundError
from invoice_intelligence.application.ports.extraction_queue import CompletedPatternExecution
from invoice_intelligence.domain.extraction import ExtractionAnomaly
from invoice_intelligence.domain.workflow import ValidationRoute, WorkflowStatus
from tests.test_catalog_accuracy_validation import harness as _harness
from tests.test_memory_accuracy_validation import memory_harness as _memory_harness
from tests.test_memory_accuracy_validation import preview, start
from tests.test_validation_evidence_recovery import evidence_fixture

harness = _harness
memory_harness = _memory_harness


async def completed_parent(h):
    state = await preview(h)
    reference = state["preview_reference"]
    key = (h.context.tenant_id, reference["object_id"], reference["checksum"])
    h.artifacts.acceptances[key]["attempt_number"] = 3
    prior = await h.artifacts.load_pattern_acceptance(h.context.tenant_id, **reference)
    running = await start(h, reference)
    run = await h.repository.get_run(running["run_id"], h.context.tenant_id)
    await h.repository.upsert_status(run.identity, WorkflowStatus.COMPLETED, h.context.tenant_id)
    evidence = evidence_fixture("document", prior["binding"], reference)
    evidence.stage["run_id"] = run.identity.run_id
    stages = {name: deepcopy(evidence.stage) for name in ("baseline", "suggestion", "memory")}
    stages["suggestion"]["extraction"] = evidence.codec.dump(
        replace(
            evidence.baseline,
            anomalies=(
                ExtractionAnomaly(
                    "field_pattern.invalid_output_references", "rejected", "invoice_number", None
                ),
            ),
        )
    )
    h.artifacts.load_isolated_run_stage = AsyncMock(
        side_effect=lambda *args: deepcopy(stages[args[-1]])
    )
    h.service._codec = evidence.codec
    h.service._validator = SimpleNamespace(
        validate=lambda result: SimpleNamespace(route=ValidationRoute.ACCEPTED)
    )
    h.service._retry_queue = SimpleNamespace(
        completed_pattern_execution=AsyncMock(
            return_value=CompletedPatternExecution(run.identity.run_id, "f" * 64)
        )
    )
    h.bindings._retry_queue = h.service._retry_queue
    h.bindings._codec = evidence.codec
    return run, stages


async def test_single_repair_is_idempotent_and_keeps_parent_and_budgets(memory_harness):
    h = memory_harness
    parent, stages = await completed_parent(h)
    before = deepcopy(stages)
    prepared = await h.service.authorize_repaired_preview(
        h.context, "case", parent.identity.run_id, "授权一次"
    )
    again = await h.service.authorize_repaired_preview(
        h.context, "case", parent.identity.run_id, "重复点击"
    )
    assert prepared["preview_reference"] == again["preview_reference"]
    assert prepared["attempt_number"] == 4
    assert prepared["run_id"] is None
    child = await start(h, prepared["preview_reference"], "confirmed")
    repeated = await start(h, prepared["preview_reference"], "other-key")
    assert child["run_id"] == repeated["run_id"] != parent.identity.run_id
    assert len(h.queue.enqueued) == 2
    assert stages == before
    assert (
        await h.repository.get_run(parent.identity.run_id, h.context.tenant_id)
    ).status == WorkflowStatus.COMPLETED
    with pytest.raises(ResourceConflictError):
        await h.service.authorize_repaired_preview(h.context, "case", child["run_id"], "再加一次")


@pytest.mark.parametrize("change", ["scope", "active", "not_accepted", "execution"])
async def test_repair_rejects_unauthorized_or_invalid_sources(memory_harness, change):
    h = memory_harness
    parent, _ = await completed_parent(h)
    context = h.context
    if change == "scope":
        context = replace(context, tenant_id="other")
    elif change == "active":
        h.index.is_active = True
    elif change == "not_accepted":
        h.service._validator.validate = lambda result: SimpleNamespace(
            route=ValidationRoute.REVIEW_REQUIRED
        )
    else:
        h.service._retry_queue.completed_pattern_execution.return_value = None
    with pytest.raises((ResourceConflictError, ResourceNotFoundError)):
        await h.service.authorize_repaired_preview(
            context, "case", parent.identity.run_id, "授权一次"
        )
    assert len(h.queue.enqueued) == 1


async def test_changed_parent_stage_blocks_start_after_authorization(memory_harness):
    h = memory_harness
    parent, stages = await completed_parent(h)
    prepared = await h.service.authorize_repaired_preview(
        h.context, "case", parent.identity.run_id, "授权一次"
    )
    stages["suggestion"]["extraction"]["anomalies"] = []
    with pytest.raises(ResourceConflictError):
        await start(h, prepared["preview_reference"], "stale")
    assert len(h.queue.enqueued) == 1


async def test_concurrent_authorizations_have_one_preview(memory_harness):
    h = memory_harness
    parent, _ = await completed_parent(h)
    results = await asyncio.gather(
        *(
            h.service.authorize_repaired_preview(
                h.context, "case", parent.identity.run_id, "授权一次"
            )
            for _ in range(2)
        )
    )
    assert results[0]["preview_reference"] == results[1]["preview_reference"]
    assert len(h.queue.enqueued) == 1


async def test_authorization_and_start_use_distinct_persisted_audit_scopes(memory_harness):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from invoice_intelligence.infrastructure.persistence.sqlalchemy_governance import (
        SQLAlchemyMemoryGovernanceRepository,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        MemoryGovernanceAuditRow,
    )

    h = memory_harness
    MemoryGovernanceAuditRow.__table__.create(h.engine)
    h.service._audit = SQLAlchemyMemoryGovernanceRepository(h.engine)
    parent, _ = await completed_parent(h)
    prepared = await h.service.authorize_repaired_preview(
        h.context, "case", parent.identity.run_id, "授权一次"
    )
    child = await start(h, prepared["preview_reference"], "confirmed")
    assert child["run_id"] != parent.identity.run_id
    with Session(h.engine) as session:
        audits = list(session.scalars(select(MemoryGovernanceAuditRow)))
        assert len(audits) == 3
        assert len({row.idempotency_key_hash for row in audits}) == 3
