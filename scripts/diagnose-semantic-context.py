"""仅用已保存OCR复核结构，不调用任何识别或匹配Provider。"""

import argparse
import asyncio
import json
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256

from evaluation_checkpoint_snapshot import read_snapshot
from sqlalchemy import create_engine, func, select

from invoice_intelligence.application.services.current_layout import (
    amount_column,
    compose_semantic_context,
    header_kind,
    label,
    party_region,
    reference,
    role_title,
    same_row,
    scope,
    structured_label,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldLabelMatchingBudget,
)
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.amounts import parse_amount
from invoice_intelligence.domain.extraction import RawOCRObservation
from invoice_intelligence.domain.field_semantics import compact_field_label
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ExtractionRunRow,
    MemoryReviewRecoveryRow,
    ModelCallEventRow,
    StoredObjectRow,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


async def diagnose(args: argparse.Namespace) -> None:
    settings = get_settings()
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    container = build_container(settings)

    def sends() -> int:
        with engine.connect() as connection:
            return int(connection.scalar(select(func.count()).select_from(ModelCallEventRow).where(
                ModelCallEventRow.tenant_id == args.tenant_id,
            )) or 0)

    before = sends()
    reports = []
    try:
        for run_id in args.run_id:
            with engine.connect() as connection:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                payload = connection.scalar(select(MemoryReviewRecoveryRow.original_result_json)
                    .where(MemoryReviewRecoveryRow.tenant_id == args.tenant_id,
                           MemoryReviewRecoveryRow.run_id == run_id)
                    .order_by(MemoryReviewRecoveryRow.created_at).limit(1))
                document_id = connection.scalar(select(ExtractionRunRow.document_id).where(
                    ExtractionRunRow.tenant_id == args.tenant_id, ExtractionRunRow.run_id == run_id,
                ))
            if document_id is None:
                reports.append({"run_id": run_id, "reason": "saved_result_missing"})
                continue
            if payload is None:
                original, _ = await read_snapshot(container, args.tenant_id, run_id, document_id)
            else:
                original = PydanticExtractionStateCodec().load(payload, InvoiceExtraction)
            if any(link.document_id != document_id for link in original.field_binding_evidence):
                raise ValueError("Saved Run document mismatch")
            with engine.connect() as connection:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                records = connection.execute(select(
                    StoredObjectRow.object_id, StoredObjectRow.storage_uri,
                    StoredObjectRow.checksum, StoredObjectRow.size_bytes,
                    StoredObjectRow.retention_until,
                ).where(
                    StoredObjectRow.tenant_id == args.tenant_id,
                    StoredObjectRow.parent_document_id == document_id,
                    StoredObjectRow.object_kind == "derived_text",
                    StoredObjectRow.status == "available",
                    StoredObjectRow.media_type == "application/json",
                ).order_by(StoredObjectRow.created_at.desc()).limit(8)).all()
            datasets = {}
            artifacts = []
            failures: Counter[str] = Counter()
            for record in records:
                if (record.size_bytes is None or not 0 < record.size_bytes <= 8 * 1024 * 1024
                        or record.retention_until is not None
                        and record.retention_until <= datetime.now(UTC)):
                    failures["object_unavailable"] += 1
                    continue
                metadata = await container.file_storage.head(record.storage_uri)
                if (metadata.size_bytes != record.size_bytes or metadata.checksum != record.checksum
                        or metadata.media_type != "application/json"
                        or metadata.kind.value != "derived_text"):
                    raise ValueError("Saved OCR metadata mismatch")
                content = await container.file_storage.read(record.storage_uri)
                if (len(content) != record.size_bytes
                        or sha256(content).hexdigest() != record.checksum):
                    raise ValueError("Saved OCR checksum mismatch")
                data = json.loads(content)
                if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                    continue
                count = 0
                observations = {}
                for result in data["results"]:
                    for item in result.get("observations", []):
                        if not isinstance(item, dict) or not {
                            "observed_text", "normalized_text", "bounding_box", "provider_score",
                        }.issubset(item):
                            failures["non_raw_ocr_contract"] += 1
                            continue
                        item = dict(item)
                        if item.get("bounding_box") is not None:
                            item["bounding_box"] = tuple(item["bounding_box"])
                        item["anomalies"] = tuple(item.get("anomalies", []))
                        try:
                            observation = RawOCRObservation(**item)
                        except (TypeError, ValueError):
                            failures["invalid_raw_ocr_contract"] += 1
                            continue
                        observations[reference(observation)] = observation
                        count += 1
                        if len(observations) > 4096:
                            raise ValueError("Saved OCR diagnostic exceeds bounds")
                artifacts.append({"object_id": record.object_id, "checksum": record.checksum,
                                  "observation_count": count})
                for source_scope in {scope(o) for o in observations.values()}:
                    current = tuple(o for o in observations.values() if scope(o) == source_scope)
                    signature = sha256("\n".join(sorted(
                        reference(o) for o in current
                    )).encode()).hexdigest()
                    datasets[(source_scope, signature)] = current
            fields = []
            for link in original.field_binding_evidence:
                sources = {c.source_scope for c in link.association_candidates}
                matches = []
                for (_, signature), current in datasets.items():
                    anchors = tuple(o for o in current if o.page_number == link.page_number
                    and (not sources or scope(o) in sources) and o.bounding_box is not None
                    and tuple(round(n) for n in o.bounding_box) == link.bounding_box
                    and compact_field_label(o.observed_text.split("：")[0].split(":")[0])
                    == compact_field_label(link.observed_label))
                    if len(anchors) == 1:
                        matches.append((anchors[0], current, signature))
                item = {"evidence_id": link.evidence_id, "field_paths": link.candidate_field_paths,
                        "label_box": link.bounding_box, "value_box": link.current_value_box}
                if len(matches) != 1:
                    item.update(status="missing", reasons=["saved_anchor_not_unique"])
                    fields.append(item)
                    continue
                anchor, current, signature = matches[0]
                values = tuple(o for o in current if o.bounding_box is not None
                    and tuple(round(n) for n in o.bounding_box) == link.current_value_box
                    and (o.observed_text.strip() == link.current_value_text or o is anchor))
                value = values[0] if len(values) == 1 else None
                region = party_region(anchor, current)
                column = amount_column(anchor, current)
                if column is not None:
                    region = column.region
                verified = (region is not None and value is not None
                            and value.bounding_box is not None)
                if region is not None and value is not None and value.bounding_box is not None:
                    verified = (region.box[0] <= value.bounding_box[0]
                        and region.box[1] <= value.bounding_box[1]
                        and value.bounding_box[2] <= region.box[2]
                        and value.bounding_box[3] <= region.box[3]
                        and (column is None or column.summary_rows == 1))
                context = compose_semantic_context(anchor, value, current,
                    region=region, region_verified=bool(verified and not link.role_conflicts))
                status = "conflict" if any(r.endswith(("competition", "boundary"))
                    for r in context.reason_codes) else "composed" if (
                        sum(c.verified for c in context.components) > 1 and value is not None
                    ) else "partial"
                # 行头可能包含真实商品/主体值；报告仅输出组件角色、框引用和原因。
                item.update(status=status, label_reference=reference(anchor),
                    source_observations_digest=signature,
                    components=[{"kind": c.kind, "reference_id": c.reference_id,
                                 "verified": c.verified, "box": c.bounding_box}
                                for c in context.components],
                    value_reference=context.value_reference, reasons=context.reason_codes)
                fields.append(item)
            name_anchors = []
            for (_, signature), current in datasets.items():
                for observation in current:
                    if label(observation) != "名称":
                        continue
                    region = party_region(observation, current)
                    name_anchors.append({
                        "reference": reference(observation), "box": observation.bounding_box,
                        "source_digest": signature, "region_kind": region.kind if region else None,
                        "region_box": region.box if region else None,
                    })
            rebound = []
            if args.rebind:
                service = container.vision_extraction_service
                if service is None:
                    raise ValueError("Diagnostic binding runtime unavailable")
                comparison = service._ocr_comparison_service
                if comparison is None:
                    raise ValueError("Diagnostic OCR comparison unavailable")
                definitions = tuple(await container.field_semantic_catalog.list_definitions(
                    args.tenant_id, document_type="InvoiceExtraction",
                ))
                for (_, signature), current in datasets.items():
                    _, unresolved, links = await comparison._bind_raw_observations(
                        tenant_id=args.tenant_id, document_id=document_id,
                        document_type="InvoiceExtraction", definitions=definitions,
                        observations=current, label_matching_budget=FieldLabelMatchingBudget(0),
                    )
                    rebound.append({
                        "source_digest": signature,
                        "unresolved": {
                            path: sorted(reasons) for path, reasons in unresolved.items()
                        },
                        "links": [{"field_paths": link.candidate_field_paths,
                            "label_box": link.bounding_box, "value_box": link.current_value_box,
                            "association_verified": link.association_verified,
                            "association_reasons": link.association_reason_codes,
                            "semantic_components": [{"kind": component.kind,
                                "reference": component.reference_id,
                                "parent": component.parent_reference,
                                "verified": component.verified,
                            } for component in link.semantic_context.components]
                                if link.semantic_context else [],
                            "binding_reasons": link.binding_decision.reason_codes
                                if link.binding_decision else (),
                            "selected_field": link.binding_decision.selected_canonical_field_path
                                if link.binding_decision else None,
                        } for link in links],
                    })
            reports.append({"run_id": run_id, "artifacts": artifacts,
                "total_rows": [{
                    "anchor_reference": reference(anchor), "anchor_box": anchor.bounding_box,
                    "components": [{"reference": reference(item), "box": item.bounding_box,
                        "numeric": parse_amount(item.observed_text) is not None,
                        "qualifier": structured_label(item)
                            if structured_label(item) in {"(小写)", "小写", "(大写)", "大写"}
                            else None,
                    } for item in current if item.bounding_box is not None
                        and anchor.bounding_box is not None
                        and same_row(anchor.bounding_box, item.bounding_box)],
                } for current in datasets.values() for anchor in current
                    if header_kind(anchor) == "total"],
                "current_rebinding": rebound,
                "name_anchors": name_anchors,
                "role_titles": [{"role": role_title(o), "box": o.bounding_box,
                                 "reference": reference(o)}
                                for current in datasets.values() for o in current if role_title(o)],
                "artifact_failures": dict(failures),
                "counts": dict(Counter(f["status"] for f in fields)), "fields": fields})
        after = sends()
        if after != before:
            raise RuntimeError("Send audit changed during read-only diagnosis")
        print(json.dumps({"runs": reports, "new_model_send_events": after - before,
                          "writes": 0, "formal_evaluation": False}, ensure_ascii=True))
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--run-id", action="append", required=True)
    parser.add_argument("--rebind", action="store_true")
    asyncio.run(diagnose(parser.parse_args()))
