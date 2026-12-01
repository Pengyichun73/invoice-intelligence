"""Execute immutable frozen-gold pairs and persist only value-free judgments."""

import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from invoice_intelligence.application.errors import (
    EvaluationCheckpointError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.memory_benefit_results import (
    MemoryBenefitResultRepository,
)
from invoice_intelligence.application.ports.memory_effectiveness import PairedBenefitRun
from invoice_intelligence.application.ports.memory_gold import (
    GoldAnnotationRepository,
    GoldCaseFact,
    GoldObjectStore,
)
from invoice_intelligence.application.services.evaluation_provider_failure import (
    fail_fast_provider_access,
)
from invoice_intelligence.application.services.memory_benefit_evaluation import (
    FrozenInvoiceGold,
    MemoryBenefitEvaluationService,
)
from invoice_intelligence.application.services.memory_benefit_summary import (
    summarize_paired_judgments,
)

_LOGGER = logging.getLogger(__name__)


def frozen_dataset_digest(cases: Sequence[GoldCaseFact]) -> str:
    payload = [
        {
            "document_id": case.document_id,
            "document_checksum": case.document_checksum,
            "gold_checksum": case.gold_checksum,
            "template_group": case.template_group,
            "versions": case.versions,
        }
        for case in sorted(cases, key=lambda item: item.document_id)
    ]
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


class MemoryBenefitBatchService:
    def __init__(
        self, documents: DocumentReferenceRepository,
        gold_repository: GoldAnnotationRepository,
        gold_objects: GoldObjectStore,
        evaluator: MemoryBenefitEvaluationService,
        results: MemoryBenefitResultRepository,
    ) -> None:
        self._documents = documents
        self._gold_repository = gold_repository
        self._gold_objects = gold_objects
        self._evaluator = evaluator
        self._results = results

    async def active_value_blind_index_version(self, tenant_id: str) -> str:
        return await self._evaluator.active_value_blind_index_version(tenant_id)

    async def active_runtime_bindings(
        self, tenant_id: str, *, index_version: str | None = None,
    ) -> dict[str, str]:
        return await self._evaluator.active_runtime_bindings(
            tenant_id, **({"index_version": index_version} if index_version else {}),
        )

    async def index_content_digest(self, tenant_id: str, index_version: str) -> str:
        return await self._evaluator.index_content_digest(tenant_id, index_version)

    def runtime_policy_digest(self) -> str:
        return sha256(json.dumps(
            self._evaluator.checkpoint_model_versions(), sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()

    async def run(
        self, tenant_id: str, run_id: str, document_ids: Sequence[str],
        expected_dataset_digest: str, expected_bindings: dict[str, str],
        *, index_content_digest: str | None = None,
        expected_policy_digest: str | None = None,
    ) -> PairedBenefitRun:
        if not tenant_id.strip() or not run_id.strip() or len(run_id) > 64:
            raise ValueError("Benefit run identity is invalid")
        if not document_ids or len(document_ids) != len(set(document_ids)):
            raise ValueError("Benefit run requires distinct source documents")
        if expected_policy_digest is not None and self.runtime_policy_digest() != (
            expected_policy_digest
        ):
            raise ResourceConflictError("Evaluation policies changed after Job creation")
        base = {"job_id": run_id, "tenant_id": tenant_id}
        _LOGGER.info("evaluation_dataset_validation_started", extra={
            **base, "stage": "gold_validation", "case_count": len(document_ids),
        })
        existing = await self._results.get_run(tenant_id, run_id)
        if existing is not None:
            if existing.status != "completed" or (
                existing.dataset_digest != expected_dataset_digest
                or any(
                    getattr(existing, key) != value for key, value in expected_bindings.items()
                )
            ):
                raise ResourceConflictError("Benefit run binding changed")
            _LOGGER.info("evaluation_completed_run_reused", extra={
                **base, "stage": "run_reuse", "case_count": existing.case_count,
            })
            return existing
        gold_cases: list[FrozenInvoiceGold] = []
        gold_facts: list[GoldCaseFact] = []
        checksums: set[str] = set()
        for document_id in document_ids:
            _LOGGER.info("evaluation_gold_loading", extra={
                **base, "stage": "gold_loading", "document_id": document_id,
            })
            case = await self._gold_repository.get_case(tenant_id, document_id)
            document = await self._documents.get_document(document_id, tenant_id)
            if case is None or document is None:
                raise ResourceNotFoundError("Frozen gold case was not found")
            if case.status != "frozen" or not case.gold_ref or not case.gold_checksum:
                raise ResourceConflictError("Gold case is not frozen")
            if case.document_checksum != document.checksum:
                raise ResourceConflictError("Gold source checksum changed")
            if document.checksum in checksums:
                raise ResourceConflictError("Benefit dataset contains repeated source bytes")
            checksums.add(document.checksum)
            gold_facts.append(case)
            try:
                row: Any = json.loads(await self._gold_objects.get(
                    tenant_id, case.gold_ref, case.gold_checksum
                ))
                if not isinstance(row, dict):
                    raise ValueError("Gold object is not a JSON record")
                gold_cases.append(FrozenInvoiceGold.from_row(row, document))
            except (ValueError, UnicodeError) as exc:
                raise ResourceConflictError("Frozen gold object is invalid") from exc
            _LOGGER.info("evaluation_gold_validated", extra={
                **base, "stage": "gold_validated", "document_id": document_id,
            })
        if frozen_dataset_digest(gold_facts) != expected_dataset_digest:
            raise ResourceConflictError("Frozen gold dataset changed")
        pinned = expected_bindings["index_version"] if index_content_digest is not None else None
        if pinned is not None and await self.index_content_digest(tenant_id, pinned) != (
            index_content_digest
        ):
            raise ResourceConflictError("Evaluation index content changed after Job creation")
        if await self.active_runtime_bindings(tenant_id, index_version=pinned) != expected_bindings:
            raise ResourceConflictError("Evaluation runtime changed after Job creation")
        _LOGGER.info("evaluation_dataset_validated", extra={
            **base, "stage": "dataset_validated", "case_count": len(gold_cases),
            "index_version": expected_bindings["index_version"],
        })
        rows: list[dict[str, Any]] = []
        bindings_digest = sha256(json.dumps(
            {**expected_bindings, **self._evaluator.checkpoint_model_versions(),
             "index_content_digest": index_content_digest},
            sort_keys=True, separators=(",", ":")
        ).encode()).hexdigest()
        with fail_fast_provider_access():
            for case_index, (gold, fact) in enumerate(
                zip(gold_cases, gold_facts, strict=True), start=1
            ):
                _LOGGER.info("evaluation_checkpoint_loading", extra={
                    **base, "stage": "checkpoint_loading",
                    "document_id": fact.document_id,
                    "case_index": case_index, "case_count": len(gold_cases),
                })
                checkpoint = await self._results.get_checkpoint(
                    tenant_id, run_id, fact.document_id, fact.document_checksum,
                    fact.gold_checksum or "", expected_dataset_digest, bindings_digest,
                )
                if checkpoint is not None and any(
                    item["case_id"] != gold.case_id
                    or item["template_group"] != gold.template_group
                    or any(item[key] != value for key, value in expected_bindings.items())
                    for item in checkpoint
                ):
                    raise ResourceConflictError("Benefit checkpoint case binding changed")
                reused_checkpoint = checkpoint is not None
                _LOGGER.info("evaluation_case_started", extra={
                    **base, "stage": "case_start", "document_id": fact.document_id,
                    "case_index": case_index, "case_count": len(gold_cases),
                    "checkpoint_hit": reused_checkpoint,
                })
                if checkpoint is None:
                    checkpoint = await self._evaluator.run_case(
                        tenant_id=tenant_id, gold=gold, job_id=run_id,
                        **({"index_version": pinned, "index_content_digest": index_content_digest}
                           if pinned is not None else {}),
                        excluded_document_ids=tuple(document_ids),
                        excluded_checksums=tuple(sorted(checksums)),
                    )
                    _LOGGER.info("evaluation_case_checkpoint_saving", extra={
                        **base, "stage": "checkpoint_saving",
                        "document_id": fact.document_id,
                    })
                    try:
                        await self._results.save_checkpoint(
                            tenant_id, run_id, fact.document_id, fact.document_checksum,
                            fact.gold_checksum or "", expected_dataset_digest,
                            bindings_digest, checkpoint,
                        )
                    except (ValueError, TypeError) as exc:
                        raise EvaluationCheckpointError(
                            "Evaluation checkpoint contract is invalid"
                        ) from exc
                    _LOGGER.info("evaluation_case_checkpoint_saved", extra={
                        **base, "stage": "checkpoint_saved",
                        "document_id": fact.document_id,
                    })
                rows.extend(checkpoint)
                _LOGGER.info("evaluation_case_completed", extra={
                    **base, "stage": "case_complete", "document_id": fact.document_id,
                    "case_index": case_index, "case_count": len(gold_cases),
                    "checkpoint_hit": reused_checkpoint,
                })
        if pinned is not None and await self.index_content_digest(tenant_id, pinned) != (
            index_content_digest
        ):
            raise ResourceConflictError("Evaluation index content changed during Job")
        if await self.active_runtime_bindings(tenant_id, index_version=pinned) != expected_bindings:
            raise ResourceConflictError("Evaluation runtime changed during Job")
        summary = summarize_paired_judgments(rows)
        summary["metrics"]["single_annotation_case_count"] = sum(
            len(case.annotations) < 2 for case in gold_facts
        )
        _LOGGER.info("evaluation_summary_ready", extra={
            **base, "stage": "summary", "case_count": summary["case_count"],
            "blocker_count": len(summary["blocker_codes"]),
            "flow_acceptance_passed": summary["metrics"]["flow_acceptance_passed"],
            "outcome": "completed",
        })
        versions = summary["versions"]
        if versions != expected_bindings:
            raise ResourceConflictError("Paired evaluation runtime changed during Job")
        now = datetime.now(UTC)
        run = PairedBenefitRun(
            run_id=run_id, tenant_id=tenant_id, status="completed",
            dataset_digest=expected_dataset_digest,
            schema_version=versions["schema_version"],
            catalog_version=versions["catalog_version"],
            index_version=versions["index_version"],
            model_version=versions["model_version"],
            prompt_version=versions["prompt_version"],
            case_count=summary["case_count"],
            template_group_count=summary["template_group_count"],
            metrics={**summary["metrics"], "judgments_digest": summary["dataset_digest"]},
            scenarios=tuple(summary["scenarios"]),
            blocker_codes=tuple(summary["blocker_codes"]),
            created_at=now, completed_at=now,
        )
        await self._results.save_completed(run, rows)
        _LOGGER.info("evaluation_result_persisted", extra={
            **base, "stage": "result_persistence", "case_count": run.case_count,
        })
        return run
