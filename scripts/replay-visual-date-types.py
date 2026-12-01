"""只读回放保存日期类型及来源门禁，不发送模型或写回Run。"""

import argparse
import asyncio
import copy
import importlib.util
import json
import logging
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from evaluation_checkpoint_snapshot import read_snapshot

from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings


async def replay(args):
    helper_path = Path(__file__).with_name("replay-label-layout-review.py")
    spec = importlib.util.spec_from_file_location("date_replay_guards", helper_path)
    guards = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guards)
    settings = get_settings()
    counters = guards.install_guards(settings)
    implementation = VisionExtractionService
    if args.vision_source:
        spec = importlib.util.spec_from_file_location(
            "date_replay_implementation", args.vision_source,
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        implementation = module.VisionExtractionService
    container = build_container(settings)
    try:
        run = await container.business_repository.get_run(args.run_id, args.tenant_id)
        if run is None:
            raise ValueError("Scoped Run unavailable")
        original, checksum = await read_snapshot(
            container, args.tenant_id, args.run_id, run.identity.document_id,
        )
        labels = tuple(link for link in original.field_binding_evidence
                       if link.binding_decision is not None
                       and "field_binding.value_type_unavailable"
                       in link.binding_decision.reason_codes
                       and link.current_value_text is None and link.current_value_box is None
                       and not link.association_candidates)
        if not labels:
            raise ValueError("No saved unresolved label-only observations")
        scopes = {(link.binding_decision.catalog_version.value,
                   link.binding_decision.index_version.value)
                  for link in labels if link.binding_decision.index_version is not None}
        if len(scopes) != 1:
            raise ValueError("Unique saved catalog and index required")
        catalog, semantic_index = scopes.pop()
        document_id = labels[0].document_id
        # 原检查点可能不携带完整OCR，只加载checksum核验合格的保存观察。
        raw, _ = await container.memory_accuracy_validation_service._artifacts.load_saved_ocr(
            args.tenant_id, document_id, created_before=datetime.now(UTC),
        )
        if not raw:
            raise ValueError("Verified saved OCR required")
        before = replace(original, raw_ocr_observations=raw)
        service = copy.copy(container.vision_extraction_service)
        service.__class__ = implementation
        with isolated_binding_scope({
            "tenant_id": args.tenant_id, "catalog_version": catalog,
            "semantic_index_version": semantic_index,
        }):
            rebound = await service._bind_field_labels(
                replace(before, field_binding_evidence=labels), args.tenant_id,
            )
            updated = {link.evidence_id: link for link in rebound.field_binding_evidence}
            after = replace(before, field_binding_evidence=tuple(
                updated.get(link.evidence_id, link) for link in before.field_binding_evidence
            ))
            for path in ("invoice_date", "bookkeeping_datetime"):
                after = await container.ocr_comparison_service.compare_bound(
                    tenant_id=args.tenant_id, document_type="InvoiceExtraction",
                    result=after, field_path=path,
                )
        if before.invoice != after.invoice or before.field_evidence != after.field_evidence:
            raise ValueError("Replay changed immutable current evidence")
        print(json.dumps({
            "run_id": args.run_id, "snapshot_checksum": checksum,
            "mode": "saved_evidence_readonly_no_model", "guards": counters,
            "labels": [{"evidence_id": link.evidence_id,
                        "observed_value_type": link.observed_value_type,
                        "status": link.binding_decision.status.value,
                        "selected_field": link.binding_decision.selected_canonical_field_path,
                        "reason_codes": link.binding_decision.reason_codes}
                       for link in rebound.field_binding_evidence],
            "fields": {name: guards.gate_report(container, result)
                       for name, result in (("before", before), ("after", after))},
        }, ensure_ascii=True))
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--vision-source", type=Path)
    logging.disable(logging.CRITICAL)
    asyncio.run(replay(parser.parse_args()))
