"""失败验收复用只接受完整原始baseline，不制造模型输出或调用。"""

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.api.schemas.memory import CatalogValidationResponse
from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.extraction_queue import (
    CompletedPatternExecution,
    FailedPostprocessingExecution,
)
from invoice_intelligence.application.services.document_artifacts import (
    evaluation_extraction_payload,
)
from invoice_intelligence.application.services.validation_recovery import (
    REPAIR_CONTRACT,
    load_recovery_baseline,
    recovery_plan,
    repaired_recovery_plan,
    validation_attempt_limit,
)
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionAnomaly,
    FieldEvidence,
    Readability,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec
from tests.test_field_pattern_matching import fixture


def evidence_fixture(document_id="current", binding=None, reference=None):
    _, _, baseline, _, _, _, _ = fixture()
    invoice = InvoiceExtraction.model_validate(
        {
            **{key: None for key in InvoiceExtraction.model_fields},
            "invoice_number": "TEST123",
        }
    )
    baseline = replace(
        baseline,
        invoice=invoice,
        field_evidence=(
            FieldEvidence(
                "invoice_number",
                EvidenceSource.VISUAL,
                1,
                ("TEST123",),
                Readability.READABLE,
                (),
            ),
        ),
        field_binding_evidence=tuple(
            replace(link, document_id=document_id) for link in baseline.field_binding_evidence
        ),
    )
    codec = PydanticExtractionStateCodec()
    reference = reference or {"object_id": "preview", "checksum": "a" * 64}
    binding = binding or {"tenant_id": "tenant", "runtime_versions": {"schema_version": "5.0.0"}}
    prior = {
        "tenant_id": binding["tenant_id"],
        "binding": binding,
        "gold": {"document_id": document_id, "document_checksum": "d" * 64},
    }
    saved_binding = {**binding, "validation_preview_reference": reference}
    stage = {
        "version": "isolated_extraction_evidence_v1",
        "run_id": "old-run",
        "document_id": document_id,
        "binding": saved_binding,
        "runtime_versions": binding["runtime_versions"],
        "extraction": evaluation_extraction_payload(codec, baseline),
    }
    artifacts = SimpleNamespace(
        has_isolated_run_stage=AsyncMock(
            side_effect=lambda tenant, doc, run, name: name == "baseline"
        ),
        load_isolated_run_stage=AsyncMock(side_effect=lambda *args: deepcopy(stage)),
        load_run_binding=AsyncMock(
            return_value={"binding": saved_binding, "document_checksum": "d" * 64}
        ),
        load_pattern_acceptance=AsyncMock(return_value=prior),
    )
    queue = SimpleNamespace(
        failed_postprocessing_execution=AsyncMock(
            return_value=FailedPostprocessingExecution("old-run", "f" * 64)
        )
    )
    return SimpleNamespace(
        artifacts=artifacts,
        queue=queue,
        codec=codec,
        prior=prior,
        reference=reference,
        stage=stage,
        baseline=baseline,
    )


async def plan(h):
    return await recovery_plan(
        artifacts=h.artifacts,
        queue=h.queue,
        codec=h.codec,
        tenant_id=h.prior["tenant_id"],
        document_id=h.prior["gold"]["document_id"],
        run_id="old-run",
        prior=h.prior,
        reference=h.reference,
    )


async def test_baseline_reuse_is_idempotent_and_retains_original_evidence():
    h = evidence_fixture()
    recovery = await plan(h)
    assert recovery == await plan(h)
    response = CatalogValidationResponse.model_validate(
        {
            "status": "issued",
            "fields": [],
            "checks": [],
            "recovery": recovery,
        }
    )
    assert response.recovery.model_dump(mode="json") == recovery
    binding = {**h.prior["binding"], "validation_recovery": recovery}
    restored = await load_recovery_baseline(
        artifacts=h.artifacts,
        queue=h.queue,
        codec=h.codec,
        tenant_id="tenant",
        document_id="current",
        binding=binding,
    )
    assert restored == h.stage["extraction"]
    assert recovery["missing_stages"] == ["suggestion", "memory"]
    assert recovery["requires_cost_confirmation"]


@pytest.mark.parametrize(
    "change", [None, "no_parent", "parent_failure", "changed_baseline", "cycle", "attempt"]
)
async def test_reused_visual_retry_revalidates_original_execution(change):
    original = evidence_fixture()
    first = await plan(original)
    h = evidence_fixture(
        binding={**original.prior["binding"], "validation_recovery": first},
        reference={"object_id": "second-preview", "checksum": "b" * 64},
    )
    h.prior["attempt_number"] = 2
    h.stage["run_id"] = "second-run"
    h.artifacts.load_pattern_acceptance.side_effect = lambda tenant, oid, checksum: (
        original.prior if oid == "preview" else h.prior
    )
    h.artifacts.load_run_binding.side_effect = lambda tenant, doc, run: (
        original.artifacts.load_run_binding.return_value
        if run == "old-run"
        else {"binding": h.stage["binding"], "document_checksum": "d" * 64}
    )
    h.artifacts.load_isolated_run_stage.side_effect = lambda tenant, doc, run, name: deepcopy(
        original.stage if run == "old-run" else h.stage
    )
    h.queue.failed_postprocessing_execution.side_effect = lambda tenant, run: (
        original.queue.failed_postprocessing_execution.return_value
        if run == "old-run"
        else FailedPostprocessingExecution(
            "second-run", "e" * 64, "reused_visual_text_request_failure"
        )
    )
    if change == "no_parent":
        h.prior["binding"].pop("validation_recovery")
    elif change == "parent_failure":
        original.queue.failed_postprocessing_execution.return_value = None
    elif change == "changed_baseline":
        h.stage["extraction"] = h.codec.dump(replace(h.baseline, raw_ocr_observations=()))
    elif change == "cycle":
        h.prior["binding"]["validation_recovery"]["previous_run_id"] = "second-run"
    elif change == "attempt":
        h.prior["attempt_number"] = 4

    async def execute():
        return await recovery_plan(
            artifacts=h.artifacts,
            queue=h.queue,
            codec=h.codec,
            tenant_id="tenant",
            document_id="current",
            run_id="second-run",
            prior=h.prior,
            reference=h.reference,
        )

    if change is not None:
        with pytest.raises(ResourceConflictError):
            await execute()
        return
    recovered = await execute()
    response = CatalogValidationResponse.model_validate(
        {
            "status": "failed",
            "fields": [],
            "checks": [],
            "recovery": recovered,
        }
    )
    assert response.recovery.model_dump(mode="json") == recovered
    restored = await load_recovery_baseline(
        artifacts=h.artifacts,
        queue=h.queue,
        codec=h.codec,
        tenant_id="tenant",
        document_id="current",
        binding={**h.prior["binding"], "validation_recovery": recovered},
    )
    assert restored == original.stage["extraction"]


@pytest.mark.parametrize(
    "reason",
    [
        "saved_visual_text_request_failure",
        "saved_visual_retrieval_failure",
        "unknown_failure",
    ],
)
async def test_text_request_recovery_keeps_baseline_and_requires_explicit_submission(reason):
    h = evidence_fixture()
    before = deepcopy(h.stage)
    h.queue.failed_postprocessing_execution.return_value = FailedPostprocessingExecution(
        "old-run",
        "f" * 64,
        reason,
    )
    if reason == "unknown_failure":
        with pytest.raises(ResourceConflictError, match="failure kind invalid"):
            await plan(h)
        return
    recovery = await plan(h)
    assert recovery["reason_code"] == reason
    for status in ("ready", "failed", "issued"):
        response = CatalogValidationResponse.model_validate(
            {
                "status": status,
                "fields": [],
                "checks": [],
                "recovery": recovery,
            }
        )
        assert response.recovery.model_dump(mode="json") == recovery
    assert recovery["reuse_baseline"] and recovery["requires_cost_confirmation"]
    binding = {**h.prior["binding"], "validation_recovery": recovery}
    restored = await load_recovery_baseline(
        artifacts=h.artifacts,
        queue=h.queue,
        codec=h.codec,
        tenant_id="tenant",
        document_id="current",
        binding=binding,
    )
    assert restored == before["extraction"] and h.stage == before
    h.queue.failed_postprocessing_execution.return_value = FailedPostprocessingExecution(
        "old-run",
        "f" * 64,
    )
    with pytest.raises(ResourceConflictError, match="execution evidence changed"):
        await load_recovery_baseline(
            artifacts=h.artifacts,
            queue=h.queue,
            codec=h.codec,
            tenant_id="tenant",
            document_id="current",
            binding=binding,
        )


@pytest.mark.parametrize(
    "change",
    ["stage", "binding", "document", "runtime", "human", "missing_ocr", "snapshot", "scope"],
)
async def test_recovery_rejects_changed_or_untrusted_evidence(change):
    h = evidence_fixture()
    recovery = await plan(h)
    binding = {**h.prior["binding"], "validation_recovery": recovery}
    if change == "stage":
        h.stage["run_id"] = "other"
    elif change == "binding":
        h.stage["binding"] = {}
    elif change == "document":
        h.stage["document_id"] = "other"
    elif change == "runtime":
        h.stage["runtime_versions"] = {}
    elif change == "human":
        h.stage["extraction"] = h.codec.dump(
            replace(
                h.baseline,
                field_evidence=(
                    replace(h.baseline.field_evidence[0], source=EvidenceSource.HUMAN_CORRECTION),
                ),
            )
        )
    elif change == "missing_ocr":
        h.stage["extraction"] = h.codec.dump(replace(h.baseline, raw_ocr_observations=()))
    elif change == "snapshot":
        h.queue.failed_postprocessing_execution.return_value = FailedPostprocessingExecution(
            "old-run", "e" * 64
        )
    with pytest.raises(ResourceConflictError):
        await load_recovery_baseline(
            artifacts=h.artifacts,
            queue=h.queue,
            codec=h.codec,
            tenant_id="other" if change == "scope" else "tenant",
            document_id="current",
            binding=binding,
        )


@pytest.mark.parametrize(
    "change", ["no_failure", "no_baseline", "suggestion_present", "memory_present"]
)
async def test_unproven_recovery_does_not_offer_automatic_reuse(change):
    h = evidence_fixture()
    if change == "no_failure":
        h.queue.failed_postprocessing_execution.return_value = None
    else:
        h.artifacts.has_isolated_run_stage.side_effect = lambda tenant, doc, run, name: (
            False
            if change == "no_baseline"
            else name in {"baseline", change.removesuffix("_present")}
        )
    assert await plan(h) is None


@pytest.mark.parametrize("change", [None, "actor", "count", "limit", "reason", "version"])
def test_explicit_retry_limit_requires_bounded_saved_authorization(change):
    permit = {
        "version": "explicit-text-retries-v1",
        "actor_id": "trusted",
        "reason": "authorized",
        "previous_run_id": "failed",
        "previous_preview_reference": {"object_id": "ref", "checksum": "a" * 64},
        "additional_attempts": 2,
        "max_attempts": 5,
    }
    if change == "actor":
        permit["actor_id"] = None
    elif change == "count":
        permit["additional_attempts"] = 4
    elif change == "limit":
        permit["max_attempts"] = 99
    elif change == "reason":
        permit["reason"] = ""
    elif change == "version":
        permit["version"] = "unknown"
    if change:
        with pytest.raises(ResourceConflictError):
            validation_attempt_limit({"retry_authorization": permit})
    else:
        assert validation_attempt_limit({"retry_authorization": permit}) == 5
        assert validation_attempt_limit({}) == 3


@pytest.mark.parametrize("change", [None, "overflow", "nested", "missing_actor"])
def test_successor_retry_authorization_preserves_bounded_ancestry(change):
    previous = {
        "version": "explicit-text-retries-v1",
        "actor_id": "trusted",
        "reason": "first",
        "previous_run_id": "third",
        "previous_preview_reference": {"object_id": "old", "checksum": "a" * 64},
        "additional_attempts": 2,
        "max_attempts": 5,
    }
    permit = {
        **previous,
        "reason": "medium authorized",
        "previous_run_id": "fifth",
        "additional_attempts": 1,
        "max_attempts": 6,
        "previous_authorization": previous,
    }
    if change == "overflow":
        permit.update(additional_attempts=2, max_attempts=7)
    elif change == "nested":
        previous["previous_authorization"] = deepcopy(previous)
    elif change == "missing_actor":
        previous["actor_id"] = None
    if change:
        with pytest.raises(ResourceConflictError):
            validation_attempt_limit({"retry_authorization": permit})
    else:
        assert validation_attempt_limit({"retry_authorization": permit}) == 6
        assert validation_attempt_limit({"retry_authorization": previous}) == 5


def repaired_fixture():
    h = evidence_fixture()
    h.prior["attempt_number"] = 3
    h.prior["binding"]["validation_recovery"] = {"version": "old-recovery"}
    h.stage["binding"] = {**h.prior["binding"], "validation_preview_reference": h.reference}
    h.artifacts.load_run_binding.return_value["binding"] = h.stage["binding"]
    h.stages = {name: deepcopy(h.stage) for name in ("baseline", "suggestion", "memory")}
    h.stages["suggestion"]["extraction"] = h.codec.dump(
        replace(
            h.baseline,
            anomalies=(
                ExtractionAnomaly(
                    "field_pattern.invalid_output_references", "rejected", "invoice_number", None
                ),
            ),
        )
    )
    h.artifacts.load_isolated_run_stage.side_effect = lambda *args: deepcopy(h.stages[args[-1]])
    h.queue.completed_pattern_execution = AsyncMock(
        return_value=CompletedPatternExecution("old-run", "f" * 64)
    )
    return h


async def repaired_plan(h):
    return await repaired_recovery_plan(
        artifacts=h.artifacts,
        queue=h.queue,
        codec=h.codec,
        tenant_id="tenant",
        document_id="current",
        run_id="old-run",
        prior=h.prior,
        reference=h.reference,
    )


async def test_authorized_repair_reuses_baseline_and_preserves_all_parent_stages():
    h = repaired_fixture()
    before = deepcopy(h.stages)
    recovery = await repaired_plan(h)
    binding = {
        **h.prior["binding"],
        "validation_recovery": recovery,
        "validation_repair_authorization": {
            "contract": REPAIR_CONTRACT,
            "previous_run_id": "old-run",
            "previous_preview_reference": h.reference,
            "max_additional_attempts": 1,
            "actor_id": "operator",
        },
    }
    restored = await load_recovery_baseline(
        artifacts=h.artifacts,
        queue=h.queue,
        codec=h.codec,
        tenant_id="tenant",
        document_id="current",
        binding=binding,
    )
    assert restored == h.stages["baseline"]["extraction"]
    assert h.stages == before
    binding.pop("validation_repair_authorization")
    with pytest.raises(ResourceConflictError):
        await load_recovery_baseline(
            artifacts=h.artifacts,
            queue=h.queue,
            codec=h.codec,
            tenant_id="tenant",
            document_id="current",
            binding=binding,
        )


@pytest.mark.parametrize(
    "change", ["execution", "attempt", "no_rejection", "human", "value", "binding"]
)
async def test_repair_rejects_unproven_or_changed_parent(change):
    h = repaired_fixture()
    if change == "execution":
        h.queue.completed_pattern_execution.return_value = None
    elif change == "attempt":
        h.prior["attempt_number"] = 4
    elif change == "no_rejection":
        h.stages["suggestion"] = deepcopy(h.stages["baseline"])
    elif change == "human":
        h.stages["memory"]["extraction"] = h.codec.dump(
            replace(
                h.baseline,
                field_evidence=(
                    replace(h.baseline.field_evidence[0], source=EvidenceSource.HUMAN_CORRECTION),
                ),
            )
        )
    elif change == "value":
        h.stages["memory"]["extraction"] = h.codec.dump(
            replace(
                h.baseline,
                invoice=h.baseline.invoice.model_copy(update={"invoice_number": "other"}),
            )
        )
    else:
        h.stages["memory"]["binding"] = {}
    with pytest.raises(ResourceConflictError):
        await repaired_plan(h)
