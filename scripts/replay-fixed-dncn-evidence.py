"""用保存的模型关系做离线回放，不新增识别、匹配发送或业务结果。"""

import argparse
import asyncio
import json
from dataclasses import replace

from sqlalchemy import create_engine, func, select

from invoice_intelligence.application.ports.field_label_matching import FieldPatternMatch
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.extraction_validation import (
    current_field_link_status,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldSemanticBindingRequest,
)
from invoice_intelligence.bootstrap import (
    build_container,
    close_application_container,
    open_invoice_workflow_runner,
)
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.field_patterns import extract_value_shape
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec
from invoice_intelligence.workflow.state import reviewed_example_context_from_state


async def main(run_id):
    settings = get_settings()
    c = build_container(settings)
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    tenant = "memory-validation-20261007"

    def send_count():
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            return connection.scalar(
                select(func.count())
                .select_from(ModelCallEventRow)
                .where(
                    ModelCallEventRow.tenant_id == tenant,
                    ModelCallEventRow.operation.in_(
                        ("vision_extraction", "field_pattern_batch_matching")
                    ),
                )
            )

    before = send_count()
    try:
        run = await c.business_repository.get_run(run_id, tenant)
        if run is None:
            raise ValueError("Run unavailable")
        async with open_invoice_workflow_runner(c) as runner:
            state = await runner.get_state(run.identity)
        artifacts = c.isolated_extraction_binding_service._artifacts
        saved = await artifacts.load_isolated_run_stage(
            tenant,
            state["document_id"],
            run_id,
            "baseline",
        )
        memory = await artifacts.load_isolated_run_stage(
            tenant,
            state["document_id"],
            run_id,
            "memory",
        )
        snapshot = await c.isolated_extraction_binding_service.snapshot(tenant)
        for payload in (saved, memory):
            if payload["run_id"] != run_id or payload["document_id"] != state["document_id"]:
                raise ValueError("Saved stage identity mismatch")
            if any(
                payload["binding"][k] != snapshot[k]
                for k in (
                    "tenant_id",
                    "index_version",
                    "catalog_version",
                    "manifest_checksum",
                    "projection_checksum",
                )
            ):
                raise ValueError("Saved stage versions differ")
        codec = PydanticExtractionStateCodec()
        baseline = codec.load(saved["extraction"], InvoiceExtraction)
        old_memory = codec.load(memory["extraction"], InvoiceExtraction)
        context = reviewed_example_context_from_state(state["reviewed_example_context"])
        pattern_fields = {r.field_path for r in context.verified_correct_examples}
        expected = []
        for link in baseline.field_binding_evidence:
            for association in link.association_candidates:
                if association.field_path in pattern_fields:
                    expected.append(
                        (
                            association.field_path,
                            link.observed_label,
                            association.relation,
                            extract_value_shape(association.value_text),
                        )
                    )
        saved_matches = {
            m.candidate_id: m
            for link in old_memory.field_binding_evidence
            for m in link.pattern_matches
        }
        refs = context.verified_correct_examples
        ids = {r.example_id: f"p{i:02d}" for i, r in enumerate(refs)}

        class SavedProvider:
            async def suggest_batch(self, *, document_id, candidates, patterns):
                actual = [
                    (v.field_path, v.observed_label, v.local_relation, v.value_shape)
                    for v in candidates
                ]
                if document_id != state["document_id"] or actual != expected:
                    raise ValueError("Saved model input identity changed")
                if tuple(p.pattern for p in patterns) != tuple(r.field_pattern for r in refs):
                    raise ValueError("Saved pattern input changed")
                return tuple(
                    FieldPatternMatch(
                        k,
                        m.field_path,
                        m.relation,
                        tuple(ids[e] for e in m.supporting_example_ids),
                        tuple(ids[e] for e in m.conflicting_example_ids),
                    )
                    for k, m in saved_matches.items()
                )

        service = c.vision_extraction_service
        service._pattern_matching_service._provider = SavedProvider()
        document = await c.business_repository.get_document(state["document_id"], tenant)
        with isolated_binding_scope(snapshot):
            links = []
            for link in baseline.field_binding_evidence:
                if "is_seal" in link.candidate_field_paths:
                    decision = await c.field_semantic_binding_service.bind(
                        FieldSemanticBindingRequest(tenant, "InvoiceExtraction", "4.0.0", link),
                    )
                    link = replace(link, binding_decision=decision.to_summary())
                links.append(link)
            baseline = replace(baseline, field_binding_evidence=tuple(links))
            before_bindings = {
                link.evidence_id: link.binding_decision.status.value
                for link in baseline.field_binding_evidence
                if link.binding_decision is not None
            }
            result = await service.match_baseline_patterns(
                document,
                baseline,
                tenant,
                context,
                current_run_id=run_id,
            )
        matches = [m for link in result.field_binding_evidence for m in link.pattern_matches]
        after = send_count()
        if after != before:
            raise ValueError("Unexpected new remote sends during replay")
        print(
            json.dumps(
                {
                    "run_id": run_id,
                    "offline_replay": True,
                    "business_result_writes": 0,
                    "new_remote_sends": after - before,
                    "baseline_raw_observations": len(baseline.raw_ocr_observations),
                    "saved_memory_raw_observations": len(old_memory.raw_ocr_observations),
                    "ranking_applied": sum(m.applied_to_ranking for m in matches),
                    "scoring_applied": sum(m.applied_to_scoring for m in matches),
                    "target_bindings": [
                        {
                            "before_pattern_status": before_bindings[link.evidence_id],
                            "catalog": link.binding_decision.catalog_version.value,
                            "status": link.binding_decision.status.value,
                            "selected": link.binding_decision.selected_canonical_field_path,
                        }
                        for link in result.field_binding_evidence
                        if link.pattern_matches
                    ],
                    "target_value_unchanged": result.invoice.is_seal == baseline.invoice.is_seal,
                    "current_link_status": current_field_link_status(result, "is_seal"),
                    "target_ocr_statuses": [
                        {
                            "binding": o.binding_status.value,
                            "reasons": o.binding_reason_codes,
                            "link_equalities": [
                                {
                                    "id": link.evidence_id,
                                    "value": o.candidate_values == (link.current_value_text,),
                                    "box": o.bounding_box == link.current_value_box,
                                    "page": o.page_number == link.page_number,
                                }
                                for link in result.field_binding_evidence
                                if link.pattern_matches
                            ],
                        }
                        for o in result.ocr_observations
                        if o.field_path == "is_seal"
                    ],
                    "replay_field_routes": {
                        d.field_path: d.route.value
                        for d in c.extraction_validator.validate(result).field_decisions
                        if d.field_path == "is_seal"
                    },
                    "replay_target_rules": [
                        {"rule": s.rule, "verdict": s.verdict.value}
                        for d in c.extraction_validator.validate(result).field_decisions
                        if d.field_path == "is_seal"
                        for s in d.signals
                    ],
                    "replay_target_comparison": [
                        {"outcome": v.outcome.value, "reasons": v.reason_codes}
                        for v in result.ocr_comparisons
                        if v.canonical_field_path == "is_seal"
                    ],
                    "matches": [
                        {
                            "candidate_id": m.candidate_id,
                            "relation": m.relation,
                            "ranking": m.applied_to_ranking,
                            "scoring": m.applied_to_scoring,
                            "reasons": m.reason_codes,
                        }
                        for m in matches
                    ],
                },
                ensure_ascii=True,
            )
        )
    finally:
        await close_application_container(c)
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    asyncio.run(main(parser.parse_args().run_id))
