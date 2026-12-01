"""仅复用已保存的真实baseline；缺失的模型建议必须重新受控执行。"""

import json
from hashlib import sha256
from typing import Any

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.field_label_matching import (
    PATTERN_BATCH_OUTPUT_CONTRACT,
)
from invoice_intelligence.domain.extraction import EvidenceSource
from invoice_intelligence.domain.invoice import InvoiceExtraction

VERSION = "validation-baseline-reuse-v1"
REPAIR_VERSION = "validation-contract-repair-reuse-v1"
REPAIR_CONTRACT = PATTERN_BATCH_OUTPUT_CONTRACT


def validation_attempt_limit(payload: dict[str, Any]) -> int | float:
    permit = payload.get("retry_authorization")
    if permit is None:
        return 3
    if isinstance(permit, dict) and permit.get("version") == "manual-validation-resubmission-v1":
        if not all(
            permit.get(key)
            for key in (
                "actor_id",
                "reason",
                "previous_run_id",
                "previous_preview_reference",
                "submission_id",
            )
        ):
            raise ResourceConflictError("Manual validation submission authorization invalid")
        return float("inf")
    previous = permit.get("previous_authorization") if isinstance(permit, dict) else None
    if previous is not None and (
        not isinstance(previous, dict) or "previous_authorization" in previous
    ):
        raise ResourceConflictError("Validation retry authorization ancestry invalid")
    base = (
        validation_attempt_limit({"retry_authorization": previous}) if previous is not None else 3
    )
    if (
        not isinstance(permit, dict)
        or permit.get("version") != "explicit-text-retries-v1"
        or type(permit.get("additional_attempts")) is not int
        or not 1 <= permit["additional_attempts"] <= 3
        or permit.get("max_attempts") != base + permit["additional_attempts"]
        or permit["max_attempts"] > 6
        or previous is not None
        and (base == 3 or not isinstance(previous, dict))
        or not permit.get("actor_id")
        or not permit.get("reason")
        or not permit.get("previous_run_id")
        or not permit.get("previous_preview_reference")
    ):
        raise ResourceConflictError("Validation retry authorization invalid")
    return permit["max_attempts"]


async def repaired_recovery_plan(
    *,
    artifacts: Any,
    queue: Any,
    codec: Any,
    tenant_id: str,
    document_id: str,
    run_id: str,
    prior: dict[str, Any],
    reference: dict[str, str],
) -> dict[str, Any]:
    reader = getattr(queue, "completed_pattern_execution", None)
    execution = await reader(tenant_id, run_id) if reader is not None else None
    if execution is None or prior.get("attempt_number") != 3:
        raise ResourceConflictError("Repaired validation execution is not eligible")
    saved = await artifacts.load_run_binding(tenant_id, document_id, run_id)
    expected = {**prior["binding"], "validation_preview_reference": reference}
    if (
        saved is None
        or saved.get("binding") != expected
        or saved.get("document_checksum") != prior["gold"]["document_checksum"]
    ):
        raise ResourceConflictError("Repaired validation parent binding changed")
    stages = {}
    results = {}
    for name in ("baseline", "suggestion", "memory"):
        stage = await artifacts.load_isolated_run_stage(tenant_id, document_id, run_id, name)
        if (
            stage.get("version") != "isolated_extraction_evidence_v1"
            or stage.get("run_id") != run_id
            or stage.get("document_id") != document_id
            or stage.get("binding") != expected
            or stage.get("runtime_versions") != prior["binding"]["runtime_versions"]
        ):
            raise ResourceConflictError("Repaired validation stage binding changed")
        stages[name] = sha256(
            json.dumps(stage, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        results[name] = codec.load(stage["extraction"], InvoiceExtraction)
    baseline = results["baseline"]
    if (
        not baseline.raw_ocr_observations
        or not baseline.field_binding_evidence
        or not any(e.source is EvidenceSource.VISUAL for e in baseline.field_evidence)
        or any(
            e.source is EvidenceSource.HUMAN_CORRECTION
            for result in results.values()
            for e in result.field_evidence
        )
        or any(
            result.current_evidence_reviews
            or result.invoice != baseline.invoice
            or any(
                e.document_id != document_id or e.pattern_matches
                for e in result.field_binding_evidence
            )
            for result in results.values()
        )
        or not any(
            a.code == "field_pattern.invalid_output_references"
            for a in results["suggestion"].anomalies
        )
    ):
        raise ResourceConflictError("Repaired validation rejected-output evidence missing")
    return {
        "version": REPAIR_VERSION,
        "reason_code": "rejected_pattern_output_after_repair",
        "repair_contract": REPAIR_CONTRACT,
        "previous_run_id": run_id,
        "previous_preview_reference": reference,
        "failure_evidence_checksum": execution.evidence_checksum,
        "baseline_checksum": stages["baseline"],
        "parent_stage_checksums": stages,
        "available_stages": ["baseline", "suggestion", "memory"],
        "missing_stages": [],
        "recompute_stages": ["suggestion", "memory"],
        "reuse_baseline": True,
        "requires_cost_confirmation": True,
    }


async def recovery_plan(
    *,
    artifacts: Any,
    queue: Any,
    codec: Any,
    tenant_id: str,
    document_id: str,
    run_id: str,
    prior: dict[str, Any],
    reference: dict[str, str],
    _depth: int = 0,
) -> dict[str, Any] | None:
    if _depth >= 6:
        raise ResourceConflictError("Validation recovery ancestry exceeds limit")
    reader = getattr(queue, "failed_postprocessing_execution", None)
    if reader is None or codec is None:
        return None
    failure = await reader(tenant_id, run_id)
    if failure is None:
        return None
    if failure.reason_code not in {
        "local_postprocessing_failure",
        "saved_visual_text_request_failure",
        "saved_visual_retrieval_failure",
        "reused_visual_text_request_failure",
    }:
        raise ResourceConflictError("Validation recovery failure kind invalid")
    stages = {
        stage: await artifacts.has_isolated_run_stage(tenant_id, document_id, run_id, stage)
        for stage in ("baseline", "suggestion", "memory")
    }
    if stages != {"baseline": True, "suggestion": False, "memory": False}:
        return None
    saved = await artifacts.load_run_binding(tenant_id, document_id, run_id)
    expected = {**prior["binding"], "validation_preview_reference": reference}
    if (
        saved is None
        or saved.get("binding") != expected
        or saved.get("document_checksum") != prior["gold"]["document_checksum"]
    ):
        raise ResourceConflictError("Validation recovery original binding changed")
    stage = await artifacts.load_isolated_run_stage(tenant_id, document_id, run_id, "baseline")
    if (
        stage.get("version") != "isolated_extraction_evidence_v1"
        or stage.get("run_id") != run_id
        or stage.get("document_id") != document_id
        or stage.get("binding") != expected
        or stage.get("runtime_versions") != prior["binding"]["runtime_versions"]
    ):
        raise ResourceConflictError("Validation recovery baseline binding changed")
    if failure.reason_code == "reused_visual_text_request_failure":
        parent = prior["binding"].get("validation_recovery")
        if (
            not isinstance(parent, dict)
            or parent.get("version") != VERSION
            or parent.get("previous_run_id") == run_id
            or not 2 <= prior.get("attempt_number", 0) <= validation_attempt_limit(prior)
        ):
            raise ResourceConflictError("Validation recovery parent proof required")
        original = await load_recovery_baseline(
            artifacts=artifacts,
            queue=queue,
            codec=codec,
            tenant_id=tenant_id,
            document_id=document_id,
            binding=expected,
            _depth=_depth + 1,
        )
        if original != stage["extraction"]:
            raise ResourceConflictError("Validation recovery inherited baseline changed")
    result = codec.load(stage["extraction"], InvoiceExtraction)
    if (
        not result.raw_ocr_observations
        or not result.field_binding_evidence
        or not any(e.source is EvidenceSource.VISUAL for e in result.field_evidence)
        or any(e.source is EvidenceSource.HUMAN_CORRECTION for e in result.field_evidence)
        or result.current_evidence_reviews
        or any(
            e.document_id != document_id or e.pattern_matches for e in result.field_binding_evidence
        )
    ):
        raise ResourceConflictError("Validation recovery baseline evidence incomplete")
    return {
        "version": VERSION,
        "reason_code": failure.reason_code,
        "previous_run_id": run_id,
        "previous_preview_reference": reference,
        "failure_evidence_checksum": failure.evidence_checksum,
        "baseline_checksum": sha256(
            json.dumps(stage, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "available_stages": ["baseline"],
        "missing_stages": ["suggestion", "memory"],
        "reuse_baseline": True,
        "requires_cost_confirmation": True,
    }


async def load_recovery_baseline(
    *,
    artifacts: Any,
    queue: Any,
    codec: Any,
    tenant_id: str,
    document_id: str,
    binding: dict[str, Any],
    _depth: int = 0,
) -> dict[str, Any] | None:
    if _depth >= 6:
        raise ResourceConflictError("Validation recovery ancestry exceeds limit")
    plan = binding.get("validation_recovery")
    if plan is None:
        return None
    if not isinstance(plan, dict) or plan.get("version") not in {VERSION, REPAIR_VERSION}:
        raise ResourceConflictError("Validation recovery contract invalid")
    reference = plan.get("previous_preview_reference")
    if not isinstance(reference, dict) or set(reference) != {"object_id", "checksum"}:
        raise ResourceConflictError("Validation recovery reference invalid")
    prior = await artifacts.load_pattern_acceptance(
        tenant_id, reference["object_id"], reference["checksum"]
    )
    repaired = plan["version"] == REPAIR_VERSION
    if repaired:
        authorization = binding.get("validation_repair_authorization")
        if (
            not isinstance(authorization, dict)
            or authorization.get("contract") != REPAIR_CONTRACT
            or authorization.get("previous_run_id") != plan.get("previous_run_id")
            or authorization.get("previous_preview_reference") != reference
            or authorization.get("max_additional_attempts") != 1
            or not authorization.get("actor_id")
        ):
            raise ResourceConflictError("Repaired validation authorization missing")
    prior_binding = (
        {k: v for k, v in prior.get("binding", {}).items() if k != "validation_recovery"}
        if prior is not None
        else None
    )
    if (
        prior is None
        or prior.get("tenant_id") != tenant_id
        or prior.get("gold", {}).get("document_id") != document_id
        or prior_binding
        != {
            k: v
            for k, v in binding.items()
            if k not in {"validation_recovery", "validation_preview_reference"}
            and (not repaired or k != "validation_repair_authorization")
        }
    ):
        raise ResourceConflictError("Validation recovery snapshot changed")
    planner = repaired_recovery_plan if repaired else recovery_plan
    current = await planner(
        artifacts=artifacts,
        queue=queue,
        codec=codec,
        tenant_id=tenant_id,
        document_id=document_id,
        run_id=plan["previous_run_id"],
        prior=prior,
        reference=reference,
        **({} if repaired else {"_depth": _depth}),
    )
    if current != plan:
        raise ResourceConflictError("Validation recovery execution evidence changed")
    stage = await artifacts.load_isolated_run_stage(
        tenant_id, document_id, plan["previous_run_id"], "baseline"
    )
    if (
        sha256(json.dumps(stage, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        != plan["baseline_checksum"]
    ):
        raise ResourceConflictError("Validation recovery baseline changed")
    return stage["extraction"]
