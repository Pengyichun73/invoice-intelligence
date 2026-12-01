"""隔离环境内有限技术诊断，不返回票据值、密钥或原始异常正文。"""

import argparse
import asyncio
import json

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.domain.examples import IndexVersion


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("sources", "counts", "binding", "checkpoint"))
    parser.add_argument("--index")
    parser.add_argument("--run-id")
    args = parser.parse_args()
    container = build_container()
    try:
        if args.action == "sources":
            report = await container.pattern_index_manifest_service.source_report(
                "synthetic-a", IndexVersion(args.index)
            )
            value = {
                "kind": "source-preflight",
                "items": []
                if report is None
                else [
                    {
                        key: item.get(key)
                        for key in ("example_id", "field_path", "status", "reason_codes")
                    }
                    for item in report["items"]
                ],
            }
        elif args.action == "checkpoint":
            import hashlib

            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

            run = await container.business_repository.get_run(args.run_id, "synthetic-a")
            async with AsyncPostgresSaver.from_conn_string(
                container.settings.resolved_postgres_checkpoint_dsn.get_secret_value()
            ) as saver:
                saved = await saver.aget_tuple(
                    {"configurable": {"thread_id": run.identity.thread_id}}
                )
            assert saved is not None
            value = {
                "checkpoint_digest": hashlib.sha256(
                    json.dumps(saved.checkpoint, sort_keys=True, default=str).encode()
                ).hexdigest(),
                "checkpoint_id": saved.checkpoint["id"],
            }
        elif args.action == "binding":
            snapshot = await container.isolated_extraction_binding_service.snapshot("synthetic-a")
            value = {
                "memory_enabled": snapshot.get("memory_enabled", True),
                "index_version": snapshot["index_version"],
            }
        else:
            from sqlalchemy import create_engine, func, select

            from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import Base

            engine = create_engine(
                container.settings.resolved_business_database_url.get_secret_value()
            )
            try:
                with engine.connect() as connection:
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    value = {
                        "counts": {
                            table.name: connection.scalar(select(func.count()).select_from(table))
                            for table in Base.metadata.sorted_tables
                        }
                    }
            finally:
                engine.dispose()
        print(json.dumps(value, ensure_ascii=True))
    except Exception as error:
        print(json.dumps({"probe_error": type(error).__name__}))
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    asyncio.run(main())
