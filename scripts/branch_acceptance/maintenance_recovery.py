"""仅在隔离 API 已停止时，从已提交配对凭证恢复丢失的完成证明。"""

import asyncio
import hashlib
import json
import os
import re
from pathlib import Path


def require_committed_switch(state, receipt, target, previous, publication_id, locked, rolled_back):
    if (
        locked or rolled_back or not receipt
        or receipt.get("acceptance_reference") != target
        or receipt.get("previous_reference") != previous
        or state.get("release_reference") != target
        or state.get("owner") != publication_id
        or state.get("paused") is not True
        or state.get("in_flight") != 0
        or state.get("services_consistent") is not True
    ):
        raise RuntimeError("IsolatedSwitchRecoveryFactsMismatch")


async def recover_inside(publication_id):
    from invoice_intelligence.bootstrap import build_container, close_application_container
    from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext

    if not re.fullmatch(r"branch-[a-f0-9]{12}", os.environ.get("BRANCH_STORAGE_PREFIX", "")):
        raise RuntimeError("IsolatedNamespaceRequired")
    container = build_container()
    try:
        service = container.catalog_publication_service
        context = TrustedTenantContext(
            "synthetic-a", "isolated-stopped-owner-recovery", frozenset(MemoryPermission)
        )
        snapshot = await service._load(context, publication_id)
        accepted = await service._result(context, publication_id, "acceptance")
        if not accepted:
            raise RuntimeError("SavedAcceptanceRequired")
        target = accepted["acceptance_reference"]
        previous = snapshot["preview"]["previous"]["release_reference"]
        stage = await service._activation_stage(context, publication_id)
        record = await service._idempotency.get_idempotency(
            service._scope(context, publication_id + ":" + stage), "stage"
        )
        if record is None or record.response_payload or record.status != "in_progress":
            raise RuntimeError("UnknownActivationRequired")
        namespace = hashlib.sha256(context.tenant_id.encode()).hexdigest()
        key = target["checksum"]
        if stage != "activate":
            key = hashlib.sha256((key + ":" + stage).encode()).hexdigest()

        async def inspect():
            receipt = await service._idempotency.get_idempotency(
                "paired-publication:" + namespace, key
            )
            lock = await service._idempotency.get_idempotency(
                "paired-publication-lock:" + namespace, "active"
            )
            rollback = await service._idempotency.get_idempotency(
                "paired-publication-rollback:" + namespace, key
            )
            require_committed_switch(
                await service._runtime.inspect(context.tenant_id),
                receipt.response_payload if receipt else None,
                target, previous, publication_id, lock is not None, rollback is not None,
            )

        async with service._runtime.serve("api"):
            await inspect()
            await service._release_verifier.require_record(
                context.tenant_id, target, "memory", require_active=True
            )
            overview = await service.overview(context)
            if (
                overview["release_status"] != "consistent"
                or overview["release_reference"] != target
            ):
                raise RuntimeError("ActiveCombinationNotVerified")
            await inspect()
            await service._switch_proof(context, publication_id, "switch_verified", target)
            result = await service.recover(context, publication_id)
            print(json.dumps({"publication_id": publication_id, "status": result["status"],
                              "reason_code": result["reason_code"]}), flush=True)
            if result["status"] != "completed":
                raise RuntimeError("IsolatedSwitchRecoveryIncomplete")
    finally:
        await close_application_container(container)


def run(folder, publication_id):
    from .controller import OUTPUT, command, compose
    from .environment import validate_folder
    from .shared_controller import validate_shared_config

    if not re.fullmatch(r"[a-f0-9]{64}", publication_id):
        raise ValueError("PublicationIdentityRequired")
    folder = validate_folder(folder, OUTPUT)
    ownership = json.loads((folder.parent / "active.lock").read_text(encoding="utf-8"))
    if ownership.get("pid") != os.getpid() or Path(ownership.get("folder", "")).resolve() != folder:
        raise RuntimeError("ExclusiveBatchControllerRequired")
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    config = json.loads((folder / "compose.json").read_text(encoding="utf-8"))
    validate_shared_config(config, manifest)
    references = json.loads((folder / "evidence/references.json").read_text(encoding="utf-8"))
    if references.get("publication-paired") != publication_id:
        raise ValueError("SavedIsolatedPublicationRequired")
    running = command([
        "docker", "ps", "-aq", "--filter",
        "label=com.docker.compose.project=" + manifest["project"],
        "--filter", "label=com.docker.compose.service=api",
    ]).splitlines()
    if len(running) != 1:
        raise RuntimeError("UniqueStoppedApiRequired")
    state = json.loads(command(["docker", "inspect", running[0]]))[0]
    if state["Config"]["Image"] != manifest["image"]:
        raise RuntimeError("IsolatedApiImageChanged")
    if state["State"]["Running"] or state["State"].get("Restarting"):
        raise RuntimeError("StoppedApiRequired")
    if state["HostConfig"]["RestartPolicy"]["Name"] not in {"", "no"}:
        raise RuntimeError("AutomaticApiRestartForbidden")
    target = folder / "tools/maintenance_recovery.py"
    target.write_bytes(Path(__file__).read_bytes())
    return compose(folder, "run", "--rm", "--no-deps", "-T", "api", "python",
                   "/acceptance/maintenance_recovery.py", publication_id, timeout=1800)


if __name__ == "__main__":
    import sys

    asyncio.run(recover_inside(sys.argv[1]))
