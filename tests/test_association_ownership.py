"""区分搜索候选、结构关联与已经接受的字段归属。"""

from dataclasses import replace

import pytest

from invoice_intelligence.application.services.field_association_contract import (
    accepted_box_owners,
    competition_candidates,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldSemanticBindingService,
)
from invoice_intelligence.domain.field_semantics import (
    FieldBindingStatus,
    FieldContextAnchor,
    FieldContextObservation,
    FieldContextRelation,
)
from invoice_intelligence.domain.temporal import parse_current_date
from tests.test_approved_alias_binding import with_alias
from tests.test_pattern_requalification import setup_binding


@pytest.mark.parametrize("text,expected", [
    ("2024年06月15日14:23:17", "2024-06-15"),
    ("2024年06月15日 14:23:17", "2024-06-15"),
    ("2024-06-15T14:23:17", "2024-06-15"),
    ("2024-06-1514:23:17", None),
    ("2024年02月30日14:23:17", None),
])
def test_explicit_chinese_day_boundary_does_not_require_ocr_space(text, expected):
    parsed = parse_current_date(text)
    assert (parsed.isoformat() if parsed else None) == expected


@pytest.mark.parametrize("damage", [None, "region", "structure", "legacy_scores"])
def test_measured_structure_contributes_without_inventing_legacy_scores(damage):
    _, link, definitions, _ = setup_binding()
    definition = next(d for d in definitions if d.canonical_field_path == "invoice_number")
    candidate = replace(link.association_candidates[0], geometry_score=0.94,
                        structure_score=0.9, region_score=0.95)
    link = replace(link, association_candidates=(candidate,), local_region_verified=True,
                   local_region_box=(0, 0, 150, 30), local_region_anchor_ids=("row",))
    if damage == "region":
        link = replace(link, local_region_verified=False)
    elif damage == "structure":
        link = replace(link, association_verified=False)
    elif damage == "legacy_scores":
        link = replace(link, association_candidates=(replace(candidate, structure_score=0),))
    context = FieldSemanticBindingService._context_assessment(definition, link, ())
    assert context.context_score == (0.9 if damage is None else 0.5)
    assert context.position_score == (0.9 if damage is None else 0.5)


@pytest.mark.parametrize("negative", [False, True])
def test_measured_structure_cannot_replace_alias_requirements_or_negative_context(negative):
    _, link, definitions, _ = setup_binding()
    definition = next(d for d in definitions if d.canonical_field_path == "invoice_number")
    anchor = FieldContextAnchor(
        "constraint", "restricted", "restricted", FieldContextRelation.SAME_LINE,
        is_negative=negative,
    )
    definition = with_alias(definition, "synthetic-label")
    alias = replace(definition.aliases[0], context_anchors=(anchor,))
    definition = replace(definition, aliases=(alias,), context_anchors=(anchor,))
    candidate = replace(link.association_candidates[0], geometry_score=1,
                        structure_score=1, region_score=1)
    link = replace(
        link, association_candidates=(candidate,), local_region_verified=True,
        local_region_box=(0, 0, 150, 30), local_region_anchor_ids=("row",),
        context_observations=(FieldContextObservation(
            "restricted", "restricted", FieldContextRelation.SAME_LINE, 0,
        ),) if negative else (),
    )
    context = FieldSemanticBindingService._context_assessment(definition, link, (alias.alias_id,))
    assert context.negative_anchor_matched if negative else context.required_alias_context_missing
    assert context.context_score < 1


@pytest.mark.parametrize("accepted", [False, True])
def test_search_candidate_cannot_claim_box(accepted):
    _, link, _, _ = setup_binding()
    original = link.association_candidates[0]
    link = replace(link, association_candidates=(
        original, replace(original, field_path="po_number"),
    ), binding_decision=replace(
        link.binding_decision,
        status=FieldBindingStatus.ACCEPTED if accepted else FieldBindingStatus.REVIEW_REQUIRED,
        selected_canonical_field_path="invoice_number" if accepted else None,
        requires_review=not accepted,
    ))
    assert accepted_box_owners(
        (link,), page_number=link.page_number,
        source_scope=original.source_scope, value_box=original.value_box,
    ) == (("invoice_number",) if accepted else ())
    assert len(competition_candidates(link)) == 2


@pytest.mark.parametrize("damage", [None, "region", "structure", "role", "marker"])
def test_verified_role_excludes_incompatible_field_only_with_complete_evidence(damage):
    _, link, _, _ = setup_binding()
    original = replace(link.association_candidates[0], field_path="buyer_name")
    link = replace(
        link, role_support=("buyer_name",), local_region_verified=True,
        local_region_box=(0, 0, 150, 30), local_region_anchor_ids=("role-title",),
        association_reason_codes=("current_schema_semantic_label:buyer_name",),
        association_candidates=(original, replace(original, field_path="po_number")),
    )
    if damage == "region":
        link = replace(link, local_region_verified=False)
    elif damage == "structure":
        link = replace(link, association_verified=False)
    elif damage == "role":
        link = replace(link, role_conflicts=("seller_name",), association_verified=False)
    elif damage == "marker":
        link = replace(link, association_reason_codes=())
    assert len(competition_candidates(link)) == (1 if damage is None else 2)


@pytest.mark.parametrize("damage", [None, "page", "scope", "structure", "role"])
def test_real_accepted_ownership_requires_same_scope_and_structure(damage):
    _, link, _, _ = setup_binding()
    original = link.association_candidates[0]
    link = replace(link, binding_decision=replace(
        link.binding_decision, status=FieldBindingStatus.ACCEPTED,
        selected_canonical_field_path=original.field_path,
        requires_review=False,
    ))
    if damage == "structure":
        link = replace(link, association_verified=False)
    elif damage == "role":
        link = replace(link, role_conflicts=("seller_name",), association_verified=False)
    assert accepted_box_owners(
        (link,), page_number=2 if damage == "page" else 1,
        source_scope="other" if damage == "scope" else original.source_scope,
        value_box=original.value_box,
    ) == ((original.field_path,) if damage is None else ())
