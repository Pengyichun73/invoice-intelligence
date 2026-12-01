"""复核保存基线的批准模式覆盖，不调用模型或改写事实。"""

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256

from sqlalchemy import create_engine, select

from invoice_intelligence.application.services.field_association_contract import (
    competition_candidates,
    ocr_source_scope,
)
from invoice_intelligence.application.services.field_patterns import CurrentEvidencePatternSource
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.extraction import OCRComparisonOutcome, RawOCRObservation
from invoice_intelligence.domain.field_semantics import compact_field_label
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import StoredObjectRow


async def saved_ocr_snapshots(container, engine, tenant, document_id):
    with engine.connect() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        records = connection.execute(select(
            StoredObjectRow.storage_uri, StoredObjectRow.checksum, StoredObjectRow.size_bytes,
            StoredObjectRow.retention_until,
        ).where(
            StoredObjectRow.tenant_id == tenant,
            StoredObjectRow.parent_document_id == document_id,
            StoredObjectRow.object_kind == "derived_text",
            StoredObjectRow.status == "available",
            StoredObjectRow.media_type == "application/json",
        ).order_by(StoredObjectRow.created_at).limit(8)).all()
    snapshots = {}
    for row in records:
        if (row.size_bytes is None or not 0 < row.size_bytes <= 8 * 1024 * 1024
                or row.retention_until is not None and row.retention_until <= datetime.now(UTC)):
            continue
        metadata = await container.file_storage.head(row.storage_uri)
        if (metadata.size_bytes != row.size_bytes or metadata.checksum != row.checksum
                or metadata.media_type != "application/json"
                or metadata.kind.value != "derived_text"):
            raise ValueError("Saved OCR metadata mismatch")
        content = await container.file_storage.read(row.storage_uri)
        if len(content) != row.size_bytes or sha256(content).hexdigest() != row.checksum:
            raise ValueError("Saved OCR checksum mismatch")
        payload = json.loads(content)
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            continue
        observations = []
        for result in payload["results"]:
            for item in result.get("observations", []):
                item = dict(item)
                item.setdefault("bounding_box", None)
                item.setdefault("provider_score", None)
                if item.get("bounding_box") is not None:
                    item["bounding_box"] = tuple(item["bounding_box"])
                item["anomalies"] = tuple(item.get("anomalies", ()))
                observations.append(RawOCRObservation(**item))
                if len(observations) > 4096:
                    raise ValueError("Saved OCR exceeds diagnostic bounds")
        snapshots[row.checksum] = tuple(observations)
    return snapshots


async def main() -> None:
    tenant = "demo-tenant"
    container = build_container(get_settings())
    engine = create_engine(get_settings().resolved_business_database_url.get_secret_value())
    try:
        batch = container.memory_benefit_batch
        if batch is None:
            raise ValueError("Paired runtime unavailable")
        evaluator = batch._evaluator
        source = CurrentEvidencePatternSource(
            container.business_repository, container.business_repository,
            container.field_semantic_catalog, output_schema=InvoiceExtraction,
        )
        documents = (
            "66214643-c3a5-483b-8654-caab724be78c",
            "ff67192e-f8cf-4f82-9531-e786366b6b65",
            "5fb21d7c-553f-4519-b1c9-c158df434e3f",
        )
        checksums = {await source.document_checksum(tenant, key) for key in documents}
        patterns = []
        after = None
        while True:
            examples = await container.reviewed_example_repository.list_for_governance(
                tenant, schema_version="4.0.0", field_path=None, label_type=None,
                is_valid=True, limit=100, after_example_id=after,
            )
            if not examples:
                break
            approved = set(await container.memory_admission_repository.filter_approved_example_ids(
                tenant, tuple(item.example_id for item in examples),
            ))
            for example in examples:
                if example.example_id not in approved:
                    continue
                pattern = await source.resolve_pattern(example)
                if pattern and pattern.source_checksum not in checksums:
                    patterns.append(pattern)
            after = examples[-1].example_id
        reports = []
        for document_id in documents:
            saved = await evaluator._artifacts.load_evaluation_evidence(
                tenant_id=tenant, document_id=document_id,
                job_id="1f49ac5e3a9941778e4af3c6a1f7b7dc", stage="baseline",
            )
            if saved is None:
                reports.append({"document_id": document_id, "status": "baseline_missing"})
                continue
            payload, reference = saved
            baseline = container.extraction_state_codec.load(
                payload["vision_ocr"], InvoiceExtraction,
            )
            scopes = {
                (item.page_number, ocr_source_scope(
                    page_number=item.page_number, provider_name=item.provider_name,
                    provider_version=item.provider_version, model_version=item.model_version,
                    source_id=item.source_id, source_reference=item.source_reference,
                )) for item in baseline.raw_ocr_observations if item.page_number is not None
            }
            conflicts = {item.canonical_field_path for item in baseline.ocr_comparisons
                         if item.outcome is OCRComparisonOutcome.CONFLICTING}
            counts = Counter()
            fields = Counter()
            snapshots = await saved_ocr_snapshots(container, engine, tenant, document_id)
            for link in baseline.field_binding_evidence:
                for candidate in competition_candidates(link):
                    priors = [item for item in patterns if item.field_path == candidate.field_path]
                    counts["current_candidates"] += 1
                    if not priors:
                        counts["field_not_covered"] += 1
                        continue
                    compatible = [item for item in priors
                                  if compact_field_label(link.observed_label) in {
                                      compact_field_label(label) for label in item.label_variants
                                  } and candidate.relation in item.local_relations
                                  and not item.role_conflicts
                                  and (not item.role_support
                                       or item.role_support == link.role_support)]
                    if not compatible:
                        counts["label_relation_or_role_not_supported"] += 1
                        continue
                    counts["pattern_compatible"] += 1
                    fields[candidate.field_path] += 1
                    if (link.page_number, candidate.source_scope) not in scopes:
                        counts["raw_scope_missing"] += 1
                    witnesses = []
                    for checksum, observations in snapshots.items():
                        matching = [item for item in observations
                                    if item.page_number == link.page_number
                                    and item.bounding_box is not None
                                    and tuple(round(n) for n in item.bounding_box)
                                    == candidate.value_box
                                    and item.observed_text.strip() == candidate.value_text
                                    and ocr_source_scope(
                                        page_number=item.page_number,
                                        provider_name=item.provider_name,
                                        provider_version=item.provider_version,
                                        model_version=item.model_version,
                                        source_id=item.source_id,
                                        source_reference=item.source_reference,
                                    ) == candidate.source_scope]
                        if len(matching) == 1:
                            witnesses.append(checksum)
                    counts["independent_saved_value_witness" if len(witnesses) == 1
                           else "independent_value_witness_not_unique"] += 1
                    if candidate.field_path in conflicts:
                        counts["multi_source_conflict"] += 1
                    if not link.association_verified or not link.current_value_unique:
                        counts["current_association_unverified"] += 1
            reports.append({
                "document_id": document_id, "baseline_checksum": reference["checksum"],
                "counts": dict(counts), "compatible_fields": dict(fields),
                "independent_ocr_checksums": sorted(snapshots),
                "saved_policy_matches_current": payload.get("policies")
                == evaluator.checkpoint_model_versions(),
            })
        print(json.dumps({"diagnostic_only": True, "model_calls": 0,
                          "patterns": len(patterns), "documents": reports,
                          "limitations": ["compatibility_is_not_model_support_or_acceptance"]}))
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
