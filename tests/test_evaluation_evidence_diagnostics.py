"""离线诊断只读取受控对象，保存匹配引用不足时不补造模型证据。"""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_field_pattern_matching import fixture

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.evaluation_evidence_diagnostics import (
    EvaluationEvidenceDiagnostics,
)
from invoice_intelligence.domain.field_patterns import (
    FieldPatternMatchReference,
    FieldPatternReference,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import ValidationRoute


def setup_diagnostic():
    _, document, baseline, context, _, _, _ = fixture()
    reference = context.verified_correct_examples[0]
    link = baseline.field_binding_evidence[0]
    pattern = reference.field_pattern
    link = replace(link, pattern_references=(FieldPatternReference(
        "example", "invoice_number", "confirmed_correct", "isolated",
        pattern.source_document_id, pattern.source_run_id, pattern.source_checksum,
        pattern.source_evidence_ids, 1.0,
    ),))
    match = FieldPatternMatchReference("c00", "invoice_number", "ambiguous")
    result = replace(baseline, field_binding_evidence=(replace(link, pattern_matches=(match,)),))
    artifacts = SimpleNamespace(load_evaluation_evidence=AsyncMock(side_effect=[
        ({"tenant_id": "tenant", "document_id": document.document_id, "job_id": "job",
          "document_checksum": document.checksum, "versions": {"schema_version": "4.0.0",
          "catalog_version": "catalog", "index_version": "isolated"},
          "policies": {}, "vision": {}, "vision_ocr": {}},
         {"checksum": "a" * 64}),
        ({"document_checksum": document.checksum, "versions": {"schema_version": "4.0.0",
          "catalog_version": "catalog", "index_version": "isolated"},
          "baseline_reference": {"checksum": "a" * 64},
          "vision_ocr_memory": {}}, {"checksum": "b" * 64}),
    ]))
    codec = SimpleNamespace(load=lambda payload, schema: result)
    validator = SimpleNamespace(validate=lambda value: SimpleNamespace(field_decisions=tuple(
        SimpleNamespace(field_path=path, route=ValidationRoute.REVIEW_REQUIRED, signals=())
        for path in InvoiceExtraction.model_fields
    )))
    service = EvaluationEvidenceDiagnostics(artifacts, codec, validator)
    args = dict(tenant_id="tenant", document=document, job_id="job",
                versions={"schema_version": "4.0.0", "catalog_version": "catalog",
                          "index_version": "isolated"},
                policies={}, patterns={"example": reference.field_pattern},
                excluded_document_ids=(document.document_id,),
                excluded_checksums=(document.checksum,))
    return service, args, result


@pytest.mark.asyncio
async def test_offline_report_is_value_free_and_does_not_invent_support():
    service, args, _ = setup_diagnostic()
    report = await service.diagnose(**args)
    assert report["blocker_counts"]["model_not_equivalent"] == 1
    assert report["blocker_counts"]["no_positive_support"] == 1
    assert report["funnel"]["ranking_applied_count"] == 0
    assert report["funnel"]["currently_verified_sources"] == 1
    assert report["variants"]["vision_ocr"]["review_count"] == 18
    assert report["p95_extra_ms"] is None
    assert "TEST123" not in json.dumps(report)
    assert "TEST456" not in json.dumps(report)
    assert "saved_references_are_not_raw_model_response" in report["limitations"]
    assert not hasattr(service, "_provider")


@pytest.mark.asyncio
@pytest.mark.parametrize("exclusion", ["document", "checksum", "reference_changed"])
async def test_offline_verification_excludes_sources_and_changed_provenance(exclusion):
    service, args, _ = setup_diagnostic()
    pattern = args["patterns"]["example"]
    if exclusion == "document":
        args["excluded_document_ids"] += (pattern.source_document_id,)
    elif exclusion == "checksum":
        args["excluded_checksums"] += (pattern.source_checksum,)
    else:
        args["patterns"] = {"example": replace(pattern, source_run_id="other")}
    report = await service.diagnose(**args)
    assert report["funnel"]["currently_verified_sources"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["checksum", "versions", "policies", "identity", "missing"])
async def test_offline_incompatible_or_missing_evidence_never_falls_back(mismatch):
    service, args, _ = setup_diagnostic()
    if mismatch == "checksum":
        args["document"] = replace(args["document"], checksum="e" * 64)
    elif mismatch == "versions":
        args["versions"] = {"schema_version": "other", "catalog_version": "catalog"}
    elif mismatch == "policies":
        args["policies"] = {"changed": "true"}
    elif mismatch == "identity":
        args["job_id"] = "other"
    else:
        service._artifacts.load_evaluation_evidence.side_effect = [None, None]
    with pytest.raises(ResourceConflictError):
        await service.diagnose(**args)


@pytest.mark.parametrize("failure,expected", [
    ("relation", "local_relation_incompatible"), ("role", "role_conflict"),
    ("scope", "source_scope_mismatch"), ("source", "source_unverifiable"),
    ("label", "approved_label_mismatch"), ("shared", "shared_value_box"),
])
def test_offline_identifies_current_evidence_blockers(failure, expected):
    _, args, result = setup_diagnostic()
    link = result.field_binding_evidence[0]
    candidate = link.association_candidates[0]
    if failure == "relation":
        candidate = replace(candidate, relation="inline")
    elif failure == "scope":
        candidate = replace(candidate, source_scope="other")
    elif failure == "role":
        link = replace(link, role_conflicts=("seller_name",))
    elif failure == "label":
        link = replace(link, observed_label="UNKNOWN")
    match = FieldPatternMatchReference("c00", "invoice_number", "equivalent", ("example",))
    link = replace(link, association_candidates=(candidate,), pattern_matches=(match,))
    links = (link,)
    if failure == "shared":
        links += (replace(link, evidence_id="other", pattern_matches=(), association_candidates=(
            replace(candidate, field_path="voucher_number"),
        )),)
    details = EvaluationEvidenceDiagnostics._matches(
        replace(result, field_binding_evidence=links),
        {} if failure == "source" else args["patterns"],
    )
    assert expected in details[0]["blockers"]


def test_missing_raw_ocr_is_evidence_gap_not_proven_scope_mismatch():
    _, args, result = setup_diagnostic()
    link = result.field_binding_evidence[0]
    result = replace(result, field_binding_evidence=(replace(
        link, association_candidates=(link.association_candidates[0],),
    ),))
    details = EvaluationEvidenceDiagnostics._matches(
        replace(result, raw_ocr_observations=()), args["patterns"],
    )
    assert "source_scope_evidence_missing" in details[0]["blockers"]
    assert "source_scope_mismatch" not in details[0]["blockers"]
