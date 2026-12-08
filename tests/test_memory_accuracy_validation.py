"""案例验收的租户、版本、来源漂移及同一快照恢复；仅用 SQLite 和 Mock。"""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import Session
from test_catalog_accuracy_validation import harness as harness

from invoice_intelligence.application.errors import (
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from invoice_intelligence.application.ports.extraction_queue import FailedExtractionStart
from invoice_intelligence.application.services.memory_accuracy_validation import (
    MemoryAccuracyValidationService,
)
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.workflow import WorkflowStatus
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ExtractionRunRow


@pytest.fixture
def memory_harness(harness):
    h = harness
    fixed = SimpleNamespace(version="catalog", manifest_checksum="m" * 64)
    semantic = SimpleNamespace(
        index_version=IndexVersion("semantic"),
        catalog_version=IndexVersion("catalog"),
        is_active=True,
        is_valid=True,
    )
    h.index.projection_contract = SimpleNamespace(value="field_pattern_v1")
    h.projection.get_index_governance = h.projection.get_index_version

    async def active_semantic(tenant_id, schema_version):
        assert tenant_id == h.context.tenant_id
        assert schema_version == h.accuracy.runtime_versions["schema_version"]
        return semantic

    semantics = SimpleNamespace(
        get_active_index_version=AsyncMock(side_effect=active_semantic),
        verified_index_digest=AsyncMock(return_value="s" * 64),
    )
    manifests = SimpleNamespace(
        require_ready=AsyncMock(return_value=fixed),
        source_report=AsyncMock(
            return_value={
                "items": [
                    {"example_id": "example", "status": "eligible"},
                ]
            }
        ),
    )
    h.artifacts.load_pattern_index_manifest = AsyncMock(
        return_value=(
            {"projection_checksum": "p" * 64},
            "r" * 64,
        )
    )
    h.accuracy.source_facts = AsyncMock(return_value=[{"example_id": "example", "revision": 1}])

    async def verify_pins(tenant, binding, *, kind):
        assert kind == "memory"
        if tenant != h.context.tenant_id or binding["projection_checksum"] != "p" * 64:
            raise ResourceConflictError("Pins changed")

    async def verify_sources(tenant, payload):
        if payload["source_facts"] != h.accuracy.source_facts.return_value:
            raise ResourceConflictError("Sources changed")

    h.accuracy.verify_pins.side_effect = verify_pins

    async def verify_semantic(tenant, binding):
        if binding.get("paired_catalog_acceptance"):
            accepted = await h.accuracy.require_record(
                tenant,
                binding["paired_catalog_acceptance"],
                "catalog",
            )
            if accepted["binding"]["semantic_index_version"] != binding["semantic_index_version"]:
                raise ResourceConflictError("Acceptance changed")
        elif (
            semantic.index_version.value != binding["semantic_index_version"]
            or semantic.catalog_version.value != binding["catalog_version"]
        ):
            raise ResourceConflictError("Active semantic changed")

    h.accuracy.verify_memory_semantic_binding = AsyncMock(side_effect=verify_semantic)
    h.accuracy.verify_memory_preview_source = AsyncMock(side_effect=verify_sources)
    h.accuracy.issue = AsyncMock(return_value={"object_id": "issued", "checksum": "i" * 64})
    h.service = MemoryAccuracyValidationService(
        **h.dependencies,
        manifests=manifests,
        semantics=semantics,
    )
    h.fixed, h.semantic, h.manifests, h.semantics = fixed, semantic, manifests, semantics
    return h


async def preview(h):
    await h.repository.save_document(
        DocumentReference("document", "memory://original", "image/png", "d" * 64, 10),
        h.context.tenant_id,
    )
    return await h.service.preview(h.context, "case", "document", ("invoice_number",))


async def test_signed_inactive_catalog_preview_does_not_activate_indexes(memory_harness):
    h = memory_harness
    await preview(h)
    candidate = SimpleNamespace(
        index_version=IndexVersion("candidate"),
        catalog_version=IndexVersion("catalog"),
        is_active=False,
        is_valid=True,
    )
    reference = {"object_id": "signed", "checksum": "c" * 64}
    h.accuracy.require_record = AsyncMock(
        return_value={
            "binding": {
                "semantic_index_version": "candidate",
            }
        }
    )
    h.semantics.get_index_version = AsyncMock(return_value=candidate)
    result = await h.service.preview(
        h.context, "case", "document", ("invoice_number",), catalog_acceptance=reference
    )
    assert result["status"] == "ready"
    assert result["binding"]["semantic_index_version"] == "candidate"
    assert result["binding"]["paired_catalog_acceptance"] == reference
    assert result["binding"]["pattern_ranking_policy"] == "readonly-pattern-ranking-v1"
    assert h.semantic.is_active is True
    assert candidate.is_active is False
    h.accuracy.require_record.side_effect = ResourceConflictError("Signature invalid")
    with pytest.raises(ResourceConflictError):
        await h.service.preview(
            h.context, "case", "document", ("invoice_number",), catalog_acceptance=reference
        )


async def start(h, reference, key="request"):
    return await h.service.start(h.context, "case", reference, "隔离测试", key)


@pytest.mark.parametrize(
    "change,code",
    [
        ("catalog", "case_catalog_matches"),
        ("unsealed", "case_index_ready"),
        ("gold", "targets_gold_supported"),
        ("original", "original_matches"),
        ("source", "sources_qualified"),
        ("active", "index_inactive"),
    ],
)
async def test_blocked_preview_never_creates_run_or_reference(memory_harness, change, code):
    h = memory_harness
    if change == "catalog":
        h.fixed.version = "old-catalog"
    elif change == "unsealed":
        h.manifests.require_ready.side_effect = ResourceConflictError("not sealed")
    elif change == "ocr":
        h.dependencies["ocr_readiness"].check_ready.return_value = False
    elif change == "gold":
        h.gold_payload["fields"]["invoice_number"]["value"] = None
    elif change == "original":
        h.artifacts.original_valid = False
    elif change == "source":
        h.accuracy.source_facts.side_effect = ResourceConflictError("source invalid")
    elif change == "active":
        h.index.is_active = True
    result = await preview(h)
    assert result["status"] == "blocked"
    assert not {item["code"]: item["passed"] for item in result["checks"]}[code]
    assert result["preview_reference"] is None
    assert h.queue.enqueued == []
    assert h.artifacts.writes == []


async def test_same_preview_has_single_run_and_persisted_worker_binding(memory_harness):
    h = memory_harness
    result = await preview(h)
    first = await start(h, result["preview_reference"])
    second = await start(h, result["preview_reference"], "another-key")
    assert first["run_id"] == second["run_id"]
    assert len(h.queue.enqueued) == 1
    binding = h.artifacts.bindings[(h.context.tenant_id, "document", first["run_id"])]["binding"]
    assert binding["validation_kind"] == "memory"
    assert binding["validation_targets"] == "invoice_number"
    restored = await h.bindings.load(
        h.context.tenant_id,
        "document",
        first["run_id"],
        "d" * 64,
    )
    assert restored == binding
    h.accuracy.verify_memory_preview_source.assert_awaited()
    h.audit.save_audit.assert_awaited_once()


async def test_preview_scans_members_once_and_rechecks_pins(memory_harness):
    h = memory_harness
    result = await preview(h)
    assert result["status"] == "ready"
    h.accuracy.source_facts.assert_awaited_once()
    h.accuracy.verify_pins.assert_awaited()
    h.accuracy.verify_catalog_preview_source.assert_awaited()


async def test_preview_rejects_catalog_change_during_member_scan(memory_harness):
    h = memory_harness

    async def changed_sources(*args):
        h.semantic.catalog_version = IndexVersion("changed")
        return [{"example_id": "example", "revision": 1}]

    h.accuracy.source_facts.side_effect = changed_sources
    with pytest.raises(ResourceConflictError):
        await preview(h)
    assert not h.artifacts.acceptances


async def test_started_snapshot_readback_does_not_repeat_member_scan(memory_harness):
    h = memory_harness
    result = await preview(h)
    first = await start(h, result["preview_reference"])
    h.accuracy.source_facts.reset_mock()
    h.accuracy.source_facts.side_effect = AssertionError("Member scan must not repeat")
    second = await start(h, result["preview_reference"], "recovery-key")
    assert second["run_id"] == first["run_id"]
    h.accuracy.source_facts.assert_not_awaited()
    assert len(h.queue.enqueued) == 1


async def test_repeated_preview_restores_failed_run_instead_of_offering_start(memory_harness):
    h = memory_harness
    initial = await preview(h)
    started = await start(h, initial["preview_reference"])
    run = await h.repository.get_run(started["run_id"], h.context.tenant_id)
    await h.repository.upsert_status(run.identity, WorkflowStatus.FAILED, h.context.tenant_id)
    repeated = await preview(h)
    assert repeated["status"] == "failed"
    assert repeated["run_id"] == started["run_id"]
    assert repeated["preview_reference"] == initial["preview_reference"]
    assert len(h.queue.enqueued) == 1


@pytest.mark.parametrize("change", ["catalog", "sources", "gold", "original"])
async def test_changes_after_preview_block_start(memory_harness, change):
    h = memory_harness
    result = await preview(h)
    if change == "catalog":
        h.semantic.index_version = IndexVersion("another")
    elif change == "sources":
        h.accuracy.source_facts.return_value = [{"example_id": "example", "revision": 2}]
    elif change == "gold":
        h.gold_payload["gold_checksum"] = "changed"
    else:
        h.artifacts.original_valid = False
    with pytest.raises(ResourceConflictError):
        await start(h, result["preview_reference"])
    assert not h.queue.enqueued


async def test_cross_tenant_preview_is_not_found(memory_harness):
    h = memory_harness
    with pytest.raises(ResourceNotFoundError):
        await h.service.preview(
            replace(h.context, tenant_id="other"), "case", "document", ("invoice_number",)
        )


async def test_ocr_down_after_preview_does_not_block_visual_validation(memory_harness):
    h = memory_harness
    result = await preview(h)
    h.dependencies["ocr_readiness"].check_ready.return_value = False
    started = await start(h, result["preview_reference"])
    assert started["run_id"]
    assert len(h.queue.enqueued) == 1


async def test_issuance_locks_index_gold_and_targets_and_returns_memory_reference(memory_harness):
    h = memory_harness
    result = await preview(h)
    running = await start(h, result["preview_reference"])
    run = await h.repository.get_run(running["run_id"], h.context.tenant_id)
    await h.repository.upsert_status(run.identity, WorkflowStatus.COMPLETED, h.context.tenant_id)
    reference = await h.service.issue(
        h.context,
        "case",
        run_id=run.identity.run_id,
        gold_document_id="document",
        targets=("invoice_number",),
    )
    assert reference["object_id"] == "issued"
    assert h.accuracy.issue.call_args.kwargs["kind"] == "memory"
    h.accuracy.require_record.return_value = {}
    h.accuracy.issue.reset_mock()
    state = await h.service.status(h.context, "case", result["preview_reference"])
    assert state["status"] == "issued"
    h.accuracy.issue.assert_not_awaited()
    assert h.accuracy.require_record.call_args.kwargs["index_version"] == "case"
    h.index.is_active = True
    state = await h.service.status(h.context, "case", result["preview_reference"])
    assert state["status"] == "active"
    h.accuracy.issue.assert_not_awaited()
    h.accuracy.require_record.side_effect = ResourceConflictError("Evidence changed")
    state = await h.service.status(h.context, "case", result["preview_reference"])
    assert state["status"] == "acceptance_failed"
    assert state["acceptance_reference"] is None
    h.accuracy.require_record.side_effect = None
    h.index.is_active = False
    for targets in [("is_seal",), ("invoice_number", "invoice_number")]:
        with pytest.raises(ResourceConflictError):
            await h.service.issue(
                h.context,
                "case",
                run_id=run.identity.run_id,
                gold_document_id="document",
                targets=targets,
            )


async def test_catalog_preview_cannot_be_used_for_case(memory_harness):
    h = memory_harness
    result = await preview(h)
    reference = result["preview_reference"]
    key = (h.context.tenant_id, reference["object_id"], reference["checksum"])
    old = deepcopy(h.artifacts.acceptances[key])
    h.artifacts.acceptances[key]["version"] = "catalog-validation-v1"
    with pytest.raises(ResourceNotFoundError):
        await start(h, reference)
    h.artifacts.acceptances[key] = old


async def test_start_checks_sources_once_and_polling_does_not_rescan_members(memory_harness):
    h = memory_harness
    result = await preview(h)
    h.accuracy.source_facts.reset_mock()
    running = await start(h, result["preview_reference"])
    assert running["status"] == "running"
    h.accuracy.source_facts.assert_awaited_once()
    h.accuracy.source_facts.reset_mock()
    state = await h.service.status(h.context, "case", result["preview_reference"])
    assert state["run_id"] == running["run_id"]
    assert state["status"] == "running"
    h.accuracy.source_facts.assert_not_awaited()


async def test_status_still_rejects_changed_catalog(memory_harness):
    h = memory_harness
    result = await preview(h)
    await start(h, result["preview_reference"])
    h.semantic.catalog_version = IndexVersion("changed")
    state = await h.service.status(h.context, "case", result["preview_reference"])
    assert state["status"] == "blocked"
    assert state["failure_code"] == "snapshot_changed"


async def test_issue_still_rechecks_changed_member_qualification(memory_harness):
    h = memory_harness
    result = await preview(h)
    running = await start(h, result["preview_reference"])
    run = await h.repository.get_run(running["run_id"], h.context.tenant_id)
    await h.repository.upsert_status(run.identity, WorkflowStatus.COMPLETED, h.context.tenant_id)
    h.accuracy.source_facts.return_value = [{"example_id": "example", "revision": 2}]
    h.accuracy.issue.reset_mock()
    with pytest.raises(ResourceConflictError):
        await h.service.issue(
            h.context,
            "case",
            run_id=run.identity.run_id,
            gold_document_id="document",
            targets=("invoice_number",),
        )
    h.accuracy.issue.assert_not_awaited()


async def retryable(h):
    result = await preview(h)
    running = await start(h, result["preview_reference"])
    run = await h.repository.get_run(running["run_id"], h.context.tenant_id)
    await h.repository.upsert_status(run.identity, WorkflowStatus.FAILED, h.context.tenant_id)
    h.dependencies["model_calls"].summarize.return_value = []
    failure = FailedExtractionStart(
        "task", run.identity.run_id, 1, "ResourceConflictError", datetime.now(UTC)
    )

    async def restore(tenant, snapshot, **kwargs):
        assert tenant == h.context.tenant_id and snapshot == failure
        with Session(h.engine) as session, session.begin():
            session.get(
                ExtractionRunRow, run.identity.run_id
            ).status = WorkflowStatus.RECEIVED.value
        return True

    h.service._retry_queue = SimpleNamespace(
        failed_start=AsyncMock(return_value=failure),
        failed_transient_execution=AsyncMock(return_value=False),
        requeue_failed_start=AsyncMock(side_effect=restore),
    )
    state = await h.service.status(h.context, "case", result["preview_reference"])
    return state


async def test_retry_keeps_run_binding_and_is_idempotent(memory_harness):
    h = memory_harness
    state = await retryable(h)
    assert state["retry_allowed"]
    args = (
        h.context,
        "case",
        state["preview_reference"],
        state["run_id"],
        state["retry_token"],
        "已修复依赖",
        "key",
    )
    result = await h.service.retry(*args)
    assert result["run_id"] == state["run_id"]
    assert result["status"] == "running"
    repeated = await h.service.retry(*args)
    assert repeated["run_id"] == state["run_id"]
    h.service._retry_queue.requeue_failed_start.assert_awaited_once()
    records = [
        h.artifacts.acceptances[key]
        for kind, key in h.artifacts.writes
        if kind == "acceptance"
        and h.artifacts.acceptances[key].get("version") == "formal-validation-retry-v1"
    ]
    assert len(records) == 1
    assert records[0]["prior_attempt_count"] == 1


@pytest.mark.parametrize("change", ["token", "sources", "gold", "calls", "run"])
async def test_retry_rejects_unsafe_or_stale_state(memory_harness, change):
    h = memory_harness
    state = await retryable(h)
    if change == "token":
        state["retry_token"] = "0" * 64
    elif change == "sources":
        h.accuracy.source_facts.return_value = [{"example_id": "example", "revision": 2}]
    elif change == "gold":
        h.gold_payload["gold_checksum"] = "changed"
    elif change == "calls":
        h.dependencies["model_calls"].summarize.return_value = [{"attempt_count": 1}]
    else:
        state["run_id"] = "other-run"
    with pytest.raises((ResourceConflictError, ResourceNotFoundError, ServiceUnavailableError)):
        await h.service.retry(
            h.context,
            "case",
            state["preview_reference"],
            state["run_id"],
            state["retry_token"],
            "隔离恢复",
            "key",
        )
    h.service._retry_queue.requeue_failed_start.assert_not_awaited()


async def test_retry_allows_missing_optional_ocr(memory_harness):
    h = memory_harness
    state = await retryable(h)
    h.dependencies["ocr_readiness"].check_ready.return_value = False
    result = await h.service.retry(
        h.context, "case", state["preview_reference"], state["run_id"],
        state["retry_token"], "隔离恢复", "key",
    )
    assert result["run_id"] == state["run_id"]
    h.service._retry_queue.requeue_failed_start.assert_awaited_once()


async def test_retry_recovers_response_after_queue_commit_without_requeue(memory_harness):
    h = memory_harness
    state = await retryable(h)
    complete = h.repository.complete_idempotency
    once = True

    async def crash(operation, *args):
        nonlocal once
        if "memory-validation-retry:" in operation and once:
            once = False
            raise RuntimeError("stub_after_queue_commit")
        return await complete(operation, *args)

    h.repository.complete_idempotency = crash
    args = (
        h.context,
        "case",
        state["preview_reference"],
        state["run_id"],
        state["retry_token"],
        "隔离恢复",
        "key",
    )
    with pytest.raises(RuntimeError, match="stub_after_queue_commit"):
        await h.service.retry(*args)
    result = await h.service.retry(*args)
    assert result["status"] == "running"
    h.service._retry_queue.requeue_failed_start.assert_awaited_once()


async def test_retry_operations_fit_postgresql_column(memory_harness):
    h = memory_harness
    state = await retryable(h)
    claim = h.repository.claim_idempotency

    async def bounded_claim(operation, *args):
        assert len(operation) <= 128
        return await claim(operation, *args)

    h.repository.claim_idempotency = bounded_claim
    result = await h.service.retry(
        h.context,
        "case",
        state["preview_reference"],
        state["run_id"],
        state["retry_token"],
        "恢复执行",
        "key",
    )
    assert result["status"] == "running"
    h.service._retry_queue.requeue_failed_start.assert_awaited_once()


async def test_independent_attempt_retains_failed_run_and_requires_start(memory_harness):
    h = memory_harness
    state = await retryable(h)
    h.service._retry_queue.failed_transient_execution.return_value = True
    prepared = await h.service.new_attempt_preview(
        h.context, "case", "document", ("invoice_number",), state["run_id"]
    )
    repeated = await h.service.new_attempt_preview(
        h.context, "case", "document", ("invoice_number",), state["run_id"]
    )
    assert prepared["preview_reference"] == repeated["preview_reference"]
    assert prepared["previous_run_id"] == state["run_id"]
    assert prepared["attempt_number"] == 2 and prepared["run_id"] is None
    assert len(h.queue.enqueued) == 1
    started = await start(h, prepared["preview_reference"], "new-attempt")
    assert started["run_id"] != state["run_id"]
    assert (
        await h.repository.get_run(state["run_id"], h.context.tenant_id)
    ).status == WorkflowStatus.FAILED
    assert (await start(h, prepared["preview_reference"], "different-key"))["run_id"] == started[
        "run_id"
    ]
    assert len(h.queue.enqueued) == 2


@pytest.mark.parametrize("changed", [False, True])
async def test_recovery_inherits_publication_budget_even_via_independent_entry(
    memory_harness, changed
):
    h = memory_harness
    state = await retryable(h)
    h.service._retry_queue.failed_transient_execution.return_value = True
    prepared = await h.service.new_attempt_preview(
        h.context,
        "case",
        "document",
        ("invoice_number",),
        state["run_id"],
    )
    h.model_calls.publication_budget_for_run.return_value = {
        "publication_id": "a" * 64,
        "phase": "memory",
        "limit": 24,
    }
    h.model_calls.register_publication_budget = AsyncMock()
    if changed:
        with pytest.raises(ResourceConflictError, match="budget changed"):
            await h.service.start(
                h.context,
                "case",
                prepared["preview_reference"],
                "confirmed",
                "recovery",
                publication_budget={"publication_id": "b" * 64, "limit": 24},
            )
        h.model_calls.register_publication_budget.assert_not_awaited()
        assert len(h.queue.enqueued) == 1
    else:
        child = await start(h, prepared["preview_reference"], "recovery")
        h.model_calls.register_publication_budget.assert_awaited_once_with(
            h.context.tenant_id,
            child["run_id"],
            "a" * 64,
            "memory",
            24,
            previous_run_id=state["run_id"],
        )


async def test_saved_baseline_recovery_prepares_once_and_checks_evidence_before_start(
    memory_harness,
):
    from invoice_intelligence.application.ports.extraction_queue import (
        FailedPostprocessingExecution,
    )
    from tests.test_validation_evidence_recovery import evidence_fixture

    h = memory_harness
    state = await retryable(h)
    reference = state["preview_reference"]
    prior = await h.artifacts.load_pattern_acceptance(h.context.tenant_id, **reference)
    evidence = evidence_fixture("document", prior["binding"], reference)
    evidence.stage["run_id"] = state["run_id"]
    h.artifacts.has_isolated_run_stage = evidence.artifacts.has_isolated_run_stage
    h.artifacts.load_isolated_run_stage = evidence.artifacts.load_isolated_run_stage
    h.service._codec = evidence.codec
    h.service._retry_queue.failed_postprocessing_execution = AsyncMock(
        return_value=FailedPostprocessingExecution(state["run_id"], "f" * 64)
    )
    h.extraction._isolated_bindings._retry_queue = h.service._retry_queue
    h.extraction._isolated_bindings._codec = evidence.codec
    h.dependencies["ocr_readiness"].check_ready.return_value = False
    h.dependencies["ocr_readiness"].check_ready.reset_mock()
    prepared = await h.service.new_attempt_preview(
        h.context, "case", "document", ("invoice_number",), state["run_id"]
    )
    repeated = await h.service.new_attempt_preview(
        h.context, "case", "document", ("invoice_number",), state["run_id"]
    )
    assert prepared["preview_reference"] == repeated["preview_reference"]
    assert prepared["recovery"]["reuse_baseline"]
    assert prepared["run_id"] is None and len(h.queue.enqueued) == 1
    h.service._retry_queue.failed_postprocessing_execution.return_value = (
        FailedPostprocessingExecution(state["run_id"], "e" * 64)
    )
    with pytest.raises(ResourceConflictError):
        await start(h, prepared["preview_reference"], "stale")
    assert len(h.queue.enqueued) == 1
    h.service._retry_queue.failed_postprocessing_execution.return_value = (
        FailedPostprocessingExecution(state["run_id"], "f" * 64)
    )
    child = await start(h, prepared["preview_reference"], "confirmed")
    assert child["run_id"] != state["run_id"] and len(h.queue.enqueued) == 2
    assert (
        await h.repository.get_run(state["run_id"], h.context.tenant_id)
    ).status == WorkflowStatus.FAILED
    assert (await start(h, prepared["preview_reference"], "double-click"))["run_id"] == child[
        "run_id"
    ]
    assert len(h.queue.enqueued) == 2
    h.dependencies["ocr_readiness"].check_ready.assert_not_awaited()


@pytest.mark.parametrize("change", ["unsafe", "target", "gold", "tenant", "limit"])
async def test_independent_attempt_rejects_unsafe_changes(memory_harness, change):
    h = memory_harness
    state = await retryable(h)
    h.service._retry_queue.failed_transient_execution.return_value = change != "unsafe"
    context, gold, targets = h.context, "document", ("invoice_number",)
    if change == "target":
        targets = ("buyer_name",)
    if change == "gold":
        gold = "different"
    if change == "tenant":
        context = replace(context, tenant_id="other")
    if change == "limit":
        key = (
            h.context.tenant_id,
            state["preview_reference"]["object_id"],
            state["preview_reference"]["checksum"],
        )
        h.artifacts.acceptances[key]["attempt_number"] = 3
    with pytest.raises((ResourceConflictError, ResourceNotFoundError)):
        await h.service.new_attempt_preview(context, "case", gold, targets, state["run_id"])
    assert len(h.queue.enqueued) == 1


@pytest.mark.parametrize(
    "change", [None, "no_reason", "too_many", "second_extension", "unproven", "renewed"]
)
async def test_exhausted_text_attempt_requires_once_only_explicit_extension(
    memory_harness, monkeypatch, change
):
    from invoice_intelligence.application.services import catalog_accuracy_validation as module

    h = memory_harness
    state = await retryable(h)
    key = (
        h.context.tenant_id,
        state["preview_reference"]["object_id"],
        state["preview_reference"]["checksum"],
    )
    prior = h.artifacts.acceptances[key]
    prior["attempt_number"] = 3
    if change in {"second_extension", "renewed"}:
        prior["retry_authorization"] = {
            "version": "explicit-text-retries-v1",
            "actor_id": "trusted",
            "reason": "authorized",
            "previous_run_id": "parent",
            "previous_preview_reference": state["preview_reference"],
            "additional_attempts": 2,
            "max_attempts": 5,
        }
        if change == "renewed":
            prior["attempt_number"] = 5
    proof = {"reason_code": "reused_visual_text_request_failure", "reuse_baseline": True}
    monkeypatch.setattr(
        module, "recovery_plan", AsyncMock(return_value=None if change == "unproven" else proof)
    )

    async def execute():
        return await h.service.new_attempt_preview(
            h.context,
            "case",
            "document",
            ("invoice_number",),
            state["run_id"],
            additional_attempts=4 if change == "too_many" else 1 if change == "renewed" else 2,
            reason="" if change == "no_reason" else "explicit authorization",
        )

    if change and change != "renewed":
        with pytest.raises(ResourceConflictError):
            await execute()
    else:
        result = await execute()
        assert result["attempt_number"] == (6 if change == "renewed" else 4)
        assert result["retry_authorization"]["max_attempts"] == (6 if change == "renewed" else 5)
        if change == "renewed":
            assert (
                result["retry_authorization"]["previous_authorization"]
                == prior["retry_authorization"]
            )
        assert result["retry_authorization"]["actor_id"] == h.context.actor_id
        assert result["retry_authorization"]["previous_run_id"] == state["run_id"]
    assert len(h.queue.enqueued) == 1


@pytest.mark.parametrize("attempt", [6, 1000])
async def test_explicit_manual_text_submission_ignores_attempt_count(
    memory_harness, monkeypatch, attempt
):
    from invoice_intelligence.application.services import catalog_accuracy_validation as module

    h = memory_harness
    state = await retryable(h)
    key = (
        h.context.tenant_id,
        state["preview_reference"]["object_id"],
        state["preview_reference"]["checksum"],
    )
    h.artifacts.acceptances[key]["attempt_number"] = attempt
    proof = {
        "reason_code": "reused_visual_text_request_failure",
        "reuse_baseline": True,
        "previous_preview_reference": state["preview_reference"],
    }
    monkeypatch.setattr(module, "recovery_plan", AsyncMock(return_value=proof))
    result = await h.service.new_attempt_preview(
        h.context,
        "case",
        "document",
        ("invoice_number",),
        state["run_id"],
        manual_submission="a" * 32,
        reason="manual",
    )
    assert result["attempt_number"] == attempt + 1
    assert result["retry_authorization"]["version"] == "manual-validation-resubmission-v1"
    assert result["retry_authorization"]["actor_id"] == h.context.actor_id
    assert len(h.queue.enqueued) == 1


async def test_retry_limit_is_bound_to_preview_not_request_key(memory_harness):
    h = memory_harness
    state = await retryable(h)
    operation = h.service._scope(
        h.context, "case", "retry", snapshot_checksum=state["preview_reference"]["checksum"]
    )
    for key in ("first", "second", "third"):
        await h.repository.claim_idempotency(operation, key, key, state["run_id"])
        await h.repository.complete_idempotency(operation, key, key, {"run_id": state["run_id"]})
    result = await h.service.status(h.context, "case", state["preview_reference"])
    assert not result["retry_allowed"]
    assert result["retry_block_reason"] == "retry_limit_exhausted"
