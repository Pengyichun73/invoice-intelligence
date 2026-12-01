"""读取补采 Run 的有界审核框位摘要；禁止远程识别与业务值输出。"""

import argparse
import asyncio
import json

from invoice_intelligence.bootstrap import (
    build_container,
    close_application_container,
    open_extraction_workflow_service,
)
from invoice_intelligence.config.settings import get_settings


async def inspect(args):
    container = build_container(get_settings())
    try:
        async with open_extraction_workflow_service(container) as service:
            run = await service.get_run(args.run_id, args.tenant_id)
            report = {"run_id": args.run_id, "document_id": run.identity.document_id,
                      "status": run.status.value}
            if run.status.value == "pending_review":
                payload = await service.get_review_extraction(args.run_id, args.tenant_id)
                links = []
                for item in payload.get("field_binding_evidence", []):
                    paths = item.get("candidate_field_paths", [])
                    candidates = item.get("association_candidates", [])
                    if not set(paths) & set(args.field) and not any(
                        candidate.get("field_path") in args.field for candidate in candidates
                    ):
                        continue
                    decision = item.get("binding_decision") or {}
                    links.append({
                        "evidence_id": item.get("evidence_id"), "field_paths": paths,
                        "label_box": item.get("bounding_box"),
                        "current_value_box": item.get("current_value_box"),
                        "association_verified": item.get("association_verified"),
                        "association_reasons": item.get("association_reason_codes"),
                        "region_verified": item.get("local_region_verified"),
                        "role_support": item.get("role_support"),
                        "role_conflicts": item.get("role_conflicts"),
                        "binding_status": decision.get("status"),
                        "candidates": [{"index": index, "field_path": candidate.get("field_path"),
                                        "value_box": candidate.get("value_box"),
                                        "relation": candidate.get("relation")}
                                       for index, candidate in enumerate(candidates)
                                       if candidate.get("field_path") in args.field],
                    })
                report["links"] = links[:72]
                report["anomaly_codes"] = [item.get("code") for item in payload.get("anomalies", [])]
            print(json.dumps(report, ensure_ascii=True))
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--field", action="append", required=True)
    asyncio.run(inspect(parser.parse_args()))
