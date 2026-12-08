"""Paired evidence writes are atomic, tenant-scoped, and value-free."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.ports.memory_effectiveness import PairedBenefitRun
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_memory_benefit_results import (
    SQLAlchemyMemoryBenefitResultRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    MemoryBenefitJudgmentRow,
    MemoryBenefitRunRow,
)


@pytest.mark.asyncio
async def test_atomic_value_free_benefit_write_and_replay() -> None:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine, tables=[
        MemoryBenefitRunRow.__table__, MemoryBenefitJudgmentRow.__table__,
    ])
    repository = SQLAlchemyMemoryBenefitResultRepository(engine)
    now = datetime.now(UTC)
    run = PairedBenefitRun(
        run_id="run-1", tenant_id="tenant-a", status="completed",
        dataset_digest="a" * 64, schema_version="3.0.0",
        catalog_version="catalog-a", index_version="field-pattern-v1-a",
        model_version="model-a", prompt_version="prompt-a", case_count=1,
        template_group_count=1,
        metrics={"passed": False, "coverage_sufficient": False,
                 "review_reduction_vs_ocr": 0.0, "correct_field_delta": 0,
                 "wrong_auto_passes": 0, "p95_extra_ms": 0.0},
        scenarios=(), blocker_codes=("paired_coverage_below_minimum",),
        created_at=now, completed_at=now,
    )
    fields = {path: {
        "correct": True, "scorable": True, "review_required": False, "auto_accepted": True,
        "evidence_page_number": None, "raw_value": "PRIVATE-INVOICE",
    } for path in InvoiceExtraction.model_fields}
    rows = [{
        "case_id": "case-1", "variant": variant,
        "document_checksum": "b" * 64, "template_group": "group-a",
        "elapsed_ms": 100.0, "fields": fields,
    } for variant in ("vision", "vision_ocr", "vision_ocr_memory")]
    await repository.save_completed(run, rows)
    await repository.save_completed(run, rows)
    assert await repository.get_run("tenant-b", "run-1") is None
    assert (await repository.get_run("tenant-a", "run-1")).case_count == 1
    with Session(engine) as session:
        saved = session.scalars(select(MemoryBenefitJudgmentRow)).all()
        assert len(saved) == 3
        assert "PRIVATE-INVOICE" not in str(saved[0].fields_json)
    engine.dispose()


@pytest.mark.parametrize("status", [
    "source_scope_mismatch", "association_unverified", "role_conflicting",
    "party_assignment_unverified", "selected_association_unverified",
])
def test_current_association_diagnostics_survive_checkpoint(status: str) -> None:
    fields = {path: {
        "correct": False, "scorable": True, "review_required": True, "auto_accepted": False,
        "current_link_status": status, "reread_eligibility_reason": status,
    } for path in InvoiceExtraction.model_fields}
    row = {
        "case_id": "case-1", "variant": "vision_ocr_memory",
        "document_checksum": "b" * 64, "template_group": "group-a",
        "elapsed_ms": 100.0, "fields": fields,
        "schema_version": "4.0.0", "model_version": "model-a", "prompt_version": "prompt-a",
        "catalog_version": "catalog-a", "index_version": "index-a",
        "ocr_status": "available", "image_quality": "unknown", "error_category": "none",
        "gold_complete": True, "ocr_healthy": True, "index_source_overlap": False,
    }
    safe = SQLAlchemyMemoryBenefitResultRepository._safe_checkpoint_judgment(row)
    assert safe["fields"]["seller_name"]["current_link_status"] == status
    assert safe["fields"]["seller_name"]["reread_eligibility_reason"] == status
    fields["seller_name"]["current_link_status"] = "untrusted_free_text"
    with pytest.raises(ValueError, match="invalid evidence diagnostics"):
        SQLAlchemyMemoryBenefitResultRepository._safe_checkpoint_judgment(row)


@pytest.mark.parametrize("reason", ["eligible_label_anchor", "no_unique_ocr_comparison"])
def test_current_location_eligibility_diagnostics_are_value_free(reason: str) -> None:
    fields = {path: {
        "correct": False, "scorable": True, "review_required": True, "auto_accepted": False,
        "reread_eligibility_reason": reason, "raw_value": "PRIVATE-INVOICE",
    } for path in InvoiceExtraction.model_fields}
    safe = SQLAlchemyMemoryBenefitResultRepository._safe_judgment({
        "case_id": "case-1", "variant": "vision_ocr_memory",
        "document_checksum": "b" * 64, "template_group": "group-a",
        "elapsed_ms": 100.0, "fields": fields,
    })
    assert safe["fields"]["invoice_number"]["reread_eligibility_reason"] == reason
    assert "PRIVATE-INVOICE" not in str(safe)


@pytest.mark.parametrize("reason", ["pattern_requalified", "pattern_ranking_only"])
def test_pattern_application_funnel_survives_checkpoint(reason: str) -> None:
    fields = {path: {
        "correct": False, "scorable": True, "review_required": True, "auto_accepted": False,
    } for path in InvoiceExtraction.model_fields}
    funnel = {
        "approved_rule_fields": 3, "current_region_fields": 0,
        "retrieved_case_fields": 3, "focused_fields": 0,
        "reread_attempted_fields": 0, "reread_applied_fields": 0,
        "retrieval_candidate_fields": 18, "pattern_ranking_applied_fields": 3,
        "pattern_scoring_applied_fields": 2, "skip_reason": reason,
    }
    row = {
        "case_id": "case-1", "variant": "vision_ocr_memory",
        "document_checksum": "b" * 64, "template_group": "group-a",
        "elapsed_ms": 100.0, "fields": fields, "funnel": funnel,
        "schema_version": "4.0.0", "model_version": "model-a", "prompt_version": "prompt-a",
        "catalog_version": "catalog-a", "index_version": "index-a",
        "ocr_status": "available", "image_quality": "unknown", "error_category": "none",
        "gold_complete": True, "ocr_healthy": True, "index_source_overlap": False,
    }
    safe = SQLAlchemyMemoryBenefitResultRepository._safe_checkpoint_judgment(row)
    assert safe["funnel"] == funnel
    for invalid in (True, -1, 19, "2"):
        funnel["pattern_scoring_applied_fields"] = invalid
        with pytest.raises(ValueError, match="invalid funnel diagnostics"):
            SQLAlchemyMemoryBenefitResultRepository._safe_checkpoint_judgment(row)


@pytest.mark.asyncio
async def test_evaluator_output_persists_and_reloads_complete_checkpoint() -> None:
    from test_memory_benefit_evaluation import (
        RUNTIME_VERSIONS,
        _Catalog,
        _Extraction,
        _gold,
        _Leakage,
        _Retrieval,
        _Validator,
    )

    from invoice_intelligence.application.services.memory_benefit_evaluation import (
        MemoryBenefitEvaluationService,
    )
    from invoice_intelligence.domain.evaluation_jobs import EvaluationJob, EvaluationJobStatus
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_evaluation_jobs import (
        SQLAlchemyEvaluationJobRepository,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        DocumentRow,
        EvaluationJobReportRow,
        EvaluationJobRow,
        MemoryBenefitCheckpointRow,
        MemoryBenefitJobCaseRow,
    )

    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine, tables=[
        DocumentRow.__table__, EvaluationJobRow.__table__, MemoryBenefitJobCaseRow.__table__,
        MemoryBenefitCheckpointRow.__table__, EvaluationJobReportRow.__table__,
    ])
    now = datetime.now(UTC)
    gold = _gold()
    evaluator = MemoryBenefitEvaluationService(
        extraction_service=_Extraction(), validator=_Validator(), example_retrieval=_Retrieval(),
        leakage_repository=_Leakage(), field_semantic_catalog=_Catalog(),
        runtime_versions=RUNTIME_VERSIONS,
    )
    rows = await evaluator.run_case(tenant_id="isolated-tenant", gold=gold)
    versions = {key: rows[0][key] for key in RUNTIME_VERSIONS}
    job = EvaluationJob(
        job_id="checkpoint-job", tenant_id="isolated-tenant", snapshot_id=None,
        dataset_id="gold", dataset_version="a" * 64, schema_version="4.0.0",
        catalog_version=rows[0]["catalog_version"], index_version=rows[0]["index_version"],
        model_version=versions["model_version"], prompt_version=versions["prompt_version"],
        threshold_version="synthetic", status=EvaluationJobStatus.PENDING, attempt_count=0,
        next_attempt_at=None, lease_expires_at=None, worker_id=None, lease_token=None,
        failure_code=None, report=None, created_at=now, updated_at=now,
        evidence_class="memory_benefit",
    )
    try:
        with Session(engine) as session:
            session.add(DocumentRow(
                document_id=gold.document.document_id, tenant_id=job.tenant_id,
                storage_uri="memory://synthetic", mime_type="image/png",
                checksum=gold.document.checksum, size_bytes=1, storage_status="available",
                created_at=now,
            ))
            session.commit()
        await SQLAlchemyEvaluationJobRepository(engine).create_memory_benefit_job(
            job, "synthetic", "synthetic", (gold.document.document_id,),
        )
        repository = SQLAlchemyMemoryBenefitResultRepository(engine)
        await repository.save_checkpoint(
            job.tenant_id, job.job_id, gold.document.document_id, gold.document.checksum,
            "b" * 64, "a" * 64, "c" * 64, rows,
        )
        restored = await repository.get_checkpoint(
            job.tenant_id, job.job_id, gold.document.document_id, gold.document.checksum,
            "b" * 64, "a" * 64, "c" * 64,
        )
        assert restored == tuple(repository._safe_checkpoint_judgment(row) for row in rows)
        assert restored[2]["funnel"] == rows[2]["funnel"]
        assert await repository.get_checkpoint(
            "other-tenant", job.job_id, gold.document.document_id, gold.document.checksum,
            "b" * 64, "a" * 64, "c" * 64,
        ) is None
    finally:
        engine.dispose()
