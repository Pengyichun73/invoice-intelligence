"""日期前缀隔离及受控后缀等价回归。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.services.field_semantic_catalog import FieldSemanticCatalog
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    DeterministicMultiSourceOCRComparisonService,
)
from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionResult,
    FieldEvidence,
    Readability,
)
from invoice_intelligence.domain.field_semantics import field_label_matches
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.corrections.scopes import PydanticCorrectionScopeResolver
from tests.test_pattern_requalification import setup_binding


@pytest.mark.parametrize(
    "path,label,expected,matched",
    [
        ("bookkeeping_datetime", "入账时间", "入账日期", True),
        ("bookkeeping_datetime", "入 账 时 间", "入账日期", True),
        ("invoice_date", "开票时间", "开票日期", True),
        ("invoice_date", "入账时间", "开票日期", False),
        ("bookkeeping_datetime", "开票时间", "入账日期", False),
        ("bookkeeping_datetime", "付款时间", "入账日期", False),
        ("bookkeeping_datetime", "入账日期范围", "入账日期", False),
        ("invoice_date", "首次开票时间", "开票日期", False),
        ("company_name", "公司时间", "公司日期", False),
    ],
)
def test_date_label_policy(path, label, expected, matched):
    assert field_label_matches(path, label, expected) is matched


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,label",
    [
        ("bookkeeping_datetime", "入账时间"),
        ("invoice_date", "开票时间"),
    ],
)
async def test_date_catalog_recall_and_semantic_gate_share_policy(path, label):
    service, link, definitions, _ = setup_binding()
    catalog = object.__new__(FieldSemanticCatalog)
    catalog.list_definitions = AsyncMock(return_value=definitions)
    link = replace(link, observed_label=label, normalized_label=label, observed_value_type="date")
    candidates = await catalog.find_binding_candidates("tenant", "InvoiceExtraction", link)
    by_path = {item.canonical_field_path: item for item in candidates}
    assert by_path[path].alias_match_score == 1.0
    scored = service._score_candidates(
        evidence=link,
        definitions=definitions,
        exact_by_path=by_path,
        retrieved_by_path={},
        reranked=((path, 0.9),),
    )
    target = next(item for item in scored if item.canonical_field_path == path)
    assert "field_binding.date_label_exact_match_required" not in target.rule_failures
    comparison = object.__new__(DeterministicMultiSourceOCRComparisonService)
    match = comparison._match_label(label, definitions)
    assert match is not None
    assert match.candidate_paths == (path,)


@pytest.mark.asyncio
@pytest.mark.parametrize("path,label", [
    ("bookkeeping_datetime", "入账日期"), ("invoice_date", "开票日期"),
])
@pytest.mark.parametrize("hint", ["date-like string", "date string", None])
async def test_unknown_visual_date_hint_is_parsed_before_binding(path, label, hint):
    binding, link, definitions, _ = setup_binding()
    visual = replace(
        link, observed_label=label, normalized_label=label, observed_value_type=hint,
        binding_decision=None, current_value_text=None, current_value_box=None,
        current_value_source=None, current_value_unique=False, association_verified=False,
        association_candidates=(), bounding_box=None,
    )
    result = ExtractionResult(
        invoice=InvoiceExtraction.model_validate({
            **dict.fromkeys(InvoiceExtraction.model_fields), path: "2026-02-03",
        }),
        field_evidence=(FieldEvidence(
            path, EvidenceSource.VISUAL, 1, ("2026/02/03",), Readability.READABLE, (),
        ),), field_binding_evidence=(visual,), anomalies=(),
    )
    seen = []

    async def bind(request):
        seen.append(request.evidence)
        score, known, compatible = binding._value_type_compatibility(
            request.evidence.observed_value_type,
            next(d.value_type for d in definitions if d.canonical_field_path == path),
        )
        assert (score, known, compatible) == (1.0, True, True)
        return SimpleNamespace(candidates=(), to_summary=lambda: None)

    service = object.__new__(VisionExtractionService)
    service._schema_version = "4.0.0"
    service._field_semantic_binding_service = SimpleNamespace(bind=bind)
    service._field_semantic_catalog = SimpleNamespace(
        list_definitions=AsyncMock(return_value=definitions),
    )
    service._correction_scope_resolver = PydanticCorrectionScopeResolver(
        vendor_feature_fields=(), template_feature_fields=(),
    )
    normalized = await service._bind_field_labels(result, "tenant")
    service._field_semantic_catalog.list_definitions.assert_awaited_once()
    assert len(seen) == 1 and seen[0].observed_value_type == "date"
    assert normalized.invoice == result.invoice
    assert normalized.field_evidence == result.field_evidence
    assert normalized.field_binding_evidence[0].current_value_box is None
    assert not normalized.field_binding_evidence[0].association_verified


@pytest.mark.parametrize("case", [
    "invalid", "compact_number", "unreadable", "ambiguous", "wrong_page",
    "multiple", "wrong_label", "known_incompatible", "no_evidence",
])
def test_unknown_date_hint_does_not_supply_missing_or_conflicting_evidence(case):
    _, link, definitions, _ = setup_binding()
    field = FieldEvidence(
        "invoice_date", EvidenceSource.VISUAL, 1,
        ("2026/02/03",), Readability.READABLE, (),
    )
    visual = replace(
        link, observed_label="开票日期", normalized_label="开票日期",
        observed_value_type="date-like string", current_value_text=None,
        current_value_box=None, association_candidates=(), association_verified=False,
        current_value_unique=False, current_value_source=None,
    )
    if case in {"invalid", "compact_number"}:
        field = replace(field, candidate_values=(
            "2026/02/30" if case == "invalid" else "20260203",
        ))
    elif case == "unreadable":
        field = replace(field, readability=Readability.UNREADABLE)
    elif case == "ambiguous":
        field = replace(field, ambiguous=True)
    elif case == "wrong_page":
        field = replace(field, page_number=2)
    elif case == "multiple":
        field = replace(field, candidate_values=("2026/02/03", "2026/02/04"))
    elif case == "wrong_label":
        visual = replace(visual, observed_label="付款日期", normalized_label="付款日期")
    elif case == "known_incompatible":
        visual = replace(visual, observed_value_type="boolean")
    result = ExtractionResult(
        invoice=None, anomalies=(),
        field_evidence=() if case == "no_evidence" else (field,),
    )
    assert VisionExtractionService._normalize_visual_date_type(
        result, visual, definitions,
    ) == visual
