"""仅复核保存证据；无模型、OCR、检索或业务写入能力。"""

from collections import Counter
from collections.abc import Mapping
from typing import Any

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.workflow import (
    ExtractionStateCodec,
    ExtractionValidator,
)
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.application.services.extraction_validation import (
    current_field_link_status,
)
from invoice_intelligence.application.services.field_association_contract import ocr_source_scope
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.extraction import ExtractionResult, OCRComparisonOutcome
from invoice_intelligence.domain.field_patterns import FieldPattern
from invoice_intelligence.domain.field_semantics import compact_field_label
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import SignalVerdict, ValidationRoute

_SAFE_RULES = frozenset({
    "schema_validation", "field_presence", "image_clarity", "image_resolution",
    "vision_evidence_presence", "ocr_multi_source_comparison",
    "business_rule.amount_total_consistency", "format.date", "format.currency",
    "format.identifier", "current_evidence_corroboration",
    "field_label_value_alignment_unverified",
})


class EvaluationEvidenceDiagnostics:
    def __init__(
        self, artifacts: DocumentArtifactService, codec: ExtractionStateCodec,
        validator: ExtractionValidator,
    ) -> None:
        self._artifacts = artifacts
        self._codec = codec
        self._validator = validator

    async def diagnose(
        self, *, tenant_id: str, document: DocumentReference, job_id: str,
        versions: Mapping[str, str], policies: Mapping[str, str],
        patterns: Mapping[str, FieldPattern],
        excluded_document_ids: tuple[str, ...], excluded_checksums: tuple[str, ...],
    ) -> dict[str, Any]:
        saved = await self._artifacts.load_evaluation_evidence(
            tenant_id=tenant_id, document_id=document.document_id, job_id=job_id,
            stage="baseline",
        )
        completed = await self._artifacts.load_evaluation_evidence(
            tenant_id=tenant_id, document_id=document.document_id, job_id=job_id, stage="result",
        )
        if saved is None or completed is None:
            raise ResourceConflictError("Offline evaluation evidence is incomplete")
        baseline, baseline_ref = saved
        result, result_ref = completed
        expected = {
            "tenant_id": tenant_id, "document_id": document.document_id,
            "job_id": job_id, "document_checksum": document.checksum,
            "versions": dict(versions), "policies": dict(policies),
        }
        if any(baseline.get(key) != value for key, value in expected.items()):
            raise ResourceConflictError("Offline baseline bindings changed")
        if (result.get("document_checksum") != document.checksum
                or result.get("versions") != dict(versions)
                or result.get("baseline_reference") != baseline_ref):
            raise ResourceConflictError("Offline result bindings changed")
        try:
            vision = self._codec.load(baseline["vision"], InvoiceExtraction)  # type: ignore[arg-type]
            ocr = self._codec.load(baseline["vision_ocr"], InvoiceExtraction)  # type: ignore[arg-type]
            memory = self._codec.load(result["vision_ocr_memory"], InvoiceExtraction)  # type: ignore[arg-type]
        except (ValueError, TypeError, KeyError) as exc:
            raise ResourceConflictError("Offline extraction evidence is invalid") from exc
        references = {
            ref.example_id: ref for link in memory.field_binding_evidence
            for ref in link.pattern_references
        }
        valid_patterns = {
            key: value for key, value in patterns.items()
            if value.source_document_id not in (document.document_id, *excluded_document_ids)
            and value.source_checksum not in (document.checksum, *excluded_checksums)
            and value.schema_version == versions["schema_version"]
            and value.catalog_version == versions["catalog_version"]
            and key in references
            and references[key].index_version == versions["index_version"]
            and references[key].field_path == value.field_path
            and references[key].source_document_id == value.source_document_id
            and references[key].source_run_id == value.source_run_id
            and references[key].source_checksum == value.source_checksum
            and references[key].source_evidence_ids == value.source_evidence_ids
        }
        variants = {
            name: self._decisions(value)
            for name, value in (("vision", vision), ("vision_ocr", ocr),
                                ("vision_ocr_memory", memory))
        }
        details = self._matches(memory, valid_patterns)
        reference_ids = {
            ref.example_id for link in memory.field_binding_evidence
            for ref in link.pattern_references
        }
        return {
            "diagnostic_version": "offline-evaluation-evidence-v1", "diagnostic_only": True,
            "job_id": job_id, "document_id": document.document_id,
            "document_checksum": document.checksum, "versions": dict(versions),
            "object_checksums": {
                "baseline": baseline_ref["checksum"], "result": result_ref["checksum"],
            },
            "variants": variants, "matches": details,
            "funnel": {
                "saved_unique_pattern_references": len(reference_ids),
                "currently_verified_sources": len(reference_ids & valid_patterns.keys()),
                "saved_model_match_count": len(details),
                "currently_eligible_candidate_combinations": sum(
                    item.field_path in {prior.field_path for prior in valid_patterns.values()}
                    for link in memory.field_binding_evidence
                    if link.document_id == document.document_id and link.bounding_box is not None
                    for item in link.association_candidates
                ),
                "ranking_applied_count": sum(item["ranking_applied"] for item in details),
                "scoring_applied_count": sum(item["scoring_applied"] for item in details),
                "qualification_changed_fields": [
                    path for path in InvoiceExtraction.model_fields
                    if variants["vision_ocr"]["fields"][path]["review_required"]
                    != variants["vision_ocr_memory"]["fields"][path]["review_required"]
                ],
            },
            "blocker_counts": dict(Counter(
                code for item in details for code in item["blockers"]
            )),
            "limitations": [
                "saved_references_are_not_raw_model_response",
                "source_verification_is_current_not_historical",
                "unreferenced_model_candidates_cannot_be_reconstructed",
                "incomplete_stage_timing_no_p95",
                "not_a_formal_paired_report",
                *(["raw_ocr_scope_evidence_missing"] if not memory.raw_ocr_observations else []),
            ],
            "p95_extra_ms": None,
        }

    def _decisions(self, result: ExtractionResult[InvoiceExtraction]) -> dict[str, Any]:
        decisions = {
            item.field_path: item for item in self._validator.validate(result).field_decisions
            if item.field_path is not None
        }
        if set(decisions) != set(InvoiceExtraction.model_fields):
            raise ResourceConflictError("Offline field decisions are incomplete")
        return {
            "review_count": sum(item.route is not ValidationRoute.ACCEPTED
                                for item in decisions.values()),
            "fields": {path: {
                "review_required": item.route is not ValidationRoute.ACCEPTED,
                "current_link_status": current_field_link_status(result, path),
                "failed_rules": sorted({signal.rule for signal in item.signals
                                        if signal.verdict is SignalVerdict.FAILED
                                        and signal.rule in _SAFE_RULES}),
            }
                       for path, item in sorted(decisions.items())},
        }

    @staticmethod
    def _matches(
        result: ExtractionResult[InvoiceExtraction], patterns: Mapping[str, FieldPattern],
    ) -> list[dict[str, Any]]:
        scopes: dict[int, set[str]] = {}
        for observation in result.raw_ocr_observations:
            if observation.page_number is not None:
                scopes.setdefault(observation.page_number, set()).add(ocr_source_scope(
                    page_number=observation.page_number, provider_name=observation.provider_name,
                    provider_version=observation.provider_version,
                    model_version=observation.model_version, source_id=observation.source_id,
                    source_reference=observation.source_reference,
                ))
        boxes: dict[tuple[int, str, tuple[int, int, int, int]], set[str]] = {}
        for link in result.field_binding_evidence:
            for candidate in link.association_candidates:
                boxes.setdefault((link.page_number, candidate.source_scope, candidate.value_box),
                                 set()).add(candidate.field_path)
        conflicts = {item.canonical_field_path for item in result.ocr_comparisons
                     if item.outcome is OCRComparisonOutcome.CONFLICTING}
        details = []
        for link in result.field_binding_evidence:
            for match in link.pattern_matches:
                blockers = []
                if match.relation != "equivalent":
                    blockers.append("model_not_equivalent")
                if not match.supporting_example_ids:
                    blockers.append("no_positive_support")
                if match.conflicting_example_ids:
                    blockers.append("negative_support")
                support = [patterns[key] for key in match.supporting_example_ids
                           if key in patterns and patterns[key].field_path == match.field_path]
                if len(support) != len(match.supporting_example_ids):
                    blockers.append("source_unverifiable")
                candidates = [item for item in link.association_candidates
                              if item.field_path == match.field_path]
                # 模型ID不能在排序后反推成数组下标；同字段多值时明确保留诊断缺口。
                if len(candidates) != 1:
                    blockers.append("candidate_mapping_unavailable")
                else:
                    candidate = candidates[0]
                    if any(candidate.relation not in prior.local_relations for prior in support):
                        blockers.append("local_relation_incompatible")
                    if any(compact_field_label(link.observed_label) not in {
                        compact_field_label(label) for label in prior.label_variants
                    } for prior in support):
                        blockers.append("approved_label_mismatch")
                    if not result.raw_ocr_observations:
                        blockers.append("source_scope_evidence_missing")
                    elif candidate.source_scope not in scopes.get(link.page_number, set()):
                        blockers.append("source_scope_mismatch")
                    if len(boxes[(link.page_number, candidate.source_scope,
                                  candidate.value_box)]) != 1:
                        blockers.append("shared_value_box")
                if (link.role_conflicts or any(prior.role_conflicts or (
                    prior.role_support and prior.role_support != link.role_support
                ) for prior in support)):
                    blockers.append("role_conflict")
                if (match.field_path in {"buyer_name", "seller_name", "company_name"}
                        and link.role_support != (match.field_path,)):
                    blockers.append("role_support_missing")
                if match.field_path in conflicts:
                    blockers.append("multi_source_conflict")
                details.append({
                    "field_path": match.field_path, "candidate_id": match.candidate_id,
                    "page_number": link.page_number, "relation": match.relation,
                    "support_count": len(match.supporting_example_ids),
                    "conflict_count": len(match.conflicting_example_ids),
                    "ranking_applied": match.applied_to_ranking,
                    "scoring_applied": match.applied_to_scoring,
                    "blockers": sorted(set(blockers)),
                })
        return details
