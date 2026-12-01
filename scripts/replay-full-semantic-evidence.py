"""完整基础语义离线回放；不写业务结果、不调用识别或匹配模型。"""

import argparse
import asyncio
import json
from collections import Counter
from dataclasses import replace
from hashlib import sha256

from invoice_intelligence.application.services.current_layout import detail_regions
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.bootstrap import (
    build_container,
    close_application_container,
    open_invoice_workflow_runner,
)
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
from invoice_intelligence.domain.extraction import OCRProviderStatus, RawOCRResult
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.value_comparison import PARTY_NAME_FIELDS, comparable_party_name
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec

TENANT = "memory-validation-20261007"


async def main(run_id: str) -> None:
    c = build_container(get_settings())
    try:
        run = await c.business_repository.get_run(run_id, TENANT)
        if run is None:
            raise ValueError("Source Run unavailable")
        async with open_invoice_workflow_runner(c) as runner:
            state = await runner.get_state(run.identity)
        saved = await c.isolated_extraction_binding_service._artifacts.load_isolated_run_stage(
            TENANT,
            state["document_id"],
            run_id,
            "baseline",
        )
        if saved["run_id"] != run_id or saved["document_id"] != state["document_id"]:
            raise ValueError("Source identity changed")
        baseline = PydanticExtractionStateCodec().load(saved["extraction"], InvoiceExtraction)
        snapshot = dict(saved["binding"])
        snapshot.update(
            semantic_index_version="isolated-semantics-4.0.0-20261007-v2-full-r3",
            semantic_checksum="a3216cb20ae267242643be5302ce210709305bdd6cd19d603afaa39d5652155c",
        )
        service = c.vision_extraction_service
        header_diagnostics = []
        original_header_check = c.ocr_comparison_service._unvalued_repeated_amount_header

        def check_header(anchor, observations, evidence):
            decision = original_header_check(anchor, observations, evidence)
            if "invoice_total_amount" in evidence.candidate_field_paths:
                header_diagnostics.append({"id": evidence.evidence_id, "has_value": bool(evidence.current_value_text),
                                           "candidates": len(evidence.association_candidates), "excluded": decision})
            return decision

        c.ocr_comparison_service._unvalued_repeated_amount_header = check_header
        service._field_semantic_binding_service._label_matching_provider = None
        raw_ids = {sha256(
            (f"ocr-binding\0{state['document_id']}\0{o.provider_name}\0"
             f"{o.source_id}\0{o.page_number}\0{o.normalized_text}\0{o.bounding_box}").encode()
        ).hexdigest() for o in baseline.raw_ocr_observations}
        visual = tuple(
            replace(link, binding_decision=None)
            for link in baseline.field_binding_evidence
            if link.evidence_id not in raw_ids
        )
        with isolated_binding_scope(snapshot):
            result = await service._bind_field_labels(
                replace(
                    baseline,
                    field_binding_evidence=visual,
                    ocr_observations=(),
                    ocr_comparisons=(),
                ),
                TENANT,
            )
            result = await c.ocr_comparison_service.compare(
                tenant_id=TENANT,
                document_id=state["document_id"],
                document_type="InvoiceExtraction",
                result=result,
                raw_results=(
                    RawOCRResult(
                        OCRProviderStatus.AVAILABLE,
                        baseline.raw_ocr_observations,
                    ),
                ),
            )
        decisions = c.extraction_validator.validate(result).field_decisions
        gold_service = c.memory_gold_service
        source_document = await c.business_repository.get_document(state["document_id"], TENANT)
        gold_case = await gold_service._repository.get_case(
            "demo-tenant", "66214643-c3a5-483b-8654-caab724be78c",
        )
        if (source_document is None or gold_case is None or gold_case.status != "frozen"
                or gold_case.document_checksum != source_document.checksum
                or gold_case.gold_checksum !=
                "423fa83da99f8d2016c1d41126b1c4fb50031cfd00b1a453de897924164b2ee9"):
            raise ValueError("Frozen Gold identity changed")
        gold = json.loads(await gold_service._objects.get(
            "demo-tenant", gold_case.gold_ref, gold_case.gold_checksum,
        ))
        values = result.invoice.model_dump(mode="json")
        mismatches = []
        for decision in decisions:
            if decision.route.value != "accepted":
                continue
            path = decision.field_path
            actual, expected = values[path], gold["fields"][path]["value"]
            if path in AMOUNT_FIELDS and actual is not None and expected is not None:
                equal = parse_amount(str(actual)) == parse_amount(str(expected))
            elif path in PARTY_NAME_FIELDS and isinstance(actual, str) and isinstance(expected, str):
                equal = comparable_party_name(actual) == comparable_party_name(expected)
            else:
                equal = actual == expected
            if not equal:
                mismatches.append(path)
        print(
            json.dumps(
                {
                    "run_id": run_id,
                    "offline_replay": True,
                    "business_writes": 0,
                    "vision_ocr_matching_sends": 0,
                    "raw_observations": len(baseline.raw_ocr_observations),
                    "accepted_gold_mismatch_fields": mismatches,
                    "route_counts": dict(Counter(d.route.value for d in decisions)),
                    "fields": [
                        {
                            "field": d.field_path,
                            "route": d.route.value,
                            "failed_rules": [
                                s.rule for s in d.signals if s.verdict.value != "passed"
                            ],
                        }
                        for d in decisions
                    ],
                "binding_reasons": dict(
                        Counter(
                            reason
                            for link in result.field_binding_evidence
                            if link.binding_decision
                            for reason in link.binding_decision.reason_codes
                        )
                ),
                "header_diagnostics": header_diagnostics,
                    "amount_comparisons": [
                        {
                            "field": x.canonical_field_path,
                            "outcome": x.outcome.value,
                            "reasons": x.reason_codes,
                        }
                        for x in result.ocr_comparisons
                        if x.canonical_field_path.startswith("invoice_total_")
                    ],
                    "amount_links": [
                        {
                            "id": x.evidence_id,
                            "paths": x.candidate_field_paths,
                            "verified": x.association_verified,
                            "association_reasons": x.association_reason_codes,
                            "binding": x.binding_decision.status.value
                            if x.binding_decision
                            else None,
                            "has_value": bool(x.current_value_text),
                            "candidates": len(x.association_candidates),
                            "region_verified": x.local_region_verified,
                            "detail_anchor": any(
                                a.bounding_box == x.bounding_box
                                and a.observed_text.strip() == x.observed_label.strip()
                                for a in baseline.raw_ocr_observations
                                if any(
                                    a.bounding_box
                                    and a.bounding_box[0] >= r.box[0]
                                    and a.bounding_box[2] <= r.box[2]
                                    and a.bounding_box[1] >= r.box[1]
                                    and a.bounding_box[3] <= r.box[3]
                                    for r in detail_regions(baseline.raw_ocr_observations)
                                )
                            ),
                        }
                        for x in result.field_binding_evidence
                        if "invoice_total_amount" in x.candidate_field_paths
                    ],
                }
            )
        )
    finally:
        await close_application_container(c)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    asyncio.run(main(parser.parse_args().run_id))
