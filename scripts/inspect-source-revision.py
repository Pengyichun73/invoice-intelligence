"""已认证的只读修订选项一致性检查，不提交修订或调用模型。"""
import asyncio
import json
import sys
from time import perf_counter
from sqlalchemy import create_engine, func, select

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.domain.governance import MemoryPermission
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ExtractionWorkItemRow


async def main():
    container = build_container()
    try:
        auth = await container.auth_context_provider.authenticate(sys.stdin.readline(16384).strip())
        context = container.authorization_policy.trusted_tenant_context(auth, trace_id=None)
        if MemoryPermission.GOVERN not in context.permissions:
            raise RuntimeError("Governance permission required")
        engine = create_engine(container.settings.resolved_business_database_url.get_secret_value())
        try:
            with engine.connect() as connection:
                active = connection.scalar(select(func.count()).select_from(ExtractionWorkItemRow)
                    .where(ExtractionWorkItemRow.status == "claimed"))
                print(json.dumps({"active_extraction_claims": active}))
        finally:
            engine.dispose()
        governance = container.memory_governance_service
        service = governance._source_evidence
        example = await container.reviewed_example_repository.get_for_governance(
            context.tenant_id, "a5d4343ba3838294448993871fedc2cea97fa3eb491ea96e2a1f9ecbc9353190",
        )
        result = await service._queries.get_result(example.run_id, context.tenant_id)
        revalidation = await service._validator.revalidation(example)
        effective = revalidation["result"] if revalidation else await service._validator.effective_payload(
            example, result.payload,
        )
        started = perf_counter()
        summary = await service.summarize(context, example)
        full_ms = (perf_counter() - started) * 1000
        if "--profile" in sys.argv:
            started = perf_counter()
            lightweight = await service.summarize_status(context, example)
            print(json.dumps({"full_detail_ms": round(full_ms, 1),
                "source_status_ms": round((perf_counter() - started) * 1000, 1),
                "same_status": lightweight.status == summary.status}))
        for observation in summary.observations:
            if not observation.get("revision_eligible"):
                continue
            link = next(item for item in effective["field_binding_evidence"]
                        if item.get("evidence_id") == observation["evidence_id"])
            boxes = await service._saved_boxes(example, link)
            fallback = await service._saved_boxes_for_link(example, link)
            for ref in observation["revision_value_references"]:
                box = next((item for item in boxes if item.get("reference_id") == ref), None)
                raw = next((item for item in fallback if item.get("reference_id") == ref), None)
                print(json.dumps({"evidence_id": observation["evidence_id"],
                    "offered_reference": ref, "in_primary_boxes": box is not None,
                    "primary_count": len(boxes), "in_fallback_boxes": raw is not None,
                    "primary_value_matches": service._matches(example, box.get("text")) if box else None,
                    "fallback_value_matches": service._matches(example, raw.get("text")) if raw else None}))
        if "--validate" in sys.argv:
            class WritesDisabled(Exception):
                pass

            async def deny_write(*args, **kwargs):
                raise WritesDisabled()

            async def deny_remote(*args, **kwargs):
                raise RuntimeError("Remote requests prohibited during inspection")

            service._artifacts.store_source_evidence_revision = deny_write
            if container.qwen_client is not None:
                container.qwen_client._execute = deny_remote
            admission = await service._admissions.get(context.tenant_id, example.example_id)
            choices = [item for item in summary.observations if item.get("revision_eligible")]
            if len(choices) != 1 or len(choices[0]["revision_value_references"]) != 1:
                raise RuntimeError("Unique verified selection required")
            observation = choices[0]
            labels = [item for item in observation["review_ocr_boxes"]
                      if item["bounding_box"] == observation["bounding_box"]]
            if len(labels) != 1:
                raise RuntimeError("Unique saved label required")
            try:
                await service.revise(context, example, expected_revision=admission.revision,
                    document_checksum=summary.document_checksum,
                    evidence_id=observation["evidence_id"],
                    ocr_reference=observation["revision_value_references"][0],
                    label_ocr_reference=labels[0]["reference_id"],
                    source_snapshot_checksum=summary.source_snapshot_checksum,
                    reason="read-only validation")
            except WritesDisabled:
                print(json.dumps({"revision_validation": "passed", "artifact_writes": 0}))
    finally:
        await close_application_container(container)


asyncio.run(main())
