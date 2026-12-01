"""安全降审目标只读预检，不调用识别或匹配Provider。"""

import asyncio
import json
from collections import Counter

from sqlalchemy import create_engine, select

from invoice_intelligence.application.services.field_patterns import CurrentEvidencePatternSource
from invoice_intelligence.application.services.memory_benefit_evaluation import FrozenInvoiceGold
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    EvaluationJobRow,
    MemoryAdmissionRecordRow,
    MemoryBenefitJobCaseRow,
    MemoryGoldCaseRow,
    ReviewedExampleRow,
)


async def main():
    tenant = "demo-tenant"
    settings = get_settings()
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    container = build_container(settings)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            documents = list(connection.scalars(select(MemoryBenefitJobCaseRow.document_id)
                .where(MemoryBenefitJobCaseRow.tenant_id == tenant,
                       MemoryBenefitJobCaseRow.job_id == "14b57c938ae14ba999840db6a1f2faf5")
                .order_by(MemoryBenefitJobCaseRow.ordinal)))
            original_checksums = set(connection.scalars(select(
                MemoryGoldCaseRow.document_checksum,
            ).where(MemoryGoldCaseRow.tenant_id == tenant,
                    MemoryGoldCaseRow.document_id.in_(documents))))
            documents = list(connection.scalars(select(MemoryBenefitJobCaseRow.document_id)
                .where(MemoryBenefitJobCaseRow.tenant_id == tenant,
                       MemoryBenefitJobCaseRow.job_id == "1f49ac5e3a9941778e4af3c6a1f7b7dc")
                .order_by(MemoryBenefitJobCaseRow.ordinal)))
            jobs = [dict(row) for row in connection.execute(select(
                EvaluationJobRow.job_id, EvaluationJobRow.status, EvaluationJobRow.index_version,
                EvaluationJobRow.index_isolated, EvaluationJobRow.failure_code,
                EvaluationJobRow.created_at,
            ).where(EvaluationJobRow.tenant_id == tenant,
                    EvaluationJobRow.evidence_class == "memory_benefit")
                .order_by(EvaluationJobRow.created_at.desc()).limit(12)).mappings()]
            gold = [dict(row) for row in connection.execute(select(
                MemoryGoldCaseRow.document_id, MemoryGoldCaseRow.document_checksum,
                MemoryGoldCaseRow.status, MemoryGoldCaseRow.gold_checksum,
                MemoryGoldCaseRow.versions_json,
            ).where(MemoryGoldCaseRow.tenant_id == tenant,
                    MemoryGoldCaseRow.document_id.in_(documents))).mappings()]
            runs = [dict(row) for row in connection.execute(select(
                ReviewedExampleRow.run_id, MemoryAdmissionRecordRow.status,
            ).join(MemoryAdmissionRecordRow,
                   MemoryAdmissionRecordRow.example_id == ReviewedExampleRow.example_id)
                .where(ReviewedExampleRow.tenant_id == tenant,
                       MemoryAdmissionRecordRow.tenant_id == tenant)).mappings()]
        source = CurrentEvidencePatternSource(
            container.business_repository, container.business_repository,
            container.field_semantic_catalog, output_schema=InvoiceExtraction,
        )
        checksums = {row["document_checksum"] for row in gold}
        if len(documents) != 3 or len(checksums) != 3 or checksums != original_checksums:
            raise ValueError("Frozen dataset source checksums changed")
        counts = Counter()
        usable = []
        after = None
        while True:
            examples = await container.reviewed_example_repository.list_for_governance(
                tenant, schema_version="4.0.0", field_path=None, label_type=None,
                is_valid=True, limit=100, after_example_id=after,
            )
            if not examples:
                break
            approved = set(await container.memory_admission_repository.filter_approved_example_ids(
                tenant, tuple(item.example_id for item in examples),
            ))
            for example in examples:
                counts["valid"] += 1
                if example.example_id not in approved:
                    counts["not_approved"] += 1
                    continue
                counts["approved"] += 1
                pattern = await source.resolve_pattern(example)
                if pattern is None:
                    counts["pattern_unverified"] += 1
                    continue
                if pattern.source_document_id in documents or pattern.source_checksum in checksums:
                    counts["evaluation_excluded"] += 1
                    continue
                counts["usable_non_evaluation"] += 1
                usable.append({
                    "example_id": example.example_id, "run_id": example.run_id,
                    "document_id": example.document_id, "field_path": example.field_path,
                    "label_type": example.label_type.value, "checksum": pattern.source_checksum,
                    "structured": bool(pattern.semantic_context),
                })
            after = examples[-1].example_id
        validated = []
        batch = container.memory_benefit_batch
        if batch is None or len(documents) != 3:
            raise ValueError("Original paired dataset is unavailable")
        for document_id in documents:
            case = await batch._gold_repository.get_case(tenant, document_id)
            document = await container.business_repository.get_document(document_id, tenant)
            if case is None or case.status != "frozen" or document is None:
                raise ValueError("Gold precondition failed")
            raw = await batch._gold_objects.get(tenant, case.gold_ref, case.gold_checksum)
            FrozenInvoiceGold.from_row(json.loads(raw), document)
            validated.append({"document_id": document_id,
                              "fields": len(InvoiceExtraction.model_fields), "valid": True})
        print(json.dumps({
            "model": settings.qwen_vision_model, "mode": settings.memory_targeted_reread_mode,
            "documents": documents, "jobs": jobs, "gold": gold, "gold_validation": validated,
            "pattern_counts": dict(counts), "patterns": usable,
            "admission_runs": dict(Counter(row["run_id"] for row in runs
                                            if row["status"] == "approved")),
            "diagnostic_only": True, "writes": 0,
        }, default=str))
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
