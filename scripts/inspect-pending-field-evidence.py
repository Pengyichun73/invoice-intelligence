"""经 Application 查询待审证据，仅输出技术诊断，不输出字段原值。"""

import argparse
import asyncio
import json
import unicodedata

from invoice_intelligence.bootstrap import (
    build_container,
    close_application_container,
    open_extraction_workflow_service,
)
from invoice_intelligence.config.settings import get_settings


async def main(tenant_id: str, run_id: str, gold_document_id: str, field_path: str) -> None:
    container = build_container(get_settings())
    try:
        async with open_extraction_workflow_service(container) as service:
            run = await service.get_run(run_id, tenant_id)
            evidence = await service.get_review_extraction(run_id, tenant_id)
        gold_service = container.memory_gold_service
        case = await gold_service._repository.get_case(tenant_id, gold_document_id)
        if case is None or case.status != "frozen":
            raise ValueError("Scoped frozen Gold was not found")
        gold = json.loads(await gold_service._objects.get(
            tenant_id, case.gold_ref, case.gold_checksum,
        ))
        invoice = evidence.get("invoice", {})
        value = invoice.get(field_path)
        expected = gold["fields"][field_path]["value"]
        links = [item for item in evidence.get("field_binding_evidence", [])
                 if isinstance(item.get("binding_decision"), dict)
                 and item["binding_decision"].get("selected_canonical_field_path") == field_path]
        comparisons = [item for item in evidence.get("ocr_comparisons", [])
                       if item.get("canonical_field_path") == field_path]
        report = {
            "run_id": run_id, "document_id": run.identity.document_id,
            "gold_document_id": gold_document_id, "field_path": field_path,
            "exact_gold_match": value == expected,
            "unicode_width_only_match": (
                isinstance(value, str) and isinstance(expected, str)
                and unicodedata.normalize("NFKC", value) == unicodedata.normalize("NFKC", expected)
            ),
            "links": [{key: item.get(key) for key in (
                "evidence_id", "page_number", "bounding_box", "current_value_box",
                "association_verified", "association_reason_codes", "role_support",
                "role_conflicts", "local_region_verified", "local_region_reason_codes",
            )} for item in links],
            "comparisons": [{key: item.get(key) for key in ("outcome", "reason_codes")}
                            for item in comparisons],
            "technical_keys": sorted(evidence),
        }
        print(json.dumps(report, ensure_ascii=True))
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--gold-document-id", required=True)
    parser.add_argument("--field-path", required=True)
    args = parser.parse_args()
    asyncio.run(main(args.tenant_id, args.run_id, args.gold_document_id, args.field_path))
