from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import BadRequestError, ForbiddenError
from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


def service_for(states):
    service = object.__new__(MemoryGovernanceService)
    records = [SimpleNamespace(example_id=str(index), tenant_id="tenant")
               for index in range(len(states))]

    async def list_records(tenant, statuses, *, limit, after_example_id, **filters):
        assert tenant == "tenant"
        start = int(after_example_id) + 1 if after_example_id is not None else 0
        return records[start:start + limit]

    async def examples(tenant, ids):
        assert tenant == "tenant"
        return tuple(SimpleNamespace(tenant_id=tenant, example_id=identifier) for identifier in ids)

    async def summary(context, example):
        state = states[int(example.example_id)]
        return SimpleNamespace(status=state, admission_gate=(
            {"stage": "pre_admission"} if state == "precheck_passed" else None),
            source_precheck={"passed": True} if state == "precheck_passed" else None)

    service._admissions = SimpleNamespace(list_by_status=AsyncMock(side_effect=list_records))
    service._examples = SimpleNamespace(get_many_for_governance=AsyncMock(side_effect=examples))
    service._source_evidence = SimpleNamespace(summarize_status=AsyncMock(side_effect=summary))
    return service


@pytest.mark.asyncio
async def test_source_filter_scans_later_pages_and_keeps_matching_cursor():
    service = service_for(["blocked"] * 21 + ["eligible"] * 3)
    context = TrustedTenantContext("tenant", "actor", frozenset({MemoryPermission.GOVERN}))
    page = await service.list_admissions(context, statuses=(MemoryAdmissionStatus.APPROVED,),
                                         limit=2, cursor=None, source_evidence_status="eligible",
                                         run_id="run", field_path="buyer_name")
    assert [item.example.example_id for item in page.items] == ["21", "22"]
    assert page.next_cursor == "22"
    assert all(item.source_evidence_status == "eligible" for item in page.items)
    assert service._admissions.list_by_status.await_args.kwargs["run_id"] == "run"
    assert service._admissions.list_by_status.await_args.kwargs["field_path"] == "buyer_name"
    second = await service.list_admissions(context, statuses=(MemoryAdmissionStatus.APPROVED,),
                                           limit=2, cursor=page.next_cursor,
                                           source_evidence_status="eligible")
    assert [item.example.example_id for item in second.items] == ["23"]
    assert second.next_cursor is None


@pytest.mark.asyncio
async def test_precheck_and_empty_filter_and_unfiltered_query():
    service = service_for(["precheck_passed", "blocked"])
    context = TrustedTenantContext("tenant", "actor", frozenset({MemoryPermission.GOVERN}))
    page = await service.list_admissions(context, statuses=(MemoryAdmissionStatus.PENDING,),
                                         limit=2, cursor=None,
                                         source_evidence_status="precheck_passed")
    assert len(page.items) == 1
    assert page.items[0].source_evidence_status == "precheck_passed"
    empty = await service.list_admissions(context, statuses=(MemoryAdmissionStatus.PENDING,),
                                          limit=2, cursor=None, source_evidence_status="eligible")
    assert empty.items == () and empty.next_cursor is None
    service._source_evidence.summarize_status.reset_mock()
    await service.list_admissions(context, statuses=(MemoryAdmissionStatus.PENDING,),
                                  limit=2, cursor=None)
    service._source_evidence.summarize_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_sparse_source_filter_returns_scan_cursor_without_dropping_later_matches():
    service = service_for(["blocked"] * 65 + ["eligible"])
    context = TrustedTenantContext("tenant", "actor", frozenset({MemoryPermission.GOVERN}))
    first = await service.list_admissions(context, statuses=(MemoryAdmissionStatus.APPROVED,),
                                          limit=20, cursor=None, source_evidence_status="eligible")
    assert first.items == () and first.next_cursor == "59"
    second = await service.list_admissions(context, statuses=(MemoryAdmissionStatus.APPROVED,),
                                           limit=20, cursor=first.next_cursor,
                                           source_evidence_status="eligible")
    assert [item.example.example_id for item in second.items] == ["65"]
    assert second.next_cursor is None


@pytest.mark.asyncio
async def test_filter_rejects_invalid_status_and_missing_permission():
    service = service_for([])
    context = TrustedTenantContext("tenant", "actor", frozenset({MemoryPermission.GOVERN}))
    with pytest.raises(BadRequestError):
        await service.list_admissions(context, statuses=(), limit=2, cursor=None,
                                      source_evidence_status="approved")
    with pytest.raises(ForbiddenError):
        await service.list_admissions(TrustedTenantContext("other", "actor", frozenset()),
                                      statuses=(), limit=2, cursor=None,
                                      source_evidence_status="eligible")
    service._admissions.list_by_status.assert_not_awaited()
