"""只读复核已保存审核证据；不调用Vision、OCR或模式匹配Provider。"""

import argparse
import asyncio
import json
from collections import Counter
from dataclasses import replace

from sqlalchemy import create_engine, func, select

from invoice_intelligence.application.services.field_patterns import CurrentEvidencePatternSource
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import SignalVerdict, ValidationRoute
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ExampleIndexProjectionRow,
    MemoryAdmissionRecordRow,
    MemoryReviewRecoveryRow,
    ModelCallEventRow,
    ReviewedExampleRow,
    ReviewTaskRow,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


async def main(args):
    settings = get_settings()
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    container = build_container(settings)
    source = CurrentEvidencePatternSource(
        container.business_repository,
        container.business_repository,
        container.field_semantic_catalog,
        output_schema=InvoiceExtraction,
    )

    def sends():
        with engine.connect() as connection:
            return connection.scalar(
                select(func.count())
                .select_from(ModelCallEventRow)
                .where(
                    ModelCallEventRow.tenant_id == args.tenant_id,
                )
            )

    before = sends()
    reports = []
    try:
        for run_id in args.run_id:
            with engine.connect() as connection:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                rows = connection.execute(
                    select(
                        ReviewedExampleRow.example_id,
                        ReviewedExampleRow.field_path,
                        MemoryAdmissionRecordRow.status,
                    )
                    .join(
                        MemoryAdmissionRecordRow,
                        MemoryAdmissionRecordRow.example_id == ReviewedExampleRow.example_id,
                    )
                    .where(
                        ReviewedExampleRow.tenant_id == args.tenant_id,
                        MemoryAdmissionRecordRow.tenant_id == args.tenant_id,
                        ReviewedExampleRow.run_id == run_id,
                    )
                ).all()
                recovery = connection.scalar(
                    select(MemoryReviewRecoveryRow.original_result_json)
                    .where(
                        MemoryReviewRecoveryRow.tenant_id == args.tenant_id,
                        MemoryReviewRecoveryRow.run_id == run_id,
                    )
                    .order_by(MemoryReviewRecoveryRow.created_at)
                    .limit(1)
                )
                requests = connection.execute(
                    select(ReviewTaskRow.status, ReviewTaskRow.request_json).where(
                        ReviewTaskRow.tenant_id == args.tenant_id,
                        ReviewTaskRow.run_id == run_id,
                    )
                ).all()
                projections = (
                    connection.execute(
                        select(ExampleIndexProjectionRow.status).where(
                            ExampleIndexProjectionRow.tenant_id == args.tenant_id,
                            ExampleIndexProjectionRow.example_id.in_([r.example_id for r in rows]),
                        )
                    )
                    .scalars()
                    .all()
                )
            examples = await container.reviewed_example_repository.get_eligible_by_ids(
                args.tenant_id,
                "4.0.0",
                tuple(r.example_id for r in rows if r.status == "approved"),
            )
            patterns = []
            blockers = Counter()
            for example in examples:
                pattern = await source.resolve_pattern(example)
                if pattern is not None:
                    patterns.append(
                        {"field_path": example.field_path, "example_id": example.example_id}
                    )
                elif example.evidence_reference.evidence_source == "human_correction":
                    blockers["human_only_provenance"] += 1
                else:
                    blockers["pattern_source_or_association_or_catalog_unverified"] += 1
            diagnostic = None
            if recovery is not None:
                original = PydanticExtractionStateCodec().load(recovery, InvoiceExtraction)
                baseline = replace(
                    original,
                    anomalies=tuple(
                        a
                        for a in original.anomalies
                        if not (
                            a.field_path is None and a.code == "field_pattern.matching_unavailable"
                        )
                    ),
                )
                validation = container.extraction_validator.validate(baseline)
                diagnostic = [
                    {
                        "field_path": d.field_path,
                        "rules": [
                            s.rule for s in d.signals if s.verdict is not SignalVerdict.PASSED
                        ],
                    }
                    for d in validation.field_decisions
                    if d.route is ValidationRoute.REVIEW_REQUIRED
                ]
            reports.append(
                {
                    "run_id": run_id,
                    "admission_counts": dict(Counter(r.status for r in rows)),
                    "projection_counts_all_versions": dict(Counter(projections)),
                    "usable_patterns": patterns,
                    "pattern_blockers": dict(blockers),
                    "saved_review_requests": [
                        {
                            "status": status,
                            "field_count": sum(
                                bool(f.get("field_path")) for f in payload.get("fields", [])
                            ),
                            "binding_count": len(payload.get("field_bindings", [])),
                        }
                        for status, payload in requests
                    ],
                    "current_policy_baseline_simulation": diagnostic,
                }
            )
        after = sends()
        if after != before:
            raise RuntimeError("Model send audit changed during offline diagnostic")
        print(
            json.dumps(
                {
                    "runs": reports,
                    "new_model_send_events": after - before,
                    "writes": 0,
                    "formal_evaluation": False,
                },
                ensure_ascii=True,
            )
        )
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--run-id", action="append", required=True)
    asyncio.run(main(parser.parse_args()))
