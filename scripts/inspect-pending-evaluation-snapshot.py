"""通过现有Gateway只读检查第三份评估样本，不运行Workflow或Provider。"""

import argparse
import asyncio
import json
from collections import Counter

from evaluation_checkpoint_snapshot import read_snapshot
from sqlalchemy import create_engine, select

from invoice_intelligence.bootstrap import (
    build_container,
    close_application_container,
)
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow


async def main(
    run_id: str = "run_dc1e9a6d402c4a6cb7a910e028f23f73",
    document_id: str = "5fb21d7c-553f-4519-b1c9-c158df434e3f",
) -> None:
    tenant = "demo-tenant"
    settings = get_settings()
    dsn = settings.resolved_postgres_checkpoint_dsn
    if settings.checkpoint_backend != "postgres" or dsn is None:
        raise ValueError("Existing PostgreSQL checkpoint is required")
    container = build_container(settings)
    try:
        run = await container.business_repository.get_run(run_id, tenant)
        document = await container.business_repository.get_document(document_id, tenant)
        if run is None or document is None or run.identity.document_id != document_id:
            raise ValueError("Pending snapshot source identity mismatch")
        result, snapshot_checksum = await read_snapshot(container, tenant, run_id, document_id)
        validation = container.extraction_validator.validate(result)
        engine = create_engine(settings.resolved_business_database_url.get_secret_value())
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                calls = connection.execute(select(
                    ModelCallEventRow.operation, ModelCallEventRow.model_version,
                    ModelCallEventRow.execution_id, ModelCallEventRow.call_number,
                    ModelCallEventRow.attempt_number, ModelCallEventRow.outcome,
                    ModelCallEventRow.latency_ms,
                ).where(ModelCallEventRow.tenant_id == tenant,
                        ModelCallEventRow.run_id == run_id).limit(21)).mappings().all()
            if len(calls) > 20:
                raise ValueError("Diagnostic call audit limit exceeded")
        finally:
            engine.dispose()
        print(json.dumps({
            "diagnostic_only": True, "remote_sends": 0, "checkpoint_writes": 0,
            "run_id": run_id, "document_id": document_id, "checksum": document.checksum,
            "status": run.status.value, "schema_fields": len(InvoiceExtraction.model_fields),
            "snapshot_checksum": snapshot_checksum,
            "visual_fields": [item.field_path for item in result.field_evidence
                              if item.source.value == "visual"],
            "human_fields": [item.field_path for item in result.field_evidence
                             if item.source.value == "human_correction"],
            "binding_count": len(result.field_binding_evidence),
            "binding_links": [{
                "evidence_id": link.evidence_id, "fields": link.candidate_field_paths,
                "page": link.page_number, "label_box": link.bounding_box,
                "value_box": link.current_value_box, "source": link.current_value_source,
                "association_verified": link.association_verified,
                "current_value_unique": link.current_value_unique,
                "role_support": link.role_support, "role_conflicts": link.role_conflicts,
                "region_verified": link.local_region_verified,
                "binding_status": link.binding_decision.status.value
                if link.binding_decision else None,
                "binding_reasons": link.binding_decision.reason_codes
                if link.binding_decision else (),
                "association_reasons": link.association_reason_codes,
                "candidate_boxes": [{"field": candidate.field_path,
                                     "box": candidate.value_box,
                                     "source_scope": candidate.source_scope,
                                     "relation": candidate.relation}
                                    for candidate in link.association_candidates],
            } for link in result.field_binding_evidence],
            "raw_ocr_count": len(result.raw_ocr_observations),
            "bound_ocr_count": len(result.ocr_observations),
            "validation_routes": dict(Counter(item.route.value
                                               for item in validation.field_decisions)),
            "review_fields": [{"field": item.field_path,
                               "reasons": sorted({signal.rule for signal in item.signals
                                                  if signal.verdict.value == "failed"})}
                              for item in validation.field_decisions
                              if item.route.value != "accepted"],
            "pattern_ranking": sum(match.applied_to_ranking
                                   for link in result.field_binding_evidence
                                   for match in link.pattern_matches),
            "pattern_scoring": sum(match.applied_to_scoring
                                   for link in result.field_binding_evidence
                                   for match in link.pattern_matches),
            "calls": [dict(call) for call in calls],
            "pages": [{"page": page.page_number, "width": page.width,
                       "height": page.height} for page in result.page_quality],
        }))
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", default="run_dc1e9a6d402c4a6cb7a910e028f23f73")
    parser.add_argument("--document-id", default="5fb21d7c-553f-4519-b1c9-c158df434e3f")
    args = parser.parse_args()
    asyncio.run(main(args.run_id, args.document_id))
