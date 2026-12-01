"""保存证据的零模型布局回放；仅可选写入独立诊断Artifact。"""

import argparse
import asyncio
import json
from dataclasses import asdict, replace
from hashlib import sha256

from evaluation_checkpoint_snapshot import read_snapshot
from sqlalchemy import create_engine, func, select

from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldLabelMatchingBudget,
)
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    ocr_binding_evidence_id,
)
from invoice_intelligence.application.services.source_evidence_resolution import (
    trace_source_conflicts,
)
from invoice_intelligence.application.services.current_layout import (
    _row_key, key_value_row, party_region, role_title, table_column,
)
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.extraction import OCRProviderStatus, RawOCRResult
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    CorrectionEventRow,
    ExampleIndexProjectionRow,
    ExtractionResultRow,
    ExtractionRunRow,
    IndexVersionRow,
    MemoryAdmissionRecordRow,
    ModelCallEventRow,
    ReviewedExampleRow,
    ReviewTaskRow,
)


def digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def facts(engine, tenant, run_id):
    result = {}
    with engine.connect() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        for model in (
            ExtractionRunRow,
            ExtractionResultRow,
            ReviewTaskRow,
            CorrectionEventRow,
            ReviewedExampleRow,
            MemoryAdmissionRecordRow,
            IndexVersionRow,
            ExampleIndexProjectionRow,
        ):
            table = model.__table__
            query = select(table)
            if "tenant_id" in table.c:
                query = query.where(table.c.tenant_id == tenant)
            elif "run_id" in table.c:
                query = query.where(
                    table.c.run_id.in_(
                        select(ExtractionRunRow.run_id).where(
                            ExtractionRunRow.tenant_id == tenant,
                        )
                    )
                )
            else:
                raise ValueError("History table has no trusted tenant scope")
            if "run_id" in table.c:
                query = query.where(table.c.run_id == run_id)
            rows = [dict(row) for row in connection.execute(query).mappings()]
            result[table.name] = digest(
                sorted(rows, key=lambda row: json.dumps(row, sort_keys=True, default=str))
            )
        result["model_sends"] = connection.scalar(
            select(func.count())
            .select_from(ModelCallEventRow)
            .where(ModelCallEventRow.tenant_id == tenant)
        )
    return result


def field_report(extraction, outcome, path):
    decision = next(item for item in outcome.field_decisions if item.field_path == path)
    links = [
        link
        for link in extraction.field_binding_evidence
        if link.bounding_box
        and (
            path in link.candidate_field_paths
            or link.binding_decision
            and link.binding_decision.selected_canonical_field_path == path
        )
    ]
    # 搜索召回仍展示，但不据此选择主来源或宣布通过。
    return {
        "route": decision.route.value,
        "failed_rules": [
            signal.rule for signal in decision.signals if signal.verdict.value != "passed"
        ],
        "links": [
            {
                "evidence_id": link.evidence_id,
                "label": link.observed_label,
                "label_box": link.bounding_box,
                "value_box": link.current_value_box,
                "association_verified": link.association_verified,
                "selected_field": link.binding_decision.selected_canonical_field_path
                if link.binding_decision
                else None,
                "binding_status": link.binding_decision.status.value
                if link.binding_decision
                else None,
                "source_status": (
                    "verified_binding" if link.association_verified
                    and link.binding_decision is not None
                    and link.binding_decision.status.value == "accepted"
                    and link.binding_decision.selected_canonical_field_path == path
                    else "candidate_only"
                ),
                "layout_metrics": [
                    {
                        "value_box": candidate.value_box,
                        "geometry_score": candidate.geometry_score,
                        "structure_score": candidate.structure_score,
                        "layout_association_score": candidate.layout_association_score,
                        "competition_penalty": candidate.competition_penalty,
                    }
                    for candidate in link.association_candidates
                    if candidate.field_path == path
                ],
                "score": link.binding_decision.top1_score if link.binding_decision else None,
                "margin": link.binding_decision.score_margin if link.binding_decision else None,
                "reasons": list(
                    dict.fromkeys(
                        (
                            *(link.binding_decision.reason_codes if link.binding_decision else ()),
                            *link.association_reason_codes,
                        )
                    )
                ),
                "structure_anchor_ids": link.local_region_anchor_ids,
            }
            for link in links
        ],
    }


async def main(args):
    settings = get_settings()
    if settings.embedding_provider != "local" or settings.reranking_provider != "local":
        raise ValueError("Layout replay requires local semantic providers")
    container = build_container(settings)
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    try:
        tenant, run_id = args.tenant_id, args.run_id
        run = await container.business_repository.get_run(run_id, tenant)
        if run is None:
            raise ValueError("Run unavailable")
        document_id = run.identity.document_id
        document = await container.business_repository.get_document(document_id, tenant)
        if document is None:
            raise ValueError("Document unavailable")
        before = facts(engine, tenant, run_id)
        baseline, snapshot_checksum = await read_snapshot(container, tenant, run_id, document_id)
        artifacts = container.isolated_extraction_binding_service._artifacts
        saved = await artifacts.load_run_binding(tenant, document_id, run_id)
        if (
            not saved
            or saved.get("document_checksum") != document.checksum
            or saved.get("run_id") != run_id
            or saved.get("document_id") != document_id
            or saved.get("binding", {}).get("tenant_id") != tenant
        ):
            raise ValueError("Saved binding source mismatch")
        raw, references = await artifacts.load_saved_ocr(
            tenant, document_id, created_before=run.updated_at
        )
        if not raw or not references:
            raise ValueError("Saved OCR unavailable; no new OCR will be requested")
        raw_ids = {ocr_binding_evidence_id(document_id, observation) for observation in raw}
        visual = tuple(
            link
            for link in baseline.field_binding_evidence
            if link.evidence_id not in raw_ids
            and not (link.current_value_source or "").startswith("ocr:")
        )
        comparison = container.vision_extraction_service._ocr_comparison_service
        if comparison is None:
            raise ValueError("OCR comparison service unavailable")
        original = container.extraction_state_codec.dump(baseline)
        with isolated_binding_scope(saved["binding"]):
            replay = await comparison.compare(
                tenant_id=tenant,
                document_id=document_id,
                document_type="InvoiceExtraction",
                result=replace(
                    baseline,
                    raw_ocr_observations=raw,
                    ocr_observations=(),
                    ocr_comparisons=(),
                    field_binding_evidence=visual,
                    current_evidence_reviews=(),
                ),
                raw_results=(RawOCRResult(OCRProviderStatus.AVAILABLE, raw),),
                label_matching_budget=FieldLabelMatchingBudget(0),
            )
        payload = container.extraction_state_codec.dump(replay)
        current_gate = container.extraction_validator.validate(replay)
        conflict_traces = {}
        for previous in original.get("ocr_comparisons", []):
            if previous.get("outcome") == "conflicting" or previous.get("conflicting_sources"):
                path = previous["canonical_field_path"]
                _reasons, trace = trace_source_conflicts(original, payload, path)
                conflict_traces[path] = trace
                # 历史冲突只进入独立诊断；不能覆盖当前保存证据重建出的门禁。
        old_gate = container.extraction_validator.validate(baseline)
        new_gate = container.extraction_validator.validate(replay)
        after = facts(engine, tenant, run_id)
        _, after_snapshot = await read_snapshot(container, tenant, run_id, document_id)
        if before != after or snapshot_checksum != after_snapshot:
            raise ValueError("History, checkpoint, index or send audit changed during diagnostic")
        report = {
            "version": "layout-diagnostic-v1",
            "layout_policy": "colonless-rows-indented-roles-typed-values-v3",
            "tenant_id": tenant,
            "run_id": run_id,
            "document_id": document_id,
            "document_checksum": document.checksum,
            "snapshot_checksum": snapshot_checksum,
            "binding": saved["binding"],
            "saved_ocr_references": references,
            "layout_rows": [
                {
                    "label": item.observed_text,
                    "label_box": item.bounding_box,
                    "key_value_boxes": [value.bounding_box for value in row.candidates]
                    if (row := key_value_row(item, raw)) is not None else [],
                    "table_column": table_column(item, raw) is not None,
                    "role_region": region.kind
                    if (region := party_region(item, raw)) is not None else None,
                }
                for item in raw if _row_key(item) or role_title(item)
            ],
            "binding_policy": asdict(container.field_semantic_binding_service._policy),
            "comparison_policy_checksum": digest(asdict(comparison._policy)),
            "conflict_traces": conflict_traces,
            "counts": {
                stage: {
                    route: sum(d.route.value == route for d in gate.field_decisions)
                    for route in ("accepted", "review_required", "rejected")
                }
                for stage, gate in (("before", old_gate),
                                    ("rebuilt_current_evidence", current_gate),
                                    ("after", new_gate))
            },
            "fields": [
                {
                    "field_path": item.field_path,
                    "value_changed": getattr(baseline.invoice, item.field_path)
                    != getattr(replay.invoice, item.field_path),
                    "before": field_report(baseline, old_gate, item.field_path),
                    "after": field_report(replay, new_gate, item.field_path),
                }
                for item in new_gate.field_decisions
            ],
            "observations": [
                {
                    "evidence_id": link.evidence_id,
                    "label": link.observed_label,
                    "label_box": link.bounding_box,
                    "value_box": link.current_value_box,
                    "candidate_field_paths": link.candidate_field_paths,
                    "binding_decision": asdict(link.binding_decision)
                    if link.binding_decision
                    else None,
                    "association_verified": link.association_verified,
                    "association_reason_codes": link.association_reason_codes,
                }
                for link in replay.field_binding_evidence
                if link.bounding_box
            ],
            "history_before": before,
            "history_after": after,
            "new_model_send_events": after["model_sends"] - before["model_sends"],
            "formal_qualification": False,
            "historical_run_updated": False,
        }
        reference = None
        if args.persist_report:
            object_id, checksum = await artifacts.store_pattern_acceptance(
                tenant, document_id, report
            )
            reference = {"object_id": object_id, "checksum": checksum}
        print(json.dumps({"report_reference": reference, **report}, ensure_ascii=True, default=str))
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--persist-report", action="store_true")
    asyncio.run(main(parser.parse_args()))
