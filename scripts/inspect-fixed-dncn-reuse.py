"""只读汇总固定隔离Run、同次阶段证据与调用审计；不输出业务值。"""

import argparse
import asyncio
import json
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256

from sqlalchemy import create_engine, func, select

from invoice_intelligence.application.services.field_association_contract import (
    competition_candidates,
    ocr_source_scope,
)
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.field_semantics import compact_field_label
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


async def main(args):
    settings = get_settings()
    container = build_container(settings)
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    tenant = "memory-validation-20261007"
    try:
        run = await container.business_repository.get_run(args.run_id, tenant)
        if run is None:
            raise ValueError("Run unavailable")
        from invoice_intelligence.bootstrap import open_invoice_workflow_runner

        async with open_invoice_workflow_runner(container) as runner:
            state = await runner.get_state(run.identity)
        extraction = state.get("extraction") or {}
        decisions = state.get("field_decisions", [])
        links = extraction.get("field_binding_evidence", [])
        target = [link for link in links if "is_seal" in link.get("candidate_field_paths", [])]
        stages = {}
        artifacts = container.isolated_extraction_binding_service._artifacts
        for ref in state.get("isolated_stage_references", []):
            record = await artifacts._repository.get(tenant, ref["object_id"])
            if record is None:
                raise ValueError("Stage object unavailable")
            expiry = record.retention_until
            if expiry is not None and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=UTC)
            if (
                record.parent_document_id != state["document_id"]
                or record.status.value != "available"
                or expiry is None
                or expiry <= datetime.now(UTC)
                or record.checksum != ref["checksum"]
                or not record.size_bytes
                or record.size_bytes > 8 * 1024 * 1024
            ):
                raise ValueError("Stage object invalid")
            content = await artifacts._storage.read(record.storage_uri)
            if len(content) != record.size_bytes or sha256(content).hexdigest() != ref["checksum"]:
                raise ValueError("Stage checksum invalid")
            payload = json.loads(content)
            if (
                payload["run_id"] != args.run_id
                or payload["document_id"] != state["document_id"]
                or payload["binding"] != state["isolated_binding"]
            ):
                raise ValueError("Stage identity mismatch")
            stages[ref["stage"]] = payload["extraction"]
        stage_summaries = {}
        for stage, data in stages.items():
            stage_links = data.get("field_binding_evidence", [])
            matches = [m for link in stage_links for m in link.get("pattern_matches", [])]
            stage_summaries[stage] = {
                "links": len(stage_links),
                "pattern_references": sum(
                    len(link.get("pattern_references", [])) for link in stage_links
                ),
                "matches": len(matches),
                "ranking_applied": sum(bool(m.get("applied_to_ranking")) for m in matches),
                "scoring_applied": sum(bool(m.get("applied_to_scoring")) for m in matches),
                "anomaly_codes": [a["code"] for a in data.get("anomalies", [])],
            }
        gates = []
        memory = stages.get("memory")
        context = state.get("reviewed_example_context") or {}
        references = [
            r
            for key in (
                "verified_correct_examples",
                "reviewed_correction_examples",
                "reviewed_negative_examples",
            )
            for r in context.get(key, [])
        ]
        patterns = {r["example_id"]: r["field_pattern"] for r in references}
        if memory:
            result = PydanticExtractionStateCodec().load(memory, InvoiceExtraction)
            boxes = {}
            for link in result.field_binding_evidence:
                for association in competition_candidates(link):
                    boxes.setdefault(
                        (link.page_number, association.source_scope, association.value_box), set()
                    ).add(association.field_path)
            scopes = {
                (
                    o.page_number,
                    ocr_source_scope(
                        page_number=o.page_number,
                        provider_name=o.provider_name,
                        provider_version=o.provider_version,
                        model_version=o.model_version,
                        source_id=o.source_id,
                        source_reference=o.source_reference,
                    ),
                )
                for o in result.raw_ocr_observations
                if o.page_number is not None
            }
            for link in result.field_binding_evidence:
                for match in link.pattern_matches:
                    if match.relation != "equivalent" or match.field_path != "is_seal":
                        continue
                    support = [patterns[k] for k in match.supporting_example_ids]
                    for association in link.association_candidates:
                        if association.field_path != match.field_path:
                            continue
                        gates.append(
                            {
                                "evidence_id": link.evidence_id,
                                "historical_label_matches": all(
                                    compact_field_label(link.observed_label)
                                    in {compact_field_label(v) for v in p["label_variants"]}
                                    for p in support
                                ),
                                "local_relation_compatible": all(
                                    association.relation in p["local_relations"] for p in support
                                ),
                                "current_scope_present": (
                                    link.page_number,
                                    association.source_scope,
                                )
                                in scopes,
                                "competing_field_paths": sorted(
                                    boxes.get(
                                        (
                                            link.page_number,
                                            association.source_scope,
                                            association.value_box,
                                        ),
                                        set(),
                                    )
                                ),
                                "structure_reason_codes": list(
                                    association.semantic_context.reason_codes
                                )
                                if association.semantic_context
                                else [],
                                "role_conflicts": list(link.role_conflicts),
                                "multisource_conflict": any(
                                    c.canonical_field_path == match.field_path
                                    and c.outcome.value == "conflicting"
                                    for c in result.ocr_comparisons
                                ),
                            }
                        )
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            calls = [
                dict(row)
                for row in connection.execute(
                    select(
                        ModelCallEventRow.provider,
                        ModelCallEventRow.operation,
                        ModelCallEventRow.outcome,
                        func.count().label("events"),
                        func.max(ModelCallEventRow.attempt_number).label("maximum_attempt"),
                    )
                    .where(
                        ModelCallEventRow.tenant_id == tenant,
                        ModelCallEventRow.run_id == args.run_id,
                    )
                    .group_by(
                        ModelCallEventRow.provider,
                        ModelCallEventRow.operation,
                        ModelCallEventRow.outcome,
                    )
                ).mappings()
            ]
        print(
            json.dumps(
                {
                    "run_id": args.run_id,
                    "status": run.status.value,
                    "failure_message": run.failure_message,
                    "binding": state.get("isolated_binding"),
                    "stage_references": state.get("isolated_stage_references", []),
                    "stage_summaries": stage_summaries,
                    "matching_gate_diagnostics": gates,
                    "baseline_final_target_equal": (
                        stages["baseline"]["invoice"]["is_seal"]
                        == stages["memory"]["invoice"]["is_seal"]
                        if set(stages) == {"baseline", "memory"}
                        else None
                    ),
                    "route_counts": dict(Counter(d.get("route") for d in decisions)),
                    "field_decisions": [
                        {k: d.get(k) for k in ("field_path", "route", "score")} for d in decisions
                    ],
                    "target_links": [
                        {
                            "evidence_id": link.get("evidence_id"),
                            "association_verified": link.get("association_verified"),
                            "current_value_unique": link.get("current_value_unique"),
                            "pattern_references": link.get("pattern_references", []),
                            "pattern_matches": link.get("pattern_matches", []),
                            "association_reason_codes": link.get("association_reason_codes", []),
                            "binding_decision": link.get("binding_decision"),
                        }
                        for link in target
                    ],
                    "recall_counts": {
                        k: len((state.get("reviewed_example_context") or {}).get(k, []))
                        for k in (
                            "verified_correct_examples",
                            "reviewed_correction_examples",
                            "reviewed_negative_examples",
                        )
                    },
                    "calls": calls,
                    "writes": 0,
                },
                ensure_ascii=True,
                default=str,
            )
        )
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    asyncio.run(main(parser.parse_args()))
