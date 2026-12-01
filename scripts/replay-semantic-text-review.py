"""只读回放保存建议与独立v3模拟，不发送模型或改写业务事实。"""

import argparse
import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

from evaluation_checkpoint_snapshot import read_snapshot
from sqlalchemy import event
from sqlalchemy.engine import Engine

from invoice_intelligence.application.ports.current_evidence_review import TextFieldReview
from invoice_intelligence.application.services.current_evidence_review import (
    apply_review_choices,
    review_candidates,
)
from invoice_intelligence.application.services.semantic_text_review import (
    equivalent_expressions,
    expression_map,
)
from invoice_intelligence.application.services.text_review_batch import (
    build_field_summary,
    validate_field_reviews,
)
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.infrastructure.qwen.client import QwenRemoteClient


def readonly_connection(connection, record):
    cursor = connection.cursor()
    try:
        cursor.execute("SET default_transaction_read_only = on")
        connection.commit()
    finally:
        cursor.close()


async def reject_model(*args, **kwargs):
    raise RuntimeError("Read-only replay forbids model sends")


async def replay(tenant: str, run_id: str) -> dict:
    event.listen(Engine, "connect", readonly_connection)
    original_parse = QwenRemoteClient.parse_chat
    QwenRemoteClient.parse_chat = reject_model
    container = build_container(get_settings())
    try:
        run = await container.business_repository.get_run(run_id, tenant)
        if run is None:
            raise ValueError("Run unavailable")
        document = await container.business_repository.get_document(
            run.identity.document_id, tenant,
        )
        original, snapshot = await read_snapshot(
            container, tenant, run_id, run.identity.document_id,
        )
        artifacts = container.memory_accuracy_validation_service._artifacts
        records = await artifacts._repository.list_for_document(
            tenant, run.identity.document_id, limit=64, created_before=datetime.now(UTC),
        )
        responses = []
        for record in records:
            if (record.status.value != "available" or record.media_type != "application/json"
                    or not record.size_bytes or record.size_bytes > 1024 * 1024):
                continue
            content = await artifacts._storage.read(record.storage_uri)
            if sha256(content).hexdigest() != record.checksum:
                raise ValueError("Artifact checksum mismatch")
            payload = json.loads(content)
            if (isinstance(payload, dict) and payload.get("run_id") == run_id
                    and payload.get("contract") == "current-evidence-review-v2"):
                responses.append(payload)
        if len(responses) != 1:
            raise ValueError("Unique saved v2 response required")
        saved = responses[0]
        if saved["document_checksum"] != document.checksum:
            raise ValueError("Response source mismatch")
        raw, _ = await artifacts.load_saved_ocr(
            tenant, run.identity.document_id, created_before=datetime.now(UTC),
        )
        if not raw:
            raise ValueError("Verified saved OCR required")
        baseline = replace(original, raw_ocr_observations=raw, current_evidence_reviews=())
        paths = tuple(type(original.invoice).model_fields)
        generated = review_candidates(baseline, paths)
        candidates = []
        for ref in saved["sent_references"]:
            matches = [c for c in generated if c.evidence_id == ref["evidence_id"]
                       and c.value_reference == ref["value_reference"]
                       and c.field_path == ref["field_path"]]
            if len(matches) != 1:
                raise ValueError("Saved candidate cannot be reconstructed uniquely")
            candidates.append(replace(matches[0], candidate_id=ref["candidate_id"]))
        candidates = tuple(candidates)
        catalog = await container.field_semantic_catalog.prompt_catalog(tenant)
        definitions = tuple({"field_path": d.canonical_field_path} for d in catalog.definitions)
        validator = container.extraction_validator
        gate = validator.validate(baseline)
        summaries = build_field_summary(baseline, definitions, candidates, gate)
        output = {"run_id": run_id, "snapshot_checksum": snapshot,
                  "model_sends": 0, "business_writes": 0, "stages": {}}
        items = tuple(TextFieldReview.model_validate(item) for item in saved["field_reviews"])
        expressions = expression_map(candidates)
        for stage in ("saved_v2_response", "v3_mock_semantics"):
            proposed = items
            if stage == "v3_mock_semantics":
                proposed = []
                for item in items:
                    refs = tuple(ref for ref, (path, _) in expressions.items()
                                 if path == item.field_path)
                    values = tuple(expressions[ref][1] for ref in refs)
                    relation = "format" if equivalent_expressions(
                        item.field_path, values, "format", None,
                    ) else "semantic"
                    proposed.append(item.model_copy(update={
                        "relation": relation if item.outcome == "selected" else None,
                        "relation_category": "abbreviation"
                        if relation == "semantic" and item.outcome == "selected" else None,
                        "expression_references": refs if item.outcome == "selected" else (),
                    }))
                proposed = tuple(proposed)
            reviews = validate_field_reviews(candidates, summaries, proposed,
                                             semantic_enabled=stage == "v3_mock_semantics")
            result = await apply_review_choices(
                container.ocr_comparison_service, tenant,
                replace(baseline, current_evidence_reviews=reviews), candidates,
            )
            final = validator.validate(result)
            before = {d.field_path: d.route.value for d in gate.field_decisions}
            review_map = {r.field_path: r for r in result.current_evidence_reviews}
            output["stages"][stage] = [{
                "field": d.field_path, "baseline": before[d.field_path],
                "final": d.route.value,
                "applied": review_map[d.field_path].applied,
                "reason": review_map[d.field_path].application_reason,
                "reference_error": review_map[d.field_path].reference_error,
                "blockers": [s.rule for s in d.signals if s.verdict.value != "passed"],
            } for d in final.field_decisions]
        return output
    finally:
        await close_application_container(container)
        QwenRemoteClient.parse_chat = original_parse
        event.remove(Engine, "connect", readonly_connection)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(replay(args.tenant_id, args.run_id)), ensure_ascii=True))
