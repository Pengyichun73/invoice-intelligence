"""独立值更正只写新事实，所有外部能力均隔离。"""

import copy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_reviewed_source_artifacts import memory_service
from test_source_evidence_revision import revision_fixture

from invoice_intelligence.application.errors import (
    BadRequestError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from invoice_intelligence.application.services.source_evidence_resolution import (
    source_snapshot_checksum,
)
from invoice_intelligence.domain.extraction import ExtractionResult
from invoice_intelligence.domain.invoice import InvoiceExtraction


def value_fixture(path="invoice_collection_type_desc", old="Original", new="Corrected"):
    service, context, example, link, _, artifacts, _, _, _ = revision_fixture()
    example = replace(example, field_path=path, reviewed_value=old, model_value=old)
    stored, records, _ = memory_service()
    artifacts.store_value_revision = stored.store_value_revision
    artifacts.load_value_revision = stored.load_value_revision
    artifacts.store_reviewed_source_validation = stored.store_reviewed_source_validation
    artifacts.load_reviewed_source_validation = stored.load_reviewed_source_validation
    invoice = InvoiceExtraction.model_validate(
        {
            **dict.fromkeys(InvoiceExtraction.model_fields),
            path: old,
        }
    )
    service._value_revision_schema = InvoiceExtraction
    service._value_revision_codec = SimpleNamespace(
        load=lambda *args: ExtractionResult(invoice, (), ())
    )
    service._value_revision_admissions = SimpleNamespace(
        record_review_facts=AsyncMock(return_value=SimpleNamespace(recovery_id="recovery")),
        materialize_review_candidates=AsyncMock(
            return_value=SimpleNamespace(example_ids=("new-case",))
        ),
    )
    service.summarize = AsyncMock(return_value=SimpleNamespace())
    # 返回真实 dataclass，供 replace 处理；详情逻辑由原有回归覆盖。
    from invoice_intelligence.application.services.source_evidence_revision import (
        SourceEvidenceSummary,
    )

    service.summarize.return_value = SourceEvidenceSummary(
        "blocked", (), example.run_id, example.document_id, "a" * 64, None, None
    )
    request = dict(
        expected_revision=service._admissions.get.return_value.revision,
        document_checksum="a" * 64,
        source_snapshot_checksum=source_snapshot_checksum(
            service._queries.get_result.return_value.payload["field_binding_evidence"]
        ),
        corrected_value=new,
        reason="独立核对原件值",
    )
    return service, context, example, link, request, records


@pytest.mark.asyncio
async def test_revision_creates_new_facts_and_pending_case_without_changing_source():
    service, context, example, link, request, records = value_fixture()
    before = copy.deepcopy(link)
    first = await service.revise_value(context, example, **request)
    second = await service.revise_value(context, example, **request)
    assert first.value_revision_reference == second.value_revision_reference
    assert first.value_revision_reference["example_ids"] == ["new-case"]
    assert len(records) == 2 and before == link
    calls = service._value_revision_admissions.record_review_facts.await_args_list
    assert calls[0] == calls[1]
    facts = calls[0].kwargs
    assert facts["original_result"].invoice.invoice_collection_type_desc == "Original"
    assert facts["reviewed_result"].invoice.invoice_collection_type_desc == "Corrected"
    assert facts["review"].reviewer_id == context.actor_id
    assert len(facts["review"].fields) == 1 and not facts["review"].field_bindings
    assert facts["source_guard"].example_id == example.example_id
    assert example.reviewed_value == "Original"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,old,new,expected",
    [
        ("invoice_date", "2026-08-10", "2026/08/11", "2026-08-11"),
        ("bookkeeping_datetime", "2026-08-10", "2026-08-11", "2026-08-11"),
        ("invoice_total_amount", "10.00", "12.50", "12.50"),
        ("invoice_number", "0001", "0002", "0002"),
        ("is_seal", "Original", None, None),
    ],
)
async def test_schema_normalizes_values_without_losing_identifier_zeroes(path, old, new, expected):
    service, context, example, _, request, _ = value_fixture(path, old, new)
    await service.revise_value(context, example, **request)
    facts = service._value_revision_admissions.record_review_facts.await_args.kwargs
    assert facts["review"].corrected_invoice[path] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["tenant", "revision", "snapshot", "checksum", "type", "noop", "ocr", "reason"]
)
async def test_invalid_input_creates_no_facts_or_artifacts(case):
    service, context, example, _, request, records = value_fixture()
    error = (BadRequestError, ResourceConflictError, ResourceNotFoundError)
    if case == "tenant":
        context = replace(context, tenant_id="other")
    elif case == "revision":
        request["expected_revision"] += 1
    elif case == "snapshot":
        request["source_snapshot_checksum"] = "b" * 64
    elif case == "checksum":
        request["document_checksum"] = "b" * 64
    elif case == "type":
        request["corrected_value"] = {"invalid": True}
    elif case == "noop":
        request["corrected_value"] = example.reviewed_value
    elif case == "reason":
        request["reason"] = " "
    else:
        request.update(evidence_id="invented", ocr_reference="invented")
    with pytest.raises(error):
        await service.revise_value(context, example, **request)
    assert not records
    service._value_revision_admissions.record_review_facts.assert_not_awaited()


@pytest.mark.asyncio
async def test_different_revision_cannot_overwrite_prior_artifact():
    service, context, example, _, request, records = value_fixture()
    await service.revise_value(context, example, **request)
    with pytest.raises(ResourceConflictError, match="immutable"):
        await service.revise_value(context, example, **{**request, "corrected_value": "Different"})
    assert len(records) == 2
    assert service._value_revision_admissions.record_review_facts.await_count == 1


@pytest.mark.asyncio
async def test_pending_materialization_does_not_seal_empty_completion():
    service, context, example, _, request, records = value_fixture()
    service._value_revision_admissions.materialize_review_candidates.side_effect = [
        SimpleNamespace(example_ids=()),
        SimpleNamespace(example_ids=("new-case",)),
    ]
    pending = await service.revise_value(context, example, **request)
    assert pending.value_revision_reference["status"] == "pending_materialization"
    assert len(records) == 1
    completed = await service.revise_value(context, example, **request)
    assert completed.value_revision_reference["example_ids"] == ["new-case"]
    assert len(records) == 2


@pytest.mark.parametrize(
    "extra", ["tenant_id", "actor_id", "field_path", "value_box", "association_verified"]
)
def test_value_revision_api_rejects_untrusted_identity_and_coordinates(extra):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from invoice_intelligence.api.dependencies import (
        get_memory_governance_service,
        get_trusted_tenant_context,
    )
    from invoice_intelligence.api.routes.memory import router
    from invoice_intelligence.domain.governance import TrustedTenantContext

    service = SimpleNamespace(revise_reviewed_value=AsyncMock())
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_memory_governance_service] = lambda: service
    app.dependency_overrides[get_trusted_tenant_context] = lambda: TrustedTenantContext(
        "tenant", "actor", frozenset()
    )
    request = {
        "expected_revision": 2,
        "document_checksum": "a" * 64,
        "source_snapshot_checksum": "b" * 64,
        "corrected_value": "Corrected",
        "reason": "核对原件",
        extra: "untrusted",
    }
    with TestClient(app) as client:
        response = client.post(
            "/memory/examples/example/value-revisions",
            json=request,
            headers={"Idempotency-Key": "synthetic-key"},
        )
    assert response.status_code == 422
    service.revise_reviewed_value.assert_not_awaited()


@pytest.mark.asyncio
async def test_value_revision_requires_govern_permission_before_access():
    from invoice_intelligence.application.errors import ForbiddenError
    from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
    from invoice_intelligence.domain.governance import TrustedTenantContext

    service = object.__new__(MemoryGovernanceService)
    with pytest.raises(ForbiddenError):
        await service.revise_reviewed_value(
            TrustedTenantContext("tenant", "actor", frozenset()), "example"
        )


@pytest.mark.asyncio
async def test_completed_idempotency_returns_original_response_without_new_facts():
    from dataclasses import asdict

    from invoice_intelligence.application.ports.business_persistence import IdempotencyStatus
    from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
    from invoice_intelligence.application.services.source_evidence_revision import (
        SourceEvidenceSummary,
    )
    from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext

    service = object.__new__(MemoryGovernanceService)
    service._source_evidence = SimpleNamespace(revise_value=AsyncMock())
    service._get_example = AsyncMock()
    expected = SourceEvidenceSummary(
        "blocked",
        (),
        "run",
        "document",
        "a" * 64,
        None,
        None,
        value_revision_reference={"example_ids": ["new-case"]},
    )
    service._idempotency = SimpleNamespace(
        claim_idempotency=AsyncMock(),
        get_idempotency=AsyncMock(
            return_value=SimpleNamespace(
                status=IdempotencyStatus.COMPLETED, response_payload={"summary": asdict(expected)}
            )
        ),
    )
    context = TrustedTenantContext("tenant", "actor", frozenset({MemoryPermission.GOVERN}))
    result = await service.revise_reviewed_value(
        context, "example", idempotency_key="synthetic-key"
    )
    assert result == expected
    service._source_evidence.revise_value.assert_not_awaited()
