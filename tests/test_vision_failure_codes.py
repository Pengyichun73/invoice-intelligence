"""新旧视觉错误码保持相同分类和评估重试边界。"""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import VisionExtractionError
from invoice_intelligence.application.ports.evaluation_jobs import EvaluationJobRepository
from invoice_intelligence.application.services.evaluation_jobs import EvaluationJobService
from invoice_intelligence.application.services.evaluation_provider_failure import (
    fail_fast_provider_access,
    is_permanent_provider_failure,
    is_vision_response_contract_failure,
    should_abort_evaluation,
)
from invoice_intelligence.application.vision_failure_codes import (
    canonical_vision_failure_code,
    saved_vision_failure_details,
)
from invoice_intelligence.domain.evaluation_jobs import EvaluationJob, EvaluationJobStatus

FAILURES = (
    ("schema_retry_exhausted", "vision.response.contract_invalid", True, True),
    ("payload_policy", "vision.input.payload_policy", True, False),
    ("access_denied", "vision.remote.access_denied", True, False),
    ("request_rejected", "vision.remote.request_rejected", True, False),
    ("request_budget_exhausted", "vision.remote.request_budget_exhausted", True, False),
    ("unavailable", "vision.remote.unavailable", False, False),
    ("remote_error", "vision.remote.error", False, False),
    ("circuit_open", "vision.remote.circuit_open", False, False),
)


def test_saved_failure_details_only_expose_registered_codes():
    assert saved_vision_failure_details(
        "PRIVATE [vision.qwen.schema_retry_exhausted] PRIVATE"
    ) == {
        "provider_failure_code": "vision.response.contract_invalid",
        "legacy_failure_code": "vision.qwen.schema_retry_exhausted",
    }
    assert saved_vision_failure_details("[vision.remote.request_rejected]") == {
        "provider_failure_code": "vision.remote.request_rejected",
    }
    assert saved_vision_failure_details("PRIVATE [vision.unknown.unavailable]") == {}
    assert saved_vision_failure_details(None) == {}


@pytest.mark.parametrize("provider", [None, "qwen", "openai"])
@pytest.mark.parametrize("legacy,canonical,permanent,contract", FAILURES)
def test_new_and_legacy_failure_classification(provider, legacy, canonical, permanent, contract):
    code = canonical if provider is None else f"vision.{provider}.{legacy}"
    error = VisionExtractionError("synthetic", reason_code=code)
    wrapped = RuntimeError("synthetic wrapper")
    wrapped.__cause__ = error
    error.__context__ = wrapped
    assert canonical_vision_failure_code(code) == canonical
    assert is_permanent_provider_failure(wrapped) is permanent
    assert is_vision_response_contract_failure(wrapped) is contract
    assert not should_abort_evaluation(wrapped)
    with fail_fast_provider_access():
        assert should_abort_evaluation(wrapped) is permanent
    assert not should_abort_evaluation(wrapped)


@pytest.mark.parametrize("code", [
    "vision.unknown.schema_retry_exhausted", "vision.qwen.unknown", "unknown",
])
def test_unknown_codes_are_not_inferred(code):
    assert canonical_vision_failure_code(code) == code
    error = VisionExtractionError("synthetic", reason_code=code)
    assert not is_permanent_provider_failure(error)
    assert not is_vision_response_contract_failure(error)


@pytest.mark.parametrize("provider", [None, "qwen", "openai"])
@pytest.mark.parametrize("legacy,canonical,permanent,contract", FAILURES)
async def test_mock_job_preserves_retry_and_persisted_failure_codes(
    provider, legacy, canonical, permanent, contract,
):
    code = canonical if provider is None else f"vision.{provider}.{legacy}"
    error = RuntimeError("synthetic wrapper")
    error.__cause__ = VisionExtractionError("synthetic", reason_code=code)
    repository = AsyncMock(spec=EvaluationJobRepository)
    repository.get_memory_benefit_documents.return_value = ("synthetic-document",)
    batch = AsyncMock()
    batch.run.side_effect = error
    service = EvaluationJobService(repository, memory_benefit_batch=batch)

    async def renew(job, lease_seconds, stop: asyncio.Event):
        await stop.wait()

    service._renew_suite_lease = AsyncMock(side_effect=renew)
    now = datetime.now(UTC)
    job = EvaluationJob(
        job_id="synthetic-job", tenant_id="synthetic-tenant", snapshot_id=None,
        dataset_id="synthetic-gold", dataset_version="synthetic-dataset",
        schema_version="5.0.0", catalog_version="synthetic-catalog",
        index_version="isolated-pattern-5.0.0-synthetic", model_version="synthetic-model",
        prompt_version="synthetic-prompt", threshold_version="synthetic-threshold",
        status=EvaluationJobStatus.RUNNING, attempt_count=1, next_attempt_at=None,
        lease_expires_at=None, worker_id="synthetic-worker", lease_token="synthetic-lease",
        failure_code=None, report=None, created_at=now, updated_at=now,
        evidence_class="memory_benefit", index_content_digest="a" * 64, index_isolated=True,
    )
    await service._execute_memory_benefit_job(job, 60)
    expected = (
        "evaluation.vision_schema_exhausted" if contract
        else "evaluation.provider_permanent_failure" if permanent
        else "evaluation.benefit_provider_failure"
    )
    repository.fail.assert_awaited_once_with(job, expected, retry=not permanent, max_attempts=3)
    repository.complete_memory_benefit.assert_not_awaited()
    batch.run.assert_awaited_once()
