from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from invoice_intelligence.api.dependencies import (
    get_promotion_candidate_service,
    get_transaction_analysis_service,
    get_trusted_tenant_context,
)
from invoice_intelligence.api.errors import install_exception_handlers
from invoice_intelligence.api.routes.promotion import router as promotion_router
from invoice_intelligence.api.routes.transactions import router as transaction_router
from invoice_intelligence.application.errors import ResourceNotFoundError
from invoice_intelligence.domain.governance import TrustedTenantContext
from invoice_intelligence.domain.transactions import RiskAssessment, RiskStatus


class CandidateQueries:
    def __init__(self):
        self.calls = []

    async def get(self, context=None, *, candidate_id, tenant_id=None):
        tenant = context.tenant_id if context else tenant_id
        self.calls.append((tenant, candidate_id))
        if tenant != "tenant-a" or candidate_id == "missing":
            raise ResourceNotFoundError("Candidate was not found")
        if context:
            return RiskAssessment(
                assessment_id="assessment-1", tenant_id=tenant,
                candidate_transaction_id=candidate_id, status=RiskStatus.CONFIRMED,
                idempotency_key_hash="private-idempotency-hash", revision=3,
                created_at=datetime(2026, 11, 26, tzinfo=UTC),
            )
        return SimpleNamespace(
            candidate_id=candidate_id, artifact_id="artifact-1", model_evaluation_id="evaluation-1",
            status="canary", revision=3, dataset_version="dataset-v1", evaluation_run_id="run-1",
            model_version="model-v1", prompt_version="prompt-v1", schema_version="5.0.0",
            index_version="index-v1", threshold_version="threshold-v1", hard_failure_code=None,
            compatibility_errors=(), approved_by="reviewer-a", rejection_reason=None,
        )


@pytest.mark.parametrize(
    "path", ["/model-promotion/candidate-1", "/transactions/candidates/candidate-1"]
)
def test_candidate_get_uses_trusted_context_and_existing_safe_response(path):
    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(promotion_router, prefix="/api/v1")
    app.include_router(transaction_router, prefix="/api/v1")
    service = CandidateQueries()
    app.dependency_overrides[get_promotion_candidate_service] = lambda: service
    app.dependency_overrides[get_transaction_analysis_service] = lambda: service
    tenant = ["tenant-a"]
    app.dependency_overrides[get_trusted_tenant_context] = lambda: TrustedTenantContext(
        tenant_id=tenant[0], actor_id="reviewer-a", permissions=frozenset(),
    )
    client = TestClient(app)
    response = client.get(f"/api/v1{path}?tenant_id=tenant-b")
    assert response.status_code == 200
    assert response.json()["revision"] == 3
    assert service.calls == [("tenant-a", "candidate-1")]
    assert "idempotency_key_hash" not in response.json()
    tenant[0] = "tenant-b"
    foreign = client.get(f"/api/v1{path}")
    missing = client.get(f"/api/v1{path.rsplit('/', 1)[0]}/missing")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()
