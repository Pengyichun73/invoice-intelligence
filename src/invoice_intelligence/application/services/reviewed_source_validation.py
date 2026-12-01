"""独立复核审核来源，不改变原机器关联或业务审核事实。"""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Any, cast

from invoice_intelligence.application.errors import ResourceConflictError, WorkflowError
from invoice_intelligence.application.ports.admission import MemoryAdmissionRepository
from invoice_intelligence.application.ports.business_persistence import BusinessQueryRepository
from invoice_intelligence.application.ports.memory import MemoryRecoveryRepository
from invoice_intelligence.application.services import current_layout as layout
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.application.services.execution_optimization import (
    optimization_enabled,
    reuse_evidence,
)
from invoice_intelligence.application.services.field_association_contract import (
    semantic_context_from_state,
)
from invoice_intelligence.application.services.source_evidence_resolution import (
    approved_source_label,
    reviewed_value_matches,
    same_saved_claim,
    select_saved_source,
    source_snapshot_checksum,
    trace_source_conflicts,
)
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
from invoice_intelligence.domain.examples import ExampleLabelType, ReviewedExample
from invoice_intelligence.domain.extraction import BoundingBox, RawOCRObservation
from invoice_intelligence.domain.field_semantics import compact_field_label
from invoice_intelligence.domain.json_types import JsonValue
from invoice_intelligence.domain.workflow import HumanReviewAction

POLICY_VERSION = "reviewed-source-validation-v5-traceable-layout"


def _objects(value: object) -> list[dict[str, Any]]:
    if (
        not isinstance(value, list)
        or len(value) > 4096
        or any(not isinstance(item, dict) for item in value)
    ):
        raise ResourceConflictError("Reviewed source evidence contract invalid")
    return value


@dataclass(frozen=True, slots=True)
class ReviewedSourceValidation:
    verified: bool
    reason_codes: tuple[str, ...]
    evidence_id: str | None = None
    artifact_reference: dict[str, JsonValue] | None = None


def verify_current_structure(
    link: dict[str, Any],
    observations: tuple[RawOCRObservation, ...],
    field_path: str,
    matches: Callable[[object], bool],
) -> tuple[str, ...]:
    """从原OCR重算局部关系，候选分和人工选择均不提供结构证明。"""
    candidates = link.get("association_candidates", [])
    selected = [
        c
        for c in candidates
        if isinstance(c, dict)
        and c.get("field_path") == field_path
        and c.get("value_box") == link.get("current_value_box")
        and c.get("value_text") == link.get("current_value_text")
    ]
    if len(selected) != 1 or not isinstance(selected[0].get("source_scope"), str):
        return ("reviewed_source.candidate_untraceable",)
    candidate = selected[0]
    current = tuple(
        o
        for o in observations
        if layout.scope(o) == candidate["source_scope"] and o.page_number == link.get("page_number")
    )
    context = semantic_context_from_state(link.get("semantic_context"))

    def fragment_matches(observation: RawOCRObservation) -> bool:
        if context is None or context.reason_codes:
            return False
        return any(
            component.kind in {"label", "column_header", "row_header"}
            and component.verified
            and component.ocr_reference == layout.reference(observation)
            and component.source_scope == layout.scope(observation)
            and list(component.bounding_box) == link.get("bounding_box")
            and component.text_span is not None
            and 0
            <= component.text_span[0]
            < component.text_span[1]
            <= len(observation.observed_text)
            and compact_field_label(observation.observed_text[slice(*component.text_span)])
            == compact_field_label(component.text)
            == compact_field_label(link.get("observed_label", ""))
            for component in context.components
        )

    anchors = tuple(
        o
        for o in current
        if list(o.bounding_box or ()) == link.get("bounding_box")
        and (
            layout.label(o) == compact_field_label(link.get("observed_label", ""))
            or fragment_matches(o)
        )
    )
    if len(anchors) != 1:
        return ("reviewed_source.label_reference_missing",)
    anchor = anchors[0]
    values = tuple(
        o
        for o in current
        if list(o.bounding_box or ()) == candidate["value_box"] and matches(o.observed_text)
    )
    if candidate.get("relation") == "inline":
        import re

        parts = re.split(r"[:：=]", anchor.observed_text, maxsplit=1)
        if (
            candidate["value_box"] != list(anchor.bounding_box or ())
            or len(parts) != 2
            or not matches(parts[1].strip())
        ):
            return ("reviewed_source.inline_relation_invalid",)
    else:
        if len(values) != 1:
            return ("reviewed_source.value_reference_missing",)
        value = values[0]
        row = layout.key_value_row(anchor, current)
        column = (
            layout.amount_column(anchor, current)
            if field_path.startswith("invoice_total_")
            else None
        )
        supported = bool(row and row.candidates == (value,)) or bool(
            column and column.summary_rows == 1 and column.candidates == (value,)
        )
        if not supported:
            grid = layout.table_column(anchor, current)
            supported = bool(grid and grid.candidates == (value,))
        if not supported and field_path == "invoice_total_tax_price":
            rendering = layout.amount_rendering_row(anchor, current)
            supported = bool(rendering and rendering.candidates == (value,))
        if not supported:
            return ("reviewed_source.structure_unverified",)
    if field_path in {"buyer_name", "seller_name", "company_name"}:
        if link.get("role_support") != [field_path] or link.get("role_conflicts"):
            return ("reviewed_source.role_conflict",)
        region = layout.party_region(anchor, current)
        explicit = {
            "buyer_name": {"购方名称", "购买方名称", "买方名称"},
            "seller_name": {"销货方名称", "销售方名称", "销方名称", "卖方名称"},
            "company_name": {"公司名称"},
        }
        direct = layout.label(anchor) in explicit[field_path]
        if not direct and (
            region is None
            or not values
            or values[0].bounding_box is None
            or not any(
                layout.reference(o) in region.anchors and layout.role_title(o) == field_path
                for o in current
            )
            or not _contains(region.box, values[0].bounding_box)
        ):
            return ("reviewed_source.role_support_missing",)
    return ()


def _contains(container: BoundingBox, box: BoundingBox) -> bool:
    return (
        container[0] <= box[0] < box[2] <= container[2]
        and container[1] <= box[1] < box[3] <= container[3]
    )


class ReviewedSourceValidationService:
    def __init__(
        self,
        queries: BusinessQueryRepository,
        recoveries: MemoryRecoveryRepository[Any],
        admissions: MemoryAdmissionRepository,
        artifacts: DocumentArtifactService,
        *,
        final_gate: Callable[[dict[str, Any], str], bool] | None = None,
    ) -> None:
        self._queries = queries
        self._recoveries = recoveries
        self._admissions = admissions
        self._artifacts = artifacts
        self._final_gate = final_gate
        self._revalidation_loader: (
            Callable[[ReviewedExample], Awaitable[dict[str, Any] | None]] | None
        ) = None

    def attach_revalidation_loader(
        self, loader: Callable[[ReviewedExample], Awaitable[dict[str, Any] | None]]
    ) -> None:
        if self._revalidation_loader is not None:
            raise ValueError("Source revalidation loader already configured")
        self._revalidation_loader = loader

    async def revalidation(self, example: ReviewedExample) -> dict[str, Any] | None:
        return (
            await self._revalidation_loader(example)
            if self._revalidation_loader is not None
            else None
        )

    async def effective_payload(
        self, example: ReviewedExample, original: dict[str, Any]
    ) -> dict[str, Any]:
        saved = await self.revalidation(example)
        return saved["result"] if saved is not None else original

    @staticmethod
    def revision_link(
        example: ReviewedExample, link: dict[str, Any], revision: dict[str, Any]
    ) -> dict[str, Any]:
        """人工来源确认的独立视图；机器分数和机器验证标志保持原样。"""
        decision = link.get("binding_decision")
        if not isinstance(decision, dict):
            decision = {}
        selected = [
            c
            for c in link.get("association_candidates", [])
            if isinstance(c, dict)
            and c.get("field_path") == example.field_path
            and c.get("value_box") == revision.get("value_box")
        ]
        value_text = (
            selected[0].get("value_text") if len(selected) == 1 else revision.get("value_text")
        )
        candidates = list(link.get("association_candidates", []))
        candidate = revision.get("association_candidate")
        if isinstance(candidate, dict) and not selected:
            candidates.append(candidate)
        return {
            **link,
            "human_association_confirmed": True,
            "current_value_unique": True,
            "current_value_box": revision.get("value_box"),
            "current_value_text": value_text,
            "association_candidates": candidates,
            "binding_decision": {
                **decision,
                "status": "accepted",
                "selected_canonical_field_path": example.field_path,
                "schema_version": example.schema_version,
                "catalog_version": revision.get("binding_catalog_version", example.catalog_version),
            },
        }

    async def source_revision(self, example: ReviewedExample) -> dict[str, Any] | None:
        admission = await self._admissions.get(example.tenant_id, example.example_id)
        if admission is None:
            return None
        revalidated = await self.revalidation(example)
        revision = await self._artifacts.load_latest_source_evidence_revision(
            example.tenant_id,
            example.document_id,
            example.example_id,
            admission_revision=admission.revision,
            **(
                {"revalidation_scope_checksum": source_snapshot_checksum(revalidated["scope"])}
                if revalidated is not None
                else {}
            ),
        )
        if (
            revision is not None
            and revalidated is not None
            and revision.get("version") == "source_evidence_revision_v2"
            and revision.get("validation_catalog_version")
            != revalidated["scope"]["catalog_version"]
            and revalidated.get("final_field_gate", {}).get("passed") is True
        ):
            selection = select_saved_source(
                example,
                _objects(revalidated["result"].get("field_binding_evidence", [])),
            )
            link = selection.link
            decision = link.get("binding_decision", {}) if link is not None else {}
            if (
                link is not None
                and decision.get("status") == "accepted"
                and decision.get("selected_canonical_field_path") == example.field_path
                and decision.get("catalog_version") == revalidated["scope"]["catalog_version"]
                and link.get("association_verified") is True
                and link.get("current_value_unique") is True
                and reviewed_value_matches(example, link.get("current_value_text"))
            ):
                # 使用新版机器关联独立核验；旧人工修订保留，不继承其目录资格。
                return None
        return revision

    async def schema_copy_eligible(
        self,
        target: ReviewedExample,
        source: ReviewedExample,
        snapshot_checksum: str,
    ) -> bool:
        if (
            target.tenant_id != source.tenant_id
            or target.schema_version != "5.0.0"
            or source.schema_version != "4.0.0"
            or target.field_path in {"invoice_date", "bookkeeping_datetime"}
            or target.field_path != source.field_path
            or target.run_id != source.run_id
            or target.document_id != source.document_id
            or target.reviewed_value != source.reviewed_value
            or not source.is_valid
            or not target.is_valid
        ):
            return False
        snapshot = await self._artifacts.load_schema_copy_snapshot(
            target.tenant_id,
            target.document_id,
            snapshot_checksum,
        )
        from dataclasses import asdict
        from json import dumps, loads

        if (
            snapshot is None
            or snapshot.get("version") != "schema-copy-v1"
            or snapshot.get("source") != loads(dumps(asdict(source), default=str))
            or snapshot.get("target_schema_version") != target.schema_version
            or snapshot.get("target_catalog_version") != target.catalog_version
        ):
            return False
        for example in (source, target):
            admission = await self._admissions.get(example.tenant_id, example.example_id)
            if (
                admission is None
                or admission.tenant_id != target.tenant_id
                or admission.status is not MemoryAdmissionStatus.APPROVED
            ):
                return False
        return True

    async def validate(
        self,
        example: ReviewedExample,
        link: dict[str, Any],
        all_links: list[Any],
        checksum: str,
        approved_labels: set[str],
        matches: Callable[[object], bool],
        *,
        validation_catalog_version: str | None = None,
        index_manifest_checksum: str | None = None,
        source_revision: dict[str, Any] | None = None,
        persist: bool = True,
        admission_precheck: bool = False,
        revalidation_snapshot: dict[str, Any] | None = None,
    ) -> ReviewedSourceValidation:
        if admission_precheck and persist:
            raise ResourceConflictError("Admission precheck cannot persist formal qualification")
        reasons: set[str] = set()
        admission = await self._admissions.get(example.tenant_id, example.example_id)
        if (
            admission is None
            or admission.tenant_id != example.tenant_id
            or admission.example_id != example.example_id
            or admission.status
            not in (
                {MemoryAdmissionStatus.PENDING, MemoryAdmissionStatus.QUARANTINED}
                if admission_precheck
                else {MemoryAdmissionStatus.APPROVED}
            )
            or not example.is_reviewed
            or not example.is_valid
        ):
            return ReviewedSourceValidation(False, ("reviewed_source.not_eligible",))
        run = await self._queries.get_run(example.run_id, example.tenant_id)
        if (
            run is None
            or run.identity.document_id != example.document_id
            or run.status.value != "completed"
        ):
            return ReviewedSourceValidation(False, ("reviewed_source.run_unavailable",))
        history = await self._recoveries.list_run_review_recoveries(
            example.tenant_id,
            example.run_id,
            example.document_id,
        )
        if any(
            r.tenant_id != example.tenant_id
            or r.identity.run_id != example.run_id
            or r.document.document_id != example.document_id
            or r.document.checksum != checksum
            for r in history
        ):
            return ReviewedSourceValidation(False, ("reviewed_source.scope_mismatch",))
        sources = [r for r in history if example.example_id in r.example_ids]
        if len(sources) != 1:
            return ReviewedSourceValidation(False, ("reviewed_source.review_snapshot_missing",))
        source = sources[0]
        revalidated = (
            revalidation_snapshot if admission_precheck else await self.revalidation(example)
        )
        effective_original = (
            revalidated["result"] if revalidated is not None else source.original_result_payload
        )
        expected_catalog = (
            revalidated["scope"]["catalog_version"]
            if revalidated is not None
            else example.catalog_version
        )
        if revalidated is not None and validation_catalog_version != expected_catalog:
            return ReviewedSourceValidation(
                False, ("reviewed_source.revalidation_catalog_mismatch",)
            )
        if (
            revalidated is not None
            and source_revision is None
            and not revalidated.get("final_field_gate", {}).get("passed")
        ):
            reasons.add("reviewed_source.final_field_gate_unverified")
        if source_revision is None:
            source_revision = await self.source_revision(example)
        if source_revision is not None:
            if (
                source_revision.get("evidence_id") != link.get("evidence_id")
                or source_revision.get("document_checksum") != checksum
                or source_revision.get("field_path") != example.field_path
                or source_revision.get("admission_revision") != admission.revision
                or source_revision.get("example_fingerprint") != example.fingerprint
                or source_revision.get("run_id") != example.run_id
                or source_revision.get("schema_version") != example.schema_version
                or source_revision.get("tenant_id") != example.tenant_id
                or source_revision.get("example_id") != example.example_id
                or source_revision.get("document_id") != example.document_id
                or source_revision.get("catalog_version") != example.catalog_version
            ):
                return ReviewedSourceValidation(
                    False, ("reviewed_source.source_revision_scope_mismatch",)
                )
            link = self.revision_link(example, link, source_revision)
            if source_revision.get("version") == "source_evidence_revision_v2":
                if source_revision.get(
                    "policy_version"
                ) != "source-evidence-revision-v2" or source_revision.get(
                    "validation_catalog_version"
                ) != (validation_catalog_version or example.catalog_version):
                    return ReviewedSourceValidation(
                        False, ("reviewed_source.source_revision_policy_mismatch",)
                    )
                saved_result = await self._queries.get_result(example.run_id, example.tenant_id)
                if saved_result is None or source_revision.get(
                    "source_snapshot_checksum"
                ) != source_snapshot_checksum(
                    saved_result.payload.get("field_binding_evidence", [])
                ):
                    return ReviewedSourceValidation(
                        False, ("reviewed_source.source_snapshot_changed",)
                    )
        expected_action = {
            ExampleLabelType.CONFIRMED_CORRECT: HumanReviewAction.CONFIRM_CORRECT,
            ExampleLabelType.CORRECTED: HumanReviewAction.CORRECT,
            ExampleLabelType.CONFIRMED_INCORRECT: HumanReviewAction.CONFIRM_INCORRECT,
        }[example.label_type]
        if source.review.reviewer_id != example.reviewer_id or not any(
            d.field_path == example.field_path and d.action is expected_action
            for d in source.review.fields
        ):
            reasons.add("reviewed_source.explicit_value_review_missing")
        if example.source_event_id is not None and not any(
            e.event_id == example.source_event_id
            and e.event.field_path == example.field_path
            and e.event.is_reviewed
            and e.event.is_valid
            for e in source.correction_events
        ):
            reasons.add("reviewed_source.correction_event_missing")
        original_invoice = source.original_result_payload.get("invoice")
        submitted_value = (
            source.review.corrected_invoice.get(example.field_path)
            if expected_action is HumanReviewAction.CORRECT
            and source.review.corrected_invoice is not None
            else original_invoice.get(example.field_path)
            if isinstance(original_invoice, dict)
            else None
        )
        if submitted_value != example.reviewed_value:
            reasons.add("reviewed_source.review_fact_value_mismatch")
        if example.reviewed_value is None:
            reasons.add("reviewed_source.null_value")
        if example.field_path in AMOUNT_FIELDS:
            invoice = source.reviewed_result_payload.get("invoice")
            amounts = {
                path: parse_amount(str(invoice.get(path)))
                if isinstance(invoice, dict) and invoice.get(path) is not None
                else None
                for path in AMOUNT_FIELDS
            }
            net, tax, total = (
                amounts[path]
                for path in (
                    "invoice_total_amount",
                    "invoice_total_tax_amount",
                    "invoice_total_tax_price",
                )
            )
            if net is None or tax is None or total is None or net + tax != total:
                reasons.add("reviewed_source.amount_reconciliation_unverified")
        decision_summary = link.get("binding_decision")
        if (
            not isinstance(decision_summary, dict)
            or decision_summary.get("status") != "accepted"
            or decision_summary.get("selected_canonical_field_path") != example.field_path
            or decision_summary.get("schema_version") != example.schema_version
            or decision_summary.get("catalog_version") != expected_catalog
            or link.get("document_id") != example.document_id
            or link.get("current_value_unique") is not True
        ):
            reasons.add("reviewed_source.binding_scope_or_competition")
        label = link.get("observed_label")
        if approved_source_label(link, approved_labels) is None:
            reasons.add("reviewed_source.label_not_approved")
        if link.get("role_conflicts"):
            reasons.add("reviewed_source.role_conflict")
        if not matches(link.get("current_value_text")):
            reasons.add("reviewed_source.reviewed_value_mismatch")
        selected_scope = {
            c.get("source_scope")
            for c in _objects(link.get("association_candidates", []))
            if c.get("value_box") == link.get("current_value_box")
            and c.get("field_path") == example.field_path
        }
        if len(selected_scope) != 1 or not all(isinstance(s, str) and s for s in selected_scope):
            reasons.add("reviewed_source.source_scope_unverified")
        selections = []
        originals = []
        for record in history:
            original = _objects(record.original_result_payload.get("field_binding_evidence", []))
            for decision in record.review.field_bindings:
                if (
                    decision.evidence_id != link.get("evidence_id")
                    or decision.action != "map"
                    or decision.selected_canonical_field_path != example.field_path
                ):
                    continue
                saved = [
                    o
                    for o in original
                    if isinstance(o, dict) and o.get("evidence_id") == decision.evidence_id
                ]
                if len(saved) != 1:
                    continue
                before = saved[0]
                picked = None
                if decision.selected_association_index is not None:
                    candidates = _objects(before.get("association_candidates", []))
                    index = decision.selected_association_index
                    if 0 <= index < len(candidates):
                        picked = candidates[index]
                elif decision.selected_ocr_reference is not None:
                    boxes = _objects(before.get("review_ocr_boxes", []))
                    picked = next(
                        (
                            b
                            for b in boxes
                            if isinstance(b, dict)
                            and b.get("reference_id") == decision.selected_ocr_reference
                        ),
                        None,
                    )
                    if picked is not None:
                        picked = {
                            **picked,
                            "value_box": picked.get("bounding_box"),
                            "value_text": picked.get("text"),
                        }
                if (
                    isinstance(picked, dict)
                    and picked.get("source_scope") in selected_scope
                    and picked.get("value_box") == link.get("current_value_box")
                    and matches(picked.get("value_text"))
                    and (picked.get("field_path", example.field_path) == example.field_path)
                    and before.get("document_id") == example.document_id
                    and before.get("page_number") == link.get("page_number")
                    and before.get("bounding_box") == link.get("bounding_box")
                    and before.get("observed_label") == label
                ):
                    selections.append(record.recovery_id)
                    originals.append(before)
        if source_revision is not None:
            selections = ["source-revision"]
            current_paths = {
                str(code).removeprefix("current_catalog_label:")
                for code in link.get("association_reason_codes", [])
                if str(code).startswith("current_catalog_label:")
            }
            if any(
                isinstance(candidate, dict)
                and candidate.get("field_path") != example.field_path
                and candidate.get("field_path") in current_paths
                and candidate.get("value_box") == link.get("current_value_box")
                and candidate.get("source_scope") in selected_scope
                for candidate in link.get("association_candidates", [])
            ):
                reasons.add("reviewed_source.shared_value_box")
        automatic_binding = (
            source_revision is None
            and link.get("association_verified") is True
            and link.get("current_value_unique") is True
        )
        if automatic_binding:
            original_links = _objects(effective_original.get("field_binding_evidence", []))
            originals = [
                o for o in original_links if o.get("evidence_id") == link.get("evidence_id")
            ]
            if len(originals) != 1 or any(
                originals[0].get(key) != link.get(key)
                for key in (
                    "binding_decision",
                    "current_value_box",
                    "current_value_text",
                    "page_number",
                    "bounding_box",
                    "association_candidates",
                    "association_verified",
                    "current_value_unique",
                )
            ):
                reasons.add("reviewed_source.automatic_binding_snapshot_mismatch")
            try:
                gate_passed = self._final_gate is not None and self._final_gate(
                    effective_original, example.field_path
                )
            except (ValueError, TypeError, KeyError, WorkflowError):
                gate_passed = False
            if not gate_passed:
                reasons.add("reviewed_source.final_field_gate_unverified")
        if not automatic_binding and (
            len(selections) != 1 or link.get("human_association_confirmed") is not True
        ):
            reasons.add("reviewed_source.explicit_box_review_missing")
        for other in all_links:
            if (
                not isinstance(other, dict)
                or other.get("evidence_id") == link.get("evidence_id")
                or other.get("page_number") != link.get("page_number")
            ):
                continue
            other_decision = other.get("binding_decision")
            if not isinstance(other_decision, dict) or other_decision.get("status") != "accepted":
                continue
            for candidate in other.get("association_candidates", []):
                if (
                    isinstance(candidate, dict)
                    and candidate.get("field_path")
                    == other_decision.get("selected_canonical_field_path")
                    and candidate.get("value_box") == other.get("current_value_box")
                    and candidate.get("value_text") == other.get("current_value_text")
                    and other.get("current_value_box") is not None
                    and other.get("current_value_text") is not None
                    and candidate.get("source_scope") in selected_scope
                    and candidate.get("value_box") == link.get("current_value_box")
                    and candidate.get("field_path") != example.field_path
                ):
                    reasons.add("reviewed_source.shared_value_box")
            if (
                other_decision.get("selected_canonical_field_path") == example.field_path
                and other.get("current_value_box")
                and other.get("current_value_text") is not None
                and (
                    other.get("current_value_box") != link.get("current_value_box")
                    or not matches(other.get("current_value_text"))
                )
            ):
                reasons.add("reviewed_source.multiple_value_claims")
        conflict_reasons, conflict_trace = trace_source_conflicts(
            source.original_result_payload, effective_original, example.field_path
        )
        reasons.update(conflict_reasons)
        visual = [
            e
            for e in _objects(source.original_result_payload.get("field_evidence", []))
            if isinstance(e, dict)
            and e.get("field_path") == example.field_path
            and e.get("source") == "visual"
        ]
        if not visual or not any(e.get("candidate_values") for e in visual):
            reasons.add("reviewed_source.visual_evidence_missing")
        elif any(
            e.get("ambiguous")
            or e.get("readability") != "readable"
            or any(not matches(v) for v in e.get("candidate_values", []))
            for e in visual
        ):
            reasons.add("reviewed_source.visual_conflict_or_unreadable")
        if any(
            isinstance(a, dict)
            and a.get("field_path") == example.field_path
            and ("type" in str(a.get("code")) or "date" in str(a.get("code")))
            for a in _objects(source.original_result_payload.get("anomalies", []))
        ):
            reasons.add("reviewed_source.type_anomaly")
        observations, object_refs = await self._artifacts.load_saved_ocr(
            example.tenant_id,
            example.document_id,
            created_before=source.created_at,
        )
        if not observations:
            reasons.add("reviewed_source.saved_ocr_missing")
        else:
            if source_revision is not None:
                from invoice_intelligence.application.services.current_layout import (
                    reference,
                    scope,
                )

                selected = [
                    o for o in observations if reference(o) == source_revision.get("ocr_reference")
                ]
                if (
                    len(selected) != 1
                    or list(selected[0].bounding_box or ()) != source_revision.get("value_box")
                    or selected[0].observed_text.strip() != source_revision.get("value_text")
                    or selected[0].page_number != link.get("page_number")
                    or scope(selected[0]) not in selected_scope
                ):
                    reasons.add("reviewed_source.selected_ocr_reference_invalid")
                label_reference = source_revision.get("label_ocr_reference")
                if label_reference is not None:
                    labels = [o for o in observations if reference(o) == label_reference]
                    if (
                        len(labels) != 1
                        or list(labels[0].bounding_box or ()) != link.get("bounding_box")
                        or labels[0].page_number != link.get("page_number")
                        or scope(labels[0]) not in selected_scope
                    ):
                        reasons.add("reviewed_source.selected_label_reference_invalid")
            if not optimization_enabled(example.tenant_id):
                reasons.update(
                    verify_current_structure(link, observations, example.field_path, matches)
                )
            else:
                # 回调的当前比较结果也属于输入；不以函数身份缓存值匹配规则。
                texts: set[str] = set()
                candidates = [
                    candidate
                    for candidate in link.get("association_candidates", [])
                    if isinstance(candidate, dict)
                    and candidate.get("field_path") == example.field_path
                    and candidate.get("value_box") == link.get("current_value_box")
                    and candidate.get("value_text") == link.get("current_value_text")
                ]
                if len(candidates) == 1 and isinstance(candidates[0].get("source_scope"), str):
                    candidate = candidates[0]
                    for observation in observations:
                        if layout.scope(observation) != candidate[
                            "source_scope"
                        ] or observation.page_number != link.get("page_number"):
                            continue
                        if list(observation.bounding_box or ()) == candidate["value_box"]:
                            texts.add(observation.observed_text)
                        if candidate.get("relation") == "inline" and list(
                            observation.bounding_box or ()
                        ) == link.get("bounding_box"):
                            parts = re.split(r"[:：=]", observation.observed_text, maxsplit=1)
                            if len(parts) == 2:
                                texts.add(parts[1].strip())
                matched_texts = {text: matches(text) for text in sorted(texts)}
                structure_key = (
                    "reviewed-source-structure-v1",
                    POLICY_VERSION,
                    source_snapshot_checksum(
                        {
                            "example": asdict(example),
                            "document_checksum": checksum,
                            "review_reference": source.recovery_id,
                            "review_created_at": source.created_at,
                            "review": asdict(source.review),
                            "source": source.original_result_payload,
                            "reviewed": source.reviewed_result_payload,
                            "link": link,
                            "all_links": all_links,
                            "observations": [asdict(o) for o in observations],
                            "ocr_objects": object_refs,
                            "source_revision": source_revision,
                            "admission_revision": admission.revision,
                            "admission_decision_id": admission.current_decision_id,
                            "revalidation": revalidated,
                            "validation_catalog_version": validation_catalog_version,
                            "index_manifest_checksum": index_manifest_checksum,
                            "approved_labels": sorted(approved_labels),
                            "matched_texts": matched_texts,
                        }
                    ),
                )

                async def verify_structure() -> tuple[str, ...]:
                    return verify_current_structure(
                        link,
                        observations,
                        example.field_path,
                        lambda value: matched_texts[cast(str, value)],
                    )

                # 只复用纯结构计算，前面的动态资格和后面的事实写入仍逐次执行。
                reasons.update(
                    await reuse_evidence(example.tenant_id, structure_key, verify_structure)
                )
        snapshot_digest = sha256(
            json.dumps(
                {
                    "source": source.original_result_payload,
                    "reviewed": source.reviewed_result_payload,
                    "selected_originals": originals,
                },
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
        ).hexdigest()
        payload: dict[str, JsonValue] = {
            "version": "reviewed_source_validation_v1",
            "policy_version": POLICY_VERSION,
            "tenant_id": example.tenant_id,
            "example_id": example.example_id,
            "run_id": example.run_id,
            "document_id": example.document_id,
            "document_checksum": checksum,
            "field_path": example.field_path,
            "schema_version": example.schema_version,
            "catalog_version": example.catalog_version,
            "review_reference": source.recovery_id,
            "source_event_id": example.source_event_id,
            "binding_review_references": cast(list[JsonValue], sorted(selections)),
            "admission_revision": admission.revision,
            "admission_decision_id": admission.current_decision_id,
            "example_fingerprint": example.fingerprint,
            "source_snapshot_checksum": snapshot_digest,
            "ocr_objects": cast(list[JsonValue], list(object_refs)),
            "evidence_id": link.get("evidence_id"),
            "verified": not reasons,
            "reason_codes": cast(list[JsonValue], sorted(reasons)),
            "conflict_trace": cast(JsonValue, conflict_trace),
            "duplicate_evidence_ids": cast(
                JsonValue,
                sorted(
                    str(other["evidence_id"])
                    for other in all_links
                    if isinstance(other, dict) and same_saved_claim(link, other, example.field_path)
                ),
            ),
            "source_qualification": (
                "unqualified"
                if reasons
                else "human_source_revision"
                if source_revision is not None
                else "automatic_deterministic_binding"
                if automatic_binding
                else "unqualified"
            ),
        }
        if source_revision is not None:
            payload["source_revision_reference"] = source_revision.get("artifact_reference")
        if revalidated is not None:
            payload["source_revalidation_reference"] = revalidated.get("artifact_reference")
        if automatic_binding and not reasons:
            payload["final_field_gate_reference"] = {
                "run_id": example.run_id,
                "field_path": example.field_path,
                "source_snapshot_checksum": snapshot_digest,
                "route": "accepted",
            }
        if validation_catalog_version is not None:
            payload["validation_catalog_version"] = validation_catalog_version
            payload["index_manifest_checksum"] = index_manifest_checksum
        fingerprint = sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if not persist:
            return ReviewedSourceValidation(
                not reasons, tuple(sorted(reasons)), link.get("evidence_id")
            )
        artifact = await self._artifacts.store_reviewed_source_validation(
            example.tenant_id,
            example.document_id,
            fingerprint,
            payload,
        )
        if not isinstance(artifact.get("checksum"), str):
            raise ResourceConflictError("Reviewed source validation was not saved")
        return ReviewedSourceValidation(
            not reasons, tuple(sorted(reasons)), link.get("evidence_id"), artifact
        )
