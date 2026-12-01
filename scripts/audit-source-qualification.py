"""只读复核全部已批准来源与封存摘要，不输出业务值。"""

import asyncio
import json
from collections import Counter
from dataclasses import asdict
from hashlib import sha256

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.governance import TrustedTenantContext
from invoice_intelligence.domain.field_semantics import compact_field_label
from invoice_intelligence.application.services.source_evidence_resolution import (
    belongs_to_field, reviewed_value_matches,
)


def context_checks(definition, link):
    """记录约束失败分量，只保存文本摘要，不泄露业务值。"""
    output = []
    label = compact_field_label(link.get("observed_label", ""))
    observations = link.get("context_observations", [])
    for alias in definition.aliases if definition else ():
        if not alias.eligible_for_binding or compact_field_label(alias.alias_text) != label:
            continue
        for anchor in alias.context_anchors:
            matches = [item for item in observations if
                       compact_field_label(anchor.text) in compact_field_label(item.get("text", ""))]
            output.append({
                "anchor_id": anchor.anchor_id,
                "text_checksum": sha256(anchor.text.encode()).hexdigest(),
                "is_current_label": compact_field_label(anchor.text) in label,
                "is_current_value": bool(link.get("current_value_text")) and
                    compact_field_label(anchor.text) in compact_field_label(link["current_value_text"]),
                "required_relation": anchor.relation.value,
                "max_distance": anchor.max_distance,
                "negative": anchor.is_negative,
                "text_match_count": len(matches),
                "matching_observations": [{
                    "relation": item.get("relation"), "distance": item.get("distance"),
                    "relation_passed": item.get("relation") == anchor.relation.value,
                    "distance_passed": anchor.max_distance is None or
                        item.get("distance") is not None and item["distance"] <= anchor.max_distance,
                } for item in matches],
            })
    return output


async def audit():
    container = build_container(get_settings())
    tenant = "demo-tenant"
    try:
        repo = container.reviewed_example_repository
        source = container.memory_governance_service._source_evidence
        context = TrustedTenantContext(tenant, "source-qualification-readonly", frozenset())
        cases = await repo.list_for_governance(
            tenant,
            schema_version="5.0.0",
            field_path=None,
            label_type=None,
            is_valid=None,
            limit=200,
            after_example_id=None,
        )
        rows, states, review_facts, admission_facts, run_facts = [], [], [], [], []
        for case in cases:
            projections = await repo.list_example_projections(
                tenant,
                case.example_id,
                index_version=IndexVersion("case-5.0.0-demo-20261008-batch5-v1"),
                status=None,
                limit=2,
            )
            states.extend(asdict(row) for row in projections)
            admission = await container.memory_admission_repository.get(tenant, case.example_id)
            if admission is None or admission.status is not MemoryAdmissionStatus.APPROVED:
                continue
            admission_facts.append(asdict(admission))
            review_facts.append(asdict(case))
            histories = await source._validator._recoveries.list_run_review_recoveries(
                tenant, case.run_id, case.document_id)
            review_facts.extend(asdict(history) for history in histories)
            result_fact = await source._queries.get_result(case.run_id, tenant)
            run_facts.append(asdict(result_fact))
            summary = await source.summarize(context, case)
            result = await source._queries.get_result(case.run_id, tenant)
            effective = await source._validator.effective_payload(case, result.payload)
            links = effective.get("field_binding_evidence", [])
            selected = next((link for link in links if link.get("evidence_id") == summary.evidence_id), {})
            definition = await source._pattern_source.approved_definition(case)
            saved = await source._revalidation.load(case)
            history = await source._validator._recoveries.list_run_review_recoveries(
                tenant, case.run_id, case.document_id)
            recoveries = [record for record in history if case.example_id in record.example_ids]
            original = recoveries[0].original_result_payload if len(recoveries) == 1 else {}
            rows.append(
                {
                    "example_id": case.example_id,
                    "run_id": case.run_id,
                    "field_path": case.field_path,
                    "status": summary.status,
                    "reason_codes": summary.reason_codes,
                    "evidence_id": summary.evidence_id,
                    "qualification_source": (summary.evidence or {}).get("source_qualification"),
                    "revalidation_reference": summary.revalidation_reference,
                    "qualification_reference": getattr(summary, "qualification_reference", None),
                    "diagnostics": summary.diagnostics,
                    "snapshot_checksum": getattr(summary, "source_snapshot_checksum", None),
                    "direct_checks": {
                        "selected_label": selected.get("observed_label"),
                        "label_box": selected.get("bounding_box"),
                        "value_box": selected.get("current_value_box"),
                        "selected_value_present": selected.get("current_value_text") is not None,
                        "selected_value_matches_review": reviewed_value_matches(case, selected.get("current_value_text")),
                        "binding": selected.get("binding_decision"),
                        "association_verified": selected.get("association_verified"),
                        "current_value_unique": selected.get("current_value_unique"),
                        "final_field_gate": saved.get("final_field_gate") if saved else None,
                        "review_snapshot_count": len(recoveries),
                        "related_saved_claims": [{
                            "evidence_id": item.get("evidence_id"),
                            "label": item.get("observed_label"),
                            "label_box": item.get("bounding_box"),
                            "value_box": item.get("current_value_box"),
                            "value_matches_review": reviewed_value_matches(case, item.get("current_value_text")),
                            "association_verified": item.get("association_verified"),
                            "selected_field": (item.get("binding_decision") or {}).get("selected_canonical_field_path"),
                            "matching_target_candidate_count": sum(
                                candidate.get("field_path") == case.field_path and
                                reviewed_value_matches(case, candidate.get("value_text"))
                                for candidate in item.get("association_candidates", [])),
                        } for item in links if belongs_to_field(item, case.field_path)],
                        "alias_context_checks": context_checks(definition, selected),
                        "original_comparisons": [{k: item.get(k) for k in (
                            "canonical_field_path", "outcome", "unresolved_reasons", "conflicting_sources")}
                            for item in original.get("ocr_comparisons", [])
                            if item.get("canonical_field_path") == case.field_path],
                        "visual_checks": [{
                            "evidence_id": item.get("evidence_id"),
                            "readability": item.get("readability"), "ambiguous": item.get("ambiguous"),
                            "candidate_count": len(item.get("candidate_values", [])),
                            "all_values_match_review": bool(item.get("candidate_values")) and all(
                                reviewed_value_matches(case, value) for value in item.get("candidate_values", [])),
                        } for item in original.get("field_evidence", [])
                            if item.get("field_path") == case.field_path and item.get("source") == "visual"],
                    },
                    "revision_evidence_ids": (summary.revision_options or {}).get(
                        "evidence_ids", []
                    ),
                    "observations": [
                        {
                            "evidence_id": item.get("evidence_id"),
                            "status": item.get("qualification_status"),
                            "reason_codes": item.get("reason_codes"),
                            "ocr_box_count": len(item.get("review_ocr_boxes", [])),
                        }
                        for item in summary.observations
                    ],
                }
            )
        v1 = await repo.get_index_governance(
            tenant, IndexVersion("case-5.0.0-demo-20261008-batch5-v1")
        )
        v2_name = "case-5.0.0-demo-20261008-batch5-v2"
        # 旧封存对象仅用于摘要对照，不以旧策略对象授权新模式检索。
        v2 = await source._artifacts.load_pattern_index_manifest(tenant, v2_name)
        ready = await source._artifacts.load_pattern_index_manifest(tenant, v2_name, stage="ready")
        report = await source._artifacts.load_index_source_report(tenant, v2_name)
        active = await repo.get_active_version(tenant)
        view = (
            await container.memory_governance_service._get_index_view(tenant, active)
            if active
            else None
        )
        semantic = await source._revalidation._projections.get_active_version(tenant, "5.0.0")
        definitions = await source._revalidation._catalog.list_definitions(
            tenant, document_type="InvoiceExtraction")
        return {
            "tenant_id": tenant,
            "review_fact_checksum": sha256(json.dumps(review_facts, sort_keys=True, default=str).encode()).hexdigest(),
            "admission_fact_checksum": sha256(json.dumps(admission_facts, sort_keys=True, default=str).encode()).hexdigest(),
            "run_result_checksum": sha256(json.dumps(run_facts, sort_keys=True, default=str).encode()).hexdigest(),
            "source_counts": dict(Counter(row["status"] for row in rows)),
            "items": rows,
            "v1_counts": asdict(v1.projection_counts),
            "v1_state_checksum": sha256(
                json.dumps(states, sort_keys=True, default=str).encode()
            ).hexdigest(),
            "v2_manifest_checksum": v2[1] if v2 else None,
            "v2_ready_checksum": ready[1] if ready else None,
            "v2_report_reference": report.get("artifact_reference") if report else None,
            "active_index": active.value if active else None,
            "active_catalog_versions": sorted({d.catalog_version.value for d in definitions}),
            "active_semantic_index": semantic.index_version.value if semantic else None,
            "effective_mode": view.effective_memory_mode if view else None,
        }
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(audit()), ensure_ascii=True))
