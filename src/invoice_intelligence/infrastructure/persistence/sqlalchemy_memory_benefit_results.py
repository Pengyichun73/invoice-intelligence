"""Write value-free paired judgments and summary in one PostgreSQL transaction."""

import asyncio
import math
from collections.abc import Sequence
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.memory_effectiveness import PairedBenefitRun
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_memory_effectiveness import (
    SQLAlchemyMemoryEffectivenessRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    DocumentRow,
    EvaluationJobRow,
    MemoryBenefitCheckpointRow,
    MemoryBenefitJudgmentRow,
    MemoryBenefitRunRow,
)


class SQLAlchemyMemoryBenefitResultRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
        self._reader = SQLAlchemyMemoryEffectivenessRepository(engine)

    async def get_run(self, tenant_id: str, run_id: str) -> PairedBenefitRun | None:
        return await self._reader.get_run(tenant_id, run_id)

    async def get_checkpoint(
        self, tenant_id: str, run_id: str, document_id: str,
        document_checksum: str, gold_checksum: str,
        dataset_digest: str, bindings_digest: str,
    ) -> tuple[dict[str, Any], ...] | None:
        return await asyncio.to_thread(
            self._get_checkpoint_sync, tenant_id, run_id, document_id,
            document_checksum, gold_checksum, dataset_digest, bindings_digest,
        )

    def _get_checkpoint_sync(
        self, tenant_id: str, run_id: str, document_id: str,
        document_checksum: str, gold_checksum: str,
        dataset_digest: str, bindings_digest: str,
    ) -> tuple[dict[str, Any], ...] | None:
        with self._sessions() as session:
            row = session.scalar(select(MemoryBenefitCheckpointRow).where(
                MemoryBenefitCheckpointRow.tenant_id == tenant_id,
                MemoryBenefitCheckpointRow.run_id == run_id,
                MemoryBenefitCheckpointRow.document_id == document_id,
            ))
            if row is None:
                return None
            if (row.document_checksum, row.gold_checksum, row.dataset_digest,
                    row.bindings_digest) != (
                document_checksum, gold_checksum, dataset_digest, bindings_digest
            ):
                raise ResourceConflictError("Benefit checkpoint bindings changed")
            judgments = tuple(
                self._safe_checkpoint_judgment(item) for item in row.judgments_json
            )
            if len(judgments) != 3 or {item["variant"] for item in judgments} != {
                "vision", "vision_ocr", "vision_ocr_memory"
            } or any(
                item["document_checksum"] != document_checksum for item in judgments
            ):
                raise ResourceConflictError("Benefit checkpoint is incomplete")
            return judgments

    async def save_checkpoint(
        self, tenant_id: str, run_id: str, document_id: str,
        document_checksum: str, gold_checksum: str,
        dataset_digest: str, bindings_digest: str,
        judgments: Sequence[dict[str, Any]],
    ) -> None:
        safe_rows = tuple(self._safe_checkpoint_judgment(item) for item in judgments)
        if {item["variant"] for item in safe_rows} != {
            "vision", "vision_ocr", "vision_ocr_memory"
        } or len(safe_rows) != 3 or any(
            item["document_checksum"] != document_checksum for item in safe_rows
        ):
            raise ValueError("Benefit checkpoint requires one complete document pair")
        try:
            await asyncio.to_thread(
                self._save_checkpoint_sync, tenant_id, run_id, document_id,
                document_checksum, gold_checksum, dataset_digest, bindings_digest,
                safe_rows,
            )
        except IntegrityError as exc:
            existing = await self.get_checkpoint(
                tenant_id, run_id, document_id, document_checksum,
                gold_checksum, dataset_digest, bindings_digest,
            )
            if existing != safe_rows:
                raise ResourceConflictError("Benefit checkpoint changed concurrently") from exc

    def _save_checkpoint_sync(
        self, tenant_id: str, run_id: str, document_id: str,
        document_checksum: str, gold_checksum: str,
        dataset_digest: str, bindings_digest: str,
        judgments: tuple[dict[str, Any], ...],
    ) -> None:
        with self._sessions.begin() as session:
            job = session.scalar(select(EvaluationJobRow).where(
                EvaluationJobRow.tenant_id == tenant_id,
                EvaluationJobRow.job_id == run_id,
                EvaluationJobRow.evidence_class == "memory_benefit",
            ))
            document = session.scalar(select(DocumentRow).where(
                DocumentRow.tenant_id == tenant_id,
                DocumentRow.document_id == document_id,
            ))
            if job is None or document is None or document.checksum != document_checksum:
                raise ResourceConflictError("Benefit checkpoint source is unavailable")
            existing = session.scalar(select(MemoryBenefitCheckpointRow).where(
                MemoryBenefitCheckpointRow.tenant_id == tenant_id,
                MemoryBenefitCheckpointRow.run_id == run_id,
                MemoryBenefitCheckpointRow.document_id == document_id,
            ).with_for_update())
            if existing is not None:
                if (existing.document_checksum, existing.gold_checksum,
                        existing.dataset_digest, existing.bindings_digest,
                        tuple(existing.judgments_json)) != (
                    document_checksum, gold_checksum, dataset_digest,
                    bindings_digest, judgments
                ):
                    raise ResourceConflictError("Benefit checkpoint has conflicting evidence")
                return
            session.add(MemoryBenefitCheckpointRow(
                checkpoint_id=sha256(f"{run_id}:{document_id}".encode()).hexdigest(),
                tenant_id=tenant_id, run_id=run_id, document_id=document_id,
                document_checksum=document_checksum, gold_checksum=gold_checksum,
                dataset_digest=dataset_digest, bindings_digest=bindings_digest,
                judgments_json=list(judgments), created_at=datetime.now(UTC),
            ))

    async def save_completed(
        self, run: PairedBenefitRun, judgments: Sequence[dict[str, Any]]
    ) -> None:
        if run.status != "completed" or run.completed_at is None:
            raise ValueError("Only completed benefit runs can be persisted")
        if len(judgments) != run.case_count * 3:
            raise ValueError("Benefit run requires all three judgments per case")
        safe_rows = tuple(self._safe_judgment(item) for item in judgments)
        try:
            await asyncio.to_thread(self._save_sync, run, safe_rows)
        except IntegrityError as exc:
            existing = await self.get_run(run.tenant_id, run.run_id)
            if existing is None or not self._same(existing, run):
                raise ResourceConflictError("Benefit run changed during completion") from exc

    def _save_sync(
        self, run: PairedBenefitRun, judgments: tuple[dict[str, Any], ...]
    ) -> None:
        with self._sessions.begin() as session:
            existing = session.scalar(select(MemoryBenefitRunRow).where(
                MemoryBenefitRunRow.tenant_id == run.tenant_id,
                MemoryBenefitRunRow.run_id == run.run_id,
            ).with_for_update())
            if existing is not None:
                mapped = self._reader._run_sync(run.tenant_id, run.run_id)
                if mapped is None or not self._same(mapped, run):
                    raise ResourceConflictError("Benefit run has conflicting evidence")
                return
            session.add(MemoryBenefitRunRow(
                run_id=run.run_id, tenant_id=run.tenant_id, status="completed",
                dataset_digest=run.dataset_digest,
                schema_version=run.schema_version,
                catalog_version=run.catalog_version,
                index_version=run.index_version,
                model_version=run.model_version,
                prompt_version=run.prompt_version,
                case_count=run.case_count,
                template_group_count=run.template_group_count,
                metrics_json=run.metrics,
                scenarios_json=list(run.scenarios),
                blocker_codes_json=list(run.blocker_codes),
                created_at=run.created_at, completed_at=run.completed_at,
            ))
            session.flush()
            for item in judgments:
                key = f"{run.run_id}:{item['case_id']}:{item['variant']}"
                session.add(MemoryBenefitJudgmentRow(
                    judgment_id=sha256(key.encode()).hexdigest(),
                    tenant_id=run.tenant_id, run_id=run.run_id,
                    case_id=item["case_id"], variant=item["variant"],
                    document_checksum=item["document_checksum"],
                    template_group=item["template_group"],
                    elapsed_ms=item["elapsed_ms"], fields_json=item["fields"],
                ))

    @staticmethod
    def _same(existing: PairedBenefitRun, new: PairedBenefitRun) -> bool:
        return (
            existing.status == new.status == "completed"
            and existing.dataset_digest == new.dataset_digest
            and existing.case_count == new.case_count
            and existing.template_group_count == new.template_group_count
            and existing.schema_version == new.schema_version
            and existing.catalog_version == new.catalog_version
            and existing.index_version == new.index_version
            and existing.model_version == new.model_version
            and existing.prompt_version == new.prompt_version
            and existing.metrics == new.metrics
            and existing.scenarios == new.scenarios
            and existing.blocker_codes == new.blocker_codes
        )

    @staticmethod
    def _safe_judgment(row: dict[str, Any]) -> dict[str, Any]:
        fields = row.get("fields")
        if not isinstance(fields, dict) or set(fields) != set(InvoiceExtraction.model_fields):
            raise ValueError("Benefit judgment has incomplete fields")
        safe_fields = {}
        for path, decision in fields.items():
            if not isinstance(decision, dict) or any(
                type(decision.get(key)) is not bool
                for key in ("correct", "scorable", "review_required", "auto_accepted")
            ):
                raise ValueError("Benefit judgment has invalid field decisions")
            page = decision.get("evidence_page_number")
            if page is not None and (type(page) is not int or page <= 0):
                raise ValueError("Benefit judgment has invalid evidence page")
            allowed_rules = {
                "schema_validation", "field_presence", "image_clarity",
                "image_resolution", "vision_evidence_presence",
                "ocr_multi_source_comparison", "business_rule.amount_total_consistency",
                "format.date", "format.currency", "format.identifier",
                "current_evidence_corroboration",
                "field_label_value_alignment_unverified",
            }
            failed_rules = decision.get("failed_rules", ())
            if not isinstance(failed_rules, (tuple, list)) or any(
                rule not in allowed_rules for rule in failed_rules
            ):
                raise ValueError("Benefit judgment has invalid rule diagnostics")
            ocr_outcome = decision.get("ocr_outcome", "not_recorded")
            if ocr_outcome not in {
                "not_recorded", "not_compared", "corroborated", "consistent",
                "conflicting", "ocr_only", "vision_only", "unresolved", "unavailable",
                "insufficient_evidence",
            }:
                raise ValueError("Benefit judgment has invalid OCR diagnostics")
            ocr_reason_codes = decision.get("ocr_reason_codes", ())
            allowed_ocr_reasons = {
                "ocr_comparison.automatic_fill_forbidden", "ocr_comparison.corroborated",
                "ocr_comparison.field_binding_unavailable",
                "ocr_comparison.field_binding_unresolved",
                "ocr_comparison.field_risk_requires_review",
                "ocr_comparison.insufficient_comparable_evidence",
                "ocr_comparison.majority_vote_forbidden", "ocr_comparison.ocr_only",
                "ocr_comparison.ocr_unavailable", "ocr_comparison.positive_validation_only",
                "ocr_comparison.provider_partial_unavailable", "ocr_comparison.safe_degradation",
                "ocr_comparison.source_conflict", "ocr_comparison.value_normalization_unresolved",
                "ocr_comparison.value_position_unresolved",
                "ocr_comparison.vision_candidates_unresolved",
                "ocr_comparison.vision_field_binding_unavailable", "ocr_comparison.vision_only",
            }
            if (not isinstance(ocr_reason_codes, (list, tuple))
                or len(ocr_reason_codes) > len(allowed_ocr_reasons)
                or any(code not in allowed_ocr_reasons for code in ocr_reason_codes)):
                raise ValueError("Benefit judgment has invalid OCR reason diagnostics")
            binding_reason_codes = decision.get("binding_reason_codes", ())
            allowed_binding_reasons = {
                "field_binding.active_index_unavailable",
                "field_binding.ambiguous_alias_requires_context",
                "field_binding.ambiguous_candidates", "field_binding.compact_label_conflict",
                "field_binding.current_context_missing",
                "field_binding.current_position_or_value_missing",
                "field_binding.detail_instance_ambiguous",
                "field_binding.detail_instance_unavailable",
                "field_binding.index_scope_mismatch", "field_binding.margin_below_acceptance",
                "field_binding.model_ambiguous", "field_binding.model_candidate_not_top",
                "field_binding.model_margin_below_acceptance",
                "field_binding.model_rerank_disagrees",
                "field_binding.model_retrieval_disagrees",
                "field_binding.model_score_below_acceptance",
                "field_binding.model_unavailable", "field_binding.model_unrelated",
                "field_binding.negative_alias_match", "field_binding.negative_context_anchor",
                "field_binding.no_candidate", "field_binding.no_qualified_candidate",
                "field_binding.normalized_label_empty",
                "field_binding.required_alias_context_missing",
                "field_binding.rerank_result_missing", "field_binding.rerank_score_below_threshold",
                "field_binding.retrieval_unavailable", "field_binding.score_below_acceptance",
                "field_binding.value_type_incompatible", "field_binding.value_type_unavailable",
            }
            if (not isinstance(binding_reason_codes, (list, tuple))
                or len(binding_reason_codes) > len(allowed_binding_reasons)
                or any(code not in allowed_binding_reasons for code in binding_reason_codes)):
                raise ValueError("Benefit judgment has invalid binding reason diagnostics")
            unaccepted_count = decision.get("unaccepted_binding_count", 0)
            same_page_count = decision.get("same_page_unaccepted_count", 0)
            if (type(unaccepted_count) is not int or not 0 <= unaccepted_count <= 255
                or type(same_page_count) is not int
                or not 0 <= same_page_count <= unaccepted_count):
                raise ValueError("Benefit judgment has invalid binding counts")
            evidence_source = decision.get("evidence_source", "not_recorded")
            readability = decision.get("evidence_readability", "not_recorded")
            binding_status = decision.get("ocr_binding_status", "not_recorded")
            link_status = decision.get("current_link_status", "not_recorded")
            value_present = decision.get("value_present")
            candidate_count = decision.get("vision_candidate_count", 0)
            if (evidence_source not in {
                "not_recorded", "none", "visual", "human_correction",
            } or readability not in {
                "not_recorded", "none", "readable", "partially_readable",
                "unreadable", "missing",
            } or binding_status not in {
                "not_recorded", "none", "multiple", "accepted",
                "review_required", "unresolved", "ignored",
            } or link_status not in {
                "not_recorded", "no_accepted_ocr", "multiple_accepted_ocr",
                "no_accepted_label_link", "multiple_label_links", "non_unique_link",
                "region_mismatch", "value_mismatch", "unique_link",
                "source_scope_mismatch", "association_unverified", "role_conflicting",
                "party_assignment_unverified", "selected_association_unverified",
            } or (value_present is not None and type(value_present) is not bool)
            or type(candidate_count) is not int or not 0 <= candidate_count <= 32):
                raise ValueError("Benefit judgment has invalid evidence diagnostics")
            region_applied = decision.get("region_reread_applied", False)
            region_attempted = decision.get("region_reread_attempted", False)
            hint_label = decision.get("hint_label_type")
            eligibility_reason = decision.get("reread_eligibility_reason", "not_recorded")
            if type(region_applied) is not bool or type(region_attempted) is not bool:
                raise ValueError("Benefit judgment has invalid reread diagnostics")
            if hint_label not in {
                None, "confirmed_correct", "corrected", "confirmed_incorrect",
            }:
                raise ValueError("Benefit judgment has invalid hint diagnostics")
            if eligibility_reason not in {
                "not_recorded", "no_approved_rule", "no_invoice", "no_ocr_comparison",
                "ocr_unresolved", "ocr_conflicting", "ocr_not_actionable",
                "ocr_partial_unavailable", "current_link_not_unique",
                "accepted_binding_not_unique", "accepted_binding_no_region",
                "accepted_binding_ambiguous", "eligible",
                "party_assignment_unverified", "no_unique_ocr_comparison",
                "eligible_label_anchor", "no_accepted_ocr", "multiple_accepted_ocr",
                "no_accepted_label_link", "multiple_label_links", "non_unique_link",
                "region_mismatch", "value_mismatch", "source_scope_mismatch",
                "association_unverified", "role_conflicting",
                "selected_association_unverified",
            }:
                raise ValueError("Benefit judgment has invalid reread eligibility diagnostics")
            safe_fields[path] = {
                "correct": decision["correct"],
                "scorable": decision["scorable"],
                "review_required": decision["review_required"],
                "auto_accepted": decision["auto_accepted"],
                "evidence_page_number": page,
                "failed_rules": sorted(set(failed_rules)),
                "ocr_outcome": ocr_outcome,
                "ocr_reason_codes": sorted(set(ocr_reason_codes)),
                "binding_reason_codes": sorted(set(binding_reason_codes)),
                "unaccepted_binding_count": unaccepted_count,
                "same_page_unaccepted_count": same_page_count,
                "evidence_source": evidence_source,
                "evidence_readability": readability,
                "vision_candidate_count": candidate_count,
                "ocr_binding_status": binding_status,
                "current_link_status": link_status,
                "value_present": value_present,
                "region_reread_applied": region_applied,
                "region_reread_attempted": region_attempted,
                "hint_label_type": hint_label,
                "reread_eligibility_reason": eligibility_reason,
            }
        identifiers = ("case_id", "variant", "document_checksum", "template_group")
        if any(not isinstance(row.get(key), str) or not row[key] for key in identifiers):
            raise ValueError("Benefit judgment has incomplete identifiers")
        if row["variant"] not in {"vision", "vision_ocr", "vision_ocr_memory"}:
            raise ValueError("Benefit judgment has invalid variant")
        elapsed = row.get("elapsed_ms")
        if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or (
            not math.isfinite(elapsed) or elapsed < 0
        ):
            raise ValueError("Benefit judgment has invalid elapsed time")
        safe_funnel = None
        if row.get("funnel") is not None:
            funnel = row["funnel"]
            keys = {
                "approved_rule_fields", "current_region_fields", "retrieved_case_fields",
                "focused_fields", "reread_attempted_fields", "reread_applied_fields",
            }
            optional_keys = {
                "retrieval_candidate_fields", "pattern_ranking_applied_fields",
                "pattern_scoring_applied_fields",
            }
            if (not isinstance(funnel, dict)
                or not keys | {"skip_reason"} <= set(funnel)
                or not set(funnel) <= keys | optional_keys | {"skip_reason"}
                or any(type(funnel[key]) is not int or not 0 <= funnel[key] <= 18 for key in keys)
                or any(type(funnel[key]) is not int or not 0 <= funnel[key] <= 18
                       for key in optional_keys & set(funnel))
                or funnel["skip_reason"] not in {
                    "no_approved_rules", "no_current_region", "no_case_match",
                    "no_baseline_review", "reread_not_applied", "applied",
                    "pattern_requalified", "pattern_ranking_only",
                }):
                raise ValueError("Benefit judgment has invalid funnel diagnostics")
            safe_funnel = {key: funnel[key] for key in sorted(keys)}
            for key in sorted(optional_keys & set(funnel)):
                safe_funnel[key] = funnel[key]
            safe_funnel["skip_reason"] = funnel["skip_reason"]
        return {
            **{key: row[key] for key in identifiers},
            "elapsed_ms": elapsed, "fields": safe_fields,
            **({"funnel": safe_funnel} if safe_funnel is not None else {}),
        }

    @classmethod
    def _safe_checkpoint_judgment(cls, row: dict[str, Any]) -> dict[str, Any]:
        safe = cls._safe_judgment(row)
        for key in ("schema_version", "model_version", "prompt_version",
                    "catalog_version", "index_version", "ocr_status",
                    "image_quality", "error_category"):
            value = row.get(key)
            if not isinstance(value, str) or not value or len(value) > 256:
                raise ValueError("Benefit checkpoint has invalid metadata")
            safe[key] = value
        for key in ("gold_complete", "ocr_healthy", "index_source_overlap"):
            if type(row.get(key)) is not bool:
                raise ValueError("Benefit checkpoint has invalid evidence status")
            safe[key] = row[key]
        return safe
