"""治理发布与准确性验收分别验证；治理通过不宣称准确率通过。"""

import json
from copy import deepcopy
from typing import Any

from pydantic import TypeAdapter

from invoice_intelligence.application.errors import ForbiddenError, ResourceConflictError
from invoice_intelligence.application.services.accuracy_publication import PIN_KEYS
from invoice_intelligence.application.services.catalog_rules import alias_signature
from invoice_intelligence.application.services.example_index_projection import (
    SOURCE_PREFLIGHT_MAX_MEMBERS,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    model_alias_runtime_versions_compatible,
    released_runtime_versions_compatible,
)
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction

GOVERNANCE_VERSION = "governance-release-v1"


class ReleaseVerificationService:
    def __init__(
        self,
        *,
        accuracy: Any,
        artifacts: Any,
        semantics: Any,
        manifests: Any,
        examples: Any,
        learning: Any,
        catalog: Any,
    ) -> None:
        self._accuracy, self._artifacts = accuracy, artifacts
        self._semantics, self._manifests, self._examples = semantics, manifests, examples
        self._learning, self._catalog = learning, catalog

    @property
    def runtime_versions(self) -> dict[str, str]:
        return self._accuracy.runtime_versions

    async def issue(self, *args: Any, **kwargs: Any) -> Any:
        return await self._accuracy.issue(*args, **kwargs)

    async def verify_pins(self, *args: Any, **kwargs: Any) -> Any:
        return await self._accuracy.verify_pins(*args, **kwargs)

    async def verify_catalog_preview_source(self, *args: Any, **kwargs: Any) -> Any:
        return await self._accuracy.verify_catalog_preview_source(*args, **kwargs)

    async def verify_memory_preview_source(self, *args: Any, **kwargs: Any) -> Any:
        return await self._accuracy.verify_memory_preview_source(*args, **kwargs)

    async def ready_manifest(self, tenant: str, index: str) -> Any:
        return await self._artifacts.load_pattern_index_manifest(tenant, index, stage="ready")

    async def issue_governance(
        self,
        context: TrustedTenantContext,
        *,
        publication_id: str,
        binding: dict[str, Any],
        source_versions: tuple[str, ...],
        source_digest: str,
        release_scope: str,
    ) -> dict[str, str]:
        if (
            not {
                MemoryPermission.READ,
                MemoryPermission.GOVERN_FIELD_ALIAS,
                MemoryPermission.REBUILD_INDEX,
            }
            <= context.permissions
        ):
            raise ForbiddenError("Governance publication permission required")
        payload = {
            "version": GOVERNANCE_VERSION,
            "validation_mode": "governance",
            "release_scope": release_scope,
            "tenant_id": context.tenant_id,
            "publication_id": publication_id,
            "actor_id": context.actor_id,
            "binding": deepcopy(binding),
            "source_versions": list(source_versions),
            "source_digest": source_digest,
            "sources": [],
            "document_id": None,
            "governance_passed": True,
            "accuracy_status": "not_run",
        }
        await self._verify(context.tenant_id, payload)
        if release_scope == "paired":
            report = await self._manifests.source_report(
                context.tenant_id,
                IndexVersion(binding["index_version"]),
            )
            if report is None:
                raise ResourceConflictError("Governance case source membership missing")
            ids = tuple(x["example_id"] for x in report["items"] if x["status"] == "eligible")
            payload["sources"] = await self._source_facts(context.tenant_id, binding, ids)
            await self._verify(context.tenant_id, payload, verify_sources=True)
        object_id, checksum = await self._artifacts.store_pattern_acceptance(
            context.tenant_id,
            None,
            payload,
        )
        reference = {"object_id": object_id, "checksum": checksum}
        await self.retain_record_evidence(context, reference, "memory")
        return reference

    async def retain_record_evidence(
        self,
        context: TrustedTenantContext,
        reference: dict[str, str],
        kind: str,
        *,
        recover_expired: bool = False,
        require_active: bool = False,
    ) -> int:
        if not context.permits(MemoryPermission.REBUILD_INDEX):
            raise ResourceConflictError("Publication retention permission required")
        with self._artifacts.publication_evidence_scope(
            context.tenant_id,
            recover_expired=recover_expired,
        ) as scope:
            await self.require_record(
                context.tenant_id,
                reference,
                kind,
                require_active=require_active,
                allow_released_model_migration=require_active,
            )
        return await self._artifacts.retain_publication_evidence(
            scope,
            reference,
            context.actor_id,
            "Retain verified governance release dependencies",
        )

    async def _source_facts(
        self,
        tenant: str,
        binding: dict[str, Any],
        ids: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        if not ids or len(ids) > SOURCE_PREFLIGHT_MAX_MEMBERS or len(ids) != len(set(ids)):
            raise ResourceConflictError("Governance case source membership invalid")
        ordered = tuple(sorted(ids))
        facts = []
        for offset in range(0, len(ordered), 100):
            facts.extend(
                await self._accuracy.source_facts(tenant, binding, ordered[offset : offset + 100])
            )
        return facts

    async def _load(self, tenant: str, ref: dict[str, str]) -> dict[str, Any] | None:
        if not isinstance(ref, dict) or set(ref) != {"object_id", "checksum"}:
            raise ResourceConflictError("Publication release reference invalid")
        payload = await self._artifacts.load_pattern_acceptance(
            tenant,
            ref["object_id"],
            ref["checksum"],
        )
        if payload is None or payload.get("version") != GOVERNANCE_VERSION:
            return None
        keys = {
            "version",
            "validation_mode",
            "release_scope",
            "tenant_id",
            "publication_id",
            "actor_id",
            "binding",
            "source_versions",
            "source_digest",
            "sources",
            "document_id",
            "governance_passed",
            "accuracy_status",
        }
        if (
            set(payload) != keys
            or payload["tenant_id"] != tenant
            or payload["validation_mode"] != "governance"
            or payload["release_scope"] not in {"field_only", "paired"}
            or payload["governance_passed"] is not True
            or payload["accuracy_status"] != "not_run"
            or not isinstance(payload["binding"], dict)
        ):
            raise ResourceConflictError("Governance release metadata invalid")
        return payload

    async def describe_record(self, tenant: str, ref: dict[str, str], kind: str) -> dict[str, Any]:
        payload = await self._load(tenant, ref)
        return (
            payload
            if payload is not None
            else await self._accuracy.describe_record(tenant, ref, kind)
        )

    async def require_record(
        self,
        tenant_id: str,
        reference: dict[str, str],
        kind: str,
        *,
        index_version: str | None = None,
        require_active: bool = False,
        allow_released_model_migration: bool = False,
    ) -> dict[str, Any]:
        payload = await self._load(tenant_id, reference)
        if payload is None:
            return await self._accuracy.require_record(
                tenant_id,
                reference,
                kind,
                index_version=index_version,
                require_active=require_active,
                allow_released_model_migration=allow_released_model_migration,
            )
        if kind not in {"catalog", "memory"}:
            raise ResourceConflictError("Publication release kind invalid")
        await self._verify(
            tenant_id, payload, verify_sources=True, allow_migration=allow_released_model_migration
        )
        binding = payload["binding"]
        target = (
            binding["semantic_index_version"] if kind == "catalog" else binding["index_version"]
        )
        if index_version is not None and target != index_version:
            raise ResourceConflictError("Governance release index mismatch")
        if require_active:
            active = await self._semantics.get_active_index_version(
                tenant_id,
                self.runtime_versions["schema_version"],
            )
            if active is None or active.index_version.value != binding["semantic_index_version"]:
                raise ResourceConflictError("Governance active semantic index changed")
            if payload["release_scope"] == "paired":
                case = await self._examples.get_active_version(tenant_id)
                if case is None or case.value != binding["index_version"]:
                    raise ResourceConflictError("Governance active case index changed")
        return payload

    async def _verify(
        self,
        tenant: str,
        record: dict[str, Any],
        *,
        verify_sources: bool = False,
        allow_migration: bool = False,
    ) -> None:
        binding = record["binding"]
        if (
            not isinstance(binding, dict)
            or not set(PIN_KEYS) | {"tenant_id"} <= set(binding)
            or not isinstance(record["source_versions"], list)
            or not 0 < len(record["source_versions"]) <= 100
            or not all(isinstance(v, str) and v for v in record["source_versions"])
            or len(set(record["source_versions"])) != len(record["source_versions"])
            or not isinstance(record["sources"], list)
        ):
            raise ResourceConflictError("Governance binding metadata invalid")
        published = binding.get("runtime_versions")
        compatible = model_alias_runtime_versions_compatible(published, self.runtime_versions)
        if allow_migration and isinstance(published, dict):
            compatible = released_runtime_versions_compatible(published, self.runtime_versions)
        if binding.get("tenant_id") != tenant or not compatible:
            raise ResourceConflictError("Governance runtime binding changed")
        if record["release_scope"] not in {"field_only", "paired"}:
            raise ResourceConflictError("Governance release scope invalid")
        if record["release_scope"] == "field_only" and any(
            binding.get(k) is not None
            for k in ("index_version", "manifest_checksum", "projection_checksum")
        ):
            raise ResourceConflictError("Field-only release cannot enable case memory")
        if record["release_scope"] == "field_only" and record["sources"]:
            raise ResourceConflictError("Field-only release cannot claim case sources")
        if record["release_scope"] == "paired" and not all(
            isinstance(binding[k], str) and binding[k]
            for k in ("index_version", "manifest_checksum", "projection_checksum")
        ):
            raise ResourceConflictError("Paired release case binding missing")
        definitions = await self._catalog.list_definitions(
            tenant,
            document_type="InvoiceExtraction",
            catalog_version=FieldSemanticCatalogVersion(binding["catalog_version"]),
        )
        if (
            len(definitions) != len(InvoiceExtraction.model_fields)
            or {d.canonical_field_path for d in definitions} != set(InvoiceExtraction.model_fields)
            or any(
                not d.is_valid
                or d.schema_version != self.runtime_versions["schema_version"]
                or d.tenant_scope != tenant
                or d.catalog_version.value != binding["catalog_version"]
                or d.display_name != InvoiceExtraction.model_fields[d.canonical_field_path].title
                or d.description
                != InvoiceExtraction.model_fields[d.canonical_field_path].description
                or d.value_type
                != json.dumps(
                    TypeAdapter(
                        InvoiceExtraction.model_fields[d.canonical_field_path].annotation
                    ).json_schema(mode="validation"),
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                for d in definitions
            )
        ):
            raise ResourceConflictError("Governance schema coverage changed")
        source = await self._learning.preview_catalog_merge(
            TrustedTenantContext(
                tenant,
                "release-verifier",
                frozenset({MemoryPermission.READ, MemoryPermission.GOVERN_FIELD_ALIAS}),
            ),
            tuple(record["source_versions"]),
        )
        if source.digest != record["source_digest"] or source.conflicts:
            raise ResourceConflictError("Governance approved source snapshot changed")
        aliases = tuple(a for d in definitions for a in (*d.aliases, *d.negative_aliases))
        if any(not a.eligible_for_binding for a in aliases) or {
            alias_signature(a) for a in aliases
        } != {alias_signature(s.alias) for s in (source.effective_sources or source.sources)}:
            raise ResourceConflictError("Governance catalog rule membership changed")
        checksum = await self._semantics.verified_index_digest(
            tenant,
            IndexVersion(binding["semantic_index_version"]),
            catalog_version=binding["catalog_version"],
            schema_version=self.runtime_versions["schema_version"],
        )
        if not checksum or checksum != binding["semantic_checksum"]:
            raise ResourceConflictError("Governance semantic projection changed")
        if record["release_scope"] == "paired":
            await self._accuracy.verify_pins(
                tenant,
                binding,
                allow_released_model_migration=allow_migration,
            )
            if verify_sources:
                ids = tuple(x["example_id"] for x in record["sources"])
                if record["sources"] != await self._source_facts(tenant, binding, ids):
                    raise ResourceConflictError("Governance case source snapshot changed")

    async def read_active_memory_binding(self, tenant_id: str) -> dict[str, Any]:
        semantic = await self._semantics.get_active_index_version(
            tenant_id,
            self.runtime_versions["schema_version"],
        )
        if semantic is not None and await self._examples.get_active_version(tenant_id) is not None:
            return await self._accuracy.read_active_memory_binding(tenant_id)
        checksum = None
        if semantic is not None:
            checksum = await self._semantics.verified_index_digest(
                tenant_id,
                semantic.index_version,
                catalog_version=semantic.catalog_version.value,
                schema_version=self.runtime_versions["schema_version"],
            )
            if not checksum:
                raise ResourceConflictError("Current field-only projection unavailable")
        return {
            "tenant_id": tenant_id,
            "catalog_version": semantic.catalog_version.value if semantic else None,
            "semantic_index_version": semantic.index_version.value if semantic else None,
            "semantic_checksum": checksum,
            "index_version": None,
            "manifest_checksum": None,
            "projection_checksum": None,
            "runtime_versions": self.runtime_versions,
        }
