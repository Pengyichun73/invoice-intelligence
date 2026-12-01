"""仅在专用隔离 PostgreSQL 库验证并发预算，不发送远程请求。"""

import argparse
import asyncio
import json
import re
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from invoice_intelligence.application.services.model_observability import ModelCallRecorder
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.infrastructure.persistence.sqlalchemy_model_observability import (
    SQLAlchemyModelCallRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow


async def verify(database: str) -> None:
    if not re.fullmatch(r"isolated_field_pattern_budget_[a-z0-9_]+", database):
        raise ValueError("必须使用明确命名的专用隔离数据库")
    settings = get_settings()
    url = make_url(settings.resolved_business_database_url.get_secret_value())
    if url.get_backend_name() != "postgresql" or url.database == database:
        raise ValueError("不能在应用业务库执行预算测试")
    engine = create_engine(url.set(database=database), pool_size=12, max_overflow=0)
    try:
        ModelCallEventRow.__table__.create(engine, checkfirst=True)
        recorder = ModelCallRecorder(SQLAlchemyModelCallRepository(engine))
        identity = uuid4().hex
        run_id = uuid4().hex

        async def reserve(tenant: str, task: str, current: ModelCallRecorder) -> int | None:
            async with current.bind(tenant, "extraction", task, run_id=run_id):
                return await current.reserve_request(
                    identity, provider="mock", model_version="isolated-budget-v1",
                )

        attempts = await asyncio.gather(*(
            reserve("isolated-tenant-a", f"task-{index}", recorder) for index in range(12)
        ))
        granted = sorted(value for value in attempts if value is not None)
        if granted != [1, 2, 3]:
            raise AssertionError("并发发送预算不满足最多三次")
        restarted = ModelCallRecorder(SQLAlchemyModelCallRepository(engine))
        if await reserve("isolated-tenant-a", "new-worker-task", restarted) is not None:
            raise AssertionError("恢复或新任务重置了同 Run 预算")
        if await reserve("isolated-tenant-b", "tenant-b-task", restarted) != 1:
            raise AssertionError("不同租户预算发生串扰")
        print(json.dumps({
            "database": database, "concurrent_reservations": 12,
            "granted": len(granted), "resume_blocked": True, "tenant_isolated": True,
            "remote_sends": 0,
        }))
    finally:
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("database")
    asyncio.run(verify(parser.parse_args().database))
