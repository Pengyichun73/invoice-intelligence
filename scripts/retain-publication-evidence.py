"""恢复当前正式组合的完整证据依赖，不修改验收正文或触发模型请求。"""

import argparse
import asyncio
import json
import logging

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


async def execute(tenant_id: str, commit: bool) -> None:
    container = build_container()
    try:
        runtime = container.catalog_publication_runtime
        if runtime is None:
            raise RuntimeError("Trusted publication runtime unavailable")
        reference_pair = await runtime.resolve_release(tenant_id)
        if reference_pair is None:
            raise RuntimeError("Active publication reference unavailable")
        reference = {"object_id": reference_pair[0], "checksum": reference_pair[1]}
        service = container.accuracy_publication_service
        artifacts = container.isolated_extraction_binding_service.artifacts
        print(json.dumps({"stage": "verify", "reference": reference}), flush=True)
        with artifacts.publication_evidence_scope(tenant_id, recover_expired=True) as scope:
            await service.require_record(
                tenant_id, reference, "memory", require_active=True,
                allow_released_model_migration=True,
            )
        print(json.dumps({"stage": "verified", "objects": len(scope.records)}), flush=True)
        if not commit:
            return
        if await runtime.resolve_release(tenant_id) != reference_pair:
            raise RuntimeError("Active publication changed during verification")
        context = TrustedTenantContext(
            tenant_id, "publication-retention-maintenance",
            frozenset({MemoryPermission.REBUILD_INDEX}),
        )
        retained = await artifacts.retain_publication_evidence(
            scope, reference, context.actor_id,
            "User authorized restoration of checksum-verified active publication evidence",
        )
        print(json.dumps({"stage": "retained", "objects": retained}), flush=True)
        await container.isolated_extraction_binding_service.snapshot(tenant_id)
        print(json.dumps({"stage": "ready", "model_requests": 0}), flush=True)
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--commit", action="store_true")
    arguments = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(execute(arguments.tenant, arguments.commit))
    except Exception as error:
        print(json.dumps({"stage": "blocked", "error_type": type(error).__name__,
                          "reason": str(error)[:160]}), flush=True)
        raise SystemExit(1) from None
