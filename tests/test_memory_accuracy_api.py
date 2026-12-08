"""案例验收 API 不接受客户端租户或目录，仅读写独立验收记录。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from invoice_intelligence.api.dependencies import (
    get_memory_accuracy_validation_service,
    get_trusted_tenant_context,
)
from invoice_intelligence.api.errors import install_exception_handlers
from invoice_intelligence.api.routes.memory import router
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


def test_repaired_completed_validation_status_retains_typed_recovery(client):
    http, service, _ = client
    recovery = {
        "version": "validation-contract-repair-reuse-v1",
        "reason_code": "rejected_pattern_output_after_repair",
        "repair_contract": "field-pattern-batch-output-v2",
        "previous_run_id": "old-run",
        "previous_preview_reference": {"object_id": "old-preview", "checksum": "a" * 64},
        "failure_evidence_checksum": "b" * 64,
        "baseline_checksum": "c" * 64,
        "parent_stage_checksums": {
            "baseline": "c" * 64,
            "suggestion": "d" * 64,
            "memory": "e" * 64,
        },
        "available_stages": ["baseline", "suggestion", "memory"],
        "missing_stages": [],
        "recompute_stages": ["suggestion", "memory"],
        "reuse_baseline": True,
        "requires_cost_confirmation": True,
    }
    service.status.return_value = {
        "status": "active",
        "fields": [],
        "checks": [],
        "attempt_number": 4,
        "run_id": "repaired-run",
        "run_status": "completed",
        "recovery": recovery,
    }
    response = http.get("/memory/indexes/case/accuracy-validation")
    assert response.status_code == 200
    assert response.json()["recovery"] == recovery
    assert response.json()["attempt_number"] == 4
    service.start.assert_not_awaited()
    service.retry.assert_not_awaited()


def test_repaired_recovery_response_rejects_unknown_contract_and_incomplete_stages():
    from pydantic import ValidationError

    from invoice_intelligence.api.schemas.memory import RepairedValidationRecoveryResponse

    with pytest.raises(ValidationError):
        RepairedValidationRecoveryResponse.model_validate(
            {
                "version": "validation-contract-repair-reuse-v1",
                "repair_contract": "unknown-contract",
                "parent_stage_checksums": {"baseline": "a" * 64},
            }
        )


@pytest.fixture
def client():
    context = TrustedTenantContext("tenant", "actor", frozenset(MemoryPermission))
    reply = {
        "status": "ready",
        "fields": [],
        "checks": [],
        "preview_reference": {"object_id": "preview", "checksum": "a" * 64},
    }
    service = SimpleNamespace(
        preview=AsyncMock(return_value=reply),
        new_attempt_preview=AsyncMock(return_value=reply),
        retry=AsyncMock(return_value=reply),
        start=AsyncMock(return_value=reply),
        status=AsyncMock(return_value=reply),
        issue=AsyncMock(
            return_value={
                "object_id": "issued",
                "checksum": "b" * 64,
            }
        ),
    )
    app = FastAPI()
    app.include_router(router)
    install_exception_handlers(app)
    app.dependency_overrides[get_memory_accuracy_validation_service] = lambda: service
    app.dependency_overrides[get_trusted_tenant_context] = lambda: context
    with TestClient(app) as http:
        yield http, service, context


def test_memory_preview_start_status_and_issuance_use_trusted_context(client):
    http, service, context = client
    root = "/memory/indexes/case"
    result = http.post(
        root + "/accuracy-validation-previews",
        json={
            "gold_document_id": "gold",
            "targets": ["invoice_number"],
        },
    )
    assert result.status_code == 200
    service.preview.assert_awaited_once_with(context, "case", "gold", ("invoice_number",))
    reference = result.json()["preview_reference"]
    assert (
        http.post(
            root + "/accuracy-validations",
            json={
                "preview_reference": reference,
                "reason": "synthetic",
            },
            headers={"Idempotency-Key": "key"},
        ).status_code
        == 200
    )
    service.start.assert_awaited_once_with(context, "case", reference, "synthetic", "key")
    result = http.get(root + "/accuracy-validation")
    assert result.status_code == 200
    assert result.headers["Cache-Control"] == "no-store"
    incomplete = http.get(root + "/accuracy-validation", params={"preview_object_id": "only"})
    assert incomplete.status_code == 400
    issued = http.post(
        root + "/accuracy-acceptance",
        json={
            "run_id": "run",
            "gold_document_id": "gold",
            "targets": ["invoice_number"],
        },
    )
    assert issued.status_code == 200
    assert issued.json() == {"object_id": "issued", "checksum": "b" * 64}


def test_retry_uses_trusted_context_and_exact_failure_snapshot(client):
    http, service, context = client
    body = {
        "preview_reference": {"object_id": "preview", "checksum": "a" * 64},
        "run_id": "run",
        "retry_token": "b" * 64,
        "reason": "依赖已恢复",
    }
    assert (
        http.post(
            "/memory/indexes/case/accuracy-validation-retries",
            json=body,
            headers={"Idempotency-Key": "retry-key"},
        ).status_code
        == 200
    )
    service.retry.assert_awaited_once_with(
        context, "case", body["preview_reference"], "run", "b" * 64, "依赖已恢复", "retry-key"
    )
    assert (
        http.post(
            "/memory/indexes/case/accuracy-validation-retries", json={**body, "tenant_id": "other"}
        ).status_code
        == 422
    )


def test_independent_attempt_preview_uses_trusted_context_without_start(client):
    http, service, context = client
    body = {"gold_document_id": "gold", "targets": ["invoice_number"], "previous_run_id": "old-run"}
    assert (
        http.post("/memory/indexes/case/accuracy-validation-previews", json=body).status_code == 200
    )
    service.new_attempt_preview.assert_awaited_once_with(
        context, "case", "gold", ("invoice_number",), "old-run"
    )
    service.preview.assert_not_awaited()
    service.start.assert_not_awaited()
    assert (
        http.post(
            "/memory/indexes/case/accuracy-validation-previews", json={**body, "tenant_id": "other"}
        ).status_code
        == 422
    )


@pytest.mark.parametrize(
    "extra",
    [{"tenant_id": "other"}, {"catalog_version": "other"}, {"semantic_index_version": "other"}],
)
def test_memory_preview_rejects_client_binding(client, extra):
    http, service, _ = client
    result = http.post(
        "/memory/indexes/case/accuracy-validation-previews",
        json={
            "gold_document_id": "gold",
            "targets": ["invoice_number"],
            **extra,
        },
    )
    assert result.status_code == 422
    service.preview.assert_not_awaited()
