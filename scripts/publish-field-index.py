"""可信登录、字段目录合并及一次受控验收；不自动重试验收。"""

import argparse
import asyncio
import importlib.util
import json
import subprocess
import sys
import traceback
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


async def execute(request):
    from invoice_intelligence.bootstrap import build_container, close_application_container
    from invoice_intelligence.config.settings import get_settings
    from invoice_intelligence.domain.field_semantics import FieldAliasStatus
    from invoice_intelligence.domain.governance import MemoryPermission

    container = build_container(get_settings())
    try:
        auth = await container.auth_context_provider.authenticate(request.pop("token"))
        context = container.authorization_policy.trusted_tenant_context(auth, trace_id=uuid4().hex)
        if MemoryPermission.REBUILD_INDEX not in context.permissions:
            raise RuntimeError("Formal index publication permission required")
        service = container.memory_governance_service
        schema = container.accuracy_publication_service.runtime_versions["schema_version"]
        action = request["action"]
        state = request.get("state", {})
        if state and state.get("tenant_id") != context.tenant_id:
            raise RuntimeError("Publication tenant mismatch")
        if action in {"inspect", "prepare"}:
            candidates = []
            cursor = None
            for _ in range(20):
                page = await service._field_alias_candidates.list_for_governance(
                    context.tenant_id,
                    (FieldAliasStatus.APPROVED,),
                    schema_version=schema,
                    document_type="InvoiceExtraction",
                    canonical_field_path=None,
                    limit=100,
                    after_candidate_id=cursor,
                )
                candidates.extend(page)
                if len(page) < 100:
                    break
                cursor = page[-1].candidate_id
            else:
                raise RuntimeError("Approved candidate inspection limit exceeded")
            catalogs = await service.list_field_catalog_versions(context)
            active = [item for item in catalogs if item.is_active and item.is_valid]
            if len(active) != 1:
                raise RuntimeError("Unique active catalog required")
            selected = [
                item
                for item in candidates
                if not request.get("aliases") or item.alias_text in request["aliases"]
            ]
            if request.get("aliases") and set(request["aliases"]) != {
                item.alias_text for item in selected
            }:
                raise RuntimeError("Requested aliases are not all approved")
            versions = tuple(
                sorted(
                    {
                        active[0].catalog_version,
                        *(
                            item.promoted_catalog_version.value
                            for item in selected
                            if item.promoted_catalog_version
                        ),
                    }
                )
            )
            preview = await service.preview_field_catalog_merge(context, versions)
            result = dict(
                tenant_id=context.tenant_id,
                schema_version=schema,
                active_catalog=active[0].catalog_version,
                source_versions=versions,
                source_digest=preview.digest,
                conflict_count=len(preview.conflicts),
                merge_conflicts=preview.conflicts,
                approved_aliases=[
                    dict(
                        candidate_id=item.candidate_id,
                        field_path=item.canonical_field_path,
                        alias_text=item.alias_text,
                        revision=item.revision,
                    )
                    for item in candidates
                ],
            )
            if action == "inspect":
                sources, more = await container.memory_gold_service.sources(
                    context,
                    0,
                    100,
                    None,
                    None,
                    None,
                    None,
                    gold_status="frozen",
                )
                result["frozen_sources"] = sources
                result["more_frozen_sources"] = more
                return result
            if preview.conflicts:
                raise RuntimeError("Catalog merge conflicts require governance")
            old = await container.field_semantic_projection_repository.get_active_version(
                context.tenant_id,
                schema,
            )
            if old is None:
                raise RuntimeError("Active semantic model binding required")
            merge = await service.merge_field_catalogs(
                context,
                versions,
                preview.digest,
                "合并已批准别名并构建新字段索引",
                f"field-index-publication:{preview.digest}",
            )
            version = f"semantics-{schema}-merged-{preview.digest[:16]}"
            await service.register_field_semantic_index(
                context,
                index_version=version,
                schema_version=schema,
                catalog_version=merge.catalog_version,
                dense_model_version=old.dense_model_version.value,
                sparse_model_version=old.sparse_model_version.value
                if old.sparse_model_version
                else None,
            )
            projection = await service.project_field_semantic_index(context, version, limit=32)
            from invoice_intelligence.domain.examples import IndexVersion

            checksum = (
                await container.field_semantic_index_projection_service.verified_index_digest(
                    context.tenant_id,
                    IndexVersion(version),
                    catalog_version=merge.catalog_version,
                    schema_version=schema,
                )
            )
            if not checksum or projection.batch.failed:
                raise RuntimeError("Semantic projection incomplete")
            return {
                **result,
                "index_version": version,
                "catalog_version": merge.catalog_version,
                "index_checksum": checksum,
                "activated": False,
            }
        validation = container.catalog_accuracy_validation_service
        version = state["index_version"]
        if action == "restore-release":
            configured = container.settings.memory_pattern_release_objects.get(context.tenant_id)
            if configured is None:
                raise RuntimeError("Existing formal release required for restoration")
            artifacts = container.accuracy_publication_service._artifacts
            release = await artifacts.load_pattern_acceptance(
                context.tenant_id,
                configured[0],
                configured[1],
            )
            if (
                not release
                or release.get("tenant_id") != context.tenant_id
                or release.get("kind") != "memory"
                or release.get("passed") is not True
            ):
                raise RuntimeError("Existing formal release evidence invalid")
            binding = release["binding"]
            await container.accuracy_publication_service.verify_pins(context.tenant_id, binding)
            from invoice_intelligence.domain.examples import IndexVersion

            await container.field_semantic_index_projection_service.activate_index_version(
                context.tenant_id,
                IndexVersion(binding["semantic_index_version"]),
                catalog_actor=context.actor_id,
                reason="恢复已发布的双索引绑定，保留新字段索引验收等待配对迁移",
                idempotency_key=f"field-index-restore:{state['source_digest']}",
                restore_published_catalog=True,
            )
            restored = await container.isolated_extraction_binding_service.snapshot(
                context.tenant_id
            )
            if (
                not restored
                or restored["semantic_index_version"] != binding["semantic_index_version"]
            ):
                raise RuntimeError("Formal extraction restoration verification failed")
            object_id, checksum = await artifacts.store_pattern_acceptance(
                context.tenant_id,
                state["gold_document_id"],
                {
                    "version": "field-index-release-restoration-v1",
                    "tenant_id": context.tenant_id,
                    "actor_id": context.actor_id,
                    "source_index": version,
                    "restored_index": binding["semantic_index_version"],
                    "formal_release_reference": {
                        "object_id": configured[0],
                        "checksum": configured[1],
                    },
                    "new_catalog_acceptance": state.get("acceptance_reference"),
                    "reason": "paired_memory_release_requires_migration",
                    "formal_snapshot_verified": True,
                },
            )
            return {
                **state,
                "activated": False,
                "release_restored": True,
                "restoration_reference": {"object_id": object_id, "checksum": checksum},
                "active_semantic_index": binding["semantic_index_version"],
                "publication_blocker": "paired_memory_release_requires_migration",
            }
        if action == "preview":
            gold_id = request["gold_document_id"]
            targets = tuple(request["targets"])
            preview = await validation.preview(context, version, gold_id, targets)
            return {**state, "gold_document_id": gold_id, "targets": targets, "validation": preview}
        if action == "start":
            if state["validation"]["status"] != "ready" or state.get("run_id"):
                raise RuntimeError("One ready validation preview required")
            result = await validation.start(
                context,
                version,
                state["validation"]["preview_reference"],
                "用户确认费用并授权一次新字段索引验收",
                f"field-index:{state['source_digest']}",
            )
            return {**state, "validation": result, "run_id": result["run_id"]}
        if action == "status":
            result = await validation.status(
                context, version, state["validation"]["preview_reference"]
            )
            if state.get("release_restored"):
                formal = await container.isolated_extraction_binding_service.snapshot(
                    context.tenant_id,
                )
                if (not formal or formal["semantic_index_version"]
                        != state["active_semantic_index"]):
                    raise RuntimeError("Restored formal publication binding changed")
                state = {**state, "formal_snapshot_verified": True}
            return {
                **state,
                "validation": result,
                "run_id": result.get("run_id", state.get("run_id")),
            }
        if action == "issue":
            acceptance = await validation.issue(
                context,
                version,
                run_id=state["run_id"],
                gold_document_id=state["gold_document_id"],
                targets=tuple(state["targets"]),
            )
            return {**state, "acceptance_reference": acceptance}
        if action == "publish":
            if context.tenant_id in container.settings.memory_pattern_release_objects:
                binding = await container.isolated_extraction_binding_service.snapshot(
                    context.tenant_id,
                )
                if binding and binding["semantic_index_version"] != version:
                    raise RuntimeError(
                        "Paired formal memory release requires migration before activation"
                    )
            await service.activate_field_semantic_index(
                context,
                version,
                acceptance_reference=state["acceptance_reference"],
                reason="已批准别名合并索引验收通过并激活",
                idempotency_key=f"field-index-activate:{state['source_digest']}",
            )
            return {**state, "activated": True}
        raise RuntimeError("Unknown publication action")
    finally:
        await close_application_container(container)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=(
            "inspect",
            "prepare",
            "preview",
            "start",
            "status",
            "issue",
            "publish",
            "restore-release",
        ),
    )
    parser.add_argument("--container", action="store_true")
    parser.add_argument("--state", default=".data/run/field-index-publication-20261017.json")
    parser.add_argument("--gold-document-id")
    parser.add_argument("--targets", nargs="+")
    parser.add_argument("--aliases", nargs="+")
    parser.add_argument("--container-pythonpath")
    args = parser.parse_args()
    if args.container:
        try:
            print(
                json.dumps(
                    asyncio.run(execute(json.load(sys.stdin))), ensure_ascii=True, default=str
                )
            )
        except Exception as exc:
            print(
                json.dumps(
                    dict(
                        error_type=type(exc).__name__,
                        frames=[
                            dict(
                                file=Path(frame.filename).name,
                                line=frame.lineno,
                                function=frame.name,
                            )
                            for frame in traceback.extract_tb(exc.__traceback__)[-6:]
                        ],
                    )
                )
            )
            raise SystemExit(1) from None
        return
    spec = importlib.util.spec_from_file_location(
        "auth_helpers", ROOT / "scripts/verify-acceptance-auth.py"
    )
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    token = helper.token_for(
        "admin", (ROOT / "secrets/acceptance_admin_password.txt").read_text().strip()
    )
    path = ROOT / args.state
    request = dict(action=args.action, token=token)
    if args.aliases:
        request["aliases"] = args.aliases
    if args.action not in {"inspect", "prepare"}:
        request["state"] = json.loads(path.read_text(encoding="utf-8"))
    if args.action == "preview":
        if not args.gold_document_id or not args.targets:
            raise RuntimeError("Explicit frozen Gold and targets required")
        request.update(gold_document_id=args.gold_document_id, targets=args.targets)
    docker_args = ["docker", "exec", "-i"]
    if args.container_pythonpath:
        docker_args.extend(["-e", "PYTHONPATH=" + args.container_pythonpath])
    operation = subprocess.run(
        docker_args
        + [
            "invoice-intelligence-api-1",
            "python",
            "/tmp/publish-field-index.py",
            args.action,
            "--container",
        ],
        input=json.dumps(request),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=240,
    )
    if operation.returncode:
        print(operation.stdout[-3000:])
        raise SystemExit(operation.returncode)
    result = json.loads(operation.stdout)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                key: result[key]
                for key in (
                    "index_version",
                    "catalog_version",
                    "activated",
                    "run_id",
                    "conflict_count",
                    "acceptance_reference",
                )
                if key in result
            },
            ensure_ascii=True,
        )
    )
    if "validation" in result:
        print(
            json.dumps(
                {
                    key: result["validation"].get(key)
                    for key in (
                        "status",
                        "checks",
                        "failure_code",
                        "recovery",
                    )
                },
                ensure_ascii=True,
            )
        )


if __name__ == "__main__":
    main()
