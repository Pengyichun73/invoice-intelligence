"""审核入队只检查保存来源，执行前完整资格校验不能绕过。"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_released_extraction_binding import service_for_release

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.extraction_workflow import ExtractionWorkflowService
from invoice_intelligence.domain.workflow import (
    FieldReviewDecision,
    HumanCorrection,
    HumanReviewAction,
    WorkflowIdentity,
    WorkflowStatus,
)


async def prepared():
    bindings, artifacts, accuracy = service_for_release()
    snapshot = await bindings.snapshot("tenant")
    saved = {
        "run_id": "run",
        "document_id": "document",
        "document_checksum": "e" * 64,
        "binding": snapshot,
    }
    artifacts.load_run_binding.return_value = deepcopy(saved)
    accuracy.require_record.reset_mock()
    return bindings, artifacts, accuracy, saved


@pytest.mark.asyncio
async def test_review_source_check_skips_scans_but_worker_revalidates_changed_sources():
    bindings, artifacts, accuracy, _ = await prepared()
    accuracy.require_record.side_effect = ResourceConflictError("changed member")
    await bindings.verify_review_source("tenant", "document", "run", "e" * 64)
    artifacts.load_run_binding.assert_awaited_once_with("tenant", "document", "run")
    accuracy.require_record.assert_not_awaited()
    with pytest.raises(ResourceConflictError, match="changed member"):
        await bindings.load("tenant", "document", "run", "e" * 64)
    accuracy.require_record.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "run",
        "document",
        "checksum",
        "tenant",
        "runtime",
        "missing_pin",
        "extra_marker",
        "version",
        "missing",
    ],
)
async def test_review_source_mismatch_stops_without_member_scan(change):
    bindings, artifacts, accuracy, saved = await prepared()
    if change in {"run", "document", "checksum"}:
        saved[
            {"run": "run_id", "document": "document_id", "checksum": "document_checksum"}[change]
        ] = "changed"
    elif change == "tenant":
        saved["binding"]["tenant_id"] = "other"
    elif change == "runtime":
        saved["binding"]["runtime_versions"] = {"schema_version": "old"}
    elif change == "missing_pin":
        del saved["binding"]["semantic_checksum"]
    elif change == "extra_marker":
        saved["binding"]["memory_validation_version"] = "memory-validation-v1"
    elif change == "version":
        saved["binding"]["version"] = "unknown"
    artifacts.load_run_binding.return_value = None if change == "missing" else saved
    with pytest.raises(ResourceConflictError):
        await bindings.verify_review_source("tenant", "document", "run", "e" * 64)
    accuracy.require_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_unbound_review_does_not_create_a_snapshot():
    bindings, artifacts, accuracy, _ = await prepared()
    bindings._release_objects = {}
    artifacts.load_run_binding.return_value = None
    await bindings.verify_review_source("tenant", "document", "run", "e" * 64)
    accuracy.require_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_validation_review_keeps_its_existing_verification_contract():
    bindings, artifacts, _, saved = await prepared()
    saved["binding"]["purpose"] = "accuracy_validation"
    artifacts.load_run_binding.return_value = saved
    bindings.load = AsyncMock()
    await bindings.verify_review_source("tenant", "document", "run", "e" * 64)
    bindings.load.assert_awaited_once_with("tenant", "document", "run", "e" * 64)


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_submission_queues_original_decision_with_lease_and_checkpoint_without_scan(
    duplicate,
):
    bindings, _, accuracy, _ = await prepared()
    accuracy.require_record.side_effect = AssertionError("Submission must not scan members")
    identity = WorkflowIdentity("thread", "run", "document")
    run = SimpleNamespace(identity=identity, status=WorkflowStatus.PENDING_REVIEW)
    document = SimpleNamespace(document_id="document", checksum="e" * 64)
    repository = SimpleNamespace(
        get_run=AsyncMock(return_value=run), get_document=AsyncMock(return_value=document)
    )
    queue = SimpleNamespace(
        has_resume=AsyncMock(return_value=duplicate), enqueue_resume=AsyncMock(return_value=run)
    )
    runner = SimpleNamespace(get_pending_checkpoint_id=AsyncMock(return_value="checkpoint"))
    service = ExtractionWorkflowService(
        runner,
        repository,
        repository,
        repository,
        extraction_queue=queue,
        isolated_bindings=bindings,
    )
    correction = HumanCorrection(
        None,
        (
            FieldReviewDecision(
                "invoice_number", HumanReviewAction.CONFIRM_INCORRECT, "not_visible", None
            ),
        ),
        "reviewer",
        "InvoiceExtraction",
    )
    result = await service.submit_review(
        "run",
        correction,
        "stable-key",
        "tenant",
        trace_id="trace",
        review_id="review",
        expected_review_revision=3,
        review_lease_token="lease",
    )
    assert result is run
    accuracy.require_record.assert_not_awaited()
    if duplicate:
        queue.enqueue_resume.assert_not_awaited()
        repository.get_document.assert_not_awaited()
    else:
        args, kwargs = queue.enqueue_resume.call_args
        assert args == (identity, "tenant", correction)
        assert kwargs["review_id"] == "review"
        assert kwargs["expected_revision"] == 3
        assert kwargs["lease_token"] == "lease"
        assert kwargs["checkpoint_id"] == "checkpoint"
        assert kwargs["trace_id"] == "trace"
