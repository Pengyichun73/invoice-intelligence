"""独立重验保留人工事实，不继承旧视觉或绕过签发资格。"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.catalog_accuracy_validation import (
    CatalogAccuracyValidationService,
)
from invoice_intelligence.domain.governance import TrustedTenantContext


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,error,allowed",
    [
        ("completed", "Accuracy publication automatic target missing", True),
        ("completed", None, False),
        ("completed", "Accuracy publication stage binding mismatch", False),
        ("processing", "Accuracy publication automatic target missing", False),
        ("failed", None, True),
        ("failed", "deterministic_failure", False),
    ],
)
async def test_fresh_predecessor_requires_completed_failed_automatic_gate(state, error, allowed):
    service = object.__new__(CatalogAccuracyValidationService)
    service._queries = SimpleNamespace(
        get_run=AsyncMock(
            return_value=SimpleNamespace(
                status=SimpleNamespace(value=state),
            )
        )
    )
    service._assess = AsyncMock(side_effect=ResourceConflictError(error) if error else None)
    service._retry_queue = SimpleNamespace(
        failed_transient_execution=AsyncMock(
            return_value=state == "failed" and error is None,
        ),
        failed_access_execution=AsyncMock(return_value=False),
    )
    context = TrustedTenantContext("tenant", "actor", frozenset())
    if allowed:
        await service._require_fresh_predecessor(context, "index", {}, "previous")
    else:
        with pytest.raises(ResourceConflictError):
            await service._require_fresh_predecessor(context, "index", {}, "previous")
    service._queries.get_run.assert_awaited_once_with("previous", "tenant")


@pytest.mark.asyncio
async def test_explicit_fresh_submission_accepts_verified_access_failure():
    service = object.__new__(CatalogAccuracyValidationService)
    service._queries = SimpleNamespace(
        get_run=AsyncMock(
            return_value=SimpleNamespace(
                status=SimpleNamespace(value="failed"),
            )
        )
    )
    service._retry_queue = SimpleNamespace(
        failed_transient_execution=AsyncMock(return_value=False),
        failed_access_execution=AsyncMock(return_value=True),
    )
    await service._require_fresh_predecessor(
        TrustedTenantContext("tenant", "actor", frozenset()),
        "index",
        {},
        "previous",
    )
    service._retry_queue.failed_access_execution.assert_awaited_once_with("tenant", "previous")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "ready",
        "missing",
        "run",
        "document",
        "binding",
        "human",
        "empty",
        "accepted",
    ],
)
async def test_pending_fresh_requires_complete_automatic_stages(case):
    from invoice_intelligence.domain.extraction import EvidenceSource

    service = object.__new__(CatalogAccuracyValidationService)
    service.validation_kind = "memory"
    service._queries = SimpleNamespace(
        get_run=AsyncMock(
            return_value=SimpleNamespace(
                status=SimpleNamespace(value="pending_review"),
                identity=SimpleNamespace(document_id="document"),
            )
        )
    )
    stage = {
        "run_id": "previous",
        "document_id": "document",
        "binding": {"pin": "fixed", "validation_preview_reference": {"checksum": "a"}},
        "extraction": {},
    }
    if case in {"run", "document"}:
        stage["run_id" if case == "run" else "document_id"] = "other"
    elif case == "binding":
        stage["binding"]["pin"] = "changed"
    service._artifacts = SimpleNamespace(
        load_isolated_run_stage=AsyncMock(
            return_value=None if case == "missing" else stage,
        )
    )
    service._codec = SimpleNamespace(
        load=lambda *args: SimpleNamespace(
            invoice=None if case == "empty" else object(),
            field_evidence=(
                SimpleNamespace(
                    source=EvidenceSource.HUMAN_CORRECTION
                    if case == "human"
                    else EvidenceSource.VISUAL
                ),
            ),
        )
    )
    service._validator = SimpleNamespace(
        validate=lambda result: SimpleNamespace(
            route=SimpleNamespace(value="accepted" if case == "accepted" else "review_required"),
        )
    )
    context = TrustedTenantContext("tenant", "actor", frozenset())
    if case == "ready":
        await service._require_fresh_predecessor(
            context, "index", {"binding": {"pin": "fixed"}}, "previous"
        )
        assert service._artifacts.load_isolated_run_stage.await_count == 3
    else:
        with pytest.raises(ResourceConflictError):
            await service._require_fresh_predecessor(
                context,
                "index",
                {"binding": {"pin": "fixed"}},
                "previous",
            )


@pytest.mark.asyncio
async def test_fresh_preview_drops_inherited_visual_without_changing_original():
    service = object.__new__(CatalogAccuracyValidationService)
    context = TrustedTenantContext("tenant", "actor", frozenset())
    prior = {
        "binding": {
            "validation_recovery": {"old": "visual"},
            "validation_repair_authorization": {"old": "repair"},
            "pin": "fixed",
        },
        "gold": {"document_id": "document"},
        "targets": ["attribute_1"],
        "checks": [],
        "attempt_number": 7,
        "recovery": {"reuse_baseline": True},
        "retry_authorization": {
            "version": "manual-validation-resubmission-v1",
            "actor_id": "actor",
            "reason": "old",
            "previous_run_id": "older",
            "previous_preview_reference": {"object_id": "older", "checksum": "a" * 64},
            "submission_id": "e" * 32,
        },
    }
    original = deepcopy(prior)
    reference = {"object_id": "old", "checksum": "b" * 64}
    run = SimpleNamespace(identity=SimpleNamespace(document_id="document"))
    service._index = AsyncMock(return_value=SimpleNamespace(is_active=False))
    service._queries = SimpleNamespace(get_run=AsyncMock(return_value=run))
    service._load = AsyncMock(return_value=prior)
    service._verify = AsyncMock()
    service._require_fresh_predecessor = AsyncMock()
    service._retry_queue = SimpleNamespace(
        failed_transient_execution=AsyncMock(side_effect=AssertionError("not a failed transport")),
        failed_postprocessing_execution=AsyncMock(side_effect=AssertionError("no visual reuse")),
    )
    service._ocr_readiness = SimpleNamespace(check_ready=AsyncMock(return_value=True))
    service._artifacts = SimpleNamespace(
        load_run_binding=AsyncMock(
            return_value={"binding": {"validation_preview_reference": reference}}
        ),
        store_pattern_acceptance=AsyncMock(return_value=("new", "c" * 64)),
    )
    service._idempotency = SimpleNamespace(
        get_idempotency=AsyncMock(return_value=SimpleNamespace(resource_id="previous")),
        claim_idempotency=AsyncMock(),
        complete_idempotency=AsyncMock(),
    )
    service.status = AsyncMock(return_value={"status": "ready"})
    await service.new_attempt_preview(
        context,
        "index",
        "document",
        ("attribute_1",),
        "previous",
        manual_submission="f" * 32,
        reason="fresh authorized",
        fresh_execution=True,
    )
    saved = service._artifacts.store_pattern_acceptance.await_args.args[2]
    assert prior == original
    assert saved["binding"] == {"pin": "fixed"} and "recovery" not in saved
    assert saved["retry_authorization"]["execution_mode"] == "fresh"
    assert saved["previous_run_id"] == "previous" and saved["attempt_number"] == 8
    assert saved["gold"] == prior["gold"] and saved["targets"] == prior["targets"]
    service._require_fresh_predecessor.assert_awaited_once_with(context, "index", prior, "previous")
