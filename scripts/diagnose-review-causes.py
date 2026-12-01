"""只读保存的Run，输出有界、脱敏的字段门禁诊断，不执行识别或Workflow。"""

import argparse
import asyncio
import json
from hashlib import sha256

from evaluation_checkpoint_snapshot import read_snapshot
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings


def fingerprints(values):
    return [sha256(value.encode()).hexdigest()[:12] for value in values]


async def main(args):
    container = build_container(get_settings())
    try:
        run = await container.business_repository.get_run(args.run_id, args.tenant_id)
        if run is None:
            raise ValueError("Run unavailable")
        result, checksum = await read_snapshot(
            container, args.tenant_id, args.run_id, run.identity.document_id,
        )
        gate = container.extraction_validator.validate(result)
        print(json.dumps({
            "run_id": args.run_id, "snapshot_checksum": checksum,
            "fields": [{
                "field": item.field_path, "route": item.route.value,
                "failed": [{"rule": signal.rule, "message": signal.message}
                           for signal in item.signals if signal.verdict.value != "passed"],
            } for item in gate.field_decisions],
            "comparisons": [{
                "field": item.canonical_field_path, "outcome": item.outcome.value,
                "vision": fingerprints(item.vision_candidates),
                "ocr": fingerprints(item.ocr_candidates),
                "currency_text": {"vision": item.vision_candidates, "ocr": item.ocr_candidates}
                if item.canonical_field_path == "currency"
                and all(len(value) <= 24 for value in (*item.vision_candidates, *item.ocr_candidates))
                else None,
                "conflicts": item.conflicting_sources, "reasons": item.reason_codes,
            } for item in result.ocr_comparisons],
            "bindings": [{
                "label": item.observed_label, "paths": item.candidate_field_paths,
                "box": item.bounding_box, "value_box": item.current_value_box,
                "value_hash": fingerprints((item.current_value_text,))
                if item.current_value_text else [],
                "verified": item.association_verified,
                "selected": item.binding_decision.selected_canonical_field_path
                if item.binding_decision else None,
                "score": item.binding_decision.top1_score if item.binding_decision else None,
                "margin": item.binding_decision.score_margin if item.binding_decision else None,
                "reasons": item.binding_decision.reason_codes if item.binding_decision else (),
                "structure_reasons": item.association_reason_codes,
            } for item in result.field_binding_evidence[:128]],
        }, ensure_ascii=True))
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--run-id", required=True)
    asyncio.run(main(parser.parse_args()))
