"""只读输出隔离功能验证的发送审计及模式来源缺口，不输出业务值。"""

import asyncio
import json

from sqlalchemy import create_engine, select, func

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ModelCallEventRow, ExampleIndexProjectionRow, ReviewedExampleRow, MemoryAdmissionRecordRow,
)


async def main():
    tenant = "memory-validation-20261007"
    settings = get_settings()
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    with engine.connect() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        calls = [dict(row) for row in connection.execute(select(
            ModelCallEventRow.run_id, ModelCallEventRow.provider, ModelCallEventRow.operation,
            ModelCallEventRow.outcome, func.count().label("events"),
            func.max(ModelCallEventRow.attempt_number).label("maximum_attempt"),
        ).where(ModelCallEventRow.tenant_id == tenant).group_by(
            ModelCallEventRow.run_id, ModelCallEventRow.provider, ModelCallEventRow.operation, ModelCallEventRow.outcome,
        )).mappings()]
        cases = [dict(row) for row in connection.execute(select(
            ReviewedExampleRow.example_id, ReviewedExampleRow.run_id, ReviewedExampleRow.field_path,
            MemoryAdmissionRecordRow.status.label("admission"), ExampleIndexProjectionRow.status.label("projection"),
            ExampleIndexProjectionRow.last_error_code,
        ).join(MemoryAdmissionRecordRow, MemoryAdmissionRecordRow.example_id == ReviewedExampleRow.example_id)
          .outerjoin(ExampleIndexProjectionRow, ExampleIndexProjectionRow.example_id == ReviewedExampleRow.example_id)
          .where(ReviewedExampleRow.tenant_id == tenant, MemoryAdmissionRecordRow.tenant_id == tenant)).mappings()]
    container = build_container(settings)
    try:
        for case in cases:
            result = await container.business_repository.get_result(case["run_id"], tenant)
            links = result.payload.get("field_binding_evidence", []) if result else []
            selected = [item for item in links if (item.get("binding_decision") or {}).get("selected_canonical_field_path") == case["field_path"]]
            case["binding_summary"] = [{"association_verified": item.get("association_verified"),
                "human_association_confirmed": item.get("human_association_confirmed"),
                "unique_value": item.get("current_value_unique"), "has_value_box": item.get("current_value_box") is not None,
                "role_conflicts": item.get("role_conflicts", [])} for item in selected]
        print(json.dumps({"tenant": tenant, "calls": calls, "cases": cases, "writes": 0}, ensure_ascii=True))
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
