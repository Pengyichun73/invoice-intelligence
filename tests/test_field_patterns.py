import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.services.field_patterns import (
    CurrentEvidencePatternSource,
    alias_context_reasons,
    pattern_from_index_text,
)
from invoice_intelligence.domain.examples import (
    ExampleEvidenceReference,
    ExampleLabelType,
    ModelVersion,
    PromptVersion,
    ReviewedExample,
)
from invoice_intelligence.domain.field_patterns import extract_value_shape, shape_similarity
from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.corrections.scopes import PydanticCorrectionScopeResolver


def example(path, value):
    return ReviewedExample(
        example_id="example-1",
        tenant_id="tenant-1",
        source_feedback_id="feedback-1",
        source_event_id=None,
        document_id="document-1",
        run_id="run-1",
        document_type="InvoiceExtraction",
        field_path=path,
        schema_version="4.0.0",
        catalog_version="catalog-1",
        model_version=ModelVersion("model-1"),
        prompt_version=PromptVersion("prompt-1"),
        label_type=ExampleLabelType.CONFIRMED_CORRECT,
        model_value=value,
        reviewed_value=value,
        correction_reason=None,
        vendor_fingerprint=None,
        template_fingerprint=None,
        evidence_reference=ExampleEvidenceReference(document_reference="document-1"),
        reviewer_id="reviewer-1",
        is_reviewed=True,
        is_valid=True,
        created_at=datetime.now(UTC),
        fingerprint="fingerprint-1",
        occurrence_count=1,
        last_seen_at=datetime.now(UTC),
    )


@pytest.mark.parametrize("change", ["none", "relation", "distance", "negative", "damaged"])
def test_alias_context_qualification_preserves_governance_constraints(change):
    from invoice_intelligence.domain.field_semantics import FieldContextAnchor, FieldContextRelation

    anchor = FieldContextAnchor(
        "anchor", "合成区域", "合成区域", FieldContextRelation.SAME_LINE, 20
    )
    negative = replace(
        anchor, anchor_id="negative", text="禁止区域", normalized_text="禁止区域", is_negative=True
    )
    definition = SimpleNamespace(
        aliases=(
            SimpleNamespace(
                eligible_for_binding=True,
                alias_text="合成标签",
                context_anchors=(anchor, negative),
            ),
        )
    )
    observations = [
        dict(text="合成区域", normalized_text="合成区域", relation="same_line", distance=10)
    ]
    if change == "relation":
        observations[0]["relation"] = "following"
    elif change == "distance":
        observations[0]["distance"] = 30
    elif change == "negative":
        observations.append(
            dict(text="禁止区域", normalized_text="禁止区域", relation="same_line", distance=10)
        )
    elif change == "damaged":
        observations[0].pop("relation")
    reasons = alias_context_reasons(definition, "合成标签", observations)
    assert reasons == (
        ()
        if change == "none"
        else (
            "reviewed_source.alias_context_invalid"
            if change == "damaged"
            else "reviewed_source.alias_context_missing",
        )
    )


@pytest.mark.asyncio
async def test_manual_approval_with_human_only_provenance_is_not_a_pattern():
    provider, item, _ = source("invoice_number", "SYNTHETIC-123")
    item = replace(
        item,
        evidence_reference=ExampleEvidenceReference(
            document_reference="document-1",
            evidence_source="human_correction",
        ),
    )
    assert await provider.resolve_pattern(item) is None


def source(path="invoice_number", value="SYNTHETIC-123", ocr=None):
    definitions = PydanticCorrectionScopeResolver(
        vendor_feature_fields=(),
        template_feature_fields=(),
    ).read_field_semantics(
        InvoiceExtraction,
        "4.0.0",
        FieldSemanticCatalogVersion("catalog-1"),
    )
    definition = next(item for item in definitions if item.canonical_field_path == path)
    text = str(value) if ocr is None else ocr
    link = {
        "evidence_id": "evidence-1",
        "document_id": "document-1",
        "observed_label": definition.display_name,
        "association_verified": True,
        "current_value_unique": True,
        "current_value_text": text,
        "current_value_box": [110, 10, 180, 30],
        "binding_decision": {
            "status": "accepted",
            "selected_canonical_field_path": path,
            "schema_version": "4.0.0",
            "catalog_version": "catalog-1",
        },
        "association_candidates": [
            {
                "field_path": path,
                "value_box": [110, 10, 180, 30],
                "value_text": text,
                "relation": "adjacent",
                "source_scope": "scope-1",
            }
        ],
        "context_observations": [{"text": "PRIVATE_CONTEXT_MUST_NOT_LEAK"}],
        "role_support": [path] if path in {"buyer_name", "seller_name", "company_name"} else [],
        "role_conflicts": [],
        "bounding_box": [10, 10, 100, 30],
        "association_reason_codes": ["current_association_verified"],
    }
    result = SimpleNamespace(
        run_id="run-1", document_id="document-1", payload={"field_binding_evidence": [link]}
    )
    queries = SimpleNamespace(get_result=AsyncMock(return_value=result))
    documents = SimpleNamespace(
        get_document=AsyncMock(
            return_value=SimpleNamespace(
                storage_status="available",
                checksum="a" * 64,
            )
        )
    )
    catalog = SimpleNamespace(list_definitions=AsyncMock(return_value=definitions))
    provider = CurrentEvidencePatternSource(
        queries,
        documents,
        catalog,
        output_schema=InvoiceExtraction,
        reviewed_sources=SimpleNamespace(
            effective_payload=AsyncMock(side_effect=lambda example, payload: payload),
            revalidation=AsyncMock(return_value=None),
            source_revision=AsyncMock(return_value=None),
            validate=AsyncMock(
                side_effect=lambda example, evidence, *args, **kwargs: SimpleNamespace(
                    verified=evidence.get("association_verified") is True,
                    artifact_reference=None,
                )
            ),
        ),
    )
    return provider, example(path, value), link


@pytest.mark.asyncio
async def test_pattern_contains_no_values_or_absolute_coordinates():
    provider, reviewed, _ = source()
    pattern = await provider.resolve_pattern(reviewed)
    assert pattern is not None
    text = json.dumps(pattern.payload())
    assert "SYNTHETIC-123" not in text
    assert "PRIVATE_CONTEXT_MUST_NOT_LEAK" not in text
    assert "value_box" not in text and "bounding_box" not in text
    assert pattern_from_index_text("FIELD_PATTERN_V1\n" + text) == pattern
    provider._queries.get_result.assert_awaited_once_with("run-1", "tenant-1")
    provider._documents.get_document.assert_awaited_once_with("document-1", "tenant-1")


@pytest.mark.asyncio
async def test_saved_fractional_ocr_coordinates_are_preserved_and_eligible():
    provider, reviewed, link = source()
    link["bounding_box"] = [10.25, 10.5, 100.75, 30.5]
    link["current_value_box"] = [110.25, 10.5, 180.75, 30.5]
    link["association_candidates"][0]["value_box"] = list(link["current_value_box"])
    before = list(link["current_value_box"])
    pattern = await provider.resolve_pattern(reviewed)
    assert pattern is not None
    assert link["current_value_box"] == before
    assert "bounding_box" not in json.dumps(pattern.payload())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "box",
    [
        [True, 10, 180, 30],
        [110, 10, float("nan"), 30],
        [110, 10, float("inf"), 30],
        [-1, 10, 180, 30],
        [180, 10, 110, 30],
        [110, 30, 180, 30],
        ["110", 10, 180, 30],
    ],
)
async def test_invalid_saved_coordinates_cannot_form_pattern(box):
    provider, reviewed, link = source()
    link["current_value_box"] = box
    link["association_candidates"][0]["value_box"] = box
    assert await provider.resolve_pattern(reviewed) is None


@pytest.mark.asyncio
async def test_approved_name_punctuation_equivalence_keeps_current_source_shape():
    provider, reviewed, _ = source(
        "company_name",
        "Example（North） Ltd",
        ocr="Example(North) Ltd",
    )
    pattern = await provider.resolve_pattern(reviewed)
    assert pattern is not None
    assert pattern.role_support == ("company_name",)
    assert "Example" not in json.dumps(pattern.payload())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "missing_evidence",
        "duplicate_link",
        "unverified",
        "wrong_schema",
        "wrong_catalog",
        "wrong_document",
        "wrong_value",
        "unknown_label",
        "missing_checksum",
        "invalid",
    ],
)
async def test_untraceable_or_legacy_examples_do_not_generate_patterns(failure):
    provider, reviewed, link = source()
    result = provider._queries.get_result.return_value
    if failure == "missing_evidence":
        result.payload = {}
    elif failure == "duplicate_link":
        result.payload["field_binding_evidence"].append(dict(link))
    elif failure == "unverified":
        link["association_verified"] = False
    elif failure in {"wrong_schema", "wrong_catalog"}:
        key = "schema_version" if failure == "wrong_schema" else "catalog_version"
        link["binding_decision"][key] = "incompatible"
    elif failure == "wrong_document":
        result.document_id = "different-document"
    elif failure == "wrong_value":
        link["current_value_text"] = "DIFFERENT"
    elif failure == "unknown_label":
        link["observed_label"] = "采购方式"
    elif failure == "missing_checksum":
        provider._documents.get_document.return_value = None
    else:
        reviewed = replace(
            reviewed,
            is_valid=False,
            invalidated_reason="synthetic",
            invalidated_at=datetime.now(UTC),
        )
    assert await provider.resolve_pattern(reviewed) is None


@pytest.mark.asyncio
async def test_numeric_review_value_is_compared_using_schema_type():
    provider, reviewed, _ = source("invoice_total_tax_amount", 0, "0.00")
    pattern = await provider.resolve_pattern(reviewed)
    assert pattern is not None
    assert pattern.value_shape.value_type == "numeric"


@pytest.mark.parametrize(
    "path,value",
    [
        ("invoice_unique_code", "UNIQUE-42"),
        ("batch_code", "BATCH-42"),
        ("po_number", "4500000042"),
        ("invoice_number", "1234567890"),
        ("buyer_name", "独立主体"),
        ("currency", "人民币"),
    ],
)
@pytest.mark.asyncio
async def test_sample_specific_formats_are_not_global_requirements(path, value):
    provider, reviewed, _ = source(path, value)
    assert await provider.resolve_pattern(reviewed) is not None


def test_unknown_shape_is_neutral_and_legacy_index_is_unverified():
    assert shape_similarity(extract_value_shape(None), extract_value_shape("123")) == 0.5
    assert pattern_from_index_text("LEGACY\nmodel_value=private") is None
    assert pattern_from_index_text("FIELD_PATTERN_V1\n{}") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
async def test_schema_copy_pattern_uses_original_event_and_separate_admission(approved):
    provider, original, link = source("is_seal", "SYNTHETIC")
    target = replace(
        original,
        example_id="schema5-target",
        schema_version="5.0.0",
        catalog_version="field-semantics-base-v5",
    )
    provider._schema_copies = SimpleNamespace(
        schema_copy_source=AsyncMock(return_value=original),
        schema_copy_checksum=AsyncMock(return_value="b" * 64),
    )
    provider._reviewed_sources = SimpleNamespace(
        effective_payload=AsyncMock(side_effect=lambda example, payload: payload),
        revalidation=AsyncMock(return_value=None),
        schema_copy_eligible=AsyncMock(return_value=approved),
        source_revision=AsyncMock(return_value=None),
        validate=AsyncMock(return_value=SimpleNamespace(verified=True, artifact_reference=None)),
    )
    provider._catalog.list_definitions.return_value = tuple(
        replace(
            d,
            schema_version="5.0.0",
            catalog_version=FieldSemanticCatalogVersion(target.catalog_version),
        )
        for d in provider._catalog.list_definitions.return_value
    )
    pattern = await provider.resolve_pattern(target)
    if not approved:
        assert pattern is None
        provider._reviewed_sources.validate.assert_not_awaited()
    else:
        assert pattern.schema_version == "5.0.0"
        assert pattern.source_run_id == original.run_id
        assert "schema-copy-v1:example-1" in pattern.source_evidence_ids
        provider._reviewed_sources.validate.assert_awaited_once()
        assert link["binding_decision"]["schema_version"] == "4.0.0"


@pytest.mark.asyncio
async def test_schema_copy_unverified_association_still_requires_independent_review():
    provider, original, link = source("is_seal", "SYNTHETIC")
    link["association_verified"] = False
    target = replace(
        original,
        example_id="schema5-target",
        schema_version="5.0.0",
        catalog_version="field-semantics-base-v5",
    )
    provider._schema_copies = SimpleNamespace(
        schema_copy_source=AsyncMock(return_value=original),
        schema_copy_checksum=AsyncMock(return_value="b" * 64),
    )
    provider._reviewed_sources = SimpleNamespace(
        effective_payload=AsyncMock(side_effect=lambda example, payload: payload),
        revalidation=AsyncMock(return_value=None),
        schema_copy_eligible=AsyncMock(return_value=True),
        source_revision=AsyncMock(return_value=None),
        validate=AsyncMock(return_value=SimpleNamespace(verified=False, artifact_reference=None)),
    )
    provider._catalog.list_definitions.return_value = tuple(
        replace(
            d,
            schema_version="5.0.0",
            catalog_version=FieldSemanticCatalogVersion(target.catalog_version),
        )
        for d in provider._catalog.list_definitions.return_value
    )
    assert await provider.resolve_pattern(target) is None
    assert provider._reviewed_sources.validate.await_args.args[0] == original


@pytest.mark.asyncio
async def test_preparation_catalog_is_fixed_without_claiming_a_sealed_index():
    provider, reviewed, link = source("is_seal", "SYNTHETIC")
    original_definitions = provider._catalog.list_definitions.return_value
    newer_definitions = tuple(
        replace(d, catalog_version=FieldSemanticCatalogVersion("revised"))
        for d in original_definitions
    )
    provider._catalog.list_definitions.side_effect = (original_definitions, newer_definitions)
    pattern = await provider.resolve_pattern(reviewed, validation_catalog_version="revised")
    assert pattern is not None
    assert pattern.catalog_version == reviewed.catalog_version
    assert pattern.index_manifest_checksum is None and pattern.validation_catalog_version is None
    assert link["binding_decision"]["catalog_version"] == reviewed.catalog_version
    assert (
        provider._catalog.list_definitions.await_args.kwargs["catalog_version"].value == "revised"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "missing_label_box",
        "invalid_value_box",
        "role_conflict",
        "missing_role",
        "malformed_roles",
        "truncated",
    ],
)
async def test_unverified_current_geometry_and_roles_cannot_become_patterns(failure):
    provider, reviewed, link = source("buyer_name", "独立主体")
    if failure == "missing_label_box":
        link.pop("bounding_box")
    elif failure == "invalid_value_box":
        link["current_value_box"] = [110, 10, 110, 30]
    elif failure == "role_conflict":
        link["role_conflicts"] = ["seller_name"]
    elif failure == "missing_role":
        link["role_support"] = []
    elif failure == "malformed_roles":
        link["role_support"] = "buyer_name"
    else:
        link["association_reason_codes"] = ["ocr_comparison.association_candidates_truncated"]
    assert await provider.resolve_pattern(reviewed) is None
