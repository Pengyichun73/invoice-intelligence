"""目录发布的无 Gold 治理阶段；不执行模型或提取任务。"""

from hashlib import sha256
from typing import Any

from invoice_intelligence.application.errors import BadRequestError, ResourceConflictError
from invoice_intelligence.application.services.execution_optimization import verification_batch
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


class CatalogGovernanceMixin:
    async def _governance_binding(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        *,
        cases: bool = True,
    ) -> dict[str, Any]:
        snapshot = await self._load(context, publication_id)
        prepared = await self._result(context, publication_id, "prepare")
        if not prepared:
            raise ResourceConflictError("Publication field index preparation required")
        checksum = await self._semantics.verified_index_digest(
            context.tenant_id,
            IndexVersion(prepared["index_version"]),
            catalog_version=prepared["catalog_version"],
            schema_version=self._accuracy.runtime_versions["schema_version"],
        )
        if not checksum:
            raise ResourceConflictError("Publication field projection incomplete")
        binding = {
            "tenant_id": context.tenant_id,
            "catalog_version": prepared["catalog_version"],
            "semantic_index_version": prepared["index_version"],
            "semantic_checksum": checksum,
            "runtime_versions": self._accuracy.runtime_versions,
            "index_version": None,
            "manifest_checksum": None,
            "projection_checksum": None,
        }
        if cases and snapshot["preview"].get("release_scope", "paired") == "paired":
            candidate = await self._result(context, publication_id, "case_prepare")
            if not candidate:
                raise ResourceConflictError("Publication case index preparation required")
            index = IndexVersion(candidate["index_version"])
            fixed = await self._manifests.require_ready(
                context.tenant_id,
                index,
                binding["runtime_versions"]["schema_version"],
                "InvoiceExtraction",
            )
            ready = await self._release_verifier.ready_manifest(context.tenant_id, index.value)
            if fixed is None or ready is None or fixed.version != binding["catalog_version"]:
                raise ResourceConflictError("Publication case index not sealed or incompatible")
            binding.update(
                index_version=index.value,
                manifest_checksum=fixed.manifest_checksum,
                projection_checksum=ready[0]["projection_checksum"],
            )
        return binding

    async def governance_check(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        expected_digest: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS, MemoryPermission.REBUILD_INDEX)
        snapshot = await self._load(context, publication_id)
        preview = snapshot["preview"]
        if preview.get("validation_mode", "accuracy") != "governance":
            raise BadRequestError("Governance check requires governance publication mode")
        if expected_digest != preview["digest"]:
            raise ResourceConflictError("Publication snapshot digest changed")
        key = sha256(idempotency_key.strip().encode()).hexdigest()
        request_hash = sha256((publication_id + ":" + expected_digest).encode()).hexdigest()
        operation = self._scope(context, "governance-check-requests")
        existing = await self._idempotency.get_idempotency(operation, key)
        if existing and existing.request_hash != request_hash:
            raise ResourceConflictError("Governance idempotency input changed")
        if not idempotency_key.strip():
            raise BadRequestError("Governance idempotency key must not be blank")
        await self._verify(context, snapshot)
        binding = await self._governance_binding(context, publication_id)
        await self._idempotency.claim_idempotency(operation, key, request_hash, publication_id)

        async def action() -> dict[str, Any]:
            reference = await self._release_verifier.issue_governance(
                context,
                publication_id=publication_id,
                binding=binding,
                source_versions=tuple(preview["source_versions"]),
                source_digest=preview["source_digest"],
                release_scope=preview["release_scope"],
            )
            await self._verify(context, snapshot)
            return {"release_reference": reference, "accuracy_status": "not_run"}

        checked = await self._stage(
            context, publication_id, "governance_check", expected_digest, action
        )
        reference = checked["release_reference"]
        await self._release_verifier.require_record(context.tenant_id, reference, "memory")

        async def accept() -> dict[str, Any]:
            return {"acceptance_reference": reference}

        await self._stage(context, publication_id, "acceptance", reference["checksum"], accept)
        await self._idempotency.complete_idempotency(
            operation, key, request_hash, {"publication_id": publication_id}
        )
        return await self.read_status(context, publication_id)

    async def _prepare_governance_cases(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        if snapshot["preview"].get("release_scope") != "paired":
            raise BadRequestError("Field-only publication does not prepare case memory")
        await self._verify(context, snapshot)
        semantic = await self._governance_binding(context, publication_id, cases=False)

        async def action() -> dict[str, Any]:
            previous = snapshot["preview"]["previous"].get("released_binding") or {}
            old = (
                await self._patterns.get_index_governance(
                    context.tenant_id,
                    IndexVersion(previous["index_version"]),
                )
                if previous.get("index_version")
                else None
            )
            model = old or self._index_models
            if (
                model is None
                or (old is not None and not old.is_valid)
                or model.dense_model_version is None
            ):
                raise ResourceConflictError("Configured case index model versions unavailable")
            version = IndexVersion("cases-publication-" + publication_id[:32])
            await self._patterns.register_index_version(
                context.tenant_id,
                version,
                model.schema_version,
                model.dense_model_version,
                model.sparse_model_version,
                model.rerank_model_version,
                model.prompt_version,
                schedule_existing=False,
            )
            await self._manifests.register(
                context.tenant_id,
                None,
                version,
                model.schema_version,
                "InvoiceExtraction",
                semantic["catalog_version"],
            )
            members = set()
            if previous.get("index_version") and self._source_revalidation is not None:
                previous_report = await self._manifests.source_report(
                    context.tenant_id,
                    IndexVersion(previous["index_version"]),
                )
                if previous_report is None:
                    raise ResourceConflictError("Previous sealed source membership required")
                members = {
                    item["example_id"]
                    for item in previous_report["items"]
                    if item["status"] == "eligible"
                }
            publication = {
                key: semantic[key]
                for key in (
                    "tenant_id",
                    "catalog_version",
                    "semantic_index_version",
                    "semantic_checksum",
                )
            }
            publication["schema_version"] = model.schema_version

            async def revalidate(example: Any) -> None:
                if example.example_id in members:
                    await self._source_revalidation.preview_publication(
                        context, example, publication
                    )

            with isolated_binding_scope({**publication, "index_version": version.value}):
                async with verification_batch(context.tenant_id):
                    report = await self._patterns.prepare_sources(
                        context.tenant_id,
                        version,
                        model.schema_version,
                        **({"revalidate_source": revalidate} if members else {}),
                    )
            if not report["eligible_count"]:
                raise ResourceConflictError("No qualified case sources; use field-only cold start")
            return {
                "index_version": version.value,
                "catalog_version": semantic["catalog_version"],
                "source_report": report,
            }

        await self._stage(context, publication_id, "case_prepare", publication_id, action)
        return await self.read_status(context, publication_id)
