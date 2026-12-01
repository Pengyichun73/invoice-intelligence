"""固定模式验证目录；旧索引无清单时保持原资格规则。"""

import json
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Any, cast

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.examples import IndexProjectionRepository
from invoice_intelligence.application.ports.index_integrity import IndexIntegrityVerifier
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.application.services.field_semantic_catalog import FieldSemanticCatalog
from invoice_intelligence.application.services.reviewed_source_validation import (
    POLICY_VERSION as SOURCE_POLICY_VERSION,
)
from invoice_intelligence.domain.examples import (
    ExampleProjectionContract,
    IndexProjectionStatus,
    IndexVersion,
)
from invoice_intelligence.domain.field_semantics import (
    FieldSemanticCatalogVersion,
    FieldSemanticDefinition,
)
from invoice_intelligence.domain.governance import IndexGovernanceRecord
from invoice_intelligence.domain.json_types import JsonValue

POLICY_VERSION = "fixed-validation-catalog-v1"


def catalog_digest(definitions: tuple[FieldSemanticDefinition, ...]) -> str:
    return sha256(
        json.dumps(
            [asdict(d) for d in definitions],
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class PatternValidationCatalog:
    version: str
    manifest_checksum: str
    definitions: tuple[FieldSemanticDefinition, ...]


class PatternIndexManifestService:
    def __init__(
        self,
        artifacts: DocumentArtifactService,
        catalog: FieldSemanticCatalog[Any],
        repository: IndexProjectionRepository,
        integrity: IndexIntegrityVerifier,
    ) -> None:
        self._artifacts = artifacts
        self._catalog = catalog
        self._repository = repository
        self._integrity = integrity

    async def is_sealed(self, tenant_id: str, index: IndexVersion) -> bool:
        return (
            await self._artifacts.load_pattern_index_manifest(
                tenant_id,
                index.value,
                stage="ready",
            )
            is not None
        )

    async def register_source_report(
        self, tenant_id: str, document_id: str | None, index: IndexVersion, payload: dict[str, Any]
    ) -> dict[str, JsonValue]:
        return await self._artifacts.store_index_source_report(
            tenant_id, document_id, index.value, payload
        )

    async def default_catalog(self, tenant_id: str, schema_version: str) -> str:
        definitions = await self._catalog.list_definitions(
            tenant_id, document_type="InvoiceExtraction"
        )
        versions = {
            d.catalog_version.value
            for d in definitions
            if d.is_valid and d.schema_version == schema_version
        }
        if len(definitions) != 18 or len(versions) != 1:
            raise ResourceConflictError("Pattern source catalog coverage is incomplete")
        return versions.pop()

    async def source_report(self, tenant_id: str, index: IndexVersion) -> dict[str, Any] | None:
        report = await self._artifacts.load_index_source_report(tenant_id, index.value)
        if report is not None:
            fixed = await self.resolve(
                tenant_id, index, str(report["schema_version"]), "InvoiceExtraction"
            )
            if fixed is None or fixed.manifest_checksum != report.get("manifest_checksum"):
                raise ResourceConflictError("Index source report manifest changed")
        return report

    async def _record(
        self,
        tenant_id: str,
        index: IndexVersion,
        schema: str,
    ) -> IndexGovernanceRecord:
        record = await self._repository.get_index_governance(tenant_id, index)
        if (
            record is None
            or not record.is_valid
            or record.tenant_id != tenant_id
            or record.index_version != index
            or record.schema_version != schema
            or record.projection_contract is not ExampleProjectionContract.FIELD_PATTERN_V1
        ):
            raise ResourceConflictError("Pattern manifest index unavailable")
        return record

    @staticmethod
    def _binding_digest(record: IndexGovernanceRecord) -> str:
        return sha256(
            json.dumps(
                [
                    record.schema_version,
                    record.dense_model_version.value,
                    record.sparse_model_version.value if record.sparse_model_version else None,
                    record.rerank_model_version.value if record.rerank_model_version else None,
                    record.prompt_version.value,
                    record.projection_contract.value,
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()

    async def register(
        self,
        tenant_id: str,
        document_id: str | None,
        index_version: IndexVersion,
        schema_version: str,
        document_type: str,
        catalog_version: str,
    ) -> str:
        record = await self._record(tenant_id, index_version, schema_version)
        if record.is_active or record.projection_counts.total:
            existing = await self._artifacts.load_pattern_index_manifest(
                tenant_id,
                index_version.value,
            )
            if existing is None:
                raise ResourceConflictError("Manifest requires a new inactive empty index")
        definitions = await self._catalog.list_definitions(
            tenant_id,
            document_type=document_type,
            catalog_version=FieldSemanticCatalogVersion(catalog_version),
        )
        if not definitions or any(d.schema_version != schema_version for d in definitions):
            raise ResourceConflictError("Pattern validation catalog incompatible")
        payload: dict[str, JsonValue] = {
            "version": "pattern_index_manifest_v1",
            "tenant_id": tenant_id,
            "document_id": document_id,
            "index_version": index_version.value,
            "schema_version": schema_version,
            "document_type": document_type,
            "validation_catalog_version": catalog_version,
            "catalog_checksum": catalog_digest(definitions),
            "policy_version": POLICY_VERSION,
            "index_binding_checksum": self._binding_digest(record),
            "source_validation_policy_version": SOURCE_POLICY_VERSION,
        }
        return await self._artifacts.store_pattern_index_manifest(
            tenant_id,
            document_id,
            index_version.value,
            payload,
        )

    async def resolve(
        self,
        tenant_id: str,
        index_version: IndexVersion,
        schema_version: str,
        document_type: str,
    ) -> PatternValidationCatalog | None:
        stored = await self._artifacts.load_pattern_index_manifest(tenant_id, index_version.value)
        if stored is None:
            return None
        payload, checksum = stored
        expected_keys = {
            "version",
            "tenant_id",
            "document_id",
            "index_version",
            "schema_version",
            "document_type",
            "validation_catalog_version",
            "catalog_checksum",
            "policy_version",
            "index_binding_checksum",
        }
        if (
            set(payload)
            not in (expected_keys, expected_keys | {"source_validation_policy_version"})
            or payload.get("source_validation_policy_version") != SOURCE_POLICY_VERSION
            or payload["version"] != "pattern_index_manifest_v1"
            or payload["schema_version"] != schema_version
            or payload["document_type"] != document_type
            or payload["policy_version"] != POLICY_VERSION
            or not isinstance(payload["validation_catalog_version"], str)
        ):
            raise ResourceConflictError("Pattern index manifest incompatible")
        version = payload["validation_catalog_version"]
        record = await self._record(tenant_id, index_version, schema_version)
        if self._binding_digest(record) != payload["index_binding_checksum"]:
            raise ResourceConflictError("Pattern index bindings changed")
        try:
            definitions = await self._catalog.list_definitions(
                tenant_id,
                document_type=document_type,
                catalog_version=FieldSemanticCatalogVersion(version),
            )
        except ValueError as exc:
            raise ResourceConflictError("Pattern validation catalog unavailable") from exc
        if (
            not definitions
            or any(d.schema_version != schema_version for d in definitions)
            or catalog_digest(definitions) != payload["catalog_checksum"]
        ):
            raise ResourceConflictError("Pattern validation catalog changed")
        return PatternValidationCatalog(version, checksum, definitions)

    async def seal(
        self,
        tenant_id: str,
        index: IndexVersion,
        schema: str,
        document_type: str,
    ) -> str:
        context = await self.resolve(tenant_id, index, schema, document_type)
        stored = await self._artifacts.load_pattern_index_manifest(tenant_id, index.value)
        if context is None or stored is None:
            raise ResourceConflictError("Pattern manifest missing")
        record = await self._record(tenant_id, index, schema)
        counts = record.projection_counts
        digest = await self._integrity.verified_example_digest(tenant_id, index)
        if (
            not counts.indexed
            or counts.pending
            or counts.processing
            or counts.failed
            or counts.invalidated
            or digest is None
        ):
            raise ResourceConflictError("Pattern projection incomplete")
        report = await self.source_report(tenant_id, index)
        if report is not None:
            items = report.get("items")
            if not isinstance(items, list):
                raise ResourceConflictError("Index source report membership missing")
            members = [
                item.get("example_id")
                for item in items
                if isinstance(item, dict) and item.get("status") == "eligible"
            ]
            if len(members) != len(set(members)) or len(members) != counts.indexed:
                raise ResourceConflictError(
                    "Index source report membership differs from projection"
                )
            for member in members:
                if not isinstance(member, str):
                    raise ResourceConflictError("Index source report membership invalid")
                rows = await self._repository.list_example_projections(
                    tenant_id,
                    member,
                    index_version=index,
                    status=None,
                    limit=2,
                )
                if len(rows) != 1 or rows[0].status is not IndexProjectionStatus.INDEXED:
                    raise ResourceConflictError("Index source member is not indexed")
        document_id = cast(str | None, stored[0]["document_id"])
        ready: dict[str, JsonValue] = {
            "version": "pattern_index_ready_v1",
            "tenant_id": tenant_id,
            "index_version": index.value,
            "document_id": document_id,
            "manifest_checksum": context.manifest_checksum,
            "projection_checksum": digest,
        }
        if report is not None:
            ready["source_report_checksum"] = report["artifact_reference"]["checksum"]
        return await self._artifacts.store_pattern_index_manifest(
            tenant_id,
            document_id,
            index.value,
            ready,
            stage="ready",
        )

    async def require_ready(
        self,
        tenant_id: str,
        index: IndexVersion,
        schema: str,
        document_type: str,
    ) -> PatternValidationCatalog | None:
        context = await self.resolve(tenant_id, index, schema, document_type)
        if context is None:
            return None
        stored = await self._artifacts.load_pattern_index_manifest(
            tenant_id,
            index.value,
            stage="ready",
        )
        if stored is None:
            raise ResourceConflictError("Pattern index not sealed")
        payload = stored[0]
        digest = await self._integrity.verified_example_digest(tenant_id, index)
        expected = {
            "version",
            "tenant_id",
            "index_version",
            "document_id",
            "manifest_checksum",
            "projection_checksum",
        }
        if "source_report_checksum" in payload:
            expected.add("source_report_checksum")
            report = await self.source_report(tenant_id, index)
            if (
                report is None
                or report["artifact_reference"]["checksum"] != payload["source_report_checksum"]
            ):
                raise ResourceConflictError("Sealed index source report changed")
        if (
            set(payload) != expected
            or payload["version"] != "pattern_index_ready_v1"
            or payload["manifest_checksum"] != context.manifest_checksum
            or digest is None
            or payload["projection_checksum"] != digest
        ):
            raise ResourceConflictError("Pattern sealed projection changed")
        return context
