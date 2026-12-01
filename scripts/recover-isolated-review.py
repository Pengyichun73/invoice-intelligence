"""通过既有Application Service恢复已登记结果的隔离审核事实，不发送模型请求。"""

import argparse
import asyncio
import json

from sqlalchemy import create_engine, select, func

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import MemoryReviewRecoveryRow, ModelCallEventRow


async def main(run_id):
    tenant = "memory-validation-20261007"
    settings = get_settings()
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    with engine.connect() as connection:
        ids = connection.execute(select(MemoryReviewRecoveryRow.recovery_id).where(
            MemoryReviewRecoveryRow.tenant_id == tenant, MemoryReviewRecoveryRow.run_id == run_id,
        )).scalars().all()
        before = connection.execute(select(func.count()).select_from(ModelCallEventRow).where(ModelCallEventRow.tenant_id == tenant)).scalar_one()
    container = build_container(settings)
    try:
        result = await container.business_repository.get_result(run_id, tenant)
        if result is None:
            raise RuntimeError("Isolated result is not ready")
        outcomes = []
        for recovery_id in ids:
            item = await container.memory_admission_service.materialize_review_candidates(
                tenant_id=tenant, recovery_id=recovery_id, worker_id="isolated-reuse-recovery",
            )
            outcomes.append({"recovery_id": recovery_id, "status": item.status.value, "candidate_count": len(item.example_ids)})
        with engine.connect() as connection:
            after = connection.execute(select(func.count()).select_from(ModelCallEventRow).where(ModelCallEventRow.tenant_id == tenant)).scalar_one()
        if after != before:
            raise RuntimeError("Unexpected model call audit change")
        print(json.dumps({"run_id": run_id, "recoveries": outcomes, "new_model_events": after - before}))
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    asyncio.run(main(parser.parse_args().run_id))
