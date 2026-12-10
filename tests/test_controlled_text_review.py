"""隔离验证复核身份、无损格式和保守恢复；不访问模型。"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.controlled_text_review import (
    ControlledTextReviewService,
)
from invoice_intelligence.application.services.text_review_observation import observe_text_review
from invoice_intelligence.domain.extraction import CurrentEvidenceReview
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.value_normalization import (
    NORMALIZATION_VERSION,
    comparable_value,
    field_kind,
    format_candidate,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import IdempotencyRequestRow
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec
from invoice_intelligence.workflow.graph import _route_after_context
from tests.test_current_evidence_review import candidate, selection
from tests.test_field_pattern_matching import fixture


@pytest.mark.parametrize(
    "path,left,right,equal",
    [
        ("currency", "人民币 (CNY)", "人民币（CNY）", True),
        ("currency", "CNY", "CN Y", False),
        ("currency", "$", "USD", False),
        ("invoice_number", "001-23", "00123", False),
        ("invoice_number", "00123", "123", False),
        ("invoice_number", "AB 01", "AB01", False),
        ("company_name", "示例（甲）公司", "示例(甲)公司", True),
        ("company_name", "Example Co", "ExampleCo", False),
        ("invoice_remark", "第一行\n第二行", "第一行 第二行", False),
        ("invoice_total_amount", "1,234.00", "1234", True),
        ("invoice_total_tax_amount", "0.00", "0", True),
        ("invoice_date", "2026年10月17日", "2026-10-17", True),
    ],
)
def test_lossless_comparison(path, left, right, equal):
    kind = field_kind(path)
    assert (comparable_value(left, kind) == comparable_value(right, kind)) is equal


@pytest.mark.parametrize(
    "path,value,rule,expected",
    [
        ("invoice_total_amount", "1,234.00", "amount_decimal", "1234.00"),
        ("invoice_total_amount", "1.234,56", "amount_decimal", None),
        ("invoice_number", "00123", "amount_decimal", None),
        ("invoice_date", "2026/10/17", "calendar_date", "2026-10-17"),
        ("invoice_date", "不明确", "calendar_date", None),
        ("currency", "人民币 （CNY）", "currency_parentheses", "人民币(CNY)"),
    ],
)
def test_server_format_rules(path, value, rule, expected):
    assert format_candidate(path, value, rule) == expected


def test_format_suggestion_cannot_retype_identifier_or_supply_value():
    from pydantic import ValidationError

    from invoice_intelligence.application.ports.current_evidence_review import (
        CurrentEvidenceReferenceError,
        validate_selections,
    )

    with pytest.raises(CurrentEvidenceReferenceError):
        validate_selections((candidate(),), (selection(format_rule="amount_decimal"),))
    with pytest.raises(ValidationError):
        selection(formatted_value="invented")


def test_old_and_new_evidence_contracts_round_trip():
    _, _, baseline, _, _, _, _ = fixture()
    codec = PydanticExtractionStateCodec()
    for review in (
        CurrentEvidenceReview(
            "invoice_number", "selected", "r00", ("label",), "current_structure_support"
        ),
        CurrentEvidenceReview(
            "invoice_number",
            "selected",
            "r00",
            ("label",),
            "current_structure_support",
            normalization_version=NORMALIZATION_VERSION,
            application_reason="binding_score_insufficient",
            input_snapshot_checksum="a" * 64,
        ),
    ):
        result = replace(baseline, current_evidence_reviews=(review,))
        assert codec.load(codec.dump(result), InvoiceExtraction).current_evidence_reviews == (
            review,
        )


@pytest.fixture
def execution(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'review.sqlite'}")
    IdempotencyRequestRow.__table__.create(engine)
    codec = PydanticExtractionStateCodec()
    repository = SQLAlchemyBusinessRepository(engine, codec)
    _, document, baseline, _, _, _, _ = fixture()
    kwargs = dict(
        tenant_id="tenant",
        run_id="run-synthetic",
        document_id=document.document_id,
        checksum=document.checksum,
        baseline=baseline,
        output_schema=InvoiceExtraction,
        policy_snapshot={"mode": "shadow", "version": "test"},
    )
    documents = SimpleNamespace(get_document=AsyncMock(return_value=document))
    yield ControlledTextReviewService(repository, codec, documents), kwargs
    engine.dispose()


@pytest.mark.asyncio
async def test_saved_result_reused_after_worker_recreation(execution):
    service, kwargs = execution
    execute = AsyncMock(return_value=kwargs["baseline"])
    first = await service.execute(**kwargs, execute=execute)
    restarted = ControlledTextReviewService(service._repository, service._codec, service._documents)
    with observe_text_review() as record:
        second = await restarted.execute(**kwargs, execute=execute)
    assert record.outcome == "saved_review_reused"
    assert service._codec.dump(second) == service._codec.dump(first)
    assert second.raw_ocr_observations == first.raw_ocr_observations
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_timeout_does_not_resend_and_input_drift_is_rejected(execution):
    service, kwargs = execution
    execute = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        await service.execute(**kwargs, execute=execute)
    with observe_text_review() as record:
        recovered = await service.execute(**kwargs, execute=execute)
    assert record.outcome == "previous_execution_unconfirmed"
    assert recovered.anomalies[-1].code == "text_review.execution_unconfirmed"
    assert recovered.invoice == kwargs["baseline"].invoice
    execute.assert_awaited_once()
    with pytest.raises(ResourceConflictError):
        await service.execute(**{**kwargs, "checksum": "c" * 64}, execute=execute)


@pytest.mark.asyncio
async def test_concurrent_workers_only_one_executes(execution):
    service, kwargs = execution
    started, finish = asyncio.Event(), asyncio.Event()

    async def execute():
        started.set()
        await finish.wait()
        return kwargs["baseline"]

    first = asyncio.create_task(service.execute(**kwargs, execute=execute))
    await started.wait()
    try:
        duplicate = await service.execute(**kwargs, execute=execute)
        assert duplicate.anomalies[-1].code == "text_review.execution_unconfirmed"
    finally:
        finish.set()
        await first


@pytest.mark.asyncio
async def test_tenant_and_run_are_separate(execution):
    service, kwargs = execution
    execute = AsyncMock(return_value=kwargs["baseline"])
    for scope in ({}, {"tenant_id": "other"}, {"run_id": "other"}):
        await service.execute(**{**kwargs, **scope}, execute=execute)
    assert execute.await_count == 3


def test_no_memory_route_is_opt_in():
    state = {"status": "running", "correction_context": [], "reviewed_example_context": None}
    assert _route_after_context(state) == "validate_extraction"
    assert (
        _route_after_context({**state, "controlled_text_review_requested": True})
        == "extract_invoice"
    )


@pytest.mark.asyncio
async def test_shadow_never_applies_suggestion(monkeypatch):
    from invoice_intelligence.application.ports.current_evidence_review import (
        CurrentEvidenceBatchResult,
        TextFieldReview,
    )
    from invoice_intelligence.application.services.field_pattern_matching import (
        FieldPatternMatchingService,
    )
    from invoice_intelligence.application.services.vision_extraction import VisionExtractionService

    _, document, baseline, _, _, _, documents = fixture()
    values = dict.fromkeys(InvoiceExtraction.model_fields)
    values["invoice_number"] = "000123"
    baseline = replace(baseline, invoice=InvoiceExtraction.model_validate(values))
    provider = SimpleNamespace(
        suggest_review_batch=AsyncMock(return_value=CurrentEvidenceBatchResult((), (), tuple(
            TextFieldReview(field_path=path, outcome="selected" if path == "invoice_number"
                            else "insufficient",
                            candidate_id="r00" if path == "invoice_number" else None)
            for path in InvoiceExtraction.model_fields
        )))
    )
    service = SimpleNamespace(
        _controlled_text_review_mode="shadow",
        _pattern_matching_service=FieldPatternMatchingService(
            provider=provider, verify_reference=None, documents=documents
        ),
        _field_semantic_catalog=SimpleNamespace(
            prompt_catalog=AsyncMock(
                return_value=SimpleNamespace(
                    definitions=tuple(
                        SimpleNamespace(
                            canonical_field_path=path,
                            display_name=path,
                            description="字段",
                            value_type="string",
                        ) for path in InvoiceExtraction.model_fields
                    )
                )
            )
        ),
        _ocr_comparison_service=SimpleNamespace(_binding_service=AsyncMock()),
    )
    monkeypatch.setattr(
        "invoice_intelligence.application.services.current_evidence_review.review_candidates",
        lambda result, paths: (candidate(),),
    )
    result = await VisionExtractionService.match_baseline_patterns(
        service, document, baseline, "tenant", None, review_paths=("invoice_number",)
    )
    assert result.invoice is baseline.invoice
    assert result.field_binding_evidence == baseline.field_binding_evidence
    review = next(r for r in result.current_evidence_reviews if r.field_path == "invoice_number")
    assert review.application_reason == "shadow_only"
    assert all(r.applied is False for r in result.current_evidence_reviews)
    assert len(result.current_evidence_reviews) == 18
    provider.suggest_review_batch.assert_awaited_once()


def test_settings_default_off():
    from invoice_intelligence.config.settings import Settings

    assert Settings.model_fields["controlled_text_review_mode"].default == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,reason",
    [
        ("valid", "verified"),
        ("wrong_value", "source_conflict"),
        ("role", "role_conflict"),
        ("score", "binding_score_insufficient"),
    ],
)
async def test_enabled_review_keeps_value_source_and_score_gates(case, reason):
    from invoice_intelligence.application.services.current_evidence_review import (
        apply_review_choices,
    )
    from invoice_intelligence.domain.field_semantics import FieldBindingStatus
    from tests.test_pattern_requalification import setup_binding

    _, link, _, _ = setup_binding()
    _, _, baseline, _, _, _, _ = fixture()
    fields = dict.fromkeys(InvoiceExtraction.model_fields)
    fields["invoice_number"] = "000123" if case != "wrong_value" else "999999"
    invoice = InvoiceExtraction.model_validate(fields)
    if case == "role":
        link = replace(link, role_conflicts=("buyer_name",), association_verified=False)
    status = FieldBindingStatus.REVIEW_REQUIRED if case == "score" else FieldBindingStatus.ACCEPTED
    summary = replace(
        link.binding_decision,
        status=status,
        selected_canonical_field_path=None if case == "score" else "invoice_number",
        requires_review=case == "score",
    )
    bind = AsyncMock(
        return_value=SimpleNamespace(
            status=status,
            selected_canonical_field_path="invoice_number",
            document_type="InvoiceExtraction",
            to_summary=lambda: summary,
        )
    )
    service = SimpleNamespace(
        _binding_service=SimpleNamespace(bind=bind),
        _schema_version="5.0.0",
        compare_bound=AsyncMock(side_effect=lambda **kwargs: kwargs["result"]),
    )
    review = CurrentEvidenceReview(
        "invoice_number",
        "selected",
        "r00",
        ("label",),
        "current_structure_support",
        normalization_version=NORMALIZATION_VERSION,
    )
    result = await apply_review_choices(
        service,
        "tenant",
        replace(
            baseline,
            invoice=invoice,
            field_binding_evidence=(link,),
            current_evidence_reviews=(review,),
        ),
        (candidate(),),
    )
    assert result.invoice is invoice
    assert result.current_evidence_reviews[0].application_reason == reason
    assert result.current_evidence_reviews[0].applied is (case == "valid")
    if case in {"wrong_value", "role"}:
        bind.assert_not_awaited()


@pytest.mark.asyncio
async def test_cached_result_requires_current_document_access(execution):
    service, kwargs = execution
    execute = AsyncMock(return_value=kwargs["baseline"])
    await service.execute(**kwargs, execute=execute)
    service._documents.get_document.return_value = None
    with pytest.raises(ResourceConflictError):
        await service.execute(**kwargs, execute=execute)
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_racing_claims_and_failed_response_save_never_repeat_send(execution):
    service, kwargs = execution
    execute = AsyncMock(return_value=kwargs["baseline"])
    results = await asyncio.gather(*(
        service.execute(**kwargs, execute=execute) for _ in range(2)
    ))
    assert len(results) == 2
    execute.assert_awaited_once()
    other = {**kwargs, "run_id": "run-save-failed"}
    original = service._repository.complete_idempotency
    service._repository.complete_idempotency = AsyncMock(side_effect=RuntimeError("synthetic"))
    try:
        with pytest.raises(RuntimeError, match="synthetic"):
            await service.execute(**other, execute=execute)
    finally:
        service._repository.complete_idempotency = original
    result = await service.execute(**other, execute=execute)
    assert result.anomalies[-1].code == "text_review.execution_unconfirmed"
    assert execute.await_count == 2
