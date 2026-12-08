from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import WorkflowPersistenceError
from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
from invoice_intelligence.domain.governance import (
    GovernanceAction,
    MemoryPermission,
    TrustedTenantContext,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_version", [False, True])
async def test_source_revalidation_replay_retains_audit_trace_and_checks_version(changed_version):
    service = MemoryGovernanceService.__new__(MemoryGovernanceService)
    context = TrustedTenantContext(
        "tenant", "governor", frozenset({MemoryPermission.GOVERN}), trace_id="new-trace"
    )
    old = service._audit_event(
        context,
        GovernanceAction.REVISE_SOURCE_EVIDENCE,
        "source_revalidation",
        "example",
        "source_qualification_revalidated",
        "same-key",
        datetime.now(UTC),
        resource_version="original",
    )
    old = replace(old, trace_id="original-trace")
    result = SimpleNamespace(
        revalidation_reference={"checksum": "changed" if changed_version else "original"}
    )
    service._source_evidence = SimpleNamespace(revalidate=AsyncMock(return_value=result))
    service._get_example = AsyncMock(return_value=SimpleNamespace(example_id="example"))
    service._idempotency = SimpleNamespace(
        claim_idempotency=AsyncMock(),
        complete_idempotency=AsyncMock(),
        release_idempotency=AsyncMock(),
    )

    async def save(event):
        assert event.trace_id == old.trace_id and event.created_at == old.created_at
        if event != old:
            raise WorkflowPersistenceError("Audit resource changed")
        return old

    service._governance = SimpleNamespace(
        get_audit_by_idempotency_hash=AsyncMock(return_value=old),
        save_audit=AsyncMock(side_effect=save),
    )
    if changed_version:
        with pytest.raises(WorkflowPersistenceError):
            await service.revalidate_source_evidence(context, "example", idempotency_key="same-key")
        service._idempotency.complete_idempotency.assert_not_awaited()
        service._idempotency.release_idempotency.assert_awaited_once()
    else:
        assert (
            await service.revalidate_source_evidence(context, "example", idempotency_key="same-key")
            is result
        )
        service._idempotency.complete_idempotency.assert_awaited_once()
