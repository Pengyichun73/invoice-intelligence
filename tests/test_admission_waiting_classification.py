"""人工治理等待完成租约，不消耗故障重试，也不改变准入事实。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.ports.admission import MemoryAdmissionWorkLease
from invoice_intelligence.application.services.memory_admission import (
    DeterministicMemoryAdmissionPolicy,
    MemoryAdmissionPolicyConfig,
    MemoryAdmissionService,
)
from invoice_intelligence.application.services.memory_admission_worker import MemoryAdmissionWorker
from invoice_intelligence.application.services.memory_quality_validation import FieldRiskLevel
from invoice_intelligence.domain.admission import (
    MemoryAdmissionRecommendation,
    MemoryAdmissionStatus,
    MemoryAssessmentSource,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_admission import (
    SQLAlchemyMemoryAdmissionRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    MemoryAdmissionRecordRow,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [True, False])
@pytest.mark.parametrize("review_revision", [True, False])
async def test_service_missing_advisory_requires_human_without_loading_images(
    disabled, review_revision
):
    from dataclasses import replace

    from test_reviewed_source_validation import fixture

    _, example, _, _, admission, _, _ = fixture()
    if review_revision:
        example = replace(
            example,
            evidence_reference=replace(
                example.evidence_reference,
                validation_signals=("review_revision_requires_human_admission",),
            ),
        )
    admission.status = MemoryAdmissionStatus.PENDING
    assessment = SimpleNamespace(
        assessment_id="assessment",
        tenant_id=example.tenant_id,
        example_id=example.example_id,
        source=MemoryAssessmentSource.DETERMINISTIC,
        policy_version="policy",
        created_at=datetime.now(UTC),
        signals=(),
        recommendation=MemoryAdmissionRecommendation.RECOMMEND_APPROVAL,
    )
    service = object.__new__(MemoryAdmissionService)
    service._ownership = AsyncMock(return_value=SimpleNamespace())
    service._extraction_validator = SimpleNamespace(
        validate=Mock(return_value=SimpleNamespace(field_decisions=()))
    )
    service._require_admission = AsyncMock(return_value=admission)
    service._conflicts = SimpleNamespace(list_open_for_example=AsyncMock(return_value=()))
    service._examples = SimpleNamespace(
        get_support_diversity=AsyncMock(return_value=SimpleNamespace())
    )
    service._quality_validator = SimpleNamespace(
        validate=Mock(
            return_value=SimpleNamespace(assessment=assessment, blocking_failure_codes=())
        )
    )
    previous_advice = SimpleNamespace(
        **{
            **vars(assessment),
            "source": MemoryAssessmentSource.MODEL_ADVISORY,
            "assessment_id": "previous-advice",
        }
    )
    service._admissions = SimpleNamespace(
        save_assessment=AsyncMock(return_value=assessment),
        list_assessments=AsyncMock(return_value=(assessment, previous_advice)),
    )
    provider = SimpleNamespace(assess=AsyncMock())
    service._assessment_provider = None if disabled else provider
    service._reviewers = SimpleNamespace(get=AsyncMock(return_value=None))
    service._reviewer_profile_version = "reviewer"
    service._admission_policy = DeterministicMemoryAdmissionPolicy(
        MemoryAdmissionPolicyConfig(
            "policy", {}, frozenset(FieldRiskLevel), dict.fromkeys(FieldRiskLevel, 0.8), 0.8
        )
    )
    service._reconcile_projection = AsyncMock(return_value=False)
    service._load_images = AsyncMock()
    result = SimpleNamespace(field_evidence=(), page_quality=(), ocr_observations=())
    service._revision_quality_inputs = AsyncMock(return_value=(example, result, result))
    outcome = await service.process_admission(
        identity=SimpleNamespace(document_id=example.document_id, run_id=example.run_id),
        tenant_id=example.tenant_id,
        document=SimpleNamespace(),
        original_result=result,
        reviewed_result=result,
        examples=(example,),
    )
    case = outcome.cases[0]
    assert case.processing_disposition == "awaiting_human_governance"
    assert case.processing_reason == (
        "review_revision_requires_human_admission"
        if review_revision
        else "model_provider_disabled"
        if disabled
        else "model_evidence_not_applicable"
    )
    assert case.admission.status is MemoryAdmissionStatus.PENDING
    service._load_images.assert_not_awaited()
    provider.assess.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "disposition", ["awaiting_human_governance", "temporary_dependency_failure"]
)
async def test_worker_distinguishes_manual_wait_from_transient_failure(disposition):
    worker = object.__new__(MemoryAdmissionWorker)
    example = SimpleNamespace(run_id="run", document_id="doc", source_event_id=None)
    worker._examples = SimpleNamespace(get_for_governance=AsyncMock(return_value=example))
    worker._model_calls = None
    worker._validate_correction_event = AsyncMock()
    worker._business = SimpleNamespace(
        get_run=AsyncMock(
            return_value=SimpleNamespace(identity=SimpleNamespace(document_id="doc"))
        ),
        get_result=AsyncMock(return_value=SimpleNamespace(document_id="doc", payload={})),
    )
    worker._documents = SimpleNamespace(get_document=AsyncMock(return_value=SimpleNamespace()))
    worker._codec = SimpleNamespace(load=Mock(return_value=SimpleNamespace()))
    worker._output_schema = object
    case = SimpleNamespace(
        admission=SimpleNamespace(status=MemoryAdmissionStatus.PENDING),
        advisory_error_code="RemoteInferenceError"
        if disposition == "temporary_dependency_failure"
        else None,
        processing_disposition=disposition,
        processing_reason="model_provider_disabled",
    )
    worker._service = SimpleNamespace(
        process_admission=AsyncMock(return_value=SimpleNamespace(cases=(case,)))
    )
    worker._complete = AsyncMock()
    worker._retry_or_quarantine = AsyncMock()
    worker._quarantine = AsyncMock()
    lease = SimpleNamespace(tenant_id="tenant", example_id="case")
    await worker._process_lease(lease)
    if disposition == "awaiting_human_governance":
        worker._complete.assert_awaited_once_with(
            lease,
            MemoryAdmissionStatus.PENDING,
            error_code="awaiting_human.model_provider_disabled",
        )
        worker._retry_or_quarantine.assert_not_awaited()
    else:
        worker._retry_or_quarantine.assert_awaited_once_with(
            lease, example, "model_advisory_unavailable"
        )
        worker._complete.assert_not_awaited()
    assert case.admission.status is MemoryAdmissionStatus.PENDING


@pytest.mark.asyncio
async def test_complete_claim_stops_scheduling_with_lease_cas_and_preserves_attempts():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    MemoryAdmissionRecordRow.__table__.create(engine)
    now = datetime.now(UTC)
    lease = MemoryAdmissionWorkLease(
        "tenant", "case", "worker", "lease", 1, now + timedelta(minutes=1)
    )
    with Session(engine) as session, session.begin():
        session.add(
            MemoryAdmissionRecordRow(
                example_id="case",
                tenant_id="tenant",
                status="pending",
                current_decision_id="decision",
                policy_version="policy",
                schema_version="5.0.0",
                revision=1,
                worker_id="worker",
                lease_token="lease",
                lease_expires_at=lease.lease_expires_at,
                attempt_count=1,
                next_attempt_at=now,
                created_at=now,
                updated_at=now,
            )
        )
    repository = SQLAlchemyMemoryAdmissionRepository(engine)
    stale = MemoryAdmissionWorkLease("tenant", "case", "worker", "stale", 1, lease.lease_expires_at)
    assert not await repository.complete_claim(
        stale, error_code="awaiting_human.model_provider_disabled", error_at=now
    )
    assert await repository.complete_claim(
        lease, error_code="awaiting_human.model_provider_disabled", error_at=now
    )
    assert not await repository.complete_claim(
        lease, error_code="awaiting_human.model_provider_disabled", error_at=now
    )
    with Session(engine) as session:
        row = session.scalar(select(MemoryAdmissionRecordRow))
        assert row.status == "pending" and row.attempt_count == 1 and row.revision == 1
        assert row.current_decision_id == "decision"
        assert row.next_attempt_at is None and row.lease_token is None
    engine.dispose()
