"""API只传递可信上下文及受控预检引用，不允许客户端覆盖租户和版本。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from invoice_intelligence.api.dependencies import (
    get_catalog_accuracy_validation_service,
    get_trusted_tenant_context,
)
from invoice_intelligence.api.errors import install_exception_handlers
from invoice_intelligence.api.routes.field_semantics import router
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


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
    app.dependency_overrides[get_catalog_accuracy_validation_service] = lambda: service
    app.dependency_overrides[get_trusted_tenant_context] = lambda: context
    with TestClient(app) as http:
        yield http, service, context


def test_preview_and_start_use_trusted_context_and_exact_reference(client):
    http, service, context = client
    root = "/field-semantics/indexes/semantic"
    reply = http.post(
        root + "/accuracy-validation-previews",
        json={
            "gold_document_id": "gold",
            "targets": ["invoice_number"],
        },
    )
    assert reply.status_code == 200
    service.preview.assert_awaited_once_with(context, "semantic", "gold", ("invoice_number",))
    reference = reply.json()["preview_reference"]
    reply = http.post(
        root + "/accuracy-validations",
        json={
            "preview_reference": reference,
            "reason": "synthetic reason",
        },
        headers={"Idempotency-Key": "request-one"},
    )
    assert reply.status_code == 200
    service.start.assert_awaited_once_with(
        context,
        "semantic",
        reference,
        "synthetic reason",
        "request-one",
    )


def test_independent_attempt_preview_does_not_start_model(client):
    http, service, context = client
    body = {"gold_document_id": "gold", "targets": ["invoice_number"], "previous_run_id": "old-run"}
    assert (
        http.post(
            "/field-semantics/indexes/semantic/accuracy-validation-previews", json=body
        ).status_code
        == 200
    )
    service.new_attempt_preview.assert_awaited_once_with(
        context, "semantic", "gold", ("invoice_number",), "old-run"
    )
    service.start.assert_not_awaited()


@pytest.mark.parametrize("extra", [{"tenant_id": "other"}, {"catalog_version": "other"}])
def test_preview_rejects_client_tenant_or_catalog_override(client, extra):
    http, service, _ = client
    reply = http.post(
        "/field-semantics/indexes/semantic/accuracy-validation-previews",
        json={
            "gold_document_id": "gold",
            "targets": ["invoice_number"],
            **extra,
        },
    )
    assert reply.status_code == 422
    service.preview.assert_not_awaited()


def test_status_uncached_and_reference_pair_required(client):
    http, service, context = client
    root = "/field-semantics/indexes/semantic/accuracy-validation"
    reply = http.get(root)
    assert reply.status_code == 200
    assert reply.headers["Cache-Control"] == "no-store"
    service.status.assert_awaited_once_with(context, "semantic", None)
    service.status.reset_mock()
    assert http.get(root, params={"preview_object_id": "preview"}).status_code == 400
    service.status.assert_not_awaited()


def test_issuance_returns_only_activation_reference(client):
    http, service, context = client
    reply = http.post(
        "/field-semantics/indexes/semantic/accuracy-acceptance",
        json={
            "run_id": "run",
            "gold_document_id": "gold",
            "targets": ["invoice_number"],
        },
    )
    assert reply.status_code == 200
    assert reply.json() == {"object_id": "issued", "checksum": "b" * 64}
    service.issue.assert_awaited_once_with(
        context, "semantic", run_id="run", gold_document_id="gold", targets=("invoice_number",)
    )


def test_catalog_retry_delegates_with_trusted_actor(client):
    http, service, context = client
    reference = {"object_id": "preview", "checksum": "a" * 64}
    assert (
        http.post(
            "/field-semantics/indexes/semantic/accuracy-validation-retries",
            json={
                "preview_reference": reference,
                "run_id": "run",
                "retry_token": "b" * 64,
                "reason": "隔离恢复",
            },
            headers={"Idempotency-Key": "key"},
        ).status_code
        == 200
    )
    service.retry.assert_awaited_once_with(
        context, "semantic", reference, "run", "b" * 64, "隔离恢复", "key"
    )
