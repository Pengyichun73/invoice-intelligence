import copy
import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_field_patterns import source

from invoice_intelligence.application.services.current_layout import reference, scope
from invoice_intelligence.application.services.reviewed_source_validation import (
    ReviewedSourceValidationService,
    verify_current_structure,
)
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.extraction import RawOCRObservation
from invoice_intelligence.domain.field_semantics import FieldBindingReviewDecision
from invoice_intelligence.domain.workflow import (
    FieldReviewDecision,
    HumanCorrection,
    HumanReviewAction,
)


@pytest.mark.parametrize(
    "field,label", [("invoice_total_amount", "金额"), ("invoice_total_tax_amount", "税额")]
)
def test_currency_table_header_uses_real_fragment_and_rejects_forged_reference(field, label):
    from dataclasses import asdict

    from invoice_intelligence.application.services.current_layout import (
        compose_semantic_context,
        key_value_row,
    )

    anchor = observation(label + "（CNY）:", (10, 10, 100, 30))
    value = observation("120.00", (110, 10, 180, 30))
    peer = observation("批次号:", (10, 40, 100, 60))
    peer_value = observation("SYNTHETIC", (110, 40, 180, 60))
    raw = (anchor, value, peer, peer_value)
    row = key_value_row(anchor, raw)
    assert row is not None
    context = compose_semantic_context(anchor, value, raw, region=row.region, region_verified=True)
    serialized = json.loads(json.dumps(asdict(context)))
    for component in serialized["components"]:
        if component["text"] == label:
            component["kind"] = "column_header"
    link = {
        "observed_label": label,
        "page_number": 1,
        "bounding_box": list(anchor.bounding_box),
        "current_value_box": list(value.bounding_box),
        "current_value_text": "120.00",
        "association_candidates": [
            {
                "field_path": field,
                "source_scope": scope(anchor),
                "value_box": list(value.bounding_box),
                "value_text": "120.00",
                "relation": "adjacent",
            }
        ],
        "semantic_context": serialized,
    }
    assert verify_current_structure(link, raw, field, lambda text: text == "120.00") == ()
    next(c for c in serialized["components"] if c["text"] == label)["ocr_reference"] = "forged"
    assert verify_current_structure(link, raw, field, lambda text: text == "120.00") == (
        "reviewed_source.label_reference_missing",
    )


def observation(text, box, page=1, subinvoice="sub-a"):
    return RawOCRObservation("ocr", "stub", "1", "1", page, text, text, box, 0.9, subinvoice)


def fixture():
    provider, example, link = source()
    label = link["observed_label"]
    observations = (
        observation(label + ":", (10, 10, 100, 30)),
        observation("SYNTHETIC-123", (110, 10, 180, 30)),
        observation("批次号:", (10, 40, 100, 60)),
        observation("TEST-BATCH", (110, 40, 180, 60)),
    )
    link.update(page_number=1, association_verified=False, human_association_confirmed=True)
    link["association_candidates"][0]["source_scope"] = scope(observations[0])
    before = copy.deepcopy(link)
    before["human_association_confirmed"] = False
    snapshot = {
        "invoice": {example.field_path: "SYNTHETIC-123"},
        "field_binding_evidence": [before],
        "field_evidence": [
            {
                "field_path": example.field_path,
                "source": "visual",
                "candidate_values": ["SYNTHETIC-123"],
                "readability": "readable",
                "ambiguous": False,
            }
        ],
    }
    review = HumanCorrection(
        None,
        (FieldReviewDecision(example.field_path, HumanReviewAction.CONFIRM_CORRECT, None, None),),
        example.reviewer_id,
        example.document_type,
        (
            FieldBindingReviewDecision(
                "evidence-1", example.field_path, "synthetic review", selected_association_index=0
            ),
        ),
    )
    recovery = SimpleNamespace(
        tenant_id=example.tenant_id,
        identity=SimpleNamespace(run_id=example.run_id),
        document=SimpleNamespace(document_id=example.document_id, checksum="a" * 64),
        recovery_id="review-1",
        example_ids=(example.example_id,),
        review=review,
        correction_events=(),
        original_result_payload=snapshot,
        reviewed_result_payload={},
        created_at=datetime.now(UTC),
    )
    admission = SimpleNamespace(
        tenant_id=example.tenant_id,
        example_id=example.example_id,
        status=MemoryAdmissionStatus.APPROVED,
        revision=2,
        current_decision_id="admission-2",
    )
    artifacts = SimpleNamespace(
        load_latest_source_evidence_revision=AsyncMock(return_value=None),
        load_saved_ocr=AsyncMock(
            return_value=(observations, ({"object_id": "ocr-object", "checksum": "b" * 64},))
        ),
        store_reviewed_source_validation=AsyncMock(
            return_value={"object_id": "validation", "checksum": "c" * 64}
        ),
    )
    provider._queries.get_run = AsyncMock(
        return_value=SimpleNamespace(
            identity=SimpleNamespace(document_id=example.document_id),
            status=SimpleNamespace(value="completed"),
        )
    )
    validator = ReviewedSourceValidationService(
        provider._queries,
        SimpleNamespace(list_run_review_recoveries=AsyncMock(return_value=(recovery,))),
        SimpleNamespace(get=AsyncMock(return_value=admission)),
        artifacts,
    )
    provider._reviewed_sources = validator
    return provider, example, link, recovery, admission, artifacts, validator


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "gate", "association", "multiple", "value", "binding"])
async def test_complete_current_binding_does_not_inherit_or_get_blocked_by_old_revision(change):
    _, example, link, _, _, artifacts, validator = fixture()
    revision = dict(version="source_evidence_revision_v2", validation_catalog_version="old-catalog")
    artifacts.load_latest_source_evidence_revision.return_value = revision
    current = copy.deepcopy(link)
    current.update(association_verified=True, human_association_confirmed=False)
    current["binding_decision"]["catalog_version"] = "current-catalog"
    links = [current]
    if change == "association":
        current["association_verified"] = False
    elif change == "multiple":
        links.append(copy.deepcopy(current))
    elif change == "value":
        current["current_value_text"] = "SYNTHETIC-OTHER"
    elif change == "binding":
        current["binding_decision"]["status"] = "review_required"
    saved = dict(
        scope=dict(catalog_version="current-catalog"),
        final_field_gate=dict(passed=change != "gate"),
        result=dict(field_binding_evidence=links),
    )
    validator.attach_revalidation_loader(AsyncMock(return_value=saved))
    result = await validator.source_revision(example)
    assert result is (None if change == "none" else revision)
    assert revision == dict(
        version="source_evidence_revision_v2", validation_catalog_version="old-catalog"
    )


def test_amount_fragment_anchor_reuses_saved_uppercase_lowercase_structure():
    observations = (
        observation("价税合计（大写）", (10, 10, 100, 30)),
        observation("壹佰贰拾叁元整", (110, 10, 240, 30)),
        observation("（小写）", (250, 10, 290, 30)),
        observation("123.00", (300, 10, 360, 30)),
    )
    link = {
        "observed_label": "价税合计",
        "page_number": 1,
        "bounding_box": [10, 10, 100, 30],
        "current_value_box": [300, 10, 360, 30],
        "current_value_text": "123.00",
        "association_candidates": [
            {
                "field_path": "invoice_total_tax_price",
                "value_box": [300, 10, 360, 30],
                "value_text": "123.00",
                "source_scope": scope(observations[0]),
                "relation": "adjacent",
            }
        ],
        "semantic_context": {
            "version": "semantic_context_v1",
            "reason_codes": [],
            "components": [
                {
                    "reference_id": reference(observations[0]) + ":0:4",
                    "text": "价税合计",
                    "kind": "label",
                    "bounding_box": [10, 10, 100, 30],
                    "source_scope": scope(observations[0]),
                    "verified": True,
                    "ocr_reference": reference(observations[0]),
                    "text_span": [0, 4],
                }
            ],
        },
    }
    assert (
        verify_current_structure(
            link, observations, "invoice_total_tax_price", lambda v: v == "123.00"
        )
        == ()
    )
    link["semantic_context"]["components"][0]["ocr_reference"] = "forged"
    assert verify_current_structure(
        link, observations, "invoice_total_tax_price", lambda v: v == "123.00"
    ) == ("reviewed_source.label_reference_missing",)


@pytest.mark.asyncio
async def test_reviewed_source_generates_value_blind_pattern_without_changing_machine_flag():
    provider, example, link, _, _, artifacts, _ = fixture()
    pattern = await provider.resolve_pattern(example)
    assert pattern is not None
    assert link["association_verified"] is False
    assert pattern.source_evidence_ids[-1] == "reviewed-source-v1:" + "c" * 64
    payload = artifacts.store_reviewed_source_validation.await_args.args[-1]
    assert payload["verified"] is True
    assert "SYNTHETIC-123" not in str(payload)
    assert "value_box" not in str(pattern.payload())


@pytest.mark.asyncio
async def test_search_candidate_of_another_accepted_field_is_not_a_shared_value_claim():
    _, example, link, _, _, _, validator = fixture()
    other = copy.deepcopy(link)
    other.update(
        evidence_id="other", current_value_box=[110, 40, 180, 60], current_value_text="TEST-BATCH"
    )
    other["binding_decision"]["selected_canonical_field_path"] = "batch_code"
    other["association_candidates"][0]["field_path"] = "batch_code"
    result = await validator.validate(
        example,
        link,
        [link, other],
        "a" * 64,
        {link["observed_label"]},
        lambda value: value == "SYNTHETIC-123",
        persist=False,
    )
    assert "reviewed_source.shared_value_box" not in result.reason_codes


@pytest.mark.asyncio
async def test_deterministic_binding_does_not_require_human_box_selection():
    provider, example, link, recovery, _, artifacts, _ = fixture()
    link["association_verified"] = True
    recovery.original_result_payload["field_binding_evidence"] = [copy.deepcopy(link)]
    provider._reviewed_sources._final_gate = lambda payload, path: True
    recovery.review = replace(recovery.review, field_bindings=())
    pattern = await provider.resolve_pattern(example)
    assert pattern is not None
    payload = artifacts.store_reviewed_source_validation.await_args.args[-1]
    assert payload["source_qualification"] == "automatic_deterministic_binding"
    assert "reviewed_source.explicit_box_review_missing" not in payload["reason_codes"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing_gate", "failed_gate", "snapshot"])
async def test_automatic_source_requires_original_binding_and_final_gate(failure):
    provider, example, link, recovery, _, _, validator = fixture()
    link["association_verified"] = True
    recovery.original_result_payload["field_binding_evidence"] = [copy.deepcopy(link)]
    recovery.review = replace(recovery.review, field_bindings=())
    validator._final_gate = (
        None if failure == "missing_gate" else lambda payload, path: failure != "failed_gate"
    )
    if failure == "snapshot":
        recovery.original_result_payload["field_binding_evidence"][0]["current_value_unique"] = (
            False
        )
    assert await provider.resolve_pattern(example) is None


@pytest.mark.asyncio
async def test_search_candidates_do_not_create_a_shared_value_claim():
    _, example, link, _, _, _, validator = fixture()
    search = copy.deepcopy(link)
    search["evidence_id"] = "search-only"
    search["binding_decision"]["status"] = "review_required"
    search["binding_decision"]["selected_canonical_field_path"] = None
    search["association_candidates"][0]["field_path"] = "batch_code"
    result = await validator.validate(
        example,
        link,
        [link, search],
        "a" * 64,
        {link["observed_label"]},
        lambda value: value == example.reviewed_value,
        persist=False,
    )
    assert result.verified


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,reason",
    [
        ("no_action", "explicit_value_review_missing"),
        ("no_selection", "explicit_box_review_missing"),
        ("missing_box", "value_reference_missing"),
        ("unknown_label", "label_not_approved"),
        ("shared", "shared_value_box"),
        ("conflict", "source_conflict_unresolved"),
        ("visual_missing", "visual_evidence_missing"),
        ("wrong_visual", "visual_conflict_or_unreadable"),
        ("no_structure", "structure_unverified"),
        ("null", "null_value"),
        ("wrong_page", "label_reference_missing"),
        ("role", "role_conflict"),
    ],
)
async def test_review_and_approval_do_not_override_missing_or_conflicting_evidence(failure, reason):
    from dataclasses import replace

    _, example, link, recovery, _, artifacts, validator = fixture()
    all_links = [link]
    approved = {link["observed_label"]}
    if failure == "no_action":
        recovery.review = replace(recovery.review, fields=())
    elif failure == "no_selection":
        recovery.review = replace(recovery.review, field_bindings=())
    elif failure == "missing_box":
        observations, refs = artifacts.load_saved_ocr.return_value
        artifacts.load_saved_ocr.return_value = ((observations[0], *observations[2:]), refs)
    elif failure == "unknown_label":
        approved.clear()
    elif failure == "shared":
        competing = copy.deepcopy(link)
        competing["evidence_id"] = "other"
        competing["association_candidates"][0]["field_path"] = "batch_code"
        competing["binding_decision"]["selected_canonical_field_path"] = "batch_code"
        all_links.append(competing)
    elif failure == "conflict":
        recovery.original_result_payload["ocr_comparisons"] = [
            {
                "canonical_field_path": example.field_path,
                "conflicting_sources": ["ocr"],
            }
        ]
    elif failure == "visual_missing":
        recovery.original_result_payload["field_evidence"] = []
    elif failure == "wrong_visual":
        recovery.original_result_payload["field_evidence"][0]["candidate_values"] = ["OTHER"]
    elif failure == "no_structure":
        observations, refs = artifacts.load_saved_ocr.return_value
        artifacts.load_saved_ocr.return_value = (observations[:2], refs)
    elif failure == "null":
        example = replace(example, reviewed_value=None, model_value=None)
    elif failure == "wrong_page":
        link["page_number"] = 2
    elif failure == "role":
        link["role_conflicts"] = ["buyer_name"]
    result = await validator.validate(
        example,
        link,
        all_links,
        "a" * 64,
        approved,
        lambda v: v == "SYNTHETIC-123",
    )
    assert not result.verified
    assert "reviewed_source." + reason in result.reason_codes


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["tenant", "checksum", "unapproved", "missing_review"])
async def test_source_scope_and_current_admission_are_rechecked(failure):
    _, example, link, recovery, admission, artifacts, validator = fixture()
    if failure == "tenant":
        recovery.tenant_id = "other-tenant"
    elif failure == "checksum":
        recovery.document.checksum = "d" * 64
    elif failure == "unapproved":
        admission.status = MemoryAdmissionStatus.SUSPENDED
    else:
        recovery.example_ids = ()
    result = await validator.validate(
        example, link, [link], "a" * 64, {link["observed_label"]}, lambda v: v == "SYNTHETIC-123"
    )
    assert not result.verified
    artifacts.store_reviewed_source_validation.assert_not_awaited()


def test_cross_subinvoice_and_competing_values_cannot_supply_structure():
    _, _, link, _, _, artifacts, _ = fixture()
    observations, _ = artifacts.load_saved_ocr.return_value
    foreign = observation("SYNTHETIC-123", (110, 10, 180, 30), subinvoice="sub-b")
    assert verify_current_structure(
        link,
        (observations[0], foreign, *observations[2:]),
        "invoice_number",
        lambda v: v == "SYNTHETIC-123",
    )
    extra = observation("OTHER", (110, 12, 180, 32))
    assert verify_current_structure(
        link, (*observations, extra), "invoice_number", lambda v: v == "SYNTHETIC-123"
    )
