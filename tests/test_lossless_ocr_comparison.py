from datetime import datetime
from decimal import Decimal

import pytest

from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    DeterministicMultiSourceOCRComparisonService,
    OCRComparisonPolicy,
    _ValueKind,
)
from invoice_intelligence.domain.extraction import OCRComparisonOutcome, OCRFieldObservation
from invoice_intelligence.domain.field_semantics import (
    FieldBindingStatus,
    FieldSemanticCatalogVersion,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.temporal import parse_current_datetime
from invoice_intelligence.infrastructure.corrections.scopes import PydanticCorrectionScopeResolver


@pytest.mark.parametrize("left,right,kind", [
    ("Ab-001", "ab001", _ValueKind.IDENTIFIER),
    ("0012", "12", _ValueKind.IDENTIFIER),
    ("AB/12", "AB12", _ValueKind.IDENTIFIER),
    ("Example (North) Ltd", "Example North Ltd", _ValueKind.NAME),
    ("EXAMPLE Ltd", "Example Ltd", _ValueKind.NAME),
    ("Example Ltd.", "Example Ltd", _ValueKind.NAME),
])
def test_distinct_strings_do_not_corroborate(left, right, kind):
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    assert service._normalize_comparable(left, kind) != service._normalize_comparable(right, kind)


@pytest.mark.parametrize("kind", [_ValueKind.IDENTIFIER, _ValueKind.NAME])
def test_outer_whitespace_is_lossless(kind):
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    assert service._normalize_comparable("  Ab-001  ", kind) == "Ab-001"


@pytest.mark.parametrize("ocr_value,status,expected", [
    ("000124", FieldBindingStatus.ACCEPTED, OCRComparisonOutcome.CONFLICTING),
    ("000123", FieldBindingStatus.ACCEPTED, OCRComparisonOutcome.UNRESOLVED),
    ("000124", FieldBindingStatus.REVIEW_REQUIRED, OCRComparisonOutcome.UNRESOLVED),
])
def test_unresolved_binding_preserves_real_accepted_source_conflicts(ocr_value, status, expected):
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    service._policy = OCRComparisonPolicy(version="synthetic")
    definition = next(item for item in PydanticCorrectionScopeResolver(
        vendor_feature_fields=(), template_feature_fields=(),
    ).read_field_semantics(InvoiceExtraction, "4.0.0", FieldSemanticCatalogVersion("synthetic"))
                      if item.canonical_field_path == "invoice_number")
    result, = service._compare_paths(
        vision={"invoice_number": ("000123",)},
        observations=(OCRFieldObservation(
            "invoice_number", 1, (ocr_value,), source_id="current",
            provider_name="stub", provider_version="1", model_version="1",
            binding_status=status,
        ),),
        definitions={"invoice_number": definition},
        unresolved={"invoice_number": {"field_binding.score_below_acceptance"}},
        unavailable=False, partial_unavailable=False, provider_anomalies=(),
    )
    assert result.outcome is expected
    assert result.review_required
    assert "field_binding.score_below_acceptance" in result.reason_codes
    assert "ocr_comparison.field_binding_unresolved" in result.reason_codes
    assert bool(result.conflicting_sources) == (expected is OCRComparisonOutcome.CONFLICTING)
    assert ("ocr_comparison.source_conflict" in result.reason_codes) == (
        expected is OCRComparisonOutcome.CONFLICTING
    )


def test_decimal_grouping_and_scale_still_match():
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    assert service._normalize_comparable("1,200.00", _ValueKind.AMOUNT) == Decimal("1200.0")


@pytest.mark.parametrize("value", [
    "20260103", "2026-02-30T09:00:00", "2026-01-03 trailing",
])
def test_calendar_day_rejects_invalid_or_unstructured_text(value):
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    assert parse_current_datetime(value) is None
    assert service._normalize_comparable(value, _ValueKind.DATETIME) is None


@pytest.mark.parametrize("value", [
    "2026-01-03", "2026/01/03", "2026年1月3日", "2026-01-03T25:00:00",
    "2026-01-03T09:30:00", "2026/01/03 09:30:00", "2026年1月3日 09:30:00",
    "2026年1月3日9时30分", "2026-01-03T23:59:59-08:00",
])
def test_datetime_uses_calendar_day_and_ignores_clock(value):
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    assert service._normalize_comparable(value, _ValueKind.DATETIME) == datetime(2026, 1, 3)


def test_different_current_times_corroborate_only_when_calendar_day_matches():
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    assert service._normalize_comparable("2026-01-03T09:00:00", _ValueKind.DATETIME) == (
        service._normalize_comparable("2026-01-03T10:00:00", _ValueKind.DATETIME)
    )
    assert service._normalize_comparable("2026-01-03T09:00:00", _ValueKind.DATETIME) != (
        service._normalize_comparable("2026-01-04T09:00:00", _ValueKind.DATETIME)
    )


@pytest.mark.parametrize("value", ["2026-01-03 garbage"])
def test_date_does_not_silently_discard_trailing_text(value):
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    assert service._normalize_comparable(value, _ValueKind.DATE) is None


@pytest.mark.parametrize("left,right", [
    ("Example（North） Ltd", "Example(North) Ltd"),
    ("Example，Ltd", "Example,Ltd"),
])
def test_explicit_name_punctuation_compatibility_preserves_originals(left, right):
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    assert service._normalize_comparable(left, _ValueKind.NAME) == service._normalize_comparable(
        right, _ValueKind.NAME,
    )
    assert (
        service._normalize_comparable(left, _ValueKind.IDENTIFIER)
        != service._normalize_comparable(right, _ValueKind.IDENTIFIER)
    )
    assert left != right


@pytest.mark.parametrize("left,right", [
    ("Example，Ltd", "ExampleLtd"),
    ("EXAMPLE（North）", "Example(North)"),
    ("Ｅxample", "Example"),
    ("Example①", "Example1"),
    ("Example【North】", "Example(North)"),
    ("Example (North)", "Example(North)"),
])
def test_unapproved_unicode_folding_or_symbol_deletion_remains_distinct(left, right):
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    assert service._normalize_comparable(left, _ValueKind.NAME) != service._normalize_comparable(
        right, _ValueKind.NAME,
    )
