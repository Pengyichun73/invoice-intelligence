"""只读核对批准别名的当前锚点覆盖；不输出原值、不调用Provider。"""

import argparse
import asyncio
import json
from hashlib import sha256

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.field_semantics import compact_field_label
from invoice_intelligence.domain.invoice import InvoiceExtraction


async def main(diagnostic_id: str, document_id: str, fields: tuple[str, ...]) -> None:
    tenant = "demo-tenant"
    if not diagnostic_id.startswith("local-replay-"):
        raise ValueError("A saved local diagnostic identity is required")
    if not fields or set(fields) - set(InvoiceExtraction.model_fields):
        raise ValueError("Only current Schema fields may be diagnosed")
    container = build_container(get_settings())
    try:
        batch = container.memory_benefit_batch
        service = container.vision_extraction_service
        if batch is None or service is None:
            raise ValueError("Diagnostic services unavailable")
        document = await container.business_repository.get_document(document_id, tenant)
        if document is None:
            raise ValueError("Diagnostic document unavailable")
        saved = await batch._evaluator._artifacts.load_evaluation_evidence(
            tenant_id=tenant, document_id=document_id, job_id=diagnostic_id, stage="baseline",
        )
        if saved is None or saved[0].get("diagnostic_only") is not True or any(
            saved[0].get(key) != value for key, value in {
                "tenant_id": tenant, "document_id": document_id,
                "job_id": diagnostic_id, "document_checksum": document.checksum,
            }.items()
        ):
            raise ValueError("Saved diagnostic identity mismatch")
        current = container.extraction_state_codec.load(saved[0]["current"], InvoiceExtraction)
        definitions = await container.field_semantic_catalog.list_definitions(
            tenant, document_type="InvoiceExtraction",
        )
        comparison = service._ocr_comparison_service
        binding = comparison._binding_service
        output = []
        links = []
        for link in current.field_binding_evidence:
            paths = comparison._explicit_label_paths(
                link.observed_label, {item.canonical_field_path: item for item in definitions},
            )
            if not set(paths) & set(fields):
                continue
            links.append({
                "evidence_id": link.evidence_id, "fields": paths,
                "label_checksum": sha256(link.normalized_label.encode()).hexdigest(),
                "document_id": link.document_id, "image_reference": link.image_reference,
                "page": link.page_number, "label_box": link.bounding_box,
                "value_box": link.current_value_box, "value_source": link.current_value_source,
                "value_type": link.observed_value_type,
                "association_verified": link.association_verified,
                "status": link.binding_decision.status.value if link.binding_decision else None,
                "context_count": len(link.context_observations),
                "role_support": link.role_support, "role_conflicts": link.role_conflicts,
            })
            if not link.association_verified:
                continue
            source = tuple(candidate.source_scope for candidate in link.association_candidates)
            scoped = tuple(item for item in current.raw_ocr_observations
                           if comparison._source_scope(item) in source)
            anchor = next((item for item in scoped if comparison._integer_box(item.bounding_box)
                           == link.bounding_box), None)
            if anchor is None:
                raise ValueError("Current label scope is not independently verifiable")
            observations = tuple(comparison._context_observation(anchor, item)
                                 for item in scoped if item is not anchor)
            for definition in definitions:
                if definition.canonical_field_path not in paths or (
                    definition.canonical_field_path not in fields
                ):
                    continue
                for alias in definition.aliases:
                    if compact_field_label(alias.alias_text) != compact_field_label(
                        link.observed_label,
                    ):
                        continue
                    output.append({
                        "field": definition.canonical_field_path,
                        "evidence_id": link.evidence_id, "alias_id": alias.alias_id,
                        "source_run_id": alias.source_run_id,
                        "source_document_id": alias.source_document_id,
                        "source_evidence_id": alias.source_evidence_id,
                        "anchors": [{
                            "anchor_id": item.anchor_id,
                            "text_checksum": sha256(item.text.encode()).hexdigest(),
                            "relation": item.relation.value,
                            "max_distance": item.max_distance, "negative": item.is_negative,
                            "in_saved_context": binding._anchor_position_matches(
                                item, link.context_observations,
                            ),
                            "in_current_scope": binding._anchor_position_matches(
                                item, observations,
                            ),
                            "in_label": compact_field_label(item.text) in compact_field_label(
                                link.observed_label,
                            ),
                            "in_value": bool(link.current_value_text) and compact_field_label(
                                item.text,
                            ) in compact_field_label(link.current_value_text or ""),
                        } for item in alias.context_anchors],
                    })
        print(json.dumps({"diagnostic_only": True, "remote_sends": 0,
                          "source_checksum": saved[1]["checksum"],
                          "links": links, "alias_constraints": output}))
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("diagnostic_id")
    parser.add_argument("--document-id", default="66214643-c3a5-483b-8654-caab724be78c")
    parser.add_argument("--field", action="append")
    args = parser.parse_args()
    asyncio.run(main(args.diagnostic_id, args.document_id, tuple(args.field or ("is_seal",))))
