"""准备新版待准入来源和Gold草稿，不执行审批或远程识别。"""

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, cast

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.admission import MemoryAdmissionRepository
from invoice_intelligence.application.ports.business_persistence import BusinessQueryRepository
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.examples import (
    ExampleSchemaCopyRepository,
    ReviewedExampleRepository,
)
from invoice_intelligence.application.ports.field_semantics import FieldAliasRepository
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.application.services.field_alias_learning import FieldAliasLearningService
from invoice_intelligence.application.services.field_patterns import CurrentEvidencePatternSource
from invoice_intelligence.application.services.memory_gold import MemoryGoldService
from invoice_intelligence.application.services.memory_quality_validation import (
    DeterministicMemoryQualityValidator,
    MemoryQualityValidationContext,
    OwnershipValidationFacts,
)
from invoice_intelligence.domain.examples import ExampleLabelType
from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.json_types import JsonValue


class SchemaPublicationPreparationService:
    def __init__(
        self, *, examples: ReviewedExampleRepository, copies: ExampleSchemaCopyRepository,
        admissions: MemoryAdmissionRepository, queries: BusinessQueryRepository,
        documents: DocumentReferenceRepository, artifacts: DocumentArtifactService,
        aliases: FieldAliasRepository, learning: FieldAliasLearningService[InvoiceExtraction],
        legacy_source: CurrentEvidencePatternSource, gold: MemoryGoldService | None,
        quality: DeterministicMemoryQualityValidator[InvoiceExtraction], codec: Any,
        runtime_versions: dict[str, str],
    ) -> None:
        self._examples, self._copies, self._admissions = examples, copies, admissions
        self._queries, self._documents, self._artifacts = queries, documents, artifacts
        self._aliases, self._learning, self._legacy_source = aliases, learning, legacy_source
        self._gold, self._quality, self._codec = gold, quality, codec
        self._runtime = runtime_versions

    async def stage(
        self, context: TrustedTenantContext, *, source_example_id: str,
        validation_catalog_version: str, source_gold_document_id: str,
    ) -> dict[str, object]:
        if (not context.permits(MemoryPermission.REBUILD_INDEX)
                or self._runtime["schema_version"] != "5.0.0"):
            raise ResourceConflictError("Schema publication operator or runtime is invalid")
        source = await self._examples.get_for_governance(context.tenant_id, source_example_id)
        if (source is None or source.schema_version != "4.0.0" or source.field_path != "is_seal"
                or source.label_type is not ExampleLabelType.CONFIRMED_CORRECT):
            raise ResourceConflictError("Schema publication source is incompatible")
        pattern = await self._legacy_source.resolve_pattern(
            source, validation_catalog_version=validation_catalog_version,
        )
        if pattern is None:
            raise ResourceConflictError("Schema publication source evidence is unqualified")
        aliases = await self._aliases.list_approved_aliases(
            context.tenant_id, "4.0.0", FieldSemanticCatalogVersion(validation_catalog_version),
            document_type=source.document_type, canonical_field_paths=(source.field_path,),
        )
        qualified = tuple(a for a in aliases if a.eligible_for_binding
                          and a.alias_text in pattern.label_variants and not a.context_anchors)
        if len(qualified) != 1:
            raise ResourceConflictError("Schema publication governed label is ambiguous")
        snapshot = cast(dict[str, JsonValue], json.loads(json.dumps({
            "version": "schema-copy-v1", "source": asdict(source),
            "target_schema_version": "5.0.0", "target_catalog_version": "field-semantics-base-v5",
            "source_alias_id": qualified[0].alias_id,
            "validation_catalog_version": validation_catalog_version,
        }, default=str)))
        reference = await self._artifacts.store_schema_copy_snapshot(
            context.tenant_id, source.document_id, snapshot,
        )
        fingerprint = sha256(
            f"schema-copy-v1:{source.tenant_id}:{source.fingerprint}:5.0.0".encode()
        ).hexdigest()
        now = datetime.now(UTC)
        target = replace(
            source, example_id=sha256(f"schema-copy:{fingerprint}".encode()).hexdigest(),
            source_feedback_id=sha256(f"schema-copy-feedback:{fingerprint}".encode()).hexdigest(),
            fingerprint=fingerprint, schema_version="5.0.0",
            catalog_version="field-semantics-base-v5", occurrence_count=1,
            created_at=now, last_seen_at=now,
        )
        saved = await self._copies.stage_schema_copy(source, target, reference[1])
        stored = await self._queries.get_result(source.run_id, source.tenant_id)
        run = await self._queries.get_run(source.run_id, source.tenant_id)
        document = await self._documents.get_document(source.document_id, source.tenant_id)
        if stored is None or run is None or document is None:
            raise ResourceConflictError("Schema publication stored source is missing")
        result = self._codec.load(stored.payload, InvoiceExtraction)
        quality = self._quality.validate(MemoryQualityValidationContext(
            reviewed_example=saved, ownership=OwnershipValidationFacts(
                source.tenant_id, source.document_id, source.tenant_id, source.run_id,
                source.tenant_id, document.document_id,
            ), page_quality=result.page_quality, ocr_observations=result.ocr_observations,
            field_validation_signals=(), conflicts=(),
            support_diversity=await self._examples.get_support_diversity(
                saved.tenant_id, saved.fingerprint,
            ),
        ))
        await self._admissions.save_assessment(quality.assessment)
        alias = await self._learning.stage_schema_alias(context, qualified[0].alias_id)
        draft = await self._date_gold_draft(context, source_gold_document_id)
        admission = await self._admissions.get(saved.tenant_id, saved.example_id)
        if admission is None:
            raise ResourceConflictError("Schema publication admission missing")
        return {
            "tenant": context.tenant_id, "schema_version": "5.0.0",
            "source_example_id": source.example_id, "source_run_id": source.run_id,
            "document_id": source.document_id, "document_checksum": document.checksum,
            "target_sources": [saved.example_id], "admission_status": admission.status.value,
            "assessment_failures": list(quality.blocking_failure_codes),
            "alias_candidate_id": alias.candidate_id, "alias_status": alias.status.value,
            "alias_revision": alias.revision, "snapshot_reference": {
                "object_id": reference[0], "checksum": reference[1],
            }, **draft, "remote_recognition_sends": 0, "activated": False,
        }

    async def _date_gold_draft(
        self, context: TrustedTenantContext, source_document_id: str,
    ) -> dict[str, object]:
        if self._gold is None:
            raise ResourceConflictError("Schema publication Gold service unavailable")
        return await self._gold.draft_calendar_day_version(context, source_document_id, {
            "schema_version": "5.0.0", "model_version": self._runtime["vision_model"],
            "prompt_version": self._runtime["vision_prompt"],
            "catalog_version": "field-semantics-base-v5", "index_version": "",
        })
