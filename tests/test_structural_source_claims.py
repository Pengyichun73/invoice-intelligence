import copy
from types import SimpleNamespace

import pytest
from test_field_patterns import source
from test_reviewed_source_validation import observation

from invoice_intelligence.application.services.current_layout import scope
from invoice_intelligence.application.services.field_alias_learning import FieldAliasLearningService
from invoice_intelligence.application.services.reviewed_source_validation import (
    verify_current_structure,
)
from invoice_intelligence.application.services.source_evidence_resolution import (
    normalized_source_value,
    select_saved_source,
    trace_source_conflicts,
)
from invoice_intelligence.domain.field_semantics import (
    FieldContextObservation,
    FieldContextRelation,
)


def claim():
    _, example, link = source()
    link.update(page_number=1, current_value_source="ocr:scope-1")
    return example, link


@pytest.mark.parametrize("left,right", [("100.00", "100"), ("0.00", "0"), ("1,234.50", "1234.5")])
def test_amount_claim_checksums_follow_decimal_equality(left, right):
    assert normalized_source_value("invoice_total_amount", left) == normalized_source_value(
        "invoice_total_amount", right
    )


def test_single_search_candidate_never_becomes_selected_source():
    example, link = claim()
    link["binding_decision"]["selected_canonical_field_path"] = None
    link["candidate_field_paths"] = [example.field_path]
    selected = select_saved_source(example, [link])
    assert selected.link is None
    assert selected.observations == (link,)
    assert selected.reason_codes == ("source.target_binding_missing",)


def test_same_scoped_claim_merges_with_all_original_references_without_mutation():
    example, link = claim()
    duplicate = {**copy.deepcopy(link), "evidence_id": "duplicate"}
    before = copy.deepcopy([link, duplicate])
    selected = select_saved_source(example, [link, duplicate])
    assert selected.link is duplicate
    assert set(selected.duplicate_evidence_ids) == {"duplicate", "evidence-1"}
    assert [link, duplicate] == before


@pytest.mark.parametrize("change", ["page", "scope", "label", "box", "value", "duplicate_id"])
def test_independent_claims_cannot_be_discarded(change):
    example, link = claim()
    duplicate = {**copy.deepcopy(link), "evidence_id": "duplicate"}
    if change == "page":
        duplicate["page_number"] = 2
    elif change == "scope":
        duplicate["association_candidates"][0]["source_scope"] = "other"
    elif change == "label":
        duplicate["bounding_box"] = [1, 1, 2, 2]
    elif change == "box":
        duplicate["current_value_box"] = [200, 1, 240, 20]
    elif change == "value":
        duplicate["current_value_text"] = "OTHER"
    else:
        duplicate["evidence_id"] = link["evidence_id"]
    assert select_saved_source(example, [link, duplicate]).link is None


@pytest.mark.parametrize(
    "case,expected",
    [
        ("equal", ()),
        ("different", ("reviewed_source.source_conflict",)),
        ("missing", ("reviewed_source.source_conflict_unresolved",)),
    ],
)
def test_old_conflict_requires_traceable_named_claims(case, expected):
    example, link = claim()
    original = {
        "ocr_comparisons": [
            {
                "canonical_field_path": example.field_path,
                "outcome": "conflicting",
                "conflicting_sources": ["scope-1", "visual"],
            }
        ],
        "field_binding_evidence": [link] if case != "missing" else [],
        "field_evidence": [
            {
                "field_path": example.field_path,
                "source": "visual",
                "readability": "readable",
                "ambiguous": False,
                "candidate_values": ["OTHER" if case == "different" else "SYNTHETIC-123"],
            }
        ],
    }
    before = copy.deepcopy(original)
    reasons, diagnostics = trace_source_conflicts(original, original, example.field_path)
    assert reasons == expected
    assert "SYNTHETIC-123" not in str(diagnostics)
    assert original == before


def test_wide_table_structure_is_not_limited_by_pixel_distance():
    current = (
        observation("字段名称", (10, 10, 100, 30)),
        observation("样例", (900, 10, 970, 30)),
        observation("发票号", (10, 50, 100, 70)),
        observation("00123", (900, 50, 970, 70)),
        observation("批次号", (10, 90, 100, 110)),
        observation("B-1", (900, 90, 970, 110)),
    )
    link = {
        "observed_label": "发票号",
        "page_number": 1,
        "bounding_box": [10, 50, 100, 70],
        "current_value_box": [900, 50, 970, 70],
        "current_value_text": "00123",
        "association_candidates": [
            {
                "field_path": "invoice_number",
                "value_box": [900, 50, 970, 70],
                "value_text": "00123",
                "source_scope": scope(current[0]),
                "relation": "adjacent",
            }
        ],
    }
    assert (
        verify_current_structure(link, current, "invoice_number", lambda value: value == "00123")
        == ()
    )
    assert (
        verify_current_structure(link, current, "invoice_number", lambda value: value == "123")
        != ()
    )


def test_candidate_anchors_exclude_values_and_unverified_neighbors():
    service = FieldAliasLearningService.__new__(FieldAliasLearningService)
    evidence = SimpleNamespace(
        semantic_context=SimpleNamespace(
            reason_codes=(),
            components=(
                SimpleNamespace(
                    verified=True,
                    source_scope="scope",
                    kind="column_header",
                    bounding_box=(10, 1, 100, 9),
                    text="样例",
                ),
                SimpleNamespace(
                    verified=False,
                    source_scope="scope",
                    kind="region_title",
                    bounding_box=(10, 2, 100, 10),
                    text="邻行",
                ),
            ),
        ),
        association_candidates=(SimpleNamespace(source_scope="scope"),),
        bounding_box=(10, 10, 100, 30),
        normalized_label="采购方式",
        current_value_text="VALUE",
        context_observations=tuple(
            FieldContextObservation(text, text, FieldContextRelation.SAME_LINE, 45)
            for text in ("样例", "VALUE", "邻行")
        ),
    )
    anchors = service._candidate_anchors("candidate", evidence)
    assert [anchor.text for anchor in anchors] == ["样例"]
    assert anchors[0].max_distance is None
