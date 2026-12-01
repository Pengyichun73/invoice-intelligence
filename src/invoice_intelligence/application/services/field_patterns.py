"""组合租户隔离查询和已批准目录，生成有来源的值盲模式。"""

import json
from dataclasses import replace
from datetime import datetime
from math import isfinite
from typing import Any, cast

from pydantic import BaseModel, TypeAdapter, ValidationError

from invoice_intelligence.application.ports.business_persistence import BusinessQueryRepository
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.examples import ExampleSchemaCopyRepository
from invoice_intelligence.application.services.field_association_contract import (
    semantic_context_from_state,
)
from invoice_intelligence.application.services.field_semantic_catalog import FieldSemanticCatalog
from invoice_intelligence.application.services.pattern_index_manifest import (
    PatternIndexManifestService,
)
from invoice_intelligence.application.services.reviewed_source_validation import (
    ReviewedSourceValidationService,
)
from invoice_intelligence.application.services.source_evidence_resolution import (
    approved_source_label,
    reviewed_value_matches,
    select_revision_source,
)
from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
from invoice_intelligence.domain.examples import (
    ExampleLabelType,
    IndexVersion,
    ReviewedExample,
    ReviewedExamplePromptContext,
)
from invoice_intelligence.domain.extraction import ExtractionResult
from invoice_intelligence.domain.field_patterns import (
    FieldPattern,
    FieldPatternReference,
    ValueShape,
    extract_value_shape,
)
from invoice_intelligence.domain.field_semantics import (
    FieldBindingStatus,
    FieldContextObservation,
    FieldContextRelation,
    FieldSemanticCatalogVersion,
    FieldSemanticDefinition,
    compact_field_label,
)
from invoice_intelligence.domain.temporal import parse_current_datetime
from invoice_intelligence.domain.value_comparison import PARTY_NAME_FIELDS, comparable_party_name


def alias_context_reasons(
    definition: FieldSemanticDefinition, label: str, observations: Any
) -> tuple[str, ...]:
    aliases = [
        a
        for a in definition.aliases
        if a.eligible_for_binding
        and compact_field_label(a.alias_text) == compact_field_label(label)
    ]
    if not any(a.context_anchors for a in aliases):
        return ()
    if (
        not isinstance(observations, list)
        or len(observations) > 64
        or any(not isinstance(o, dict) for o in observations)
    ):
        return ("reviewed_source.alias_context_invalid",)
    try:
        current = tuple(
            FieldContextObservation(
                **{**o, "relation": FieldContextRelation(o["relation"])},
            )
            for o in observations
        )
    except (ValueError, TypeError, KeyError):
        return ("reviewed_source.alias_context_invalid",)

    def matches(anchor: Any) -> bool:
        return any(
            compact_field_label(anchor.text) in compact_field_label(o.text)
            and o.relation is anchor.relation
            and (
                anchor.max_distance is None
                or (o.distance is not None and o.distance <= anchor.max_distance)
            )
            for o in current
        )

    if any(
        all(not matches(a) for a in alias.context_anchors if a.is_negative)
        and (
            not any(not a.is_negative for a in alias.context_anchors)
            or any(matches(a) for a in alias.context_anchors if not a.is_negative)
        )
        for alias in aliases
    ):
        return ()
    return ("reviewed_source.alias_context_missing",)


class CurrentEvidencePatternSource:
    def __init__(
        self,
        queries: BusinessQueryRepository,
        documents: DocumentReferenceRepository,
        catalog: FieldSemanticCatalog[Any],
        *,
        output_schema: type[BaseModel],
        reviewed_sources: ReviewedSourceValidationService | None = None,
        index_manifests: PatternIndexManifestService | None = None,
        schema_copies: ExampleSchemaCopyRepository | None = None,
    ) -> None:
        self._queries = queries
        self._documents = documents
        self._catalog = catalog
        self._output_schema = output_schema
        self._reviewed_sources = reviewed_sources
        self._index_manifests = index_manifests
        self._schema_copies = schema_copies

    async def definition(self, example: ReviewedExample) -> FieldSemanticDefinition | None:
        return await self._catalog.get_definition(
            example.tenant_id,
            example.document_type,
            example.field_path,
            catalog_version=FieldSemanticCatalogVersion(example.catalog_version),
        )

    async def approved_definition(self, example: ReviewedExample) -> FieldSemanticDefinition | None:
        definitions = await self._catalog.list_definitions(
            example.tenant_id,
            document_type=example.document_type,
        )
        definition = next(
            (
                d
                for d in definitions
                if d.canonical_field_path == example.field_path
                and d.schema_version == example.schema_version
                and d.is_valid
            ),
            None,
        )
        return definition or await self.definition(example)

    async def ineligibility_reasons(
        self, example: ReviewedExample, index: IndexVersion
    ) -> tuple[str, ...]:
        """只读返回来源预检原因；不能以准入或 Gold 代替框证据。"""
        reasons = {"source.pattern_unverified"}
        if example.reviewed_value is None:
            return ("reviewed_source.null_value",)
        result = await self._queries.get_result(example.run_id, example.tenant_id)
        checksum = await self.document_checksum(example.tenant_id, example.document_id)
        if result is None or checksum is None:
            return ("source.document_or_run_unavailable",)
        effective = (
            await self._reviewed_sources.effective_payload(example, result.payload)
            if self._reviewed_sources is not None
            else result.payload
        )
        links = effective.get("field_binding_evidence", [])
        if not isinstance(links, list):
            return ("source.binding_evidence_missing",)
        revision = (
            await self._reviewed_sources.source_revision(example)
            if self._reviewed_sources
            else None
        )
        fixed = (
            await self._index_manifests.resolve(
                example.tenant_id,
                index,
                example.schema_version,
                example.document_type,
            )
            if self._index_manifests is not None
            else None
        )
        definition = (
            next(
                (d for d in fixed.definitions if d.canonical_field_path == example.field_path), None
            )
            if fixed
            else await self.definition(example)
        )
        labels = (
            {
                compact_field_label(definition.display_name),
                *(
                    compact_field_label(a.alias_text)
                    for a in definition.aliases
                    if a.eligible_for_binding
                ),
            }
            if definition
            else set()
        )
        selection = select_revision_source(example, links, revision, labels)
        if selection.link is None:
            return selection.reason_codes
        link = selection.link
        if revision is not None:
            link = self._reviewed_sources.revision_link(example, link, revision)
        if self._reviewed_sources is not None:

            def matches(value: object) -> bool:
                return reviewed_value_matches(example, value)

            validation = await self._reviewed_sources.validate(
                example,
                link,
                links,
                checksum,
                labels,
                matches,
                persist=False,
                validation_catalog_version=fixed.version if fixed else None,
                index_manifest_checksum=fixed.manifest_checksum if fixed else None,
            )
            reasons.update(validation.reason_codes)
        if approved_source_label(link, labels) is None:
            reasons.add("reviewed_source.label_not_approved")
        if not link.get("current_value_box"):
            reasons.add("source.value_box_review_missing")
        return tuple(sorted(reasons))

    async def document_checksum(self, tenant_id: str, document_id: str) -> str | None:
        document = await self._documents.get_document(document_id, tenant_id)
        if document is None or document.storage_status != "available":
            return None
        return document.checksum

    async def precedes_run(
        self,
        example: ReviewedExample,
        current_run_id: str,
        approved_at: datetime,
    ) -> bool:
        if current_run_id == example.run_id:
            return False
        current = await self._queries.get_run(current_run_id, example.tenant_id)
        source = await self._queries.get_run(example.run_id, example.tenant_id)
        result = await self._queries.get_result(example.run_id, example.tenant_id)
        return bool(
            current is not None
            and source is not None
            and result is not None
            and source.identity.document_id == example.document_id
            and source.status.value == "completed"
            and result.document_id == example.document_id
            and source.created_at < current.created_at
            and result.created_at < current.created_at
            and example.created_at < current.created_at
            and approved_at < current.created_at
        )

    async def resolve_pattern(
        self,
        example: ReviewedExample,
        *,
        index_version: IndexVersion | None = None,
        validation_catalog_version: str | None = None,
        persist_validation: bool = True,
    ) -> FieldPattern | None:
        if validation_catalog_version is not None and index_version is not None:
            raise ValueError("Validation catalog must come from exactly one fixed binding")
        origin = (
            (await self._schema_copies.schema_copy_source(example.tenant_id, example.example_id))
            if self._schema_copies is not None
            else None
        )
        evidence_example = origin or example
        if origin is not None and (
            self._reviewed_sources is None
            or self._schema_copies is None
            or not await self._reviewed_sources.schema_copy_eligible(
                example,
                origin,
                await self._schema_copies.schema_copy_checksum(
                    example.tenant_id, example.example_id
                ),
            )
        ):
            return None
        result = await self._queries.get_result(example.run_id, example.tenant_id)
        checksum = await self.document_checksum(example.tenant_id, example.document_id)
        if (
            not example.is_reviewed
            or not example.is_valid
            or example.evidence_reference.evidence_source == "human_correction"
            or result is None
            or result.document_id != example.document_id
            or result.run_id != example.run_id
            or checksum is None
        ):
            return None
        effective = (
            await self._reviewed_sources.effective_payload(example, result.payload)
            if self._reviewed_sources is not None
            else result.payload
        )
        raw = effective.get("field_binding_evidence")
        if not isinstance(raw, list):
            return None
        revision = None
        if self._reviewed_sources is not None:
            revision = await self._reviewed_sources.source_revision(example)
            if revision is not None:
                raw = [
                    self._reviewed_sources.revision_link(example, item, revision)
                    if isinstance(item, dict)
                    and item.get("evidence_id") == revision.get("evidence_id")
                    else item
                    for item in raw
                ]
        revalidation = (
            await self._reviewed_sources.revalidation(example) if self._reviewed_sources else None
        )
        source_catalog = (
            str(revalidation["scope"]["catalog_version"])
            if revalidation
            else example.catalog_version
        )
        definitions = await self._catalog.list_definitions(
            example.tenant_id,
            document_type=example.document_type,
            catalog_version=FieldSemanticCatalogVersion(source_catalog),
        )
        source_definition = next(
            (d for d in definitions if d.canonical_field_path == example.field_path),
            None,
        )
        if (
            source_definition is None
            or not source_definition.is_valid
            or source_definition.schema_version != example.schema_version
            or source_definition.catalog_version.value != source_catalog
        ):
            return None
        validation = (
            await self._index_manifests.resolve(
                example.tenant_id,
                index_version,
                example.schema_version,
                example.document_type,
            )
            if index_version is not None and self._index_manifests is not None
            else None
        )
        if validation is not None:
            definitions = validation.definitions
        elif validation_catalog_version is not None:
            definitions = await self._catalog.list_definitions(
                example.tenant_id,
                document_type=example.document_type,
                catalog_version=FieldSemanticCatalogVersion(validation_catalog_version),
            )
        definition = next(
            (item for item in definitions if item.canonical_field_path == example.field_path),
            None,
        )
        if (
            definition is None
            or not definition.is_valid
            or definition.schema_version != example.schema_version
            or definition.catalog_version.value
            != (
                validation.version if validation else (validation_catalog_version or source_catalog)
            )
            or example.document_type != self._output_schema.__name__
        ):
            return None
        approved_labels = {
            compact_field_label(definition.display_name): definition.display_name,
            **{
                compact_field_label(alias.alias_text): alias.alias_text
                for alias in definition.aliases
                if alias.eligible_for_binding
            },
        }
        negative_labels = {
            compact_field_label(a.alias_text)
            for d in definitions
            for a in d.negative_aliases
            if d.canonical_field_path == example.field_path and a.is_valid
        }
        ambiguous_labels = {
            compact_field_label(a.alias_text)
            for d in definitions
            if d.canonical_field_path != example.field_path
            for a in d.aliases
            if a.eligible_for_binding
        }
        # 不从审核值反造框位；原运行必须已有独立可验证的字段关联。
        expected = (
            example.model_value
            if example.label_type is ExampleLabelType.CONFIRMED_INCORRECT
            else example.reviewed_value
        )
        field = self._output_schema.model_fields.get(example.field_path)
        if field is None or field.annotation is None or expected is None:
            return None
        adapter: TypeAdapter[Any] = TypeAdapter(field.annotation)
        try:
            normalized_expected = adapter.validate_python(expected)
        except ValidationError:
            return None

        def matches(value: object) -> bool:
            if not isinstance(value, str):
                return False
            if example.field_path in {"invoice_date", "bookkeeping_datetime"}:
                parsed_day = parse_current_datetime(value)
                expected_day = parse_current_datetime(str(normalized_expected))
                return parsed_day is not None and parsed_day == expected_day
            if example.field_path in AMOUNT_FIELDS:
                parsed_amount = parse_amount(value)
                return parsed_amount is not None and parsed_amount == normalized_expected
            try:
                parsed = adapter.validate_python(value)
                if example.field_path in PARTY_NAME_FIELDS and isinstance(normalized_expected, str):
                    return comparable_party_name(parsed) == comparable_party_name(
                        normalized_expected
                    )
                return bool(parsed == normalized_expected)
            except ValidationError:
                return False

        selection = select_revision_source(evidence_example, raw, revision, set(approved_labels))
        if selection.link is None:
            return None
        links = []
        validation_reference = None
        for item in raw:
            if item is not selection.link:
                continue
            if not isinstance(item, dict):
                continue
            decision = item.get("binding_decision")
            label = approved_source_label(item, set(approved_labels))
            if (
                not isinstance(decision, dict)
                or decision.get("status") != FieldBindingStatus.ACCEPTED.value
                or decision.get("selected_canonical_field_path") != example.field_path
                or decision.get("schema_version") != evidence_example.schema_version
                or decision.get("catalog_version")
                != (source_catalog if revalidation else evidence_example.catalog_version)
                or item.get("document_id") != example.document_id
                or item.get("current_value_unique") is not True
                or not matches(item.get("current_value_text"))
                or not isinstance(label, str)
                or compact_field_label(label) not in approved_labels
                or compact_field_label(label) in negative_labels | ambiguous_labels
                or compact_field_label(str(item.get("observed_label", ""))) in negative_labels
            ):
                continue
            observations = item.get("context_observations", [])
            # 批准标签附带的上下文约束必须由当前保存观察满足。
            if alias_context_reasons(definition, label, observations):
                continue
            if self._reviewed_sources is None:
                continue
            else:
                validated = await self._reviewed_sources.validate(
                    evidence_example,
                    item,
                    raw,
                    checksum,
                    set(approved_labels),
                    matches,
                    validation_catalog_version=validation.version
                    if validation
                    else validation_catalog_version,
                    index_manifest_checksum=validation.manifest_checksum if validation else None,
                    persist=persist_validation,
                )
                if not validated.verified:
                    continue
                validation_reference = validated.artifact_reference
            links.append(item)
        if len(links) != 1:
            return None
        link = links[0]
        try:
            roles = _string_tuple(link.get("role_support", []))
            conflicts = _string_tuple(link.get("role_conflicts", []))
            reasons = _string_tuple(link.get("association_reason_codes", []))
        except ValueError:
            return None
        if (
            conflicts
            or "ocr_comparison.association_candidates_truncated" in reasons
            or not _valid_box(link.get("bounding_box"))
            or not _valid_box(link.get("current_value_box"))
            or (
                example.field_path in {"buyer_name", "seller_name", "company_name"}
                and roles != (example.field_path,)
            )
        ):
            return None
        candidates = link.get("association_candidates")
        if not isinstance(candidates, list):
            return None
        selected = [
            item
            for item in candidates
            if isinstance(item, dict)
            and item.get("field_path") == example.field_path
            and item.get("value_box") == link.get("current_value_box")
            and item.get("value_text") == link.get("current_value_text")
            and isinstance(item.get("source_scope"), str)
            and bool(item.get("source_scope"))
        ]
        if len(selected) != 1:
            return None
        observed = link.get("context_observations", [])
        context_texts = (
            {
                compact_field_label(cast(str, item["text"]))
                for item in observed
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            }
            if isinstance(observed, list)
            else set()
        )
        safe_anchors = tuple(
            anchor.text
            for anchor in definition.context_anchors
            if compact_field_label(anchor.text) in context_texts
        )[:16]
        try:
            semantic = semantic_context_from_state(link.get("semantic_context"))
            approved_context = {
                *approved_labels,
                *(compact_field_label(a.text) for a in definition.context_anchors),
                "合计",
                "总计",
                "小计",
                "小写",
                "大写",
            }
            safe_structure = (
                tuple(
                    (c.kind, c.text)
                    for c in semantic.components
                    if c.verified
                    and compact_field_label(c.text) in approved_context
                    and c.kind != "row_header"
                )[:16]
                if semantic
                else ()
            )
            return FieldPattern(
                field_path=example.field_path,
                label_variants=(
                    approved_labels[
                        compact_field_label(
                            cast(str, approved_source_label(link, set(approved_labels)))
                        )
                    ],
                ),
                context_anchors=safe_anchors,
                value_shape=extract_value_shape(cast(str, link["current_value_text"])),
                local_relations=(cast(str, selected[0].get("relation")),),
                role_support=roles,
                role_conflicts=conflicts,
                source_document_id=example.document_id,
                source_run_id=example.run_id,
                source_checksum=checksum,
                source_evidence_ids=(
                    cast(str, link.get("evidence_id")),
                    *(
                        (f"reviewed-source-v1:{validation_reference['checksum']}",)
                        if validation_reference
                        else ()
                    ),
                    *((f"schema-copy-v1:{origin.example_id}",) if origin else ()),
                ),
                schema_version=example.schema_version,
                catalog_version=example.catalog_version,
                semantic_context=safe_structure,
                semantic_context_version="semantic_context_v1" if safe_structure else None,
                validation_catalog_version=validation.version if validation else None,
                index_manifest_checksum=validation.manifest_checksum if validation else None,
                source_validation_reference=(
                    cast(str, validation_reference["checksum"])
                    if validation_reference and validation
                    else None
                ),
            )
        except (ValueError, TypeError):
            return None


def _valid_box(value: object) -> bool:
    if not isinstance(value, list) or len(value) != 4:
        return False
    if any(
        type(item) not in (int, float) or item < 0 or isinstance(item, float) and not isfinite(item)
        for item in value
    ):
        return False
    return bool(value[0] < value[2] and value[1] < value[3])


def _string_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("Invalid pattern string collection")
    return tuple(value)


def pattern_from_index_text(text: str) -> FieldPattern | None:
    """旧索引或缺来源记录保持未验证，不猜测模式。"""
    if len(text) > 32768:
        return None
    lines = text.splitlines()
    try:
        position = lines.index("FIELD_PATTERN_V1")
        payload = json.loads(lines[position + 1])
        if not isinstance(payload, dict):
            return None
        shape = payload.pop("value_shape")
        if not isinstance(shape, dict):
            return None
        shape["character_classes"] = _string_tuple(shape["character_classes"])
        shape["pattern_codes"] = _string_tuple(shape["pattern_codes"])
        for key in (
            "label_variants",
            "context_anchors",
            "local_relations",
            "role_support",
            "role_conflicts",
            "source_evidence_ids",
        ):
            payload[key] = _string_tuple(payload[key])
        structure = payload.get("semantic_context", [])
        if not isinstance(structure, list):
            return None
        payload["semantic_context"] = tuple(_string_tuple(item) for item in structure)
        return FieldPattern(value_shape=ValueShape(**shape), **payload)
    except (ValueError, KeyError, TypeError, IndexError):
        return None


def attach_pattern_references[InvoiceT](
    result: ExtractionResult[InvoiceT],
    context: ReviewedExamplePromptContext | None,
    *,
    current_run_id: str | None = None,
) -> ExtractionResult[InvoiceT]:
    """关联检索诊断，不更改当前值、关联资格或自动通过门禁。"""
    if context is None:
        return result
    references = (
        *context.verified_correct_examples,
        *context.reviewed_correction_examples,
        *context.reviewed_negative_examples,
    )
    links = []
    for link in result.field_binding_evidence:
        uses: list[FieldPatternReference] = []
        for reference in references:
            pattern = reference.field_pattern
            if (
                pattern is None
                or reference.field_path not in link.candidate_field_paths
                or pattern.field_path != reference.field_path
                or (
                    pattern.source_document_id == link.document_id
                    and (current_run_id is None or pattern.source_run_id == current_run_id)
                )
            ):
                continue
            uses.append(
                FieldPatternReference(
                    example_id=reference.example_id,
                    field_path=reference.field_path,
                    label_type=reference.label_type.value,
                    index_version=reference.index_version.value,
                    source_document_id=pattern.source_document_id,
                    source_run_id=pattern.source_run_id,
                    source_checksum=pattern.source_checksum,
                    source_evidence_ids=pattern.source_evidence_ids,
                    validation_catalog_version=pattern.validation_catalog_version,
                    source_validation_reference=pattern.source_validation_reference,
                    index_manifest_checksum=pattern.index_manifest_checksum,
                    value_shape_score=(
                        reference.value_shape_score
                        if reference.value_shape_score is not None
                        else 0.5
                    ),
                )
            )
            if len(uses) == 12:
                break
        links.append(replace(link, pattern_references=tuple(uses)))
    return replace(result, field_binding_evidence=tuple(links))
