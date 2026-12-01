"""幂等构建非活动隔离基础语义索引，不调用Vision/OCR或修改治理事实。"""

import asyncio
import json

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion

TENANT = "memory-validation-20261007"
INDEX = IndexVersion("isolated-semantics-4.0.0-20261007-v2-full-r3")
CATALOG = FieldSemanticCatalogVersion("tenant-alias-24b4f1fad05ecf34b7fa-r3")


async def main() -> None:
    c = build_container(get_settings())
    try:
        service = c.field_semantic_index_projection_service
        active = await c.field_semantic_projection_repository.get_active_version(TENANT, "4.0.0")
        if service is None or active is None:
            raise ValueError("Local semantic projection dependencies missing")
        count = await service.register_index_version(
            TENANT,
            INDEX,
            "4.0.0",
            CATALOG,
            active.dense_model_version,
            active.sparse_model_version,
        )
        result = await service.project_pending(TENANT, INDEX, limit=32)
        digest = await service.verified_index_digest(TENANT, INDEX)
        after = await c.field_semantic_projection_repository.get_active_version(TENANT, "4.0.0")
        if count != 18 or digest is None or after != active:
            raise ValueError("Semantic projection incomplete or active version changed")
        print(
            json.dumps(
                {
                    "semantic_index_version": INDEX.value,
                    "semantic_checksum": digest,
                    "definitions": count,
                    "indexed": result.indexed,
                    "failed": result.failed,
                    "active_changed": False,
                }
            )
        )
    finally:
        await close_application_container(c)


if __name__ == "__main__":
    asyncio.run(main())
