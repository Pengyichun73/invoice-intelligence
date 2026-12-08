"""集中发布 Router 不接受租户、操作者或运维状态伪造。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from invoice_intelligence.api.dependencies import (
    get_catalog_publication_service,
    get_trusted_tenant_context,
)
from invoice_intelligence.api.routes.field_semantics import router
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


@pytest.fixture
def client():
    service = SimpleNamespace(
        **{
            name: AsyncMock(return_value={"status": "snapshot"})
            for name in (
                "overview",
                "read_overview",
                "preview",
                "create",
                "status",
                "read_status",
                "confirm_cost",
                "activate",
                "recover",
                "recovery_preview",
                "preview_latest",
                "preview_case_recovery",
                "recover_case_projections",
                "governance_check",
            )
        }
    )
    context = TrustedTenantContext("tenant", "operator", frozenset(MemoryPermission))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_catalog_publication_service] = lambda: service
    app.dependency_overrides[get_trusted_tenant_context] = lambda: context
    with TestClient(app) as http:
        yield http, service, context


def test_reads_are_uncached_and_only_cost_endpoint_can_authorize_execution(client):
    http, service, context = client
    path = "/field-semantics/catalog-publications"
    assert http.get(path + "/overview").headers["Cache-Control"] == "no-store"
    assert http.get(path + "/" + "a" * 64).headers["Cache-Control"] == "no-store"
    service.read_overview.assert_awaited_once_with(context)
    service.read_status.assert_awaited_once_with(context, "a" * 64)
    service.overview.assert_not_awaited()
    service.status.assert_not_awaited()
    service.confirm_cost.assert_not_awaited()
    reference = {"object_id": "preview", "checksum": "b" * 64}
    response = http.post(
        path + "/" + "a" * 64 + "/cost-confirmation",
        json={
            "preview_reference": reference,
            "reason": "confirmed",
            "kind": "memory",
        },
    )
    assert response.status_code == 200
    service.confirm_cost.assert_awaited_once_with(
        context, "a" * 64, reference, "confirmed", kind="memory"
    )


def test_new_mode_is_explicit_and_governance_endpoint_requires_digest_and_key(client):
    http, service, context = client
    path = "/field-semantics/catalog-publications"
    options = {"validation_mode": "governance", "release_scope": "field_only"}
    assert (
        http.post(path + "/preview", json={"source_versions": ["source"], **options}).status_code
        == 200
    )
    service.preview.assert_awaited_once_with(context, ("source",), **options)
    assert http.post(path + "/preview-latest", json=options).status_code == 200
    service.preview_latest.assert_awaited_once_with(context, **options)
    endpoint = path + "/publication/governance-check"
    assert http.post(endpoint, json={"expected_digest": "a" * 64}).status_code == 422
    assert (
        http.post(
            endpoint,
            headers={"Idempotency-Key": "check"},
            json={"expected_digest": "a" * 64, "passed": True},
        ).status_code
        == 422
    )
    assert (
        http.post(
            endpoint, headers={"Idempotency-Key": "check"}, json={"expected_digest": "a" * 64}
        ).status_code
        == 200
    )
    service.governance_check.assert_awaited_once_with(context, "publication", "a" * 64, "check")
    service.confirm_cost.assert_not_awaited()


@pytest.mark.parametrize(
    "extra", [{"tenant_id": "other"}, {"actor_id": "other"}, {"paused": True}, {"in_flight": 0}]
)
def test_preview_rejects_client_authority_and_runtime_claims(client, extra):
    http, service, _ = client
    assert (
        http.post(
            "/field-semantics/catalog-publications/preview",
            json={
                "source_versions": ["pending"],
                **extra,
            },
        ).status_code
        == 422
    )
    service.preview.assert_not_awaited()


@pytest.mark.parametrize("fresh", [False, True])
def test_manual_resubmission_is_explicit_and_uses_trusted_context(client, fresh):
    http, service, context = client
    reference = {"object_id": "preview", "checksum": "b" * 64}
    body = {
        "preview_reference": reference,
        "reason": "manual",
        "kind": "memory",
        "resubmission_id": "c" * 32,
    }
    if fresh:
        body["fresh_execution"] = True
    path = "/field-semantics/catalog-publications/" + "a" * 64 + "/cost-confirmation"
    assert http.post(path, json=body).status_code == 200
    service.confirm_cost.assert_awaited_once_with(
        context,
        "a" * 64,
        reference,
        "manual",
        kind="memory",
        resubmission_id="c" * 32,
        **({"fresh_execution": True} if fresh else {}),
    )
    assert http.post(path, json={**body, "resubmission_id": "invalid"}).status_code == 422


def test_snapshot_requires_a_key_and_forwards_trusted_context(client):
    http, service, context = client
    body = {"source_versions": ["pending"], "expected_digest": "a" * 64, "reason": "synthetic"}
    root = "/field-semantics/catalog-publications"
    assert http.post(root, json=body).status_code == 422
    assert http.post(root, json=body, headers={"Idempotency-Key": "request"}).status_code == 200
    service.create.assert_awaited_once_with(context, ("pending",), "a" * 64, "synthetic", "request")


def test_latest_preview_and_recovery_use_trusted_context(client):
    http, service, context = client
    root = "/field-semantics/catalog-publications"
    assert http.post(root + "/preview-latest").status_code == 200
    service.preview_latest.assert_awaited_once_with(context)
    target = root + "/" + "a" * 64
    assert http.post(target + "/case-recovery-preview", json={}).status_code == 200
    service.preview_case_recovery.assert_awaited_once_with(context, "a" * 64, None)
    body = {"expected_digest": "b" * 64, "reason": "synthetic"}
    assert http.post(target + "/case-recovery", json=body).status_code == 200
    service.recover_case_projections.assert_awaited_once_with(
        context,
        "a" * 64,
        "b" * 64,
        "synthetic",
        None,
    )
    assert (
        http.post(target + "/case-recovery", json={**body, "tenant_id": "other"}).status_code == 422
    )


def test_validation_recovery_preview_does_not_confirm_cost(client):
    http, service, context = client
    path = "/field-semantics/catalog-publications/" + "a" * 64 + "/validation-recovery-preview"
    reference = {"object_id": "synthetic", "checksum": "b" * 64}
    body = {"previous_run_id": "run_synthetic", "preview_reference": reference, "kind": "catalog"}
    assert http.post(path, json=body).status_code == 200
    service.recovery_preview.assert_awaited_once_with(
        context,
        "a" * 64,
        "run_synthetic",
        reference,
        kind="catalog",
    )
    service.confirm_cost.assert_not_awaited()
    assert http.post(path, json={**body, "tenant_id": "other"}).status_code == 422


def test_explicit_text_retry_extension_uses_trusted_context_and_bounded_count(client):
    http, service, context = client
    path = "/field-semantics/catalog-publications/" + "a" * 64 + "/validation-recovery-preview"
    reference = {"object_id": "synthetic", "checksum": "b" * 64}
    body = {
        "previous_run_id": "run_synthetic",
        "preview_reference": reference,
        "kind": "memory",
        "additional_attempts": 2,
        "reason": "explicit authorization",
    }
    assert http.post(path, json=body).status_code == 200
    service.recovery_preview.assert_awaited_once_with(
        context,
        "a" * 64,
        "run_synthetic",
        reference,
        kind="memory",
        additional_attempts=2,
        reason="explicit authorization",
    )
    service.confirm_cost.assert_not_awaited()
    for count in (-1, 4, True):
        assert http.post(path, json={**body, "additional_attempts": count}).status_code == 422
