"""只读核查模式来源与评估裁决，不输出业务值或调用远程模型。"""

import argparse
import asyncio
import json
from collections import Counter

from sqlalchemy import create_engine, text

from invoice_intelligence.application.services.field_patterns import CurrentEvidencePatternSource
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.invoice import InvoiceExtraction


def review_categories(field: dict) -> list[str]:
    """仅依据已保存的诊断，不根据错误值或新 Run 反推旧原因。"""
    categories = []
    rules = set(field.get("failed_rules", []))
    reasons = set(field.get("binding_reason_codes", []))
    if rules & {"schema_validation", "format.date", "format.currency", "format.identifier"} or reasons & {
        "field_binding.value_type_incompatible", "field_binding.value_type_unavailable",
    }:
        categories.append("type_anomaly")
    if rules & {"current_evidence_corroboration", "field_label_value_alignment_unverified",
                "field_presence"} or field.get("current_link_status") not in {None, "unique_link"}:
        categories.append("association_missing")
    if reasons & {"field_binding.ambiguous_candidates", "field_binding.compact_label_conflict",
                  "field_binding.margin_below_acceptance"}:
        categories.append("candidate_competition")
    if field.get("ocr_outcome") == "conflicting":
        categories.append("source_conflict")
    if field.get("evidence_readability") == "unreadable":
        categories.append("unreadable")
    return categories or ["diagnostic_gap"]


async def main(tenant_id: str, job_id: str) -> None:
    settings = get_settings()
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    with engine.connect() as connection:
        documents = tuple(connection.execute(text(
            "select document_id from memory_benefit_job_cases "
            "where tenant_id=:tenant and job_id=:job order by ordinal"
        ), {"tenant": tenant_id, "job": job_id}).scalars())
        if not documents:
            raise ValueError("Scoped evaluation job not found")
        evaluation_checksums = set(connection.execute(text(
            "select d.checksum from documents d join memory_benefit_job_cases c "
            "on c.document_id=d.document_id where d.tenant_id=:tenant "
            "and c.tenant_id=:tenant and c.job_id=:job"
        ), {"tenant": tenant_id, "job": job_id}).scalars())
        facts = []
        for document_id in documents:
            row = connection.execute(text(
                "select count(*) from extraction_results r join documents d "
                "on d.document_id=r.document_id where d.tenant_id=:tenant "
                "and r.document_id=:document"
            ), {"tenant": tenant_id, "document": document_id}).scalar_one()
            facts.append({"document_id": document_id, "saved_extraction_results": row})
        judgments = connection.execute(text(
            "select case_id,fields_json from memory_benefit_judgments "
            "where tenant_id=:tenant and run_id=:job and variant='vision_ocr'"
        ), {"tenant": tenant_id, "job": job_id}).mappings().all()
        review_rules = Counter(
            rule for row in judgments for field in row["fields_json"].values()
            if field["review_required"] for rule in field.get("failed_rules", [])
        )
        wrong = [{"document_id": row["case_id"], "field_path": path}
                 for row in judgments for path, field in row["fields_json"].items()
                 if field["auto_accepted"] and not field["correct"]]
        review_fields = [{
            "document_id": row["case_id"], "field_path": path,
            "categories": review_categories(field),
        } for row in judgments for path, field in row["fields_json"].items()
            if field["review_required"]]
        category_counts = Counter(code for item in review_fields for code in item["categories"])
    container = build_container(settings)
    try:
        source = CurrentEvidencePatternSource(
            container.business_repository, container.business_repository,
            container.field_semantic_catalog, output_schema=InvoiceExtraction,
        )
        after = None
        counts = Counter()
        usable_ids = []
        while True:
            examples = await container.reviewed_example_repository.list_for_governance(
                tenant_id, schema_version=None, field_path=None, label_type=None,
                is_valid=True, limit=100, after_example_id=after,
            )
            if not examples:
                break
            approved = set(await container.memory_admission_repository.filter_approved_example_ids(
                tenant_id, tuple(item.example_id for item in examples),
            ))
            for example in examples:
                counts["valid_examples"] += 1
                if example.example_id not in approved:
                    counts["not_approved"] += 1
                    continue
                counts["approved_examples"] += 1
                result = await container.business_repository.get_result(example.run_id, tenant_id)
                if result is None:
                    counts["source_result_missing"] += 1
                    continue
                links = result.payload.get("field_binding_evidence", [])
                if not links:
                    counts["source_binding_evidence_missing"] += 1
                    continue
                field_links = [item for item in links if isinstance(item, dict)
                               and isinstance(item.get("binding_decision"), dict)
                               and item["binding_decision"].get("selected_canonical_field_path")
                               == example.field_path]
                if not any(item.get("association_verified") is True for item in field_links):
                    counts["source_association_unverified"] += 1
                    continue
                pattern = await source.resolve_pattern(example)
                if pattern is None:
                    counts["source_pattern_unverifiable"] += 1
                elif (pattern.source_document_id in documents
                      or pattern.source_checksum in evaluation_checksums):
                    counts["evaluation_source_excluded"] += 1
                else:
                    counts["source_pattern_verified"] += 1
                    usable_ids.append(example.example_id)
            after = examples[-1].example_id
        print(json.dumps({"job_id": job_id, "documents": facts, "wrong_auto_fields": wrong,
                          "review_rule_counts": dict(review_rules), "patterns": dict(counts),
                          "review_fields": review_fields,
                          "review_category_counts": dict(category_counts),
                          "verified_example_ids": usable_ids}, ensure_ascii=True))
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--job-id", required=True)
    args = parser.parse_args()
    asyncio.run(main(args.tenant_id, args.job_id))
