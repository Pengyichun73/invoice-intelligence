"""只读诊断指定Run，不调用识别、重排或模型，不输出发票值。"""

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime

from sqlalchemy import create_engine, select, text

from invoice_intelligence.application.services.reviewed_source_validation import (
    verify_current_structure,
)
from invoice_intelligence.application.services.source_evidence_resolution import (
    normalized_source_value,
)
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.governance import TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    MemoryAdmissionDecisionRow,
    MemoryAdmissionRecordRow,
    MemoryQualityAssessmentRow,
    MemoryReviewRecoveryRow,
    ModelCallEventRow,
    ReviewedExampleRow,
)

RUNS = (
    "run_c123264aedb4435abae0b975243bf2f8",
    "run_50e8c60d06ac424c8569789cbfb51f7d",
    "run_d66b320bd8c4467b89cf3eb275cfbef4",
)
TENANT = "demo-tenant"


def gates(container, payload):
    result = container.extraction_state_codec.load(payload, InvoiceExtraction)
    validation = container.extraction_validator.validate(result)
    return [
        {
            "field": d.field_path,
            "route": d.route.value,
            "failures": [
                {"rule": s.rule, "verdict": s.verdict.value}
                for s in d.signals
                if s.verdict.value != "passed"
            ],
        }
        for d in validation.field_decisions
    ]


async def main():
    settings = get_settings()
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    container = build_container(settings)
    source = container.memory_governance_service._source_evidence
    context = TrustedTenantContext(TENANT, "run-diagnostic-readonly", frozenset())
    output = []
    try:
        for run_id in RUNS:
            run = await container.business_repository.get_run(run_id, TENANT)
            result = await container.business_repository.get_result(run_id, TENANT)
            if run is None or result is None:
                output.append({"run_id": run_id, "status": "not_found"})
                continue
            with engine.connect() as c:
                c.execute(text("SET TRANSACTION READ ONLY"))
                recoveries = (
                    c.execute(
                        select(
                            MemoryReviewRecoveryRow.original_result_json,
                        )
                        .where(
                            MemoryReviewRecoveryRow.tenant_id == TENANT,
                            MemoryReviewRecoveryRow.run_id == run_id,
                        )
                        .order_by(MemoryReviewRecoveryRow.created_at)
                    )
                    .scalars()
                    .all()
                )
                cases = c.execute(
                    select(
                        ReviewedExampleRow.example_id,
                        ReviewedExampleRow.field_path,
                        MemoryAdmissionRecordRow.status,
                        MemoryAdmissionRecordRow.last_error_code,
                        MemoryAdmissionDecisionRow.reason_codes_json,
                    )
                    .join(
                        MemoryAdmissionRecordRow,
                        MemoryAdmissionRecordRow.example_id == ReviewedExampleRow.example_id,
                    )
                    .join(
                        MemoryAdmissionDecisionRow,
                        MemoryAdmissionDecisionRow.decision_id
                        == MemoryAdmissionRecordRow.current_decision_id,
                    )
                    .where(
                        ReviewedExampleRow.tenant_id == TENANT,
                        MemoryAdmissionRecordRow.tenant_id == TENANT,
                        MemoryAdmissionDecisionRow.tenant_id == TENANT,
                        ReviewedExampleRow.run_id == run_id,
                    )
                ).all()
                sends = (
                    c.execute(
                        select(ModelCallEventRow).where(
                            ModelCallEventRow.tenant_id == TENANT,
                            ModelCallEventRow.run_id == run_id,
                        )
                    )
                    .scalars()
                    .all()
                )
            original = recoveries[0] if recoveries else result.payload
            raw, _ = await source._artifacts.load_saved_ocr(
                TENANT,
                run.identity.document_id,
                created_before=datetime.now(UTC),
            )
            structure = []
            for link in original.get("field_binding_evidence", []):
                path = (link.get("binding_decision") or {}).get("selected_canonical_field_path")
                if path is None or not link.get("current_value_box"):
                    continue
                value = original.get("invoice", {}).get(path)

                def matches(candidate):
                    return normalized_source_value(path, candidate) == normalized_source_value(
                        path, str(value)
                    )

                structure.append(
                    {
                        "field": path,
                        "evidence_id": link.get("evidence_id"),
                        "matches_original_value": matches(link.get("current_value_text")),
                        "reasons": verify_current_structure(link, raw, path, matches),
                    }
                )
            rows = []
            for case in cases:
                example = await container.reviewed_example_repository.get_for_governance(
                    TENANT, case.example_id
                )
                summary = await source.summarize(context, example)
                with engine.connect() as c:
                    c.execute(text("SET TRANSACTION READ ONLY"))
                    assessments = c.execute(
                        select(
                            MemoryQualityAssessmentRow.source,
                            MemoryQualityAssessmentRow.recommendation,
                            MemoryQualityAssessmentRow.reason_codes_json,
                        ).where(
                            MemoryQualityAssessmentRow.tenant_id == TENANT,
                            MemoryQualityAssessmentRow.example_id == case.example_id,
                        )
                    ).all()
                rows.append(
                    {
                        "example_id": case.example_id,
                        "field": case.field_path,
                        "admission": case.status,
                        "last_error": case.last_error_code,
                        "decision_reasons": case.reason_codes_json,
                        "assessments": [dict(a._mapping) for a in assessments],
                        "source_status": summary.status,
                        "source_reasons": summary.reason_codes,
                        "revision_options": summary.revision_options,
                        "observations": [
                            {
                                k: o.get(k)
                                for k in (
                                    "evidence_id",
                                    "observed_label",
                                    "page_number",
                                    "bounding_box",
                                    "current_value_box",
                                    "association_verified",
                                    "current_value_unique",
                                    "observation_kind",
                                    "qualification_status",
                                    "reason_codes",
                                    "structure_verified",
                                    "revision_eligible",
                                )
                            }
                            for o in summary.observations
                        ],
                    }
                )
            links = []
            for link in original.get("field_binding_evidence", []):
                decision = link.get("binding_decision") or {}
                links.append(
                    {
                        "id": link.get("evidence_id"),
                        "label": link.get("observed_label"),
                        "path": decision.get("selected_canonical_field_path"),
                        "status": decision.get("status"),
                        "score": decision.get("score"),
                        "decision": {k: v for k, v in decision.items() if k not in ("candidates",)},
                        "association_verified": link.get("association_verified"),
                        "unique": link.get("current_value_unique"),
                        "label_box": link.get("bounding_box"),
                        "value_box": link.get("current_value_box"),
                        "value_is_null": link.get("current_value_text") is None,
                        "role_conflicts": link.get("role_conflicts"),
                        "association_reasons": link.get("association_reason_codes"),
                        "candidate_paths": link.get("candidate_field_paths"),
                    }
                )
            output.append(
                {
                    "run_id": run_id,
                    "status": run.status.value,
                    "original_snapshot": "review_recovery" if recoveries else "final_result",
                    "original_gates": gates(container, original),
                    "final_gates": gates(container, result.payload),
                    "null_fields": [k for k, v in original.get("invoice", {}).items() if v is None],
                    "links": links,
                    "cases": rows,
                    "saved_ocr_count": len(raw),
                    "structure_checks": structure,
                    "original_comparisons": [
                        {
                            k: item.get(k)
                            for k in (
                                "canonical_field_path",
                                "outcome",
                                "reason_codes",
                                "conflicting_sources",
                            )
                        }
                        for item in original.get("ocr_comparisons", [])
                    ],
                    "quality_provider": settings.memory_quality_assessment_provider,
                    "admission_counts": dict(Counter(r["admission"] for r in rows)),
                    "source_counts": dict(Counter(r["source_status"] for r in rows)),
                    "recorded_send_event_count": len(sends),
                }
            )
        print(
            json.dumps(
                {"runs": output, "diagnostic_model_calls": 0, "writes": 0}, ensure_ascii=True
            )
        )
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
