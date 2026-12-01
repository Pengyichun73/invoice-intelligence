"""只读定位正式 DN/CN 来源资格；不输出业务值或调用模型。"""

import asyncio
import json
import sys

from invoice_intelligence.application.services.field_patterns import CurrentEvidencePatternSource
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.field_semantics import compact_field_label
from invoice_intelligence.domain.invoice import InvoiceExtraction


async def main() -> None:
    container = build_container(get_settings())
    tenant = "demo-tenant"
    run_id = "run_0b57d7b7300244458c7cb3b132bca524"
    source = CurrentEvidencePatternSource(
        container.business_repository,
        container.business_repository,
        container.field_semantic_catalog,
        output_schema=InvoiceExtraction,
        reviewed_sources=container.reviewed_source_validation_service,
        index_manifests=container.pattern_index_manifest_service,
    )
    lines = []
    filters = []
    target_lines = []
    context_constraints = []

    def trace(frame, event, arg):
        if frame.f_code.co_name == "resolve_pattern" and event == "line":
            lines.append(frame.f_lineno)
            if (
                frame.f_locals.get("item", {}).get("evidence_id")
                == "d9a319ad852716ccb4dd5fc30779e68439fd5f56b2162dc8982e50a17eda8e94"
            ):
                target_lines.append(frame.f_lineno)
                if frame.f_lineno == 233:
                    local = frame.f_locals
                    context_constraints.extend(
                        {
                            "alias_id": alias.alias_id,
                            "anchors": [
                                {
                                    "relation": a.relation.value,
                                    "negative": a.is_negative,
                                    "matched": local["anchor_matches"](a),
                                }
                                for a in alias.context_anchors
                            ],
                        }
                        for alias in local.get("aliases", [])
                    )
            if frame.f_lineno == 203 and "is_seal" in frame.f_locals.get("item", {}).get(
                "candidate_field_paths", []
            ):
                local = frame.f_locals
                item = local.get("item", {})
                label = item.get("observed_label")
                compact = compact_field_label(label) if isinstance(label, str) else ""
                filters.append(
                    {
                        "evidence_id": item.get("evidence_id"),
                        "label_approved": compact in local.get("approved_labels", {}),
                        "label_negative": compact in local.get("negative_labels", set()),
                        "label_ambiguous": compact in local.get("ambiguous_labels", set()),
                        "schema_matches": (item.get("binding_decision") or {}).get("schema_version")
                        == local["example"].schema_version,
                        "document_matches": item.get("document_id") == local["example"].document_id,
                    }
                )
        return trace

    try:
        examples = await container.reviewed_example_repository.list_for_governance(
            tenant,
            schema_version="4.0.0",
            field_path="is_seal",
            label_type=None,
            is_valid=True,
            limit=100,
            after_example_id=None,
            run_id=run_id,
        )
        reports = []
        for example in examples:
            sys.settrace(trace)
            try:
                pattern = await source.resolve_pattern(
                    example,
                    index_version=IndexVersion("case-bge1024-4.0.0-20261001-v2-value-blind"),
                )
            finally:
                sys.settrace(None)
            result = await container.business_repository.get_result(run_id, tenant)
            links = []
            for link in result.payload.get("field_binding_evidence", []):
                decision = link.get("binding_decision") or {}
                if "is_seal" not in link.get("candidate_field_paths", []):
                    continue
                candidates = link.get("association_candidates", [])
                links.append(
                    {
                        "evidence_id": link.get("evidence_id"),
                        "status": decision.get("status"),
                        "verified": link.get("association_verified"),
                        "unique": link.get("current_value_unique"),
                        "value_matches_review": link.get("current_value_text")
                        == example.reviewed_value,
                        "catalog_matches": decision.get("catalog_version")
                        == example.catalog_version,
                        "box_types": [
                            type(v).__name__ for v in link.get("current_value_box") or []
                        ],
                        "selected_candidates": [
                            {
                                "relation": c.get("relation"),
                                "has_scope": bool(c.get("source_scope")),
                            }
                            for c in candidates
                            if c.get("field_path") == "is_seal"
                            and c.get("value_box") == link.get("current_value_box")
                            and c.get("value_text") == link.get("current_value_text")
                        ],
                        "reason_codes": link.get("association_reason_codes", []),
                    }
                )
            reports.append(
                {
                    "example_id": example.example_id,
                    "pattern_valid": pattern is not None,
                    "last_source_lines": lines[-12:],
                    "target_lines": target_lines,
                    "filters": filters,
                    "context_constraints": context_constraints,
                    "links": links,
                }
            )
        print(json.dumps({"remote_sends": 0, "writes": 0, "sources": reports}))
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    asyncio.run(main())
