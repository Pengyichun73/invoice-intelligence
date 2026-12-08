import copy

import pytest
from test_field_patterns import source

from invoice_intelligence.application.services.source_evidence_resolution import (
    approved_source_label,
    reviewed_value_matches,
    saved_semantic_context,
    select_saved_source,
    source_diagnostics,
)


@pytest.mark.parametrize("failure", [None, "unapproved", "unverified", "scope", "box"])
def test_qualified_label_requires_approved_full_path_and_real_scope(failure):
    _, _, link = source("seller_name", "Synthetic")
    link["observed_label"] = "Name"
    link["semantic_context"] = {
        "version": "semantic_context_v1",
        "components": [
            {
                "reference_id": "parent",
                "text": "Seller",
                "kind": "region_title",
                "bounding_box": [10, 1, 100, 9],
                "source_scope": "scope-1",
                "verified": True,
            },
            {
                "reference_id": "label",
                "text": "Name",
                "kind": "label",
                "bounding_box": link["bounding_box"],
                "source_scope": "scope-1",
                "verified": True,
                "parent_reference": "parent",
            },
        ],
    }
    labels = {"Seller／Name"}
    if failure == "unapproved":
        labels = {"Buyer Name"}
    elif failure == "unverified":
        link["semantic_context"]["components"][1]["verified"] = False
    elif failure == "scope":
        link["association_candidates"][0]["source_scope"] = "elsewhere"
    elif failure == "box":
        link["bounding_box"] = [1, 1, 2, 2]
    from invoice_intelligence.domain.field_semantics import compact_field_label

    assert (approved_source_label(link, {compact_field_label(v) for v in labels}) is not None) is (
        failure is None
    )


def test_label_only_observation_does_not_displace_unique_complete_source():
    _, example, link = source()
    incomplete = {
        **copy.deepcopy(link),
        "evidence_id": "label-only",
        "current_value_text": None,
        "current_value_box": None,
        "association_candidates": [],
    }
    for links in ([incomplete, link], [link, incomplete]):
        assert select_saved_source(example, links).link is link


@pytest.mark.parametrize("value", ["SYNTHETIC-123", "OTHER"])
def test_same_value_different_boxes_and_conflicting_values_remain_ambiguous(value):
    _, example, link = source()
    other = {
        **copy.deepcopy(link),
        "evidence_id": "other",
        "current_value_text": value,
        "current_value_box": [200, 10, 240, 30],
    }
    result = select_saved_source(example, [link, other])
    assert result.link is None
    assert result.reason_codes == ("source.multiple_value_claims",)


@pytest.mark.parametrize(
    "path, expected, observed, matches",
    [
        ("invoice_date", "2026-08-10", "2026/08/10 08:45:00", True),
        ("invoice_total_amount", "100.00", "100", True),
        ("seller_name", "Example（North）", "Example(North)", True),
        ("buyer_name", "Example North", "ExampleNorth", False),
        ("invoice_number", "00123", "123", False),
        ("invoice_number", "ABC", "abc", False),
    ],
)
def test_existing_comparison_contracts_preserve_meaning(path, expected, observed, matches):
    _, example, _ = source(path, expected)
    assert reviewed_value_matches(example, observed) is matches


def test_diagnostics_do_not_contain_business_values_and_do_not_mutate_source():
    _, example, link = source()
    before = copy.deepcopy(link)
    selected = select_saved_source(example, [link])
    report = source_diagnostics(
        example, selected, ("source.pattern_unverified", "reviewed_source.label_not_approved")
    )
    assert "SYNTHETIC-123" not in str(report)
    assert report["next_actions"] == ["review_label_governance"]
    assert report["primary_blocker"] == "reviewed_source.label_not_approved"
    assert link == before


@pytest.mark.asyncio
async def test_pattern_resolver_uses_same_unique_source_as_diagnostics():
    provider, example, link = source()
    incomplete = {
        **copy.deepcopy(link),
        "evidence_id": "label-only",
        "current_value_text": None,
        "current_value_box": None,
        "association_candidates": [],
    }
    provider._queries.get_result.return_value.payload["field_binding_evidence"] = [incomplete, link]
    assert await provider.resolve_pattern(example) is not None
    assert select_saved_source(example, [incomplete, link]).link is link


def test_search_and_unverified_candidates_do_not_replace_unique_accepted_claim():
    _, example, link = source()
    search = {**copy.deepcopy(link), "evidence_id": "search"}
    search["binding_decision"]["selected_canonical_field_path"] = "po_number"
    unverified = {**copy.deepcopy(link), "evidence_id": "unverified"}
    unverified["binding_decision"]["status"] = "review_required"
    selection = select_saved_source(example, [search, unverified, link])
    assert selection.link is link
    assert len(selection.observations) == 3
    assert not selection.reason_codes


def test_semantic_display_uses_unique_saved_candidate_context_not_canonical_name():
    context = {
        "version": "semantic_context_v1",
        "components": [
            {
                "reference_id": "parent",
                "text": "Buyer",
                "kind": "region_title",
                "bounding_box": [1, 1, 20, 10],
                "source_scope": "scope",
                "verified": True,
            },
            {
                "reference_id": "label",
                "text": "Name",
                "kind": "label",
                "bounding_box": [1, 20, 20, 30],
                "source_scope": "scope",
                "verified": True,
                "parent_reference": "parent",
            },
        ],
    }
    link = {
        "observed_label": "Name",
        "association_candidates": [
            {"field_path": "buyer_name", "semantic_context": context},
            {"field_path": "seller_name", "semantic_context": {**context, "components": []}},
        ],
    }
    before = copy.deepcopy(link)
    assert saved_semantic_context(link, "buyer_name")["display_label"] == "Buyer／Name"
    assert link == before
    link["association_candidates"].append(
        {
            "field_path": "buyer_name",
            "semantic_context": {
                **context,
                "components": [
                    {**context["components"][0], "text": "Other"},
                    context["components"][1],
                ],
            },
        }
    )
    assert saved_semantic_context(link, "buyer_name") is None
