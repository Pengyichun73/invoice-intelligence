"""配对 API 必须将客户端选择的隔离版本传给服务。"""

from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.api.routes.evaluations import create_memory_benefit_job
from invoice_intelligence.api.schemas.evaluations import CreateMemoryBenefitJobRequest
from invoice_intelligence.application.errors import EvaluationCheckpointError, ResourceConflictError
from invoice_intelligence.domain.governance import TrustedTenantContext


@pytest.mark.parametrize("checkpoint_failure", [False, True])
@pytest.mark.parametrize("suffix", ["v2", "v3"])
def test_http_selected_index_persists_through_service_and_repository(
    tmp_path, checkpoint_failure, suffix,
):
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine

    from invoice_intelligence.api.dependencies import (
        get_evaluation_job_service,
        get_trusted_tenant_context,
    )
    from invoice_intelligence.api.routes.evaluations import router
    from invoice_intelligence.application.ports.memory_gold import GoldCaseFact
    from invoice_intelligence.application.services.evaluation_jobs import EvaluationJobService
    from invoice_intelligence.domain.governance import MemoryPermission
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_evaluation_jobs import (
        SQLAlchemyEvaluationJobRepository,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        Base,
        EvaluationJobReportRow,
        EvaluationJobRow,
        MemoryBenefitJobCaseRow,
    )

    version = f"isolated-pattern-4.0.0-20261006-{suffix}"
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}")
    Base.metadata.create_all(engine, tables=[
        EvaluationJobRow.__table__, MemoryBenefitJobCaseRow.__table__,
        EvaluationJobReportRow.__table__,
    ])
    repository = SQLAlchemyEvaluationJobRepository(engine)
    versions = {"schema_version": "4.0.0", "catalog_version": "catalog-v1",
                "model_version": "synthetic-model", "prompt_version": "prompt-v1",
                "index_version": version}
    fact = GoldCaseFact(
        document_id="document-a", document_checksum="a" * 64, template_group="group-a",
        versions=versions, status="frozen", annotations=(), gold_ref="memory://gold",
        gold_checksum="b" * 64, adjudicator_id="reviewer-a", field_choices={},
        frozen_at=datetime.now(UTC),
    )
    batch = SimpleNamespace(
        active_runtime_bindings=AsyncMock(return_value=versions),
        index_content_digest=AsyncMock(return_value="c" * 64),
        runtime_policy_digest=lambda: "d" * 64,
        run=AsyncMock(side_effect=AssertionError("Wrong index must not reach execution")),
    )
    service = EvaluationJobService(
        repository, gold_repository=SimpleNamespace(get_case=AsyncMock(return_value=fact)),
        memory_benefit_batch=batch,
    )
    context = TrustedTenantContext(
        tenant_id="tenant-a", actor_id="reviewer-a",
        permissions=frozenset({MemoryPermission.READ_EVALUATION}),
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_evaluation_job_service] = lambda: service
    app.dependency_overrides[get_trusted_tenant_context] = lambda: context
    try:
        with TestClient(app) as client:
            response = client.post("/evaluations/memory-benefit-jobs", json={
                "document_ids": ["document-a"], "index_version": version,
            }, headers={"Idempotency-Key": "synthetic-request"})
            assert response.status_code == 200
            body = response.json()
            assert body["index_version"] == version
            assert body["index_isolated"] is True
            assert body["index_content_digest"] == "c" * 64
            replay = client.post("/evaluations/memory-benefit-jobs", json={
                "document_ids": ["document-a"], "index_version": version,
            }, headers={"Idempotency-Key": "synthetic-request"})
            assert replay.json()["job_id"] == body["job_id"]
        stored = asyncio.run(repository.get_job("tenant-a", body["job_id"]))
        assert stored.index_version == version and stored.index_content_digest == "c" * 64
        assert asyncio.run(repository.get_job("tenant-b", body["job_id"])) is None
        from dataclasses import replace
        claimed = asyncio.run(repository.claim("synthetic-worker", 60, 3))
        if checkpoint_failure:
            batch.run.side_effect = EvaluationCheckpointError("Synthetic checkpoint mismatch")
            executing = claimed
        else:
            executing = replace(claimed, index_isolated=False, index_content_digest=None)
        asyncio.run(service._execute_memory_benefit_job(executing, 60))
        blocked = asyncio.run(repository.get_job("tenant-a", body["job_id"]))
        assert blocked.status.value == "quarantined"
        if checkpoint_failure:
            assert blocked.failure_code == "evaluation.checkpoint_invalid"
            batch.run.assert_awaited_once()
        else:
            assert blocked.failure_code == "evaluation.benefit_conflict"
            batch.run.assert_not_awaited()
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [None, "isolated-v1"])
async def test_route_preserves_selected_index_before_service_validation(version):
    service = AsyncMock()
    service.create_memory_benefit_job.side_effect = ResourceConflictError("index unavailable")
    context = TrustedTenantContext(
        tenant_id="tenant-a", actor_id="reviewer-a", permissions=frozenset(),
    )
    with pytest.raises(ResourceConflictError):
        await create_memory_benefit_job(
            CreateMemoryBenefitJobRequest(document_ids=("document-a",), index_version=version),
            service, context, "request-a",
        )
    args, kwargs = service.create_memory_benefit_job.await_args
    assert args[0] is context
    assert args[1].index_version == version
    assert args[1].document_ids == ("document-a",)
    assert kwargs["idempotency_key"] == "request-a"
