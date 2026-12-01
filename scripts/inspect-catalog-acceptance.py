"""只读核对目标字段索引的正式验收记录和固定验收 Run，不输出业务值。"""

import asyncio
import json
import sys
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import create_engine, select

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ExtractionRunRow,
    StoredObjectRow,
)


async def main() -> None:
    index_version = sys.argv[1]
    container = build_container()
    try:
        auth = await container.auth_context_provider.authenticate(sys.stdin.readline(16384).strip())
        context = container.authorization_policy.trusted_tenant_context(auth, trace_id=None)
        from invoice_intelligence.domain.governance import MemoryPermission

        if MemoryPermission.REBUILD_INDEX not in context.permissions:
            raise RuntimeError("Formal publication permission required")
        engine = create_engine(container.settings.resolved_business_database_url.get_secret_value())
        try:
            with engine.connect() as connection:
                run_ids = connection.scalars(select(ExtractionRunRow.run_id).where(
                    ExtractionRunRow.tenant_id == context.tenant_id,
                ).limit(10001)).all()
                if len(run_ids) > 10000:
                    raise RuntimeError("Run inspection pagination required")
                binding_ids = [str(uuid5(NAMESPACE_URL,
                    f"{context.tenant_id}:{run_id}:isolated-run-binding-v1")) for run_id in run_ids]
                rows = connection.execute(select(
                    StoredObjectRow.object_id, StoredObjectRow.checksum,
                ).where(
                    StoredObjectRow.tenant_id == context.tenant_id,
                    StoredObjectRow.status == "available",
                    StoredObjectRow.media_type == "application/json",
                    StoredObjectRow.size_bytes <= 65536,
                    StoredObjectRow.object_id.in_(binding_ids),
                ).limit(1001)).all()
            if len(rows) > 1000:
                raise RuntimeError("Acceptance inspection pagination required")
        finally:
            engine.dispose()
        artifacts = container.accuracy_publication_service._artifacts
        records, runs = [], []
        for object_id, checksum in rows:
            payload = await artifacts.load_pattern_acceptance(
                context.tenant_id, object_id, checksum,
            )
            if (not payload
                    or payload.get("binding", {}).get("semantic_index_version") != index_version):
                continue
            if payload.get("binding", {}).get("purpose") == "accuracy_validation":
                runs.append({"run_id": payload.get("run_id"),
                             "document_id": payload.get("document_id"),
                             "validation_kind": payload["binding"].get("validation_kind")})
        if runs:
            engine = create_engine(
                container.settings.resolved_business_database_url.get_secret_value(),
            )
            try:
                with engine.connect() as connection:
                    rows = connection.execute(select(
                        StoredObjectRow.object_id, StoredObjectRow.checksum,
                    ).where(
                        StoredObjectRow.tenant_id == context.tenant_id,
                        StoredObjectRow.parent_document_id.in_([r["document_id"] for r in runs]),
                        StoredObjectRow.media_type == "application/json",
                        StoredObjectRow.size_bytes <= 65536,
                    ).limit(1001)).all()
                if len(rows) > 1000:
                    raise RuntimeError("Acceptance inspection pagination required")
            finally:
                engine.dispose()
        else:
            rows = []
        for object_id, checksum in rows:
            payload = await artifacts.load_pattern_acceptance(
                context.tenant_id, object_id, checksum,
            )
            if (not payload
                    or payload.get("binding", {}).get("semantic_index_version") != index_version):
                continue
            if payload.get("kind") == "catalog" and payload.get("passed") is True:
                try:
                    await container.accuracy_publication_service.require_record(
                        context.tenant_id, {"object_id": object_id, "checksum": checksum},
                        "catalog", index_version=index_version,
                    )
                except Exception as exc:
                    records.append({"object_id": object_id, "valid": False,
                                    "error_type": type(exc).__name__})
                else:
                    records.append({"object_id": object_id, "checksum": checksum, "valid": True})
        print(json.dumps({"index_version": index_version, "acceptances": records,
                          "validation_runs": runs}, ensure_ascii=True))
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    asyncio.run(main())
