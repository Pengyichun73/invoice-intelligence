"""发布累计预算和逻辑预算使用真实SQLite事务、Mock传输。"""

from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.model_observability import ModelCallEvent
from invoice_intelligence.infrastructure.persistence.sqlalchemy_model_observability import (
    SQLAlchemyModelCallRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    ExtractionRunRow,
    ExtractionWorkItemRow,
)


def event(run="run_catalog", identity="one", tenant="tenant"):
    return ModelCallEvent(
        event_id=sha256((tenant + run + identity).encode()).hexdigest(),
        tenant_id=tenant,
        source_type="extraction",
        source_id="task",
        run_id=run,
        batch_id=None,
        trace_id=None,
        operation="request_budget",
        provider="qwen",
        model_version="mock",
        execution_id="synthetic",
        call_number=0,
        attempt_number=0,
        outcome="reserved",
        latency_ms=0,
        input_tokens=None,
        output_tokens=None,
        estimated_cost=None,
        occurred_at=datetime.now(UTC),
    )


@pytest.fixture
def store():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    yield engine, SQLAlchemyModelCallRepository(engine)
    engine.dispose()


def reserve(engine, repository, item):
    with Session(engine) as session, session.begin():
        return repository._reserve_in_session(session, item, 3)


@pytest.mark.asyncio
async def test_no_logical_cap_preserves_count_and_publication_authorization(store):
    engine, repository = store
    await repository.register_publication_budget("tenant", "run_catalog", "f" * 64, "catalog", 7)
    for attempt in range(1, 8):
        restarted = SQLAlchemyModelCallRepository(engine)
        with Session(engine) as session, session.begin():
            assert restarted._reserve_in_session(session, event(), None) == attempt
    with Session(engine) as session, session.begin():
        assert repository._reserve_in_session(session, event(), None) is None
    status = await repository.publication_budget_status("tenant", "f" * 64)
    assert status["reserved"] == 7 and status["remaining"] == 0
    with Session(engine) as session, session.begin():
        assert repository._reserve_in_session(session, event(tenant="other"), None) == 1


@pytest.mark.asyncio
async def test_manual_fresh_run_has_no_logical_or_total_cap(store):
    engine, repository = store
    publication = "d" * 64
    await repository.register_publication_budget("tenant", "parent", publication, "memory", 1)
    assert reserve(engine, repository, event("parent")) == 1
    failed_parent(engine, "parent")
    permit = {
        "version": "manual-validation-resubmission-v1",
        "execution_mode": "fresh",
        "actor_id": "trusted",
        "reason": "independent authorized",
        "submission_id": "b" * 32,
        "previous_run_id": "parent",
        "previous_preview_reference": {"object_id": "saved", "checksum": "a" * 64},
    }
    await repository.register_publication_budget(
        "tenant",
        "fresh",
        publication,
        "memory",
        1,
        previous_run_id="parent",
        retry_authorization=permit,
    )
    for attempt in range(1, 9):
        with Session(engine) as session, session.begin():
            assert repository._reserve_in_session(session, event("fresh"), None) == attempt
    status = await repository.publication_budget_status("tenant", publication)
    assert status["reserved"] == 9 and status["remaining"] == 0


@pytest.mark.asyncio
async def test_two_validations_and_changed_models_share_cumulative_budget(store):
    engine, repository = store
    publication = "a" * 64
    await repository.register_publication_budget("tenant", "run_catalog", publication, "catalog", 4)
    await repository.register_publication_budget("tenant", "run_memory", publication, "memory", 4)
    assert reserve(engine, repository, event()) == 1
    assert reserve(engine, repository, event()) == 2
    assert reserve(engine, repository, event()) == 3
    assert reserve(engine, repository, event()) is None
    assert reserve(engine, repository, event("run_memory")) == 1
    assert reserve(engine, repository, event("run_memory", "another")) is None
    assert reserve(engine, repository, replace(event(), model_version="changed")) is None
    restarted = SQLAlchemyModelCallRepository(engine)
    await restarted.register_publication_budget("tenant", "run_catalog", publication, "catalog", 4)
    summary = await restarted.publication_budget_status("tenant", publication)
    assert summary["reserved"] == 4 and summary["remaining"] == 0
    await restarted.register_publication_budget("other", "run_catalog", publication, "catalog", 4)
    assert reserve(engine, restarted, event(tenant="other")) == 1


@pytest.mark.asyncio
async def test_budget_cannot_expand_add_phase_or_retroactively_authorize(store):
    engine, repository = store
    await repository.register_publication_budget("tenant", "run_catalog", "a" * 64, "catalog", 2)
    for run, publication, phase, limit in (
        ("run_catalog", "a" * 64, "catalog", 3),
        ("run_other", "a" * 64, "catalog", 2),
        ("run_catalog", "b" * 64, "catalog", 2),
    ):
        with pytest.raises(ResourceConflictError):
            await repository.register_publication_budget("tenant", run, publication, phase, limit)
    assert reserve(engine, repository, event("legacy")) == 1
    with pytest.raises(ResourceConflictError, match="after model activity"):
        await repository.register_publication_budget("tenant", "legacy", "a" * 64, "memory", 2)


@pytest.mark.asyncio
async def test_failed_transaction_does_not_partially_consume_budget(store):
    engine, repository = store
    await repository.register_publication_budget("tenant", "run_catalog", "a" * 64, "catalog", 2)
    with pytest.raises(RuntimeError):
        with Session(engine) as session, session.begin():
            assert repository._reserve_in_session(session, event(), 3) == 1
            raise RuntimeError("synthetic")
    assert (await repository.publication_budget_status("tenant", "a" * 64))["reserved"] == 0
    assert reserve(engine, repository, event()) == 1


@pytest.mark.asyncio
async def test_manual_resubmissions_have_no_attempt_cap_but_preserve_send_budget(store):
    engine, repository = store
    publication = "b" * 64
    await repository.register_publication_budget("tenant", "first", publication, "memory", 1)
    previous = "first"
    for number in range(2, 14):
        failed_parent(engine, previous)
        run = f"manual_{number}"
        permit = {
            "version": "manual-validation-resubmission-v1",
            "actor_id": "trusted",
            "reason": "manual",
            "submission_id": f"{number:032x}",
            "previous_run_id": previous,
            "previous_preview_reference": {"object_id": "saved", "checksum": "a" * 64},
        }
        for _ in range(2):
            await repository.register_publication_budget(
                "tenant",
                run,
                publication,
                "memory",
                1,
                previous_run_id=previous,
                retry_authorization=permit,
            )
        previous = run
    status = await repository.publication_budget_status("tenant", publication)
    assert len(status["run_history"]["memory"]) == 13
    assert reserve(engine, repository, event(previous)) == 1
    assert reserve(engine, repository, event(previous, "second")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["ready", "lease", "processing", "failed", "pending", "running", "tenant", "stale"]
)
async def test_fresh_budget_accepts_completed_review_with_all_tasks_ended(store, mode):
    engine, repository = store
    publication = "d" * 64
    await repository.register_publication_budget("tenant", "parent", publication, "memory", 1)
    assert reserve(engine, repository, event("parent")) == 1
    failed_parent(
        engine,
        "parent",
        tenant="other" if mode == "tenant" else "tenant",
        status="failed"
        if mode == "failed"
        else "processing"
        if mode == "running"
        else "pending_review"
        if mode == "pending"
        else "completed",
    )
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            ExtractionWorkItemRow(
                task_id="resume_parent",
                run_id="parent",
                tenant_id="tenant",
                kind="resume",
                status="processing" if mode == "processing" else "done",
                request_hash="review",
                attempt_count=1,
                claim_token="active" if mode == "lease" else None,
                created_at=now,
                updated_at=now,
            )
        )
    previous = "stale" if mode == "stale" else "parent"
    permit = {
        "version": "manual-validation-resubmission-v1",
        "execution_mode": "fresh",
        "actor_id": "actor",
        "reason": "fresh authorized",
        "submission_id": "e" * 32,
        "previous_run_id": previous,
        "previous_preview_reference": {"object_id": "old", "checksum": "a" * 64},
    }

    async def register():
        await repository.register_publication_budget(
            "tenant",
            "fresh",
            publication,
            "memory",
            1,
            previous_run_id=previous,
            retry_authorization=permit,
        )

    if mode not in {"ready", "failed", "pending"}:
        with pytest.raises(ResourceConflictError):
            await register()
        return
    await register()
    await register()
    assert reserve(engine, repository, event("fresh")) == 1
    status = await repository.publication_budget_status("tenant", publication)
    assert status["run_history"]["memory"] == ["parent", "fresh"]
    assert status["reserved"] == 2 and status["remaining"] == 0


@pytest.mark.asyncio
async def test_fresh_submissions_exceed_attempt_and_total_limits_with_durable_accounting(store):
    engine, repository = store
    publication = "e" * 64
    await repository.register_publication_budget("tenant", "initial", publication, "memory", 1)
    assert reserve(engine, repository, event("initial")) == 1
    previous = "initial"
    for number in range(2, 35):
        failed_parent(engine, previous)
        run = f"independent_{number}"
        permit = {
            "version": "manual-validation-resubmission-v1",
            "execution_mode": "fresh",
            "actor_id": "trusted",
            "reason": "independent authorized",
            "submission_id": f"{number:032x}",
            "previous_run_id": previous,
            "previous_preview_reference": {"object_id": "saved", "checksum": "a" * 64},
        }
        for _ in range(2):
            await repository.register_publication_budget(
                "tenant",
                run,
                publication,
                "memory",
                1,
                previous_run_id=previous,
                retry_authorization=permit,
            )
        restarted = SQLAlchemyModelCallRepository(engine)
        for attempt in range(1, 4):
            assert reserve(engine, restarted, event(run)) == attempt
        assert reserve(engine, restarted, event(run)) is None
        previous = run
    summary = await repository.publication_budget_status("tenant", publication)
    assert summary["limit"] == 1
    assert summary["reserved"] == 100 and summary["remaining"] == 0
    assert len(summary["run_history"]["memory"]) == 34
    assert reserve(engine, repository, event("initial", "other")) is None
    await repository.register_publication_budget("other", "initial", publication, "memory", 1)
    assert reserve(engine, repository, event("initial", tenant="other")) == 1
    assert reserve(engine, repository, event("initial", "other", tenant="other")) is None


def failed_parent(engine, run_id, *, tenant="tenant", status="failed", lease=None):
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            ExtractionRunRow(
                run_id=run_id,
                tenant_id=tenant,
                thread_id="thread_" + run_id,
                document_id="synthetic",
                status=status,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            ExtractionWorkItemRow(
                task_id="task_" + run_id,
                run_id=run_id,
                tenant_id=tenant,
                kind="start",
                status="done",
                request_hash="synthetic",
                attempt_count=1,
                claim_token=lease,
                created_at=now,
                updated_at=now,
            )
        )


@pytest.mark.asyncio
async def test_recovery_attempts_preserve_total_and_original_mapping(store):
    engine, repository = store
    publication = "a" * 64
    await repository.register_publication_budget("tenant", "run_catalog", publication, "catalog", 3)
    assert reserve(engine, repository, event()) == 1
    failed_parent(engine, "run_catalog")
    await repository.register_publication_budget(
        "tenant",
        "run_second",
        publication,
        "catalog",
        3,
        previous_run_id="run_catalog",
    )
    await repository.register_publication_budget(
        "tenant",
        "run_second",
        publication,
        "catalog",
        3,
        previous_run_id="run_catalog",
    )
    assert reserve(engine, repository, event("run_second")) == 1
    failed_parent(engine, "run_second")
    await repository.register_publication_budget(
        "tenant",
        "run_third",
        publication,
        "catalog",
        3,
        previous_run_id="run_second",
    )
    assert reserve(engine, repository, event("run_third")) == 1
    assert reserve(engine, repository, event("run_third")) is None
    failed_parent(engine, "run_third")
    with pytest.raises(ResourceConflictError):
        await repository.register_publication_budget(
            "tenant",
            "run_fourth",
            publication,
            "catalog",
            3,
            previous_run_id="run_third",
        )
    summary = await repository.publication_budget_status("tenant", publication)
    assert summary["reserved"] == 3 and summary["remaining"] == 0
    assert summary["run_history"]["catalog"] == ["run_catalog", "run_second", "run_third"]
    await repository.register_publication_budget("tenant", "run_catalog", publication, "catalog", 3)
    assert (await repository.publication_budget_status("tenant", publication))["reserved"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["missing", "tenant", "running", "lease", "stale"])
async def test_recovery_budget_rejects_untrusted_or_inflight_predecessor(store, mode):
    engine, repository = store
    publication = "a" * 64
    await repository.register_publication_budget("tenant", "run_catalog", publication, "catalog", 3)
    if mode != "missing":
        failed_parent(
            engine,
            "run_catalog",
            tenant="other" if mode == "tenant" else "tenant",
            status="processing" if mode == "running" else "failed",
            lease="active" if mode == "lease" else None,
        )
    with pytest.raises(ResourceConflictError):
        await repository.register_publication_budget(
            "tenant",
            "run_second",
            publication,
            "catalog",
            3,
            previous_run_id="stale" if mode == "stale" else "run_catalog",
        )
    assert (await repository.publication_budget_status("tenant", publication))["reserved"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "count", "parent", "actor", "catalog"])
async def test_explicit_text_retries_extend_attempts_once_without_expanding_sends(store, change):
    engine, repository = store
    phase = "catalog" if change == "catalog" else "memory"
    previous = None
    for run in ("first", "second", "third"):
        await repository.register_publication_budget(
            "tenant", run, "a" * 64, phase, 2, previous_run_id=previous
        )
        failed_parent(engine, run)
        previous = run
    permit = {
        "version": "explicit-text-retries-v1",
        "additional_attempts": 2,
        "max_attempts": 5,
        "actor_id": "trusted",
        "reason": "authorized",
        "previous_run_id": "third",
        "previous_preview_reference": {"object_id": "ref", "checksum": "b" * 64},
    }
    if change == "count":
        permit["additional_attempts"] = 4
    elif change == "parent":
        permit["previous_run_id"] = "other"
    elif change == "actor":
        permit["actor_id"] = None

    async def fourth():
        await repository.register_publication_budget(
            "tenant",
            "fourth",
            "a" * 64,
            phase,
            2,
            previous_run_id="third",
            retry_authorization=permit,
        )

    if change:
        with pytest.raises(ResourceConflictError):
            await fourth()
        assert (await repository.publication_budget_status("tenant", "a" * 64))["run_history"][
            phase
        ] == ["first", "second", "third"]
        return
    await fourth()
    await fourth()
    failed_parent(engine, "fourth")
    with pytest.raises(ResourceConflictError):
        await repository.register_publication_budget(
            "tenant",
            "fifth",
            "a" * 64,
            phase,
            2,
            previous_run_id="fourth",
            retry_authorization={**permit, "additional_attempts": 3, "max_attempts": 6},
        )
    await repository.register_publication_budget(
        "tenant", "fifth", "a" * 64, phase, 2, previous_run_id="fourth", retry_authorization=permit
    )
    assert reserve(engine, repository, event("fifth", "one")) == 1
    assert reserve(engine, repository, event("fifth", "two")) == 1
    assert reserve(engine, repository, event("fifth", "three")) is None
    failed_parent(engine, "fifth")
    with pytest.raises(ResourceConflictError):
        await repository.register_publication_budget(
            "tenant",
            "sixth",
            "a" * 64,
            phase,
            2,
            previous_run_id="fifth",
            retry_authorization=permit,
        )
    assert (await repository.publication_budget_status("tenant", "a" * 64))["reserved"] == 2
    renewed = {
        **permit,
        "additional_attempts": 1,
        "max_attempts": 6,
        "previous_run_id": "fifth",
        "reason": "medium authorized",
        "previous_authorization": permit,
    }
    await repository.register_publication_budget(
        "tenant", "sixth", "a" * 64, phase, 2, previous_run_id="fifth", retry_authorization=renewed
    )
    await repository.register_publication_budget(
        "tenant", "sixth", "a" * 64, phase, 2, previous_run_id="fifth", retry_authorization=renewed
    )
    assert reserve(engine, repository, event("sixth")) is None
    assert (await repository.publication_budget_status("tenant", "a" * 64))["reserved"] == 2
    failed_parent(engine, "sixth")
    with pytest.raises(ResourceConflictError):
        await repository.register_publication_budget(
            "tenant",
            "seventh",
            "a" * 64,
            phase,
            2,
            previous_run_id="sixth",
            retry_authorization=renewed,
        )
