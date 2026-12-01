"""恢复后在新候选版本重建派生索引，不改变已恢复的活动组合。"""

import asyncio
import json
import re
from urllib.parse import urlparse

from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.domain.examples import IndexVersion


async def main():
    c = build_container()
    database = urlparse(c.settings.resolved_business_database_url.get_secret_value()).path[1:]
    if database != "branch_acceptance" and not re.fullmatch(
        r"branch_acceptance_[a-f0-9]{12}_restore", database
    ):
        raise RuntimeError("IsolatedDatabaseRequired")
    try:
        fields = c.field_semantic_index_projection_service
        old = await fields.get_active_index_version("synthetic-a", "5.0.0")
        if old is None:
            raise RuntimeError("RestoredFieldVersionRequired")
        version = IndexVersion("branch-restore-fields")
        await fields.register_index_version(
            "synthetic-a",
            version,
            old.schema_version,
            old.catalog_version,
            old.dense_model_version,
            old.sparse_model_version,
        )
        for _ in range(8):
            await fields.project_pending("synthetic-a", version, limit=32)
        before = await fields.verified_index_digest(
            "synthetic-a",
            version,
            catalog_version=old.catalog_version.value,
            schema_version=old.schema_version,
        )
        assert before
        await fields._index_store.delete_tenant("synthetic-a", version)
        assert not await fields.verify_index_version("synthetic-a", version)
        blocked = False
        try:
            await fields.activate_index_version(
                "synthetic-a",
                version,
                catalog_actor="branch-fixture",
                reason="verify missing members block activation",
                idempotency_key="branch-missing-members",
            )
        except (ValueError, RuntimeError):
            blocked = True
        assert blocked
        await fields.rebuild_index_version("synthetic-a", version)
        for _ in range(8):
            await fields.project_pending("synthetic-a", version, limit=32)
        after = await fields.verified_index_digest(
            "synthetic-a",
            version,
            catalog_version=old.catalog_version.value,
            schema_version=old.schema_version,
        )
        assert before == after
        assert (
            await fields.get_active_index_version("synthetic-a", "5.0.0")
        ).index_version == old.index_version
        active = await c.reviewed_example_repository.get_active_version("synthetic-a")
        case_ready = None
        if active is not None:
            cases = c.example_index_projection_service
            prior = await cases.get_index_governance("synthetic-a", active)
            candidate = IndexVersion("branch-restore-cases")
            await cases.register_index_version(
                "synthetic-a",
                candidate,
                prior.schema_version,
                prior.dense_model_version,
                prior.sparse_model_version,
                prior.rerank_model_version,
                prior.prompt_version,
                schedule_existing=False,
            )
            await c.pattern_index_manifest_service.register(
                "synthetic-a",
                None,
                candidate,
                prior.schema_version,
                "InvoiceExtraction",
                old.catalog_version.value,
            )
            binding = await c.isolated_extraction_binding_service.snapshot("synthetic-a")
            with isolated_binding_scope({**binding, "index_version": candidate.value}):
                report = await cases.prepare_sources("synthetic-a", candidate, prior.schema_version)
                assert report["eligible_count"] > 0
                for _ in range(8):
                    await cases.project_pending("synthetic-a", candidate, limit=32)
                    if await cases.verify_index_version("synthetic-a", candidate):
                        break
                case_ready = await cases.verify_index_version("synthetic-a", candidate)
            assert case_ready
            assert await c.reviewed_example_repository.get_active_version("synthetic-a") == active
        print(
            json.dumps(
                {
                    "fields_rebuilt": True,
                    "checksum_restored": True,
                    "missing_members_block_activation": True,
                    "active_preserved": True,
                    "cases_rebuilt": case_ready,
                }
            )
        )
    finally:
        await close_application_container(c)


if __name__ == "__main__":
    asyncio.run(main())
