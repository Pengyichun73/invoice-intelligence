"""仅复核保存来源；不识别原件、不修改案例或投影记录。"""

import asyncio
import json
from collections import Counter
from dataclasses import asdict
from hashlib import sha256

from sqlalchemy import create_engine, func, select

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.governance import TrustedTenantContext
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow


async def inspect() -> dict:
    container = build_container(get_settings())
    tenant = "demo-tenant"
    version = IndexVersion("case-5.0.0-demo-20261008-batch5-v1")
    try:
        repository = container.reviewed_example_repository
        cases = await repository.list_for_governance(
            tenant,
            schema_version="5.0.0",
            field_path=None,
            label_type=None,
            is_valid=None,
            limit=100,
            after_example_id=None,
        )
        index = await repository.get_index_governance(tenant, version)
        context = TrustedTenantContext(tenant, "source-preflight-readonly", frozenset())
        source = getattr(container.memory_governance_service, "_source_evidence", None)
        results, states = [], []
        for case in cases:
            rows = await repository.list_example_projections(
                tenant,
                case.example_id,
                index_version=version,
                status=None,
                limit=2,
            )
            if not rows:
                continue
            states.extend(asdict(row) for row in rows)
            if source is None:
                continue
            admission = await container.memory_admission_repository.get(tenant, case.example_id)
            if admission is None or admission.status is not MemoryAdmissionStatus.APPROVED:
                continue
            try:
                summary = await source.summarize(context, case)
                definition = await source._pattern_source.approved_definition(case)
                results.append(
                    {
                        "example_id": case.example_id,
                        "run_id": case.run_id,
                        "field_path": case.field_path,
                        "status": summary.status,
                        "reason_codes": summary.reason_codes,
                        "source_catalog": summary.source_catalog_version,
                        "validation_catalog": summary.validation_catalog_version,
                        "diagnostics": summary.diagnostics,
                        "label": (summary.evidence or {}).get("observed_label"),
                        "approved_labels": [definition.display_name, *(
                            alias.alias_text for alias in definition.aliases
                            if alias.eligible_for_binding
                        )] if definition else [],
                        "saved_box_count": len(
                            (summary.evidence or {}).get("review_ocr_boxes", [])
                        ),
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "example_id": case.example_id,
                        "field_path": case.field_path,
                        "status": "inspection_error",
                        "error_type": type(exc).__name__,
                    }
                )
        snapshot = json.dumps(states, sort_keys=True, default=str).encode()
        active = await repository.get_active_version(tenant)
        active_view = (
            await container.memory_governance_service._get_index_view(tenant, active)
            if active
            else None
        )
        new_index = IndexVersion("case-5.0.0-demo-20261008-batch5-v2")
        ready = (
            await container.pattern_index_manifest_service.require_ready(
                tenant,
                new_index,
                "5.0.0",
                "InvoiceExtraction",
            )
            if await container.pattern_index_manifest_service.is_sealed(tenant, new_index)
            else None
        )
        engine = create_engine(get_settings().resolved_business_database_url.get_secret_value())
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            calls = connection.execute(select(
                ModelCallEventRow.operation, ModelCallEventRow.provider, func.count(),
            ).where(
                ModelCallEventRow.tenant_id == tenant,
                ModelCallEventRow.source_type == "index_projection",
                ModelCallEventRow.source_id.like(f"example:{new_index.value}:%"),
            ).group_by(ModelCallEventRow.operation, ModelCallEventRow.provider)).all()
        engine.dispose()
        return {
            "index_version": version.value,
            "counts": asdict(index.projection_counts),
            "v1_state_checksum": sha256(snapshot).hexdigest(),
            "source_counts": dict(Counter(item["status"] for item in results)),
            "items": results,
            "active_index": active.value if active else None,
            "active_effective_mode": active_view.effective_memory_mode if active_view else None,
            "v2_ready": ready is not None,
            "v2_validation_catalog": ready.version if ready else None,
            "v2_model_calls": [{"operation": row[0], "provider": row[1], "count": row[2]} for row in calls],
        }
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(inspect()), ensure_ascii=True))
