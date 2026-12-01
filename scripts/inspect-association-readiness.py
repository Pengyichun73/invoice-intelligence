"""读取保存证据并生成独立关联诊断，不发送OCR、视觉或文本请求。"""

import argparse
import asyncio
import json
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path

from sqlalchemy import create_engine, func, select
from verify_controlled_text_review import digest, history_facts, prepare, runtime_fingerprint

from invoice_intelligence.application.services.current_evidence_review import review_candidates
from invoice_intelligence.application.services.extraction_validation import current_field_link_status
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.field_association_contract import (
    accepted_box_owners,
    competition_candidates,
)
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow


async def main(args):
    settings = get_settings()
    if settings.controlled_text_review_mode != "off":
        raise ValueError("Readiness inspection requires business review off")
    if settings.embedding_provider != "local" or settings.reranking_provider != "local":
        raise ValueError("Readiness inspection requires local retrieval providers")
    container = build_container(settings)
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    try:
        run = await container.business_repository.get_run(args.source_run_id, args.tenant_id)
        if run is None:
            raise ValueError("Source run unavailable")
        document = await container.business_repository.get_document(
            run.identity.document_id, args.tenant_id,
        )
        if document is None or document.checksum != args.checksum:
            raise ValueError("Source document checksum mismatch")
        original = await container.file_storage.read(document.storage_uri)
        if sha256(original).hexdigest() != args.checksum:
            raise ValueError("Stored original checksum mismatch")
        binding_override = None
        if args.semantic_index_version:
            from invoice_intelligence.domain.examples import IndexVersion

            index_version = IndexVersion(args.semantic_index_version)
            projection = container.field_semantic_index_projection_service
            index = await projection.get_index_version(args.tenant_id, index_version)
            checksum = await projection.verified_index_digest(args.tenant_id, index_version)
            if index is None or not index.is_valid or not checksum:
                raise ValueError("Diagnostic semantic index is unavailable or incomplete")
            artifacts = container.isolated_extraction_binding_service._artifacts
            source_binding = await artifacts.load_run_binding(
                args.tenant_id, document.document_id, run.identity.run_id,
            )
            if (not source_binding or source_binding.get("document_checksum") != args.checksum
                    or source_binding.get("binding", {}).get("tenant_id") != args.tenant_id
                    or source_binding.get("document_id") != document.document_id
                    or source_binding.get("run_id") != run.identity.run_id
                    or index.schema_version != settings.invoice_schema_version):
                raise ValueError("Diagnostic source binding mismatch")
            binding_override = {**source_binding["binding"],
                                "catalog_version": index.catalog_version.value,
                                "semantic_index_version": args.semantic_index_version,
                                "semantic_checksum": checksum}
        before = history_facts(engine, args.tenant_id, run.identity.run_id)
        with engine.connect() as connection:
            events_before = connection.scalar(select(func.count()).select_from(
                ModelCallEventRow,
            ).where(ModelCallEventRow.tenant_id == args.tenant_id))
        inspection_id = "association-readiness-" + digest((
            args.tenant_id, run.identity.run_id,
            runtime_fingerprint(container.vision_extraction_service),
            binding_override,
            "diagnostic-visual-rebind-v1",
        ))[:24]
        artifacts = container.isolated_extraction_binding_service._artifacts
        saved = await artifacts.load_evaluation_baseline(
            tenant_id=args.tenant_id, document_id=document.document_id, job_id=inspection_id,
        )
        prepared = saved[0] if saved else await prepare(
            container, engine, args.tenant_id, run, document, inspection_id,
            include_memory=False,
            binding_override=binding_override,
        )
        if prepared["history"] != before:
            raise ValueError("Readiness snapshot history changed")
        codec = container.extraction_state_codec
        baseline = codec.load(prepared["baseline"], InvoiceExtraction)
        result = replace(
            codec.load(prepared["rebuilt"], InvoiceExtraction),
            raw_ocr_observations=baseline.raw_ocr_observations,
        )
        gate = container.extraction_validator.validate(result)
        rows = []
        for link in result.field_binding_evidence:
            candidates = competition_candidates(link)
            rows.append({
                "evidence_id": link.evidence_id,
                "label": link.observed_label,
                "semantic_context": asdict(link.semantic_context) if link.semantic_context else None,
                "decision": asdict(link.binding_decision) if link.binding_decision else None,
                "structure_verified": link.association_verified,
                "region_verified": link.local_region_verified,
                "role_support": link.role_support,
                "reasons": link.association_reason_codes,
                "candidates_before": len(link.association_candidates),
                "candidates_after": len(candidates),
                "candidates": [asdict(c) for c in candidates],
                "excluded_candidates": [{
                    "field": c.field_path, "box": c.value_box,
                    "reason": "explicit_catalog_or_verified_role_incompatible",
                } for c in link.association_candidates if c not in candidates],
                "accepted_owners": accepted_box_owners(
                    result.field_binding_evidence, page_number=link.page_number,
                    source_scope=candidates[0].source_scope,
                    value_box=link.current_value_box,
                ) if candidates and link.current_value_box is not None else (),
            })
        with isolated_binding_scope(prepared["binding"]):
            catalog_service = container.vision_extraction_service._field_semantic_catalog
            catalog = await catalog_service.prompt_catalog(args.tenant_id)
        active_catalog = await catalog_service.prompt_catalog(args.tenant_id)
        unchanged = before == history_facts(engine, args.tenant_id, run.identity.run_id)
        if not unchanged:
            raise ValueError("Historical facts changed during readiness inspection")
        with engine.connect() as connection:
            events_after = connection.scalar(select(func.count()).select_from(
                ModelCallEventRow,
            ).where(ModelCallEventRow.tenant_id == args.tenant_id))
        if events_after != events_before:
            raise ValueError("Model audit changed during zero-model readiness inspection")
        payload = {
            "source_run_id": run.identity.run_id, "checksum": document.checksum,
            "model_sends": 0, "model_audit_unchanged": True, "links": rows,
            "comparisons": [asdict(item) for item in result.ocr_comparisons],
            "review_candidate_counts": {
                path: len(review_candidates(result, (path,)))
                for path in InvoiceExtraction.model_fields
            },
            "history_unchanged": unchanged,
            "binding_policy": asdict(container.field_semantic_binding_service._policy),
            "catalog_version": str(catalog.catalog_version),
            "active_catalog_version": str(active_catalog.catalog_version),
            "active_catalog": [{
                "field": d.canonical_field_path, "aliases": d.approved_aliases,
            } for d in active_catalog.definitions],
            "catalog": [{
                "field": d.canonical_field_path, "display_name": d.display_name,
                "aliases": d.approved_aliases,
            } for d in catalog.definitions],
            "fields": [{
                "field": d.field_path, "route": d.route.value,
                "link_status": current_field_link_status(result, d.field_path),
                "value": str(value) if (value := getattr(result.invoice, d.field_path or "", None))
                is not None else None,
                "blockers": [s.rule for s in d.signals if s.verdict.value != "passed"],
            } for d in gate.field_decisions],
        }
        Path(args.output).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8",
        )
        print(json.dumps({
            "fields": [{"field": item["field"], "route": item["route"],
                        "blockers": item["blockers"]} for item in payload["fields"]],
            "model_sends": 0,
        }))
    finally:
        engine.dispose()
        await close_application_container(container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--source-run-id", required=True)
    parser.add_argument("--checksum", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--semantic-index-version")
    asyncio.run(main(parser.parse_args()))
