"""只读统计最近Run、准入与来源资格，不输出发票值，不调用模型。"""

import asyncio
import json
from collections import Counter

from sqlalchemy import create_engine, select

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.domain.governance import TrustedTenantContext
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ExtractionRunRow,
    MemoryAdmissionDecisionRow,
    MemoryAdmissionRecordRow,
    ReviewedExampleRow,
)


async def main():
    container = build_container()
    engine = create_engine(container.settings.resolved_business_database_url.get_secret_value())
    tenant = "demo-tenant"
    try:
        with engine.connect() as connection:
            runs = connection.execute(select(
                ExtractionRunRow.run_id, ExtractionRunRow.status,
                ExtractionRunRow.validation_route, ExtractionRunRow.created_at,
            ).where(ExtractionRunRow.tenant_id == tenant).order_by(
                ExtractionRunRow.created_at.desc(),
            ).limit(10)).all()
            rows = connection.execute(select(
                ReviewedExampleRow.example_id, ReviewedExampleRow.run_id,
                ReviewedExampleRow.field_path, MemoryAdmissionRecordRow.status,
                MemoryAdmissionDecisionRow.reason_codes_json,
            ).outerjoin(MemoryAdmissionRecordRow,
                        (MemoryAdmissionRecordRow.example_id == ReviewedExampleRow.example_id)
                        & (MemoryAdmissionRecordRow.tenant_id == ReviewedExampleRow.tenant_id))
              .outerjoin(MemoryAdmissionDecisionRow,
                         (MemoryAdmissionDecisionRow.decision_id
                          == MemoryAdmissionRecordRow.current_decision_id)
                         & (MemoryAdmissionDecisionRow.tenant_id == ReviewedExampleRow.tenant_id))
              .where(ReviewedExampleRow.tenant_id == tenant,
                     ReviewedExampleRow.run_id.in_([run.run_id for run in runs]))).all()
        output = []
        source_counts = Counter()
        source_reasons = Counter()
        context = TrustedTenantContext(tenant, "readonly-status-audit", frozenset())
        source = container.memory_governance_service._source_evidence
        for run in runs:
            members = [row for row in rows if row.run_id == run.run_id]
            reasons = Counter(code for row in members if row.status in {"quarantined", "rejected"}
                              for code in (row.reason_codes_json or []))
            qualifications = []
            for row in members:
                if row.status != "approved":
                    continue
                case = await container.reviewed_example_repository.get_for_governance(
                    tenant, row.example_id,
                )
                summary = await source.summarize(context, case)
                source_counts[summary.status] += 1
                source_reasons.update(summary.reason_codes)
                qualifications.append({"field": row.field_path, "status": summary.status,
                                       "reasons": summary.reason_codes})
            output.append({"run_id": run.run_id, "status": run.status,
                           "route": run.validation_route, "created_at": str(run.created_at),
                           "case_count": len(members),
                           "admission": dict(Counter(row.status or "unregistered" for row in members)),
                           "blocking_reasons": dict(reasons), "approved_sources": qualifications})
        print(json.dumps({"runs": output, "admission_total": dict(Counter(
            row.status or "unregistered" for row in rows)), "source_total": dict(source_counts),
            "source_reasons": dict(source_reasons)}, ensure_ascii=False))
    finally:
        engine.dispose()
        await close_application_container(container)


if __name__ == "__main__":
    asyncio.run(main())
