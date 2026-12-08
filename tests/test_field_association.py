from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from invoice_intelligence.api.schemas.workflows import FieldBindingEvidenceResponse
from invoice_intelligence.application.services.extraction_validation import (
    EvidenceBasedExtractionValidator,
    ValidationPolicy,
    ValidationThresholds,
    current_field_link_status,
    current_reread_eligibility,
)
from invoice_intelligence.application.services.field_association_contract import (
    associations_from_state,
    associations_to_state,
)
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    DeterministicMultiSourceOCRComparisonService,
    OCRComparisonPolicy,
)
from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionResult,
    FieldEvidence,
    OCRComparisonOutcome,
    OCRFieldObservation,
    OCRVisionComparison,
    PageQuality,
    RawOCRObservation,
    Readability,
    VisionPromptContext,
)
from invoice_intelligence.domain.field_semantics import (
    FieldBindingDecisionAuthority,
    FieldBindingDecisionSummary,
    FieldBindingStatus,
    FieldSemanticCatalogVersion,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import FieldDecision, ValidationRoute
from invoice_intelligence.infrastructure.corrections.scopes import (
    PydanticCorrectionScopeResolver,
)
from invoice_intelligence.infrastructure.serialization.pydantic import (
    PydanticExtractionStateCodec,
    PydanticInvoiceSchemaInspector,
)
from invoice_intelligence.workflow.nodes import InvoiceWorkflowNodes
from invoice_intelligence.workflow.state import (
    field_binding_evidence_from_state,
    field_binding_evidence_to_state,
)


@pytest.fixture
def service():
    value = object.__new__(DeterministicMultiSourceOCRComparisonService)
    value._binding_service = SimpleNamespace(minimum_candidate_margin=0.15)
    value._policy = OCRComparisonPolicy(version="synthetic-v1")
    return value


@pytest.fixture
def definitions():
    return PydanticCorrectionScopeResolver(
        vendor_feature_fields=(),
        template_feature_fields=(),
    ).read_field_semantics(
        InvoiceExtraction,
        "4.0.0",
        FieldSemanticCatalogVersion("synthetic-v1"),
    )


def raw(text, box=(10.0, 10.0, 100.0, 30.0), **kwargs):
    return RawOCRObservation(
        source_id="synthetic",
        provider_name="stub",
        provider_version="1",
        model_version="1",
        page_number=1,
        observed_text=text,
        normalized_text=text,
        bounding_box=box,
        source_reference="page-a",
        provider_score=1.0,
        **kwargs,
    )


def test_key_value_form_name_selects_its_same_row_value(service, definitions):
    anchor = raw("公司名称：", (10, 10, 100, 30))
    value = raw("Synthetic entity", (115, 10, 220, 30))
    next_label = raw("PO号：", (10, 50, 100, 70))
    next_value = raw("000123", (115, 50, 220, 70))
    label = service._match_label(anchor.observed_text, definitions)
    assert label is not None
    selected = service._nearest_value_observation(
        anchor,
        (),
        (anchor, value, next_label, next_value),
        definitions,
        label.candidate_paths,
    )
    assert selected is value


@pytest.mark.parametrize("scale,offset", [(1, 0), (2, 150)])
def test_right_aligned_zero_tax_uses_verified_key_value_rows(service, definitions, scale, offset):
    def box(coords):
        return tuple(value * scale + offset for value in coords)

    amount = raw("金额：", box((10, 10, 75, 45)))
    amount_value = raw("120.00", box((210, 15, 300, 45)))
    tax = raw("税额：", box((10, 65, 75, 100)))
    tax_value = raw("0", box((277, 70, 300, 95)))
    observations = (amount, amount_value, tax, tax_value)
    selected = service._nearest_value_observation(
        tax,
        (),
        observations,
        definitions,
        ("invoice_total_tax_amount",),
    )
    assert selected is tax_value
    link = association(service, definitions, tax, observations)
    assert link.association_verified and link.local_region_verified
    assert link.current_value_text == "0"
    assert link.local_region_reason_codes == ("current_key_value_rows_verified",)
    assert {candidate.value_box for candidate in link.association_candidates} == {
        service._integer_box(tax_value.bounding_box),
    }


def test_verified_form_row_excludes_next_role_title_from_number_competition(service, definitions):
    invoice = raw("发票号：", (10, 10, 90, 40))
    invoice_value = raw("SYNTHETIC-A", (170, 10, 270, 40))
    po = raw("PO号：", (10, 60, 80, 90))
    po_value = raw("000123", (170, 60, 270, 90))
    title = raw("购方信息", (10, 130, 160, 165))
    observations = (invoice, invoice_value, po, po_value, title)
    link = association(service, definitions, po, observations)
    assert link.association_verified
    assert link.current_value_text == "000123"
    assert len(link.association_candidates) == 1


def test_multiple_aligned_form_values_remain_competing(service, definitions):
    anchor = raw("税额：", (10, 10, 80, 40))
    first = raw("0", (220, 10, 240, 40))
    second = raw("1", (250, 10, 270, 40))
    peer = raw("金额：", (10, 70, 80, 100))
    peer_first = raw("100.00", (200, 70, 240, 100))
    peer_second = raw("200.00", (250, 70, 290, 100))
    observations = (anchor, first, second, peer, peer_first, peer_second)
    selected = service._nearest_value_observation(
        anchor,
        (),
        observations,
        definitions,
        ("invoice_total_tax_amount",),
    )
    assert selected is None
    link = association(service, definitions, anchor, observations)
    assert not link.association_verified and len(link.association_candidates) == 2


def test_form_row_cannot_borrow_column_alignment_from_another_scope(service, definitions):
    anchor = raw("税额：", (10, 10, 80, 40))
    value = raw("0", (400, 10, 420, 40))
    peer = replace(raw("金额：", (10, 70, 80, 100)), source_reference="subinvoice-b")
    peer_value = replace(raw("100.00", (360, 70, 420, 100)), source_reference="subinvoice-b")
    link = association(service, definitions, anchor, (anchor, value, peer, peer_value))
    assert not link.association_verified


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", [False, True])
async def test_detail_amount_column_without_total_does_not_poison_explicit_summary(
    service,
    definitions,
    summary,
):
    stub_binding(service)
    items = (
        raw("数量", (10, 10, 60, 35)),
        raw("单价", (150, 10, 200, 35)),
        raw("金额（不含税）", (290, 10, 410, 35)),
        raw("1", (25, 55, 40, 80)),
        raw("120.00", (150, 55, 220, 80)),
        raw("120.00", (330, 55, 410, 80)),
    )
    if summary:
        items += (
            raw("金额：", (200, 200, 270, 235)),
            raw("120.00", (330, 205, 410, 235)),
            raw("税额：", (200, 260, 270, 295)),
            raw("0", (390, 265, 410, 295)),
        )
    bound, unresolved, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=items,
    )
    header = next(link for link in links if link.bounding_box == (290, 10, 410, 35))
    assert header.binding_decision.status is FieldBindingStatus.IGNORED
    assert not header.association_verified and header.current_value_text is None
    assert header.binding_decision.reason_codes == (
        "field_binding.current_detail_column_without_total",
    )
    restored = field_binding_evidence_from_state(field_binding_evidence_to_state(header))
    assert restored == header
    assert "invoice_total_amount" not in unresolved
    assert sum(item.field_path == "invoice_total_amount" for item in bound) == int(summary)
    unresolved_visual = {}
    service._merge_visual_binding_uncertainty(
        links,
        {definition.canonical_field_path: definition for definition in definitions},
        unresolved_visual,
    )
    assert "invoice_total_amount" not in unresolved_visual
    baseline = replace(
        current_result(service, definitions), field_binding_evidence=links, ocr_observations=bound
    )
    assert current_field_link_status(baseline, "invoice_total_amount") == (
        "unique_link" if summary else "no_accepted_ocr"
    )


@pytest.mark.asyncio
async def test_unverified_single_amount_heading_is_not_excluded(service, definitions):
    stub_binding(service)
    items = (raw("金额", (10, 10, 80, 35)), raw("120.00", (10, 55, 80, 80)))
    _, _, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=items,
    )
    assert all(link.binding_decision.status is not FieldBindingStatus.IGNORED for link in links)


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", ["合计", "合", "小计"])
async def test_multiple_or_uncertain_total_rows_are_not_excluded_as_detail(
    service,
    definitions,
    marker,
):
    stub_binding(service)
    items = (
        raw("数量", (10, 10, 60, 35)),
        raw("单价", (150, 10, 200, 35)),
        raw("金额", (290, 10, 410, 35)),
        raw("1", (25, 55, 40, 80)),
        raw("120.00", (150, 55, 220, 80)),
        raw("120.00", (330, 55, 410, 80)),
        raw(marker, (10, 200, 80, 235)),
        raw("120.00", (330, 200, 410, 235)),
        raw("总计", (10, 260, 80, 295)),
        raw("120.00", (330, 260, 410, 295)),
    )
    _, unresolved, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=items,
    )
    header = next(link for link in links if link.bounding_box == (290, 10, 410, 35))
    assert header.binding_decision.status is not FieldBindingStatus.IGNORED
    if marker == "合计":
        assert not header.association_verified and "invoice_total_amount" in unresolved


def association(service, definitions, anchor, observations):
    label = service._match_label(anchor.observed_text, definitions)
    assert label is not None
    selected = (
        None
        if label.inline_value
        else service._nearest_value_observation(
            anchor,
            (),
            observations,
            definitions,
            label.candidate_paths,
        )
    )
    evidence = service._binding_evidence(
        document_id="synthetic-document",
        observation=anchor,
        label=label,
        nearby=(),
        provisional_value=(
            label.inline_value
            if label.inline_value
            else selected.observed_text.strip()
            if selected is not None
            else None
        ),
        value_observation=selected,
        inline_value=label.inline_value,
        definitions=definitions,
    )
    return service._association_evidence(
        evidence,
        anchor,
        label,
        observations,
        definitions,
        label.inline_value,
        selected,
    )


def accepted(evidence, path):
    return replace(
        evidence,
        binding_decision=FieldBindingDecisionSummary(
            decision_id=f"decision-{evidence.evidence_id}",
            evidence_id=evidence.evidence_id,
            document_type="InvoiceExtraction",
            schema_version="4.0.0",
            status=FieldBindingStatus.ACCEPTED,
            selected_canonical_field_path=path,
            reason_codes=("synthetic_accepted",),
            catalog_version=FieldSemanticCatalogVersion("synthetic-v1"),
            index_version=None,
            policy_version="synthetic-v1",
            authority=FieldBindingDecisionAuthority.DETERMINISTIC_POLICY,
            top1_score=0.9,
            top2_score=0.1,
            score_margin=0.8,
            requires_review=False,
        ),
    )


@pytest.mark.parametrize(
    "label_text,value",
    [("金额", "120.00"), ("税额", "0"), ("价税合计", "120.00"), ("发票号", "000123")],
)
def test_vertical_table_binds_row_value_not_metadata_or_other_rows(
    service,
    definitions,
    label_text,
    value,
):
    items = (
        raw("字段名称", (10, 10, 100, 30)),
        raw("参考代码", (140, 10, 220, 30)),
        raw("数值", (280, 10, 330, 30)),
        raw(label_text, (10, 60, 100, 80)),
        raw("REFERENCE-A", (140, 60, 250, 80)),
        raw(value, (280, 60, 350, 80)),
        raw("测试指标", (10, 110, 100, 130)),
        raw("REFERENCE-B", (140, 110, 250, 130)),
        raw("999", (280, 110, 330, 130)),
    )
    evidence = association(service, definitions, items[3], items)
    assert evidence.association_verified and evidence.current_value_unique
    assert evidence.current_value_text == value
    assert evidence.current_value_box == (280, 60, 350, 80)
    assert all(candidate.value_text == value for candidate in evidence.association_candidates)
    assert evidence.semantic_context.display_label == "数值／" + label_text
    assert evidence.semantic_context.value_reference is not None


@pytest.mark.parametrize("failure", ["one_row", "missing_value", "two_values", "two_headers"])
def test_vertical_table_missing_structure_never_uses_metadata_as_value(
    service,
    definitions,
    failure,
):
    items = (
        raw("字段名称", (10, 10, 100, 30)),
        raw("参考代码", (140, 10, 220, 30)),
        raw("数值", (280, 10, 330, 30)),
        raw("发票号", (10, 60, 100, 80)),
        raw("REFERENCE-A", (140, 60, 250, 80)),
        raw("000123", (280, 60, 350, 80)),
        raw("测试指标", (10, 110, 100, 130)),
        raw("REFERENCE-B", (140, 110, 250, 130)),
        raw("999", (280, 110, 330, 130)),
    )
    if failure == "one_row":
        items = items[:6]
    elif failure == "missing_value":
        items = (*items[:5], *items[6:])
    elif failure == "two_values":
        items += (raw("000124", (370, 60, 450, 80)),)
    else:
        items += (raw("示例值", (370, 10, 450, 30)),)
    evidence = association(service, definitions, items[3], items)
    assert not evidence.association_verified
    assert evidence.current_value_text != "REFERENCE-A"


@pytest.mark.parametrize("path", tuple(InvoiceExtraction.model_fields))
def test_all_schema_fields_require_current_label_value(service, definitions, path):
    definition = next(item for item in definitions if item.canonical_field_path == path)
    value = (
        "2026-01-02T09:30:00"
        if path == "bookkeeping_datetime"
        else "2026-01-02"
        if path == "invoice_date"
        else "0"
        if path == "invoice_total_tax_amount"
        else "120.00"
        if path.startswith("invoice_total_")
        else "EUR"
        if path == "currency"
        else "SYNTHETIC-123"
    )
    anchor = raw(f"{definition.display_name}: {value}")
    evidence = association(service, definitions, anchor, (anchor,))
    assert evidence.association_verified
    assert evidence.current_value_text == value
    assert len(evidence.association_candidates) == 1
    assert evidence.association_candidates[0].field_path == path


@pytest.mark.parametrize(
    "value,complete",
    [
        ("2026-01-02", True),
        ("2026/01/02", True),
        ("20260102", False),
        ("2026-01-02T09:30:00", True),
    ],
)
def test_bookkeeping_requires_valid_calendar_day_and_exact_binding(
    service,
    definitions,
    value,
    complete,
):
    anchor = raw(f"入账日期: {value}")
    link = accepted(association(service, definitions, anchor, (anchor,)), "bookkeeping_datetime")
    observation = OCRFieldObservation(
        field_path="bookkeeping_datetime",
        page_number=1,
        candidate_values=(value,),
        source_id=anchor.source_id,
        provider_name=anchor.provider_name,
        provider_version=anchor.provider_version,
        model_version=anchor.model_version,
        source_reference=anchor.source_reference,
        bounding_box=anchor.bounding_box,
        binding_status=FieldBindingStatus.ACCEPTED,
    )
    result = replace(
        current_result(service, definitions),
        field_binding_evidence=(link,),
        ocr_observations=(observation,),
    )
    status = current_field_link_status(result, "bookkeeping_datetime")
    assert status == ("unique_link" if complete else "datetime_calendar_day_missing_or_invalid")
    selected, text = service._select_value(
        anchor,
        value,
        None,
        next(item for item in definitions if item.canonical_field_path == "bookkeeping_datetime"),
    )
    assert selected is anchor and text == (value if complete else None)
    assert link.current_value_text == (value if complete else None)


def test_same_names_at_different_boxes_do_not_compete(service, definitions):
    buyer = raw("购方名称: Synthetic Co", (10.0, 10.0, 180.0, 30.0))
    seller = raw("销货方名称: Synthetic Co", (220.0, 10.0, 400.0, 30.0))
    company = raw("公司名称: Independent Co", (10.0, 90.0, 200.0, 110.0))
    observations = (buyer, seller, company)
    links = [
        accepted(association(service, definitions, item, observations), path)
        for item, path in zip(
            observations,
            ("buyer_name", "seller_name", "company_name"),
            strict=True,
        )
    ]
    assert all(item.association_verified for item in service._check_association_competition(links))
    assert links[2].role_support == ("company_name",)


def test_reverse_role_region_requires_review(service, definitions):
    region = raw("购方信息", (10.0, 10.0, 100.0, 30.0))
    anchor = raw("销货方名称: Synthetic Co", (10.0, 40.0, 220.0, 60.0))
    evidence = association(service, definitions, anchor, (region, anchor))
    assert not evidence.association_verified
    assert evidence.role_conflicts == ("buyer_name",)


@pytest.mark.parametrize("scope_change", [{"page_number": 2}, {"source_reference": "subinvoice-b"}])
def test_cross_scope_values_are_not_used(service, definitions, scope_change):
    anchor = raw("发票号")
    value = replace(raw("SYNTHETIC-123", (105.0, 10.0, 220.0, 30.0)), **scope_change)
    link = association(service, definitions, anchor, (anchor, value))
    assert len(link.review_ocr_boxes) == 1
    assert not link.association_verified
    assert link.association_candidates == ()


def test_review_ocr_context_roundtrips_and_exposes_distant_saved_boxes(service, definitions):
    anchor = raw("发票号")
    distant = raw("SYNTHETIC-123", (500, 700, 640, 720))
    evidence = association(service, definitions, anchor, (anchor, distant))
    assert not evidence.association_candidates
    assert len(evidence.review_ocr_boxes) == 2
    assert field_binding_evidence_from_state(field_binding_evidence_to_state(evidence)) == evidence
    encoded = PydanticExtractionStateCodec().dump(
        ExtractionResult(None, (), (), field_binding_evidence=(evidence,))
    )
    assert PydanticExtractionStateCodec().load(
        encoded,
        InvoiceExtraction,
    ).field_binding_evidence == (evidence,)


def test_no_box_defaults_to_unverified(service, definitions):
    anchor = raw("发票号: SYNTHETIC-123", None)
    assert not association(service, definitions, anchor, (anchor,)).association_verified


def test_close_value_candidates_remain_ambiguous(service, definitions):
    anchor = raw("发票号")
    left = raw("SYNTHETIC-A", (110.0, 10.0, 170.0, 30.0))
    right = raw("SYNTHETIC-B", (115.0, 10.0, 175.0, 30.0))
    evidence = association(service, definitions, anchor, (anchor, left, right))
    assert not evidence.association_verified
    assert len(evidence.association_candidates) == 2
    assert "ocr_comparison.value_candidate_margin_insufficient" in evidence.association_reason_codes


def test_duplicate_labels_are_not_hidden(service, definitions):
    observations = (
        raw("发票号: SYNTHETIC-A"),
        raw("发票号: SYNTHETIC-B", (10.0, 50.0, 100.0, 70.0)),
    )
    links = [
        accepted(association(service, definitions, item, observations), "invoice_number")
        for item in observations
    ]
    checked = service._check_association_competition(links)
    assert all(not item.association_verified for item in checked)
    assert all(
        "ocr_comparison.duplicate_field_label" in item.association_reason_codes for item in checked
    )


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "two_markers",
        "two_values",
        "scope",
        "no_uppercase",
        "unequal_renderings",
    ],
)
@pytest.mark.parametrize(
    "parent_text",
    [
        "价税合计（大写）",
        "价税合计 ( 大写 )",
        "价税合计（大 写）",
    ],
)
def test_explicit_amount_rendering_row_binds_only_unique_numeric_form(
    service,
    definitions,
    failure,
    parent_text,
):
    from invoice_intelligence.application.services.current_layout import (
        amount_column,
        compose_semantic_context,
        key_value_row,
    )

    anchor = raw(parent_text, (10, 100, 160, 130))
    uppercase = raw("壹佰贰拾元整", (180, 100, 330, 130))
    marker = raw("（小写）", (370, 100, 430, 130))
    numeric = raw("120.00", (470, 100, 550, 130))
    observations = [
        anchor,
        uppercase,
        marker,
        numeric,
        raw("地址", (10, 150, 70, 180)),
        raw("Synthetic address", (180, 150, 330, 180)),
    ]
    if failure == "two_markers":
        observations.append(raw("（小写）", (580, 100, 650, 130)))
    if failure == "two_values":
        observations.append(raw("130.00", (580, 100, 650, 130)))
    if failure == "scope":
        observations[3] = replace(numeric, source_reference="other-page")
    if failure == "no_uppercase":
        observations[1] = raw("Unknown", uppercase.bounding_box)
    if failure == "unequal_renderings":
        observations[3] = raw("130.00", numeric.bounding_box)
    current = tuple(observations)
    row = key_value_row(anchor, current)
    assert row is not None and row.region.kind == "amount_rendering_row"
    assert amount_column(anchor, current) is None
    label = service._match_label(anchor.observed_text, definitions)
    selected = service._nearest_value_observation(
        anchor,
        (),
        current,
        definitions,
        label.candidate_paths,
    )
    assert selected is (numeric if failure is None else None)
    context = compose_semantic_context(
        anchor,
        selected,
        current,
        region=row.region,
        region_verified=failure is None,
    )
    assert (not context.reason_codes) is (failure is None)
    if failure is None:
        link = association(service, definitions, anchor, current)
        assert link.association_verified, link.association_reason_codes
        assert link.current_value_box == service._integer_box(numeric.bounding_box)
        assert {item.value_box for item in link.association_candidates} == {
            service._integer_box(numeric.bounding_box),
        }
        assert context.display_label == "价税合计／（小写）"


def test_information_amount_ignores_unrelated_uppercase_total(service, definitions):
    anchor = raw("金额:")
    value = raw("120.00", (105.0, 10.0, 170.0, 30.0))
    unrelated = raw("价税合计(大写)", (10.0, 200.0, 170.0, 220.0))
    evidence = association(service, definitions, anchor, (anchor, value, unrelated))
    assert evidence.association_verified
    assert evidence.association_candidates[0].relation == "adjacent"


@pytest.mark.parametrize(
    "failure",
    [None, "independent_value", "wrong_scope", "no_structure", "unaccepted"],
)
def test_label_only_missing_context_uses_complete_owner_not_special_reason(
    service,
    definitions,
    failure,
):
    from invoice_intelligence.application.services.field_association_contract import (
        corroborated_label_only_observation,
    )

    anchor = raw("采集方式:", (10, 10, 100, 30))
    value = raw("SYNTHETIC", (110, 10, 180, 30))
    peer = raw("批次号:", (10, 40, 100, 60))
    peer_value = raw("BATCH", (110, 40, 180, 60))
    items = (anchor, value, peer, peer_value)
    owner = accepted(
        association(service, definitions, anchor, items),
        "invoice_collection_type_desc",
    )
    candidate = owner.association_candidates[0]
    owner = replace(
        owner,
        observed_label="采集方式",
        normalized_label="采集方式",
        association_candidates=(replace(candidate, field_path="invoice_collection_type_desc"),),
    )
    decision = replace(
        owner.binding_decision,
        evidence_id="visual-label",
        status=FieldBindingStatus.REVIEW_REQUIRED,
        selected_canonical_field_path=None,
        requires_review=True,
        reason_codes=("field_binding.required_alias_context_missing",),
    )
    visual = replace(
        owner,
        evidence_id="visual-label",
        current_value_text=None,
        current_value_box=None,
        current_value_unique=False,
        association_candidates=(),
        association_verified=False,
        association_reason_codes=(),
        binding_decision=decision,
    )
    if failure == "independent_value":
        visual = replace(visual, current_value_text="SECOND")
    if failure == "wrong_scope":
        items = tuple(replace(o, source_reference="other") for o in items)
    if failure == "no_structure":
        items = (anchor, value)
    if failure == "unaccepted":
        owner = replace(
            owner,
            binding_decision=replace(decision, evidence_id=owner.evidence_id),
        )
    assert corroborated_label_only_observation(
        visual, owner, "invoice_collection_type_desc", raw_observations=items
    ) is (failure is None)


@pytest.mark.parametrize("failure", [None, "different", "scope", "duplicate", "anomaly"])
def test_inline_uppercase_and_numeric_amount_corroborate_current_label(
    service,
    definitions,
    failure,
):
    from invoice_intelligence.application.services.current_layout import amount_rendering_row
    from invoice_intelligence.application.services.field_association_contract import (
        corroborated_label_only_observation,
    )

    anchor = raw("价税合计（大写）：壹佰贰拾元伍角", (10, 100, 330, 130))
    marker = raw("（小写）", (370, 100, 430, 130))
    numeric = raw("120.50", (470, 100, 550, 130))
    items = [anchor, marker, numeric]
    if failure == "different":
        items[2] = replace(numeric, observed_text="130.50", normalized_text="130.50")
    elif failure == "scope":
        items[2] = replace(numeric, source_reference="another-page")
    elif failure == "duplicate":
        items.append(raw("（小写）", (570, 100, 630, 130)))
    elif failure == "anomaly":
        items[2] = replace(numeric, anomalies=("invalid_observation",))
    owner = accepted(
        association(service, definitions, anchor, tuple(items)), "invoice_total_tax_price"
    )
    decision = replace(
        owner.binding_decision,
        evidence_id="visual-label",
        status=FieldBindingStatus.REVIEW_REQUIRED,
        selected_canonical_field_path=None,
        requires_review=True,
        reason_codes=("field_binding.required_alias_context_missing",),
    )
    visual = replace(
        owner,
        evidence_id="visual-label",
        observed_label="价税合计 (小写)",
        normalized_label="价税合计 (小写)",
        current_value_text=None,
        current_value_box=None,
        current_value_unique=False,
        association_candidates=(),
        association_verified=False,
        association_reason_codes=(),
        binding_decision=decision,
        semantic_context=None,
    )
    row = amount_rendering_row(anchor, tuple(items))
    assert row is not None
    assert bool(row.candidates) is (failure in {None, "anomaly"})
    assert corroborated_label_only_observation(
        visual,
        owner,
        "invoice_total_tax_price",
        raw_observations=tuple(items),
    ) is (failure is None)
    assert not corroborated_label_only_observation(
        visual,
        owner,
        "invoice_total_tax_price",
    )


def test_table_uses_total_intersection_not_detail(service, definitions):
    header = raw("金额(不含税)", (200.0, 10.0, 290.0, 30.0))
    detail = raw("60.00", (200.0, 50.0, 290.0, 70.0))
    marker = raw("合计", (10.0, 90.0, 100.0, 110.0))
    total = raw("120.00", (200.0, 90.0, 290.0, 110.0))
    observations = (header, detail, marker, total)
    evidence = association(service, definitions, header, observations)
    assert evidence.association_verified
    assert evidence.current_value_text == "120.00"
    assert any(item.relation == "summary" for item in evidence.association_candidates)
    assert all(item.value_text != "60.00" for item in evidence.association_candidates)
    extra = raw("合计", (10.0, 130.0, 100.0, 150.0))
    ambiguous = association(service, definitions, header, (*observations, extra))
    assert not ambiguous.association_verified


def test_codec_roundtrip_and_legacy_evidence(service, definitions):
    anchor = raw("公司名称: Synthetic Co")
    evidence = accepted(association(service, definitions, anchor, (anchor,)), "company_name")
    evidence = replace(
        evidence,
        local_region_box=(0, 0, 200, 100),
        local_region_anchor_ids=("synthetic-role", "synthetic-boundary"),
        local_region_verified=True,
        local_region_reason_codes=("current_role_region_verified",),
    )
    assert (
        associations_from_state(
            associations_to_state(evidence.association_candidates),
        )
        == evidence.association_candidates
    )
    state = field_binding_evidence_to_state(evidence)
    assert field_binding_evidence_from_state(state) == evidence
    payload = PydanticExtractionStateCodec._field_binding_to_state(evidence)
    assert PydanticExtractionStateCodec._field_binding_from_state(payload) == evidence
    assert FieldBindingEvidenceResponse.model_validate(payload).association_verified
    for key in (
        "association_verified",
        "association_reason_codes",
        "association_candidates",
        "role_support",
        "role_conflicts",
        "local_region_box",
        "local_region_anchor_ids",
        "local_region_verified",
        "local_region_reason_codes",
    ):
        state.pop(key)
    legacy = field_binding_evidence_from_state(state)
    assert not legacy.association_verified
    assert legacy.association_candidates == ()
    assert not legacy.local_region_verified


def test_shared_gate_cannot_erase_conflict(service, definitions):
    anchor = raw("发票号: SYNTHETIC-123")
    link = accepted(association(service, definitions, anchor, (anchor,)), "invoice_number")
    invoice = InvoiceExtraction.model_validate(
        {key: None for key in InvoiceExtraction.model_fields}
    )
    observation = OCRFieldObservation(
        field_path="invoice_number",
        page_number=1,
        candidate_values=("SYNTHETIC-123",),
        bounding_box=anchor.bounding_box,
        binding_status=FieldBindingStatus.ACCEPTED,
        source_id=anchor.source_id,
        provider_name=anchor.provider_name,
        provider_version=anchor.provider_version,
        model_version=anchor.model_version,
        source_reference=anchor.source_reference,
    )
    comparison = OCRVisionComparison(
        "invoice_number",
        (),
        ("SYNTHETIC-123",),
        (),
        (),
        OCRComparisonOutcome.OCR_ONLY,
        (),
        True,
    )
    result = ExtractionResult(
        invoice,
        (),
        (),
        ocr_observations=(observation,),
        ocr_comparisons=(comparison,),
        field_binding_evidence=(link,),
    )
    assert current_field_link_status(result, "invoice_number") == "unique_link"
    assert current_reread_eligibility(result, "invoice_number") == "eligible"
    conflicted = replace(
        result, ocr_comparisons=(replace(comparison, outcome=OCRComparisonOutcome.CONFLICTING),)
    )
    assert current_reread_eligibility(conflicted, "invoice_number") == "ocr_conflicting"
    legacy = replace(result, field_binding_evidence=(replace(link, association_verified=False),))
    assert current_reread_eligibility(legacy, "invoice_number") == "association_unverified"
    wrong_scope = replace(
        result, ocr_observations=(replace(observation, source_reference="subinvoice-b"),)
    )
    assert current_field_link_status(wrong_scope, "invoice_number") == "source_scope_mismatch"


def stub_binding(service, alternatives=(), forced_path=None):
    async def bind(request):
        path = forced_path or request.evidence.candidate_field_paths[0]
        paths = tuple(dict.fromkeys((path, *alternatives)))
        summary = accepted(
            replace(
                request.evidence,
                candidate_field_paths=paths,
            ),
            path,
        ).binding_decision
        return SimpleNamespace(
            status=FieldBindingStatus.ACCEPTED,
            selected_canonical_field_path=path,
            reason_codes=("synthetic_accepted",),
            candidates=tuple(
                SimpleNamespace(canonical_field_path=item, combined_match_score=0.9 - index * 0.3)
                for index, item in enumerate(paths)
            ),
            to_summary=lambda: summary,
        )

    service._binding_service = SimpleNamespace(minimum_candidate_margin=0.15, bind=bind)
    service._schema_version = "4.0.0"


@pytest.mark.asyncio
async def test_generic_name_requires_verified_role_container(service, definitions):
    stub_binding(service)
    title = raw("购方信息", (10, 10, 100, 30))
    anchor = raw("名称: Synthetic Co", (10, 40, 200, 60))
    tax = raw("纳税人识别号", (10, 70, 100, 90))
    boundary = raw("发票信息", (10, 110, 100, 130))
    bound, unresolved, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=(title, anchor, tax, boundary),
    )
    link = next(item for item in links if item.observed_label == "名称")
    assert link.local_region_verified and link.association_verified
    assert link.role_support == ("buyer_name",)
    assert link.binding_decision.selected_canonical_field_path == "buyer_name"
    assert any(item.text == "购方信息" for item in link.context_observations)
    assert not unresolved
    assert any(item.field_path == "buyer_name" for item in bound)


def test_explicit_party_label_cannot_override_opposite_verified_region(service, definitions):
    title = raw("购方信息", (10, 10, 100, 30))
    anchor = raw("销货方名称: Synthetic Co", (10, 40, 220, 60))
    tax = raw("纳税人识别号", (10, 70, 100, 90))
    boundary = raw("发票信息", (10, 110, 100, 130))
    evidence = association(service, definitions, anchor, (title, anchor, tax, boundary))
    assert evidence.local_region_verified
    assert evidence.role_conflicts == ("buyer_name",)
    assert not evidence.association_verified


@pytest.mark.parametrize("changed", [None, "different", "unverified", "scope"])
def test_repeated_dates_require_independently_verified_links(service, definitions, changed):
    anchors = (
        raw("开票日期: 2026-01-02", (10, 10, 220, 30)),
        raw("开票日期: 2026-01-02", (10, 110, 220, 130)),
    )
    if changed == "different":
        anchors = (anchors[0], raw("开票日期: 2026-01-03", anchors[1].bounding_box))
    links = [
        accepted(association(service, definitions, item, anchors), "invoice_date")
        for item in anchors
    ]
    if changed == "unverified":
        links[1] = replace(links[1], association_verified=False)
    links = service._check_association_competition(links)
    observations = tuple(
        OCRFieldObservation(
            field_path="invoice_date",
            page_number=1,
            candidate_values=(link.current_value_text,),
            bounding_box=item.bounding_box,
            binding_status=FieldBindingStatus.ACCEPTED,
            source_id=item.source_id,
            provider_name=item.provider_name,
            provider_version=item.provider_version,
            model_version=item.model_version,
            source_reference=item.source_reference,
        )
        for item, link in zip(anchors, links, strict=True)
    )
    if changed == "scope":
        observations = (
            observations[0],
            replace(observations[1], source_reference="other-subinvoice"),
        )
    result = replace(
        current_result(service, definitions),
        ocr_observations=observations,
        field_binding_evidence=tuple(links),
    )
    assert (current_field_link_status(result, "invoice_date") == "unique_link") is (changed is None)
    assert len(result.field_binding_evidence) == 2


@pytest.mark.parametrize("value", ["12,34.00", "1,23,456.00"])
def test_ocr_amount_invalid_grouping_is_not_silently_repaired(value):
    from invoice_intelligence.application.services.multi_source_ocr_comparison import (
        _normalize_decimal,
    )

    assert _normalize_decimal(value) is None


def table_amounts():
    return (
        raw("数量", (100, 10, 140, 30)),
        raw("金额", (300, 10, 340, 30)),
        raw("税额", (500, 10, 540, 30)),
        raw("价税合计", (700, 10, 780, 30)),
        raw("2", (100, 60, 140, 80)),
        raw("60.00", (350, 60, 390, 80)),
        raw("0.00", (550, 60, 590, 80)),
        raw("60.00", (750, 60, 790, 80)),
        raw("合计", (10, 800, 80, 820)),
        raw("120.00", (350, 800, 390, 820)),
        raw("零元整", (550, 800, 600, 820)),
        raw("壹佰贰拾元整", (720, 800, 820, 820)),
    )


@pytest.mark.parametrize("head", [1, 2, 3])
def test_distant_right_aligned_table_totals_have_independent_column_evidence(
    service,
    definitions,
    head,
):
    observations = table_amounts()
    evidence = association(service, definitions, observations[head], observations)
    assert evidence.association_verified and evidence.local_region_verified
    assert evidence.current_value_box == observations[head + 8].bounding_box
    assert len(evidence.association_candidates) == 1
    assert evidence.association_candidates[0].relation == "summary"
    assert "current_amount_column_verified" in evidence.local_region_reason_codes


def test_multiple_summary_rows_preserve_selectable_candidates_without_auto_accept(
    service,
    definitions,
):
    observations = (
        *table_amounts(),
        raw("合计", (10, 850, 80, 870)),
        raw("130.00", (350, 850, 390, 870)),
    )
    evidence = association(service, definitions, observations[1], observations)
    assert not evidence.association_verified
    assert {item.value_text for item in evidence.association_candidates} == {"120.00", "130.00"}
    assert evidence.current_value_box is None


@pytest.mark.parametrize("change", ["page", "source", "subinvoice", "repeated_header"])
def test_table_totals_cannot_cross_scope_or_repeated_header(service, definitions, change):
    observations = table_amounts()
    if change == "repeated_header":
        observations = (
            *observations,
            raw("金额", (300, 500, 340, 520)),
            raw("税额", (500, 500, 540, 520)),
            raw("5.00", (305, 550, 335, 570)),
            raw("0.00", (505, 550, 535, 570)),
        )
    else:
        updates = {
            "page": {"page_number": 2},
            "source": {"provider_name": "other"},
            "subinvoice": {"source_reference": "other-subinvoice"},
        }[change]
        observations = tuple(
            replace(item, **updates) if index >= 8 else item
            for index, item in enumerate(observations)
        )
    evidence = association(service, definitions, observations[1], observations)
    assert not evidence.association_verified
    assert not evidence.association_candidates


def test_dates_without_exact_current_catalog_label_remain_review(service, definitions):
    anchor = raw("开票日期: 2026-01-02")
    link = accepted(association(service, definitions, anchor, (anchor,)), "invoice_date")
    observation = OCRFieldObservation(
        field_path="invoice_date",
        page_number=1,
        candidate_values=("2026-01-02",),
        bounding_box=anchor.bounding_box,
        binding_status=FieldBindingStatus.ACCEPTED,
        source_id=anchor.source_id,
        provider_name=anchor.provider_name,
        provider_version=anchor.provider_version,
        model_version=anchor.model_version,
        source_reference=anchor.source_reference,
    )
    result = replace(
        current_result(service, definitions),
        ocr_observations=(observation,),
        field_binding_evidence=(link,),
    )
    assert current_field_link_status(result, "invoice_date") == "unique_link"
    unverified = replace(link, association_reason_codes=("current_association_verified",))
    assert (
        current_field_link_status(
            replace(result, field_binding_evidence=(unverified,)),
            "invoice_date",
        )
        == "date_exact_label_required"
    )


@pytest.mark.parametrize("blocked", [None, "missing", "association", "conflict", "arithmetic"])
def test_amount_group_requires_three_independent_links_and_consistency(
    service,
    definitions,
    blocked,
):
    from decimal import Decimal

    paths = ("invoice_total_amount", "invoice_total_tax_amount", "invoice_total_tax_price")
    texts = ("120.00", "0", "壹佰贰拾元整")
    anchors = tuple(
        raw(f"{title}: {value}", (10, 50 * index + 10, 260, 50 * index + 30))
        for index, (title, value) in enumerate(
            zip(
                ("金额", "税额", "价税合计(大写)"),
                texts,
                strict=True,
            )
        )
    )
    links = tuple(
        accepted(association(service, definitions, item, anchors), path)
        for item, path in zip(anchors, paths, strict=True)
    )
    baseline = current_result(service, definitions)
    invoice_values = {path: Decimal(value) for path, value in zip(paths, ("120", "0", "120"))}
    if blocked == "missing":
        invoice_values[paths[1]] = None
    if blocked == "arithmetic":
        invoice_values[paths[2]] = Decimal("130")
    if blocked == "association":
        links = (links[0], replace(links[1], association_verified=False), links[2])
    observations = tuple(
        replace(
            baseline.ocr_observations[0],
            field_path=path,
            candidate_values=(text,),
            bounding_box=anchor.bounding_box,
        )
        for path, text, anchor in zip(paths, texts, anchors, strict=True)
    )
    comparisons = tuple(
        replace(
            baseline.ocr_comparisons[0],
            canonical_field_path=path,
            outcome=OCRComparisonOutcome.CORROBORATED,
            review_required=False,
            vision_candidates=(text,),
            ocr_candidates=(text,),
        )
        for path, text in zip(paths, texts, strict=True)
    )
    if blocked == "conflict":
        comparisons = (
            comparisons[0],
            replace(
                comparisons[1],
                outcome=OCRComparisonOutcome.CONFLICTING,
                review_required=True,
            ),
            comparisons[2],
        )
    result = replace(
        baseline,
        invoice=baseline.invoice.model_copy(update=invoice_values),
        field_evidence=tuple(
            FieldEvidence(
                path,
                EvidenceSource.VISUAL,
                1,
                (text,),
                Readability.READABLE,
                (),
            )
            for path, text in zip(paths, texts, strict=True)
        ),
        ocr_observations=observations,
        field_binding_evidence=links,
        ocr_comparisons=comparisons,
        page_quality=(PageQuality(1, 1200, 1200, 1.0),),
    )
    validator = EvidenceBasedExtractionValidator(
        ValidationPolicy(ValidationThresholds(), {}),
        PydanticInvoiceSchemaInspector(),
    )
    decisions = tuple(
        item for item in validator.validate(result).field_decisions if item.field_path in paths
    )
    assert all(item.route is ValidationRoute.ACCEPTED for item in decisions) is (blocked is None)
    if blocked is not None:
        assert all(item.route is ValidationRoute.REVIEW_REQUIRED for item in decisions)
    if blocked == "missing":
        assert result.invoice.invoice_total_tax_amount is None


@pytest.mark.parametrize("same", [True, False])
def test_uppercase_and_numeric_totals_retain_both_current_boxes(service, definitions, same):
    first = raw("价税合计(大写): 壹佰贰拾元整", (10, 10, 300, 30))
    second = raw(f"价税合计(小写): {'120.00' if same else '130.00'}", (10, 100, 300, 120))
    anchors = (first, second)
    links = [
        accepted(association(service, definitions, item, anchors), "invoice_total_tax_price")
        for item in anchors
    ]
    links = service._check_association_competition(links)
    baseline = current_result(service, definitions)
    observations = tuple(
        replace(
            baseline.ocr_observations[0],
            field_path="invoice_total_tax_price",
            candidate_values=(link.current_value_text,),
            bounding_box=anchor.bounding_box,
        )
        for link, anchor in zip(links, anchors, strict=True)
    )
    result = replace(baseline, ocr_observations=observations, field_binding_evidence=tuple(links))
    assert (current_field_link_status(result, "invoice_total_tax_price") == "unique_link") is same
    assert len(result.field_binding_evidence) == 2


@pytest.mark.parametrize(
    "text,expected",
    [
        ("壹元整", "corroborated"),
        ("壹元零壹分", "conflicting"),
    ],
)
def test_chinese_numeric_corroboration_is_exact_even_with_arithmetic_tolerance(
    service,
    definitions,
    text,
    expected,
):
    path = "invoice_total_tax_price"
    definition = next(item for item in definitions if item.canonical_field_path == path)
    observation = OCRFieldObservation(
        field_path=path,
        candidate_values=(text,),
        binding_status=FieldBindingStatus.ACCEPTED,
        page_number=1,
        source_id="synthetic",
        provider_name="stub",
        provider_version="1",
        model_version="1",
        source_reference="page-a",
        bounding_box=(10, 10, 120, 30),
    )
    outcome, _, _, _ = service._compare_values(path, ("1.00",), (observation,), definition)
    assert outcome.value == expected


@pytest.mark.parametrize(
    "vision,ocr,expected",
    [
        ("人民币 (CNY)", "人民币（CNY）", "corroborated"),
        ("人民币 ( CNY )", "人民币(CNY)", "corroborated"),
        ("人民币(CNY)", "美元(USD)", "conflicting"),
        ("CNY", "CN Y", "conflicting"),
        ("$", "USD", "conflicting"),
    ],
)
def test_currency_parenthesis_spacing_does_not_change_currency_identity(
    service,
    definitions,
    vision,
    ocr,
    expected,
):
    definition = next(item for item in definitions if item.canonical_field_path == "currency")
    observation = OCRFieldObservation(
        field_path="currency",
        candidate_values=(ocr,),
        binding_status=FieldBindingStatus.ACCEPTED,
        page_number=1,
        source_id="synthetic",
        provider_name="stub",
        provider_version="1",
        model_version="1",
        source_reference="page-a",
        bounding_box=(10, 10, 120, 30),
    )
    outcome, _, _, _ = service._compare_values("currency", (vision,), (observation,), definition)
    assert outcome.value == expected
    assert observation.candidate_values == (ocr,)


@pytest.mark.asyncio
async def test_contacts_do_not_consume_business_binding_budget(service, definitions):
    stub_binding(service)
    observations = (
        raw("电话: 012-34567890"),
        raw("地址: Synthetic Street"),
        raw("发票备注: 地址变更通知", (10, 100, 300, 120)),
    )
    bound, _, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=observations,
    )
    assert len(links) == 1 and links[0].observed_label == "发票备注"
    assert bound[0].candidate_values == ("地址变更通知",)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["电话", "联系电话", "地址", "联系地址", "地址、电话"])
async def test_visual_contact_labels_are_ignored_before_retrieval(service, definitions, label):
    from unittest.mock import AsyncMock

    from invoice_intelligence.application.services.field_semantic_binding import (
        FieldSemanticBindingRequest,
        FieldSemanticBindingService,
    )

    binding = object.__new__(FieldSemanticBindingService)
    binding._schema_version = "4.0.0"
    binding._policy = SimpleNamespace(version="synthetic-v1")
    binding._projections = SimpleNamespace(get_active_version=AsyncMock(return_value=None))
    binding._catalog = SimpleNamespace(
        list_definitions=AsyncMock(
            return_value=tuple(replace(item, tenant_scope="tenant-1") for item in definitions)
        ),
        find_binding_candidates=AsyncMock(),
    )
    anchor = raw("公司名称: Synthetic Co")
    evidence = replace(association(service, definitions, anchor, (anchor,)), observed_label=label)
    decision = await binding.bind(
        FieldSemanticBindingRequest(
            tenant_id="tenant-1",
            document_type="InvoiceExtraction",
            schema_version="4.0.0",
            evidence=evidence,
        )
    )
    assert decision.status is FieldBindingStatus.IGNORED
    assert not decision.requires_review and not decision.candidates
    summary = decision.to_summary()
    assert summary.status is FieldBindingStatus.IGNORED
    assert not summary.requires_review and summary.selected_canonical_field_path is None
    binding._catalog.find_binding_candidates.assert_not_awaited()


@pytest.mark.asyncio
async def test_pipeline_preserves_alternatives_without_false_duplicate(service, definitions):
    stub_binding(service, ("buyer_name", "seller_name", "company_name"))
    observations = (
        raw("购方名称: Synthetic Co", (10.0, 10.0, 180.0, 30.0)),
        raw("销货方名称: Synthetic Co", (220.0, 10.0, 400.0, 30.0)),
        raw("公司名称: Independent Co", (10.0, 90.0, 200.0, 110.0)),
    )
    bound, unresolved, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=observations,
    )
    assert not unresolved
    assert len(bound) == len(links) == 3
    assert all(item.association_verified for item in links)
    # 语义绑定仍保留三字段竞争，但单字段标签的值框候选只归属于该标签字段。
    assert [
        tuple(candidate.field_path for candidate in item.association_candidates) for item in links
    ] == [("buyer_name",), ("seller_name",), ("company_name",)]


@pytest.mark.asyncio
async def test_pipeline_score_cannot_override_current_label(service, definitions):
    stub_binding(service, ("buyer_name",), forced_path="seller_name")
    anchor = raw("购方名称: Synthetic Co")
    _, unresolved, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=(anchor,),
    )
    assert "seller_name" in unresolved
    assert not links[0].association_verified
    assert "ocr_comparison.current_label_assignment_unverified" in links[0].association_reason_codes


@pytest.mark.asyncio
async def test_pipeline_shared_value_box_is_not_auto_accepted(service, definitions):
    stub_binding(service)
    observations = (
        raw("购方名称", (10.0, 10.0, 100.0, 30.0)),
        raw("销货方名称", (10.0, 45.0, 100.0, 65.0)),
        raw("Synthetic Co", (110.0, 10.0, 200.0, 65.0)),
    )
    _, unresolved, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=observations,
    )
    assert set(unresolved) == {"buyer_name", "seller_name"}
    assert all(not item.association_verified for item in links)


def test_candidate_truncation_is_fail_closed(service, definitions):
    anchor = raw("发票号")
    values = tuple(
        raw(f"SYNTHETIC-{index}", (110.0 + index, 10.0, 180.0 + index, 30.0)) for index in range(25)
    )
    evidence = association(service, definitions, anchor, (anchor, *values))
    assert len(evidence.association_candidates) == 24
    assert not evidence.association_verified
    assert "ocr_comparison.association_candidates_truncated" in evidence.association_reason_codes


@pytest.mark.parametrize("shift", [0.0, 3.0, -3.0])
def test_small_position_shift_keeps_current_adjacency(service, definitions, shift):
    anchor = raw("发票号")
    value = raw("SYNTHETIC-123", (105.0, 10.0 + shift, 210.0, 30.0 + shift))
    evidence = association(service, definitions, anchor, (anchor, value))
    assert evidence.association_verified
    assert evidence.current_value_text == "SYNTHETIC-123"


@pytest.mark.parametrize("scale,offset", [(1.0, 0.0), (0.5, 120.0), (3.0, 500.0)])
def test_local_search_excludes_distant_text_at_any_scale(service, definitions, scale, offset):
    def box(coords):
        return tuple(value * scale + offset for value in coords)

    anchor = raw("发票号", box((10.0, 10.0, 100.0, 30.0)))
    value = raw("SYNTHETIC-123", box((110.0, 10.0, 220.0, 30.0)))
    distant_row = raw("数量", box((10.0, 400.0, 100.0, 420.0)))
    distant_column = raw("Synthetic address", box((500.0, 10.0, 700.0, 30.0)))
    evidence = association(
        service,
        definitions,
        anchor,
        (anchor, value, distant_row, distant_column),
    )
    assert evidence.association_verified
    assert [item.value_text for item in evidence.association_candidates] == ["SYNTHETIC-123"]


def test_other_current_label_blocks_value_search(service, definitions):
    anchor = raw("发票号")
    other = raw("PO号", (110.0, 10.0, 150.0, 30.0))
    value = raw("SYNTHETIC-PO", (160.0, 10.0, 250.0, 30.0))
    evidence = association(service, definitions, anchor, (anchor, other, value))
    assert not evidence.association_verified
    assert not evidence.association_candidates


def test_unresolved_retrieval_guess_does_not_duplicate_current_label(service, definitions):
    anchor = raw("发票号: SYNTHETIC-123")
    link = accepted(association(service, definitions, anchor, (anchor,)), "invoice_number")
    guess = replace(
        link,
        evidence_id="unknown-label",
        observed_label="未知编号",
        normalized_label="未知编号",
        association_verified=False,
        association_reason_codes=("unresolved",),
        binding_decision=replace(
            link.binding_decision,
            status=FieldBindingStatus.REVIEW_REQUIRED,
            evidence_id="unknown-label",
            selected_canonical_field_path=None,
            requires_review=True,
        ),
    )
    checked = service._check_association_competition([link, guess])
    assert checked[0].association_verified
    assert not checked[1].association_verified


def test_explicit_unresolved_label_still_competes(service, definitions):
    first = raw("发票号: SYNTHETIC-A")
    second = raw("发票号: SYNTHETIC-B", (10.0, 60.0, 180.0, 80.0))
    link = accepted(association(service, definitions, first, (first, second)), "invoice_number")
    unresolved = replace(
        association(service, definitions, second, (first, second)),
        binding_decision=None,
    )
    checked = service._check_association_competition([link, unresolved])
    assert not checked[0].association_verified
    assert "ocr_comparison.duplicate_field_label" in checked[0].association_reason_codes
    assert "current_association_verified" not in checked[0].association_reason_codes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,value,path",
    [
        ("外部单号", "SYNTHETIC-123", "invoice_number"),
        ("不含税金额", "¥ 1,200.00", "invoice_total_amount"),
        ("批次编码", "0000123", "batch_code"),
    ],
)
async def test_unaccepted_unknown_label_keeps_candidates_without_field_pollution(
    service,
    definitions,
    label,
    value,
    path,
):
    async def bind(request):
        summary = accepted(
            replace(request.evidence, candidate_field_paths=(path,)),
            path,
        ).binding_decision
        return SimpleNamespace(
            status=FieldBindingStatus.REVIEW_REQUIRED,
            selected_canonical_field_path=None,
            reason_codes=("field_binding.ambiguous_candidates",),
            candidates=(
                SimpleNamespace(
                    canonical_field_path=path,
                    combined_match_score=0.5,
                ),
            ),
            to_summary=lambda: replace(
                summary,
                status=FieldBindingStatus.REVIEW_REQUIRED,
                selected_canonical_field_path=None,
                requires_review=True,
            ),
        )

    service._binding_service = SimpleNamespace(minimum_candidate_margin=0.15, bind=bind)
    service._schema_version = "4.0.0"
    bound, unresolved, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=(raw(f"{label}: {value}"),),
    )
    assert not bound and not unresolved
    assert links[0].candidate_field_paths == (path,)
    assert links[0].association_candidates
    assert links[0].association_candidates[0].value_text == value


@pytest.mark.asyncio
async def test_visible_ranking_does_not_remove_current_label_candidate(service, definitions):
    async def bind(request):
        summary = accepted(request.evidence, "invoice_number").binding_decision
        return SimpleNamespace(
            status=FieldBindingStatus.REVIEW_REQUIRED,
            selected_canonical_field_path=None,
            reason_codes=("field_binding.score_below_acceptance",),
            candidates=(
                SimpleNamespace(
                    canonical_field_path="voucher_number",
                    combined_match_score=0.5,
                ),
            ),
            to_summary=lambda: replace(
                summary,
                status=FieldBindingStatus.REVIEW_REQUIRED,
                selected_canonical_field_path=None,
                requires_review=True,
            ),
        )

    service._binding_service = SimpleNamespace(minimum_candidate_margin=0.15, bind=bind)
    service._schema_version = "4.0.0"
    bound, unresolved, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=(raw("发票号: SYNTHETIC-123"),),
    )
    assert set(links[0].candidate_field_paths) == {"invoice_number", "voucher_number"}
    assert links[0].binding_decision.selected_canonical_field_path is None
    assert {item.field_path for item in links[0].association_candidates} == {"invoice_number"}
    assert "invoice_number" in unresolved
    assert all(item.binding_status is FieldBindingStatus.REVIEW_REQUIRED for item in bound)


def current_result(service, definitions):
    anchor = raw("发票号: SYNTHETIC-123", (20.0, 20.0, 120.0, 40.0))
    link = accepted(association(service, definitions, anchor, (anchor,)), "invoice_number")
    ocr = OCRFieldObservation(
        field_path="invoice_number",
        page_number=1,
        candidate_values=("SYNTHETIC-123",),
        bounding_box=anchor.bounding_box,
        binding_status=FieldBindingStatus.ACCEPTED,
        source_id=anchor.source_id,
        provider_name=anchor.provider_name,
        provider_version=anchor.provider_version,
        model_version=anchor.model_version,
        source_reference=anchor.source_reference,
    )
    empty = InvoiceExtraction.model_validate(dict.fromkeys(InvoiceExtraction.model_fields))
    return ExtractionResult(
        empty,
        (
            FieldEvidence(
                "invoice_number",
                EvidenceSource.VISUAL,
                1,
                (),
                Readability.MISSING,
                (),
            ),
        ),
        (),
        ocr_observations=(ocr,),
        field_binding_evidence=(link,),
        ocr_comparisons=(
            OCRVisionComparison(
                "invoice_number",
                (),
                ("SYNTHETIC-123",),
                (),
                (),
                OCRComparisonOutcome.OCR_ONLY,
                (),
                True,
            ),
        ),
    )


@pytest.mark.parametrize("accepted_owner", [False, True])
def test_final_validator_distinguishes_accepted_owner_from_search_candidate(
    service,
    definitions,
    accepted_owner,
):
    result = current_result(service, definitions)
    link = result.field_binding_evidence[0]
    selected = next(
        c
        for c in link.association_candidates
        if c.field_path == "invoice_number" and c.value_box == link.current_value_box
    )
    other = replace(
        link,
        evidence_id="other-label",
        association_reason_codes=(),
        candidate_field_paths=("po_number",),
        association_candidates=(replace(selected, field_path="po_number"),),
        binding_decision=replace(
            link.binding_decision,
            evidence_id="other-label",
            status=(
                FieldBindingStatus.ACCEPTED
                if accepted_owner
                else FieldBindingStatus.REVIEW_REQUIRED
            ),
            selected_canonical_field_path="po_number" if accepted_owner else None,
            requires_review=not accepted_owner,
        ),
    )
    result = replace(result, field_binding_evidence=(link, other))
    assert current_field_link_status(result, "invoice_number") == (
        "shared_value_box" if accepted_owner else "unique_link"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked",
    [
        None,
        "conflict",
        "unreadable",
        "ambiguous",
        "duplicate",
        "missing_box",
    ],
)
async def test_label_only_location_is_batched_and_never_fills_value(service, definitions, blocked):
    from unittest.mock import AsyncMock

    baseline = current_result(service, definitions)
    anchor = raw("发票号", (20.0, 20.0, 120.0, 40.0))
    link = accepted(association(service, definitions, anchor, (anchor,)), "invoice_number")
    baseline = replace(
        baseline,
        ocr_observations=(),
        field_binding_evidence=(link,),
        ocr_comparisons=(
            replace(
                baseline.ocr_comparisons[0],
                outcome=OCRComparisonOutcome.UNRESOLVED,
                ocr_candidates=(),
            ),
        ),
    )
    if blocked == "conflict":
        baseline = replace(
            baseline,
            ocr_comparisons=(
                replace(
                    baseline.ocr_comparisons[0],
                    outcome=OCRComparisonOutcome.CONFLICTING,
                ),
            ),
        )
    elif blocked in {"unreadable", "ambiguous"}:
        baseline = replace(
            baseline,
            field_evidence=(
                replace(
                    baseline.field_evidence[0],
                    readability=Readability.UNREADABLE
                    if blocked == "unreadable"
                    else Readability.MISSING,
                    ambiguous=blocked == "ambiguous",
                ),
            ),
        )
    elif blocked == "duplicate":
        baseline = replace(baseline, field_binding_evidence=(link, link))
    elif blocked == "missing_box":
        baseline = replace(baseline, field_binding_evidence=(replace(link, bounding_box=None),))
    if blocked is None:
        assert current_reread_eligibility(baseline, "invoice_number") == "eligible_label_anchor"
    else:
        assert current_reread_eligibility(baseline, "invoice_number") != "eligible_label_anchor"
    calls = []

    class Provider:
        async def extract(self, *, output_schema, prompt_context, **kwargs):
            calls.append(prompt_context)
            assert prompt_context.current_region_hints[0].value_box is None
            return ExtractionResult(
                output_schema.model_validate({"invoice_number": "LOCATED-123"}),
                (
                    FieldEvidence(
                        "invoice_number",
                        EvidenceSource.VISUAL,
                        1,
                        ("LOCATED-123",),
                        Readability.READABLE,
                        (),
                    ),
                ),
                (),
            )

    engine = object.__new__(VisionExtractionService)
    engine._provider = Provider()
    engine._model_calls = None
    comparison = SimpleNamespace(compare_bound=AsyncMock())
    page = VisionImage(b"synthetic", "image/png", 1, 400, 300)
    result = await engine._targeted_reread(
        baseline,
        (page,),
        InvoiceExtraction,
        VisionPromptContext(focus_field_paths=("invoice_number",)),
        "tenant-1",
        "synthetic-document",
        "InvoiceExtraction",
        None,
        comparison,
        "apply",
    )
    assert result.invoice.invoice_number is None
    comparison.compare_bound.assert_not_awaited()
    assert len(calls) == (1 if blocked is None else 0)
    if blocked is None:
        assert result.field_evidence[0].ambiguous
        assert result.field_evidence[0].candidate_values == ("LOCATED-123",)


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicted", [False, True])
async def test_reread_pipeline_requires_verified_nonconflicting_region(
    service,
    definitions,
    conflicted,
):
    baseline = current_result(service, definitions)
    if conflicted:
        baseline = replace(
            baseline,
            ocr_comparisons=(
                replace(baseline.ocr_comparisons[0], outcome=OCRComparisonOutcome.CONFLICTING),
            ),
        )
    calls = []

    class Provider:
        async def extract(self, *, output_schema, prompt_context, **kwargs):
            calls.append(prompt_context.current_region_hint)
            assert tuple(output_schema.model_fields) == ("invoice_number",)
            return ExtractionResult(
                output_schema.model_validate({"invoice_number": "SYNTHETIC-123"}),
                (
                    FieldEvidence(
                        "invoice_number",
                        EvidenceSource.VISUAL,
                        1,
                        ("SYNTHETIC-123",),
                        Readability.READABLE,
                        (),
                    ),
                ),
                (),
            )

    class Comparison:
        async def compare_bound(self, *, result, **kwargs):
            return replace(
                result,
                ocr_comparisons=(
                    replace(
                        result.ocr_comparisons[0],
                        outcome=OCRComparisonOutcome.CORROBORATED,
                        vision_candidates=("SYNTHETIC-123",),
                        review_required=False,
                    ),
                ),
            )

    engine = object.__new__(VisionExtractionService)
    engine._provider = Provider()
    engine._targeted_reread_mode = "off"
    engine._model_calls = None
    with BytesIO() as output:
        Image.new("RGB", (400, 300), "white").save(output, format="PNG")
        page = VisionImage(output.getvalue(), "image/png", 1, 400, 300)
    result = await engine._targeted_reread(
        baseline,
        (page,),
        InvoiceExtraction,
        VisionPromptContext(focus_field_paths=("invoice_number",)),
        "tenant-1",
        "synthetic-document",
        "InvoiceExtraction",
        None,
        Comparison(),
        "apply",
    )
    if conflicted:
        assert result is baseline
        assert not calls
    else:
        assert len(calls) == 1
        assert result.invoice.invoice_number == "SYNTHETIC-123"
        assert "targeted_region_reread" in result.field_evidence[0].validation_signals


@pytest.mark.parametrize("native_width", [1200, 682, 240])
def test_validator_does_not_average_away_unverified_association(service, definitions, native_width):
    baseline = current_result(service, definitions)
    baseline = replace(
        baseline,
        invoice=baseline.invoice.model_copy(update={"invoice_number": "SYNTHETIC-123"}),
        field_evidence=(
            replace(
                baseline.field_evidence[0],
                candidate_values=("SYNTHETIC-123",),
                readability=Readability.READABLE,
            ),
        ),
        page_quality=(PageQuality(1, native_width, 1200, 1.0),),
        ocr_comparisons=(
            replace(
                baseline.ocr_comparisons[0],
                outcome=OCRComparisonOutcome.CORROBORATED,
                vision_candidates=("SYNTHETIC-123",),
                review_required=False,
            ),
        ),
    )
    validator = EvidenceBasedExtractionValidator(
        ValidationPolicy(ValidationThresholds(), {}),
        PydanticInvoiceSchemaInspector(),
    )
    decision = next(
        item
        for item in validator.validate(baseline).field_decisions
        if item.field_path == "invoice_number"
    )
    assert decision.route is ValidationRoute.ACCEPTED
    resolution = next(signal for signal in decision.signals if signal.rule == "image_resolution")
    assert resolution.observed_value["width"] == native_width
    assert resolution.verdict.value == ("warning" if native_width < 800 else "passed")
    legacy = replace(
        baseline,
        field_binding_evidence=(
            replace(baseline.field_binding_evidence[0], association_verified=False),
        ),
    )
    decision = next(
        item
        for item in validator.validate(legacy).field_decisions
        if item.field_path == "invoice_number"
    )
    assert decision.route is ValidationRoute.REVIEW_REQUIRED
    assert any(
        item.rule == "current_field_association" and item.score == 0 for item in decision.signals
    )


@pytest.mark.parametrize("blocked", [None, "unverified", "missing_role", "conflict", "type"])
def test_complete_current_party_evidence_needs_no_reread(service, definitions, blocked):
    from invoice_intelligence.domain.extraction import ExtractionAnomaly

    anchor = raw("公司名称: Synthetic Co")
    link = accepted(association(service, definitions, anchor, (anchor,)), "company_name")
    baseline = current_result(service, definitions)
    value = "Synthetic Co"
    result = replace(
        baseline,
        invoice=baseline.invoice.model_copy(update={"company_name": value}),
        field_evidence=(
            FieldEvidence(
                "company_name",
                EvidenceSource.VISUAL,
                1,
                (value,),
                Readability.READABLE,
                ("targeted_region_reread",) if blocked else (),
            ),
        ),
        ocr_observations=(
            replace(
                baseline.ocr_observations[0],
                field_path="company_name",
                candidate_values=(value,),
                bounding_box=anchor.bounding_box,
            ),
        ),
        field_binding_evidence=(link,),
        page_quality=(PageQuality(1, 1200, 1200, 1.0),),
        ocr_comparisons=(
            replace(
                baseline.ocr_comparisons[0],
                canonical_field_path="company_name",
                vision_candidates=(value,),
                ocr_candidates=(value,),
                outcome=OCRComparisonOutcome.CORROBORATED,
                review_required=False,
            ),
        ),
    )
    if blocked in {"unverified", "missing_role"}:
        result = replace(
            result,
            field_binding_evidence=(
                replace(
                    link,
                    association_verified=False if blocked == "unverified" else True,
                    role_support=() if blocked == "missing_role" else link.role_support,
                ),
            ),
        )
    elif blocked == "conflict":
        result = replace(
            result,
            ocr_comparisons=(
                replace(
                    result.ocr_comparisons[0],
                    outcome=OCRComparisonOutcome.CONFLICTING,
                    review_required=True,
                ),
            ),
        )
    elif blocked == "type":
        result = replace(
            result,
            anomalies=(
                ExtractionAnomaly(
                    "vision_provider_type_mismatch",
                    "synthetic error",
                    "company_name",
                    1,
                ),
            ),
        )
    validator = EvidenceBasedExtractionValidator(
        ValidationPolicy(ValidationThresholds(), {}),
        PydanticInvoiceSchemaInspector(),
    )
    decision = next(
        item
        for item in validator.validate(result).field_decisions
        if item.field_path == "company_name"
    )
    assert decision.route is (
        ValidationRoute.ACCEPTED if blocked is None else ValidationRoute.REVIEW_REQUIRED
    )


def test_verified_detail_boundary_blocks_above_voucher_value_search(service, definitions):
    anchor = raw("凭证号", (20, 70, 80, 90))
    header = raw("数量", (20, 100, 80, 120))
    items = (
        anchor,
        header,
        raw("单价", (100, 100, 160, 120)),
        raw("金额", (180, 100, 240, 120)),
        raw("2", (30, 130, 50, 150)),
        raw("5.00", (110, 130, 150, 150)),
    )
    assert not service._is_local_value_candidate(anchor, header, items, definitions)
    assert not service._is_local_value_candidate(anchor, items[-2], items, definitions)
    assert service._is_local_value_candidate(anchor, header, items[:2], definitions)


def test_review_projects_all_competing_boxes_and_unverified_binding(service, definitions):
    first = raw("发票号: SYNTHETIC-A")
    second = raw("发票号: SYNTHETIC-B", (10.0, 60.0, 180.0, 80.0))
    links = service._check_association_competition(
        [
            accepted(association(service, definitions, item, (first, second)), "invoice_number")
            for item in (first, second)
        ]
    )
    baseline = replace(current_result(service, definitions), field_binding_evidence=tuple(links))
    decisions = (
        FieldDecision(
            "invoice_number",
            None,
            (),
            (),
            0.0,
            ValidationRoute.REVIEW_REQUIRED,
            None,
        ),
    )
    request = InvoiceWorkflowNodes._review_request(decisions, baseline)
    assert len(request.field_bindings) == 2
    candidates = [
        item for item in request.evidence_sources if item.source_id.startswith("association:")
    ]
    assert len(candidates) == 2
    assert {item.candidate_values for item in candidates} == {("SYNTHETIC-A",), ("SYNTHETIC-B",)}
    assert all("current_association_verified" not in item.reason_codes for item in candidates)
    assert all("current_association_unverified" in item.reason_codes for item in candidates)


def test_review_alternate_field_does_not_inherit_verified_or_catalog_label(service, definitions):
    anchor = raw("发票号: SYNTHETIC-123")
    link = accepted(association(service, definitions, anchor, (anchor,)), "invoice_number")
    alternate = replace(link.association_candidates[0], field_path="po_number")
    link = replace(link, association_candidates=(*link.association_candidates, alternate))
    baseline = replace(current_result(service, definitions), field_binding_evidence=(link,))
    request = InvoiceWorkflowNodes._review_request(
        tuple(
            FieldDecision(path, None, (), (), 0.0, ValidationRoute.REVIEW_REQUIRED, None)
            for path in ("invoice_number", "po_number")
        ),
        baseline,
    )
    candidates = [
        item for item in request.evidence_sources if item.source_id.startswith("association:")
    ]
    selected = next(item for item in candidates if item.field_path == "invoice_number")
    alternate = next(item for item in candidates if item.field_path == "po_number")
    assert "current_association_verified" in selected.reason_codes
    assert "current_association_unverified" in alternate.reason_codes
    assert "current_association_verified" not in alternate.reason_codes
    assert "current_catalog_label:invoice_number" not in alternate.reason_codes


def test_missing_visual_field_keeps_verified_ocr_label_and_value_in_review(service, definitions):
    anchor = raw("批次号: SYNTHETIC-BATCH")
    link = accepted(association(service, definitions, anchor, (anchor,)), "batch_code")
    assert link.association_verified
    baseline = replace(current_result(service, definitions), field_binding_evidence=(link,))
    review = InvoiceWorkflowNodes._review_request(
        (
            FieldDecision(
                "batch_code",
                None,
                ("SYNTHETIC-BATCH",),
                (),
                0.0,
                ValidationRoute.REVIEW_REQUIRED,
                None,
            ),
        ),
        baseline,
    )
    assert review.field_bindings == (link,)
    assert review.fields[0].current_value is None
    unrelated = InvoiceWorkflowNodes._review_request(
        (
            FieldDecision(
                "buyer_name",
                None,
                (),
                (),
                0.0,
                ValidationRoute.REVIEW_REQUIRED,
                None,
            ),
        ),
        baseline,
    )
    assert unrelated.field_bindings == ()


@pytest.mark.parametrize(
    "label,value,readability,page,ambiguous,expected",
    [
        ("入账日期", "2026/01/03", Readability.READABLE, 1, False, "date"),
        ("入账日期", "20260103", Readability.READABLE, 1, False, "date"),
        ("入账日期", "2026/01/03 09:30:00", Readability.READABLE, 1, False, "date"),
        ("入账日期", "unreadable", Readability.READABLE, 1, False, "date"),
        ("开票日期", "2026/01/03", Readability.READABLE, 1, False, "date"),
        ("未知日期", "2026/01/03", Readability.READABLE, 1, False, "date"),
        ("入账日期", "2026/01/03", Readability.UNREADABLE, 1, False, "date"),
        ("入账日期", "2026/01/03", Readability.READABLE, 2, False, "date"),
        ("入账日期", "2026/01/03", Readability.READABLE, 1, True, "date"),
    ],
)
@pytest.mark.parametrize("observed_type", ["date", "datetime"])
def test_visual_date_type_requires_explicit_label_and_readable_current_candidate(
    service,
    definitions,
    label,
    value,
    readability,
    page,
    ambiguous,
    expected,
    observed_type,
):
    baseline = current_result(service, definitions)
    evidence = replace(
        baseline.field_binding_evidence[0],
        observed_label=label,
        normalized_label=label,
        observed_value_type=observed_type,
        binding_decision=None,
        association_verified=False,
        association_candidates=(),
        current_value_text=None,
        current_value_box=None,
        current_value_unique=False,
    )
    baseline = replace(
        baseline,
        field_evidence=(
            FieldEvidence(
                "bookkeeping_datetime",
                EvidenceSource.VISUAL,
                page,
                (value,),
                readability,
                (),
                ambiguous=ambiguous,
            ),
        ),
    )
    normalized = VisionExtractionService._normalize_visual_date_type(
        baseline,
        evidence,
        definitions,
    )
    unchanged = (
        label not in {"入账日期", "开票日期"}
        or value in {"20260103", "unreadable"}
        or label == "开票日期"
        or readability is Readability.UNREADABLE
        or page != 1
        or ambiguous
    )
    assert normalized.observed_value_type == (observed_type if unchanged else expected)
    assert normalized.current_value_text is None
    assert not normalized.association_verified


@pytest.mark.asyncio
async def test_binding_failure_keeps_candidates_without_blocking_review(service, definitions):
    async def unavailable(request):
        raise TimeoutError("synthetic failure")

    service._binding_service = SimpleNamespace(minimum_candidate_margin=0.15, bind=unavailable)
    service._schema_version = "4.0.0"
    anchor = raw("发票号: SYNTHETIC-123")
    _, unresolved, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=(anchor,),
    )
    assert "invoice_number" in unresolved
    assert len(links) == 1 and links[0].binding_decision is None
    baseline = replace(current_result(service, definitions), field_binding_evidence=links)
    request = InvoiceWorkflowNodes._review_request(
        (
            FieldDecision(
                "invoice_number",
                None,
                (),
                (),
                0.0,
                ValidationRoute.REVIEW_REQUIRED,
                None,
            ),
        ),
        baseline,
    )
    assert not request.field_bindings
    assert any(item.source_id.startswith("association:") for item in request.evidence_sources)


@pytest.mark.asyncio
async def test_equal_amounts_in_distinct_information_boxes_remain_independent(service, definitions):
    stub_binding(service)
    observations = (
        raw("金额: 120.00", (10.0, 10.0, 160.0, 30.0)),
        raw("税额: 0", (220.0, 10.0, 310.0, 30.0)),
        raw("价税合计: 120.00", (10.0, 70.0, 180.0, 90.0)),
    )
    bound, unresolved, links = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=observations,
    )
    assert not unresolved
    assert all(item.association_verified for item in links)
    values = {item.field_path: item.candidate_values for item in bound}
    assert values["invoice_total_tax_amount"] == ("0",)
    assert values["invoice_total_amount"] == values["invoice_total_tax_price"] == ("120.00",)


@pytest.mark.asyncio
async def test_similar_identifiers_and_dates_do_not_copy_between_fields(service, definitions):
    stub_binding(service)
    observations = (
        raw("发票号: SYNTHETIC-1", (10.0, 10.0, 160.0, 30.0)),
        raw("PO号: SYNTHETIC-2", (220.0, 10.0, 420.0, 30.0)),
        raw("开票日期: 2026-01-02", (10.0, 70.0, 190.0, 90.0)),
        raw("入账日期: 2026-01-03", (220.0, 70.0, 410.0, 90.0)),
        raw("DN/CN: DN", (10.0, 130.0, 160.0, 150.0)),
    )
    bound, unresolved, _ = await service._bind_raw_observations(
        tenant_id="tenant-1",
        document_id="synthetic-document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=observations,
    )
    assert not unresolved
    values = {item.field_path: item.candidate_values for item in bound}
    assert values["invoice_number"] == ("SYNTHETIC-1",)
    assert values["po_number"] == ("SYNTHETIC-2",)
    assert values["invoice_date"] == ("2026-01-02",)
    assert values["bookkeeping_datetime"] == ("2026-01-03",)
    assert values["is_seal"] == ("DN",)
