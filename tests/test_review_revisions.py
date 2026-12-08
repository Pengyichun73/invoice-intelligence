"""重新审核的租户、事务、恢复与独立事实验证。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_review_task_service import _engine

from invoice_intelligence.application.errors import (
    BadRequestError,
    ForbiddenError,
    ResourceConflictError,
    ResourceNotFoundError,
    WorkflowPersistenceError,
)
from invoice_intelligence.application.services.review_revisions import ReviewRevisionService
from invoice_intelligence.domain.extraction import ExtractionResult
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.corrections.pydantic import PydanticHumanCorrectionApplier
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    DocumentRow,
    ExtractionResultRow,
    ExtractionRunRow,
    HumanCorrectionRow,
    MemoryAdmissionRecordRow,
    ReviewedExampleRow,
    ReviewRevisionRow,
    ReviewRevisionSourceRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_review_revisions import (
    SQLAlchemyReviewRevisionRepository,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


@pytest.fixture
def fixture():
    engine = _engine()
    now = datetime.now(UTC)
    codec = PydanticExtractionStateCodec()
    invoice = InvoiceExtraction.model_validate(
        {**dict.fromkeys(InvoiceExtraction.model_fields), "invoice_number": "001"}
    )
    payload = codec.dump(ExtractionResult(invoice, (), ()))
    with Session(engine) as session, session.begin():
        session.add(
            DocumentRow(
                document_id="document",
                tenant_id="tenant",
                storage_uri="local://doc",
                mime_type="image/png",
                checksum="a" * 64,
                created_at=now,
            )
        )
        session.add(
            ExtractionRunRow(
                run_id="run",
                thread_id="thread",
                tenant_id="tenant",
                document_id="document",
                status="completed",
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            ExtractionResultRow(
                run_id="run", document_id="document", result_json=payload, created_at=now
            )
        )
        session.add(
            HumanCorrectionRow(
                correction_id="old", run_id="run", correction_json={}, created_at=now
            )
        )
        session.add(
            ReviewedExampleRow(
                example_id="case",
                tenant_id="tenant",
                replay_key="case",
                semantic_fingerprint="case",
                source_feedback_id="feedback",
                document_id="document",
                run_id="run",
                document_type="InvoiceExtraction",
                field_path="invoice_number",
                schema_version="5.0.0",
                catalog_version="catalog",
                model_version_id="model",
                prompt_version_id="prompt",
                label_type="confirmed_correct",
                model_value_json="001",
                reviewed_value_json="001",
                evidence_reference_json={},
                reviewer_id="actor",
                is_reviewed=True,
                is_valid=True,
                created_at=now,
                updated_at=now,
                last_seen_at=now,
            )
        )
        session.add(
            MemoryAdmissionRecordRow(
                example_id="case",
                tenant_id="tenant",
                schema_version="5.0.0",
                status="approved",
                current_decision_id="old-decision",
                policy_version="policy",
                revision=2,
                created_at=now,
                updated_at=now,
            )
        )
    repo = SQLAlchemyReviewRevisionRepository(engine)
    yield engine, repo, payload
    engine.dispose()


async def begin(repo, snapshot=None, key="k", fields=("invoice_number",)):
    state = await repo.context("tenant", "run")
    return await repo.begin(
        "tenant",
        "run",
        actor_id="actor",
        trace_id=None,
        fields=fields,
        reason="核对更正",
        snapshot=snapshot or state["snapshot"],
        key_hash=key,
    )


@pytest.mark.asyncio
async def test_preview_does_not_write_and_begin_suspends_only_selected_sources(fixture):
    engine, repo, original = fixture
    state = await repo.context("tenant", "run")
    assert state["can_reopen"]
    with Session(engine) as session:
        assert session.get(MemoryAdmissionRecordRow, "case").status == "approved"
        assert session.scalar(select(func.count()).select_from(ReviewRevisionRow)) == 0
    task = await begin(repo)
    assert task["status"] == "pending_review"
    assert (await begin(repo, snapshot=task["snapshot"]))["task_id"] == task["task_id"]
    with Session(engine) as session:
        admission = session.get(MemoryAdmissionRecordRow, "case")
        assert admission.status == "suspended" and admission.revision == 3
        assert session.get(ExtractionResultRow, "run").result_json == original
        assert session.get(HumanCorrectionRow, "old").correction_json == {}
        assert session.scalar(select(func.count()).select_from(ReviewRevisionSourceRow)) == 1
    with pytest.raises(ResourceConflictError):
        await begin(repo, key="another")


@pytest.mark.asyncio
async def test_unchosen_case_stays_approved_and_stale_or_cross_tenant_rejected(fixture):
    engine, repo, _ = fixture
    with pytest.raises(ResourceNotFoundError):
        await repo.context("other", "run")
    with pytest.raises(ResourceConflictError):
        await begin(repo, snapshot="b" * 64)
    await begin(repo, fields=("currency",))
    with Session(engine) as session:
        assert session.get(MemoryAdmissionRecordRow, "case").status == "approved"


@pytest.mark.asyncio
async def test_live_admission_lease_rolls_back_whole_reopen(fixture):
    engine, repo, _ = fixture
    with Session(engine) as session, session.begin():
        row = session.get(MemoryAdmissionRecordRow, "case")
        row.worker_id, row.lease_token = "worker", "token"
        row.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    with pytest.raises(ResourceConflictError):
        await begin(repo)
    with Session(engine) as session:
        assert session.get(MemoryAdmissionRecordRow, "case").status == "approved"
        assert session.scalar(select(func.count()).select_from(ReviewRevisionRow)) == 0


@pytest.mark.asyncio
async def test_submit_replay_fences_and_effective_snapshot(fixture):
    _, repo, original = fixture
    task = await begin(repo)
    payload = {
        "document_checksum": "a" * 64,
        "result": {**original, "invoice": {**original["invoice"], "invoice_number": "002"}},
    }
    kwargs = dict(actor_id="actor", revision=1, request_hash="hash", payload=payload)
    saved = await repo.submit("tenant", "run", task["task_id"], **kwargs)
    assert saved["status"] == "submitted"
    assert (await repo.submit("tenant", "run", task["task_id"], **kwargs)) == saved
    with pytest.raises(ResourceConflictError):
        await repo.submit("tenant", "run", task["task_id"], **{**kwargs, "request_hash": "other"})
    with pytest.raises(ResourceConflictError):
        await repo.submit("tenant", "run", task["task_id"], **{**kwargs, "actor_id": "someone"})
    await repo.complete("tenant", task["task_id"], "recovery", ("new",))
    state = await repo.context("tenant", "run")
    assert state["baseline"]["invoice"]["invoice_number"] == "002"
    assert state["original"]["invoice"]["invoice_number"] == "001"


@pytest.mark.asyncio
async def test_service_reuses_applier_validator_and_saved_submission_after_failure(fixture):
    engine, repo, _ = fixture
    task = await begin(repo)
    queries = SQLAlchemyBusinessRepository(engine, PydanticExtractionStateCodec())
    admissions = SimpleNamespace(
        record_review_facts=AsyncMock(side_effect=RuntimeError("dependency"))
    )
    validator = Mock()
    validator.validate.return_value = SimpleNamespace(
        route=SimpleNamespace(value="review_required"),
        field_decisions=(
            SimpleNamespace(
                field_path="invoice_number",
                route=SimpleNamespace(value="review_required"),
                signals=(),
            ),
        ),
    )
    service = ReviewRevisionService(
        repository=repo,
        queries=queries,
        documents=queries,
        recoveries=queries,
        admissions=admissions,
        codec=PydanticExtractionStateCodec(),
        applier=PydanticHumanCorrectionApplier(
            schema_version="5.0.0", vendor_feature_fields=(), template_feature_fields=()
        ),
        validator=validator,
        binding=None,
        schema=InvoiceExtraction,
        artifacts=SimpleNamespace(verify_original_content=AsyncMock(return_value=True)),
    )
    context = TrustedTenantContext("tenant", "actor", frozenset({MemoryPermission.GOVERN}))
    with pytest.raises(ForbiddenError):
        await service.get(TrustedTenantContext("tenant", "actor", frozenset()), "run")
    with pytest.raises(BadRequestError):
        await service.submit(
            context,
            "run",
            task["task_id"],
            revision=1,
            fields=[{"field_path": "currency", "value": "USD"}],
        )
    with pytest.raises(RuntimeError):
        await service.submit(
            context,
            "run",
            task["task_id"],
            revision=1,
            fields=[{"field_path": "invoice_number", "value": "002"}],
        )
    state = await repo.context("tenant", "run")
    assert state["history"][0]["status"] == "submitted"
    assert state["history"][0]["submission"]["result"]["invoice"]["invoice_number"] == "002"
    validator.validate.assert_called_once()
    admissions.record_review_facts.side_effect = queries.save_review_facts

    async def materialize(**kwargs):
        now = datetime.now(UTC)
        lease = await queries.claim_memory_recovery(
            kwargs["tenant_id"],
            kwargs["recovery_id"],
            kwargs["worker_id"],
            now=now,
            lease_expires_at=now + timedelta(minutes=1),
        )
        assert lease is not None
        assert await queries.complete_memory_recovery(
            lease,
            example_ids=("new-case",),
            completed_at=now,
        )
        return SimpleNamespace(status=SimpleNamespace(value="completed"), example_ids=("new-case",))

    admissions.materialize_review_candidates = AsyncMock(side_effect=materialize)
    result = await service.recover(context, "run", task["task_id"])
    assert result["status"] == "completed"
    assert result["example_ids"] == ["new-case"]
    latest = await repo.context("tenant", "run")
    assert latest["baseline"]["invoice"]["invoice_number"] == "002"
    assert latest["original"]["invoice"]["invoice_number"] == "001"
    assert latest["can_reopen"] is True
    assert len(latest["review_history"]) == 2
    assert (
        admissions.record_review_facts.call_args.kwargs["review"].review_revision_id
        == task["task_id"]
    )
    validator.validate.assert_called_once()


@pytest.mark.asyncio
async def test_withdrawn_case_cannot_be_reapproved(fixture):
    from dataclasses import replace

    from invoice_intelligence.domain.admission import (
        MemoryAdmissionDecisionAuthority,
        MemoryAdmissionStatus,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_admission import (
        SQLAlchemyMemoryAdmissionRepository,
    )

    engine, repo, _ = fixture
    await begin(repo)
    admissions = SQLAlchemyMemoryAdmissionRepository(engine)
    last = (await admissions.list_decisions("tenant", "case"))[-1]
    decision = replace(
        last,
        decision_id="next",
        status=MemoryAdmissionStatus.APPROVED,
        previous_status=MemoryAdmissionStatus.SUSPENDED,
        revision=4,
        idempotency_key_hash="next",
        authority=MemoryAdmissionDecisionAuthority.HUMAN_GOVERNOR,
    )
    with pytest.raises(WorkflowPersistenceError, match="withdrawn"):
        await admissions.append_decision(decision, expected_revision=3)


@pytest.mark.parametrize("extra", ["tenant_id", "reviewer_id", "bounding_box"])
def test_revision_api_rejects_client_identity_and_coordinates(extra):
    from pydantic import ValidationError

    from invoice_intelligence.api.routes.review_revisions import SubmitRequest

    with pytest.raises(ValidationError):
        SubmitRequest.model_validate(
            {
                "revision": 1,
                "fields": [{"field_path": "invoice_number", "value": "001", extra: "untrusted"}],
            }
        )


@pytest.mark.asyncio
async def test_changed_document_or_processing_run_rejects_begin(fixture):
    engine, repo, _ = fixture
    state = await repo.context("tenant", "run")
    with Session(engine) as session, session.begin():
        session.get(DocumentRow, "document").checksum = "b" * 64
    with pytest.raises(ResourceConflictError, match="snapshot"):
        await begin(repo, snapshot=state["snapshot"])
    with Session(engine) as session, session.begin():
        session.get(ExtractionRunRow, "run").status = "running"
    with pytest.raises(ResourceConflictError, match="progress"):
        await begin(repo)


@pytest.mark.asyncio
async def test_binding_validation_rejection_logs_reason_without_business_value(caplog):
    from starlette.requests import Request

    from invoice_intelligence.api.errors import _unprocessable
    from invoice_intelligence.application.errors import HumanCorrectionError

    request = Request(
        {"type": "http", "method": "POST", "path": "/memory/review-revisions/run/task/submit"}
    )
    response = await _unprocessable(
        request,
        HumanCorrectionError(
            "Selected OCR reference does not match the reviewed value",
        ),
    )
    assert response.status_code == 422
    record = caplog.records[-1]
    assert record.error_code == "review_binding.value_mismatch"
    assert "Selected OCR" not in record.getMessage()
