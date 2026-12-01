"""可信隔离提取版本快照；不改变活动目录、索引或业务Entity。"""

import json
import logging
from hashlib import sha256
from typing import Any, Literal, cast

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.catalog_publication import CatalogReleaseReader
from invoice_intelligence.application.ports.workflow import ExtractionStateCodec
from invoice_intelligence.application.services.document_artifacts import (
    DocumentArtifactService,
    evaluation_extraction_payload,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    current_isolated_binding,
    model_alias_runtime_versions_compatible,
    pinned_release_runtime_supported,
)
from invoice_intelligence.application.services.field_semantic_index_projection import (
    FieldSemanticIndexProjectionService,
)
from invoice_intelligence.application.services.pattern_index_manifest import (
    PatternIndexManifestService,
)
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.json_types import JsonValue

_LOGGER = logging.getLogger(__name__)


class IsolatedExtractionBindingService:
    def __init__(
        self,
        artifacts: DocumentArtifactService,
        manifests: PatternIndexManifestService,
        bindings: dict[str, dict[str, str]],
        allowed_tenants: tuple[str, ...],
        runtime_versions: dict[str, str],
        semantic_projection: FieldSemanticIndexProjectionService[Any] | None = None,
        accuracy_publication: Any = None,
        accuracy_validation_bindings: dict[str, dict[str, str]] | None = None,
        release_objects: dict[str, tuple[str, str]] | None = None,
        codec: ExtractionStateCodec | None = None,
        retry_queue: Any = None,
        release_reader: CatalogReleaseReader | None = None,
    ) -> None:
        if set(bindings) - set(allowed_tenants):
            raise ValueError("Fixed extraction bindings require isolated validation tenants")
        self._artifacts = artifacts
        self._manifests = manifests
        self._bindings = bindings
        self._runtime_versions = runtime_versions
        self._semantic_projection = semantic_projection
        self._accuracy_publication = accuracy_publication
        self._accuracy_bindings = accuracy_validation_bindings or {}
        self._release_objects = release_objects or {}
        self._codec = codec
        self._retry_queue = retry_queue
        self._release_reader = release_reader

    @property
    def artifacts(self) -> DocumentArtifactService:
        return self._artifacts

    async def save_suggestion(
        self, tenant_id: str, document_id: str, run_id: str, result: Any
    ) -> None:
        if self._codec is None:
            raise ResourceConflictError("Run evidence codec unavailable")
        await self.save_stage(
            tenant_id,
            document_id,
            run_id,
            "suggestion",
            evaluation_extraction_payload(self._codec, result),
        )

    async def snapshot(self, tenant_id: str) -> dict[str, JsonValue] | None:
        if tenant_id in self._accuracy_bindings:
            configured = self._accuracy_bindings[tenant_id]
            if configured.get("validation_kind", "memory") != "catalog":
                targets = configured.get("validation_targets", "").split(",")
                if (
                    not all(targets)
                    or len(targets) != len(set(targets))
                    or not set(targets) <= set(InvoiceExtraction.model_fields)
                ):
                    raise ResourceConflictError("Accuracy memory validation targets invalid")
            snapshot: dict[str, Any] = {
                "version": "formal_extraction_binding_v1",
                "purpose": "accuracy_validation",
                "tenant_id": tenant_id,
                **self._accuracy_bindings[tenant_id],
                "runtime_versions": dict(self._runtime_versions),
            }
            if self._accuracy_publication is None:
                raise ResourceConflictError("Accuracy publication verifier unavailable")
            await self._accuracy_publication.verify_pins(
                tenant_id,
                snapshot,
                kind=str(snapshot.get("validation_kind", "memory")),
            )
            return snapshot
        release_reference = (
            await self._release_reader.resolve_release(tenant_id)
            if self._release_reader is not None
            else self._release_objects.get(tenant_id)
        )
        if release_reference is not None and self._accuracy_publication is not None:
            object_id, checksum = release_reference
            try:
                record = await self._accuracy_publication.require_record(
                    tenant_id,
                    {"object_id": object_id, "checksum": checksum},
                    "memory",
                    require_active=True,
                    allow_released_model_migration=True,
                )
                # 正式提取固定发布版本，不继承Gold、恢复预算等验收执行身份。
                binding = {
                    key: record["binding"][key]
                    for key in (
                        "tenant_id",
                        "index_version",
                        "catalog_version",
                        "manifest_checksum",
                        "projection_checksum",
                        "semantic_index_version",
                        "semantic_checksum",
                        "runtime_versions",
                    )
                }
                return {
                    **binding,
                    "version": "formal_extraction_binding_v1",
                    "purpose": "released_memory",
                    **({"memory_enabled": False} if binding["index_version"] is None else {}),
                }
            except Exception as exc:
                _LOGGER.error(
                    "Released extraction binding verification failed",
                    extra={
                        "tenant_id": tenant_id,
                        "stage": "extraction_binding",
                        "operation": "released_snapshot",
                        "outcome": "blocked",
                        "error_type": type(exc).__name__,
                        "error_reason": str(exc)[:160],
                    },
                )
                raise
        if release_reference is not None:
            raise ResourceConflictError("Accuracy publication verifier unavailable")
        binding = self._bindings.get(tenant_id)
        if binding is None:
            return None
        base_keys = {"index_version", "catalog_version", "manifest_checksum", "projection_checksum"}
        semantic_keys = {"semantic_index_version", "semantic_checksum"}
        if set(binding) not in (base_keys, base_keys | semantic_keys) or any(
            not v.strip() for v in binding.values()
        ):
            raise ResourceConflictError("Invalid isolated extraction configuration")
        if self._runtime_versions.get("strategy") in {
            "fixed-isolated-extraction-v5-full-semantics",
            "accuracy-publication-v1",
            "accuracy-publication-v2-current-evidence-review",
        } and not semantic_keys <= set(binding):
            raise ResourceConflictError("Fixed semantic index configuration missing")
        fixed = await self._manifests.require_ready(
            tenant_id,
            IndexVersion(binding["index_version"]),
            self._runtime_versions["schema_version"],
            "InvoiceExtraction",
        )
        stored = await self._artifacts.load_pattern_index_manifest(
            tenant_id,
            binding["index_version"],
            stage="ready",
        )
        if (
            fixed is None
            or stored is None
            or fixed.version != binding["catalog_version"]
            or fixed.manifest_checksum != binding["manifest_checksum"]
            or stored[0].get("projection_checksum") != binding["projection_checksum"]
        ):
            raise ResourceConflictError("Fixed extraction versions changed")
        if semantic_keys <= set(binding):
            service = self._semantic_projection
            if service is None:
                raise ResourceConflictError("Fixed semantic index verifier unavailable")
            index = IndexVersion(binding["semantic_index_version"])
            if (
                await service.verified_index_digest(
                    tenant_id,
                    index,
                    catalog_version=binding["catalog_version"],
                    schema_version=self._runtime_versions["schema_version"],
                )
                != binding["semantic_checksum"]
            ):
                raise ResourceConflictError("Fixed semantic index changed")
        return {
            "version": "isolated_extraction_binding_v1",
            "tenant_id": tenant_id,
            **binding,
            "runtime_versions": cast(dict[str, JsonValue], dict(self._runtime_versions)),
        }

    async def store(
        self,
        tenant_id: str,
        document_id: str,
        run_id: str,
        checksum: str,
        snapshot: dict[str, JsonValue],
    ) -> None:
        await self._artifacts.store_run_binding(
            tenant_id,
            document_id,
            run_id,
            {
                "run_id": run_id,
                "document_id": document_id,
                "document_checksum": checksum,
                "binding": snapshot,
            },
        )

    async def load(
        self,
        tenant_id: str,
        document_id: str,
        run_id: str,
        checksum: str,
    ) -> dict[str, JsonValue] | None:
        saved = await self._artifacts.load_run_binding(tenant_id, document_id, run_id)
        if (
            saved is not None
            and isinstance(saved.get("binding"), dict)
            and (
                saved["binding"].get("catalog_validation_version") == "catalog-validation-v1"
                or saved["binding"].get("memory_validation_version") == "memory-validation-v1"
            )
        ):
            if (
                saved.get("run_id") != run_id
                or saved.get("document_id") != document_id
                or saved.get("document_checksum") != checksum
            ):
                raise ResourceConflictError("Catalog validation Run source changed")
            await self.verify_catalog_snapshot(tenant_id, saved["binding"])
            return saved["binding"]
        current = await self.snapshot(tenant_id)
        if saved is None:
            if current is not None:
                raise ResourceConflictError("Isolated Run binding missing")
            return None
        if (
            set(saved) != {"run_id", "document_id", "document_checksum", "binding"}
            or saved["run_id"] != run_id
            or saved["document_id"] != document_id
            or saved["document_checksum"] != checksum
            or saved["binding"] != current
        ):
            raise ResourceConflictError("Isolated Run binding changed")
        return current

    async def verify_review_source(
        self,
        tenant_id: str,
        document_id: str,
        run_id: str,
        checksum: str,
    ) -> None:
        """仅核验待保存审核的原件与已存快照；执行资格仍由Worker完整校验。"""
        saved = await self._artifacts.load_run_binding(tenant_id, document_id, run_id)
        if saved is None:
            reference = (
                await self._release_reader.resolve_release(tenant_id)
                if self._release_reader is not None
                else self._release_objects.get(tenant_id)
            )
            if (
                reference is not None
                or tenant_id in self._bindings
                or tenant_id in self._accuracy_bindings
            ):
                raise ResourceConflictError("Isolated Run binding missing")
            return
        if (
            set(saved) != {"run_id", "document_id", "document_checksum", "binding"}
            or saved.get("run_id") != run_id
            or saved.get("document_id") != document_id
            or saved.get("document_checksum") != checksum
            or not isinstance(saved.get("binding"), dict)
        ):
            raise ResourceConflictError("Isolated Run binding changed")
        binding = saved["binding"]
        if binding.get("purpose") != "released_memory":
            await self.load(tenant_id, document_id, run_id, checksum)
            return
        pins = {
            "index_version",
            "catalog_version",
            "manifest_checksum",
            "projection_checksum",
            "semantic_index_version",
            "semantic_checksum",
        }
        fields_only = binding.get("memory_enabled") is False
        nullable = (
            {"index_version", "manifest_checksum", "projection_checksum"} if fields_only else set()
        )
        if (
            set(binding)
            != pins
            | {"tenant_id", "runtime_versions", "purpose", "version"}
            | ({"memory_enabled"} if fields_only else set())
            or binding.get("version") != "formal_extraction_binding_v1"
            or binding.get("tenant_id") != tenant_id
            or not pinned_release_runtime_supported(
                binding.get("runtime_versions", {}),
                self._runtime_versions,
            )
            or any(binding.get(key) is not None for key in nullable)
            or any(
                not isinstance(binding.get(key), str) or not binding[key].strip()
                for key in pins - nullable
            )
        ):
            raise ResourceConflictError("Isolated Run binding changed")

    async def verify_current(self, tenant_id: str) -> None:
        snapshot = current_isolated_binding(tenant_id)
        if snapshot is not None and (
            snapshot.get("catalog_validation_version") == "catalog-validation-v1"
            or snapshot.get("memory_validation_version") == "memory-validation-v1"
        ):
            await self.verify_catalog_snapshot(tenant_id, snapshot)
            return
        if snapshot != await self.snapshot(tenant_id):
            raise ResourceConflictError("Isolated execution binding changed")

    async def verify_catalog_snapshot(self, tenant_id: str, snapshot: dict[str, Any]) -> None:
        memory = snapshot.get("memory_validation_version") == "memory-validation-v1"
        kind, marker, version = (
            ("memory", "memory_validation_version", "memory-validation-v1")
            if memory
            else ("catalog", "catalog_validation_version", "catalog-validation-v1")
        )
        if (
            snapshot.get("tenant_id") != tenant_id
            or snapshot.get("purpose") != "accuracy_validation"
            or snapshot.get("validation_kind") != kind
            or snapshot.get(marker) != version
            or not model_alias_runtime_versions_compatible(
                snapshot.get("runtime_versions"),
                self._runtime_versions,
            )
            or self._accuracy_publication is None
        ):
            raise ResourceConflictError("Catalog validation snapshot invalid")
        reference = snapshot.get("validation_preview_reference")
        if not isinstance(reference, dict):
            raise ResourceConflictError("Catalog validation preview missing")
        preview = await self._artifacts.load_pattern_acceptance(
            tenant_id,
            reference["object_id"],
            reference["checksum"],
        )
        if (
            preview is None
            or preview.get("version") != version
            or preview.get("tenant_id") != tenant_id
            or preview.get("binding")
            != {k: v for k, v in snapshot.items() if k != "validation_preview_reference"}
        ):
            raise ResourceConflictError("Catalog validation preview changed")
        await self._accuracy_publication.verify_pins(tenant_id, snapshot, kind=kind)
        verifier = (
            self._accuracy_publication.verify_memory_preview_source
            if memory
            else self._accuracy_publication.verify_catalog_preview_source
        )
        await verifier(tenant_id, preview)
        if snapshot.get("validation_recovery") is not None:
            await self._load_recovery_baseline(tenant_id, preview["gold"]["document_id"], snapshot)

    async def _load_recovery_baseline(
        self, tenant_id: str, document_id: str, binding: dict[str, Any]
    ) -> dict[str, Any] | None:
        from invoice_intelligence.application.services.validation_recovery import (
            load_recovery_baseline,
        )

        return await load_recovery_baseline(
            artifacts=self._artifacts,
            queue=self._retry_queue,
            codec=self._codec,
            tenant_id=tenant_id,
            document_id=document_id,
            binding=binding,
        )

    async def load_recovery_baseline(
        self, tenant_id: str, document_id: str
    ) -> dict[str, Any] | None:
        binding = current_isolated_binding(tenant_id)
        if binding is None:
            return None
        return await self._load_recovery_baseline(tenant_id, document_id, binding)

    async def save_stage(
        self,
        tenant_id: str,
        document_id: str,
        run_id: str,
        stage: str,
        payload: dict[str, JsonValue],
    ) -> dict[str, JsonValue] | None:
        snapshot = current_isolated_binding(tenant_id)
        if stage not in {"baseline", "memory", "suggestion"}:
            raise ValueError("Invalid isolated extraction stage")
        return await self._artifacts.store_isolated_run_stage(
            tenant_id,
            document_id,
            run_id,
            cast("Literal['baseline', 'memory', 'suggestion']", stage),
            {
                "version": "isolated_extraction_evidence_v1",
                "run_id": run_id,
                "document_id": document_id,
                "binding": snapshot,
                "extraction": payload,
                "runtime_versions": cast(dict[str, JsonValue], dict(self._runtime_versions)),
            },
        )

    async def load_stage(
        self,
        tenant_id: str,
        document_id: str,
        run_id: str,
        stage: Literal["baseline", "memory", "suggestion"],
    ) -> dict[str, JsonValue]:
        await self.verify_current(tenant_id)
        payload = await self._artifacts.load_isolated_run_stage(
            tenant_id,
            document_id,
            run_id,
            stage,
        )
        if (
            set(payload)
            not in (
                {"version", "run_id", "document_id", "binding", "extraction"},
                {"version", "run_id", "document_id", "binding", "extraction", "runtime_versions"},
            )
            or payload["version"] != "isolated_extraction_evidence_v1"
            or payload["run_id"] != run_id
            or payload["document_id"] != document_id
            or payload["binding"] != current_isolated_binding(tenant_id)
            or not isinstance(payload["extraction"], dict)
        ):
            raise ResourceConflictError("Isolated extraction stage identity changed")
        if (
            "runtime_versions" in payload
            and not model_alias_runtime_versions_compatible(
                payload["runtime_versions"],
                self._runtime_versions,
            )
            or "runtime_versions" not in payload
            and self._runtime_versions.get("strategy")
            == "accuracy-publication-v2-current-evidence-review"
        ):
            raise ResourceConflictError("Extraction evidence runtime policy changed")
        return payload["extraction"]

    async def load_suggestion(
        self,
        tenant_id: str,
        document_id: str,
        run_id: str,
    ) -> dict[str, JsonValue] | None:
        await self.verify_current(tenant_id)
        if not await self._artifacts.has_isolated_run_stage(
            tenant_id,
            document_id,
            run_id,
            "suggestion",
        ):
            return None
        return await self.load_stage(tenant_id, document_id, run_id, "suggestion")

    def restore_suggestion(self, payload: dict[str, JsonValue], output_schema: type[Any]) -> Any:
        if self._codec is None:
            raise ResourceConflictError("Extraction evidence codec missing")
        return self._codec.load(payload, output_schema)

    @staticmethod
    def fingerprint(document_id: str, snapshot: dict[str, JsonValue] | None) -> str:
        if snapshot is None:
            return sha256(document_id.encode()).hexdigest()
        return sha256(
            json.dumps(
                {"document_id": document_id, "binding": snapshot},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
