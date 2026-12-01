"""两张保存样本的隔离只读回放；默认仅盘点，--execute 才重建关联。"""

import argparse
import asyncio
import importlib
import importlib.util
import ipaddress
import json
import logging
import os
import socket
import traceback
from collections import Counter
from dataclasses import asdict, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine, make_url

from evaluation_checkpoint_snapshot import read_snapshot
from invoice_intelligence.application.ports.current_evidence_review import TextFieldReview
from invoice_intelligence.application.services.current_evidence_review import (
    apply_review_choices, review_candidates,
)
from invoice_intelligence.application.services.extraction_binding_context import isolated_binding_scope
from invoice_intelligence.application.services.field_semantic_binding import FieldLabelMatchingBudget
from invoice_intelligence.application.services.multi_source_ocr_comparison import ocr_binding_evidence_id
from invoice_intelligence.application.services.semantic_text_review import (
    equivalent_expressions, expression_map,
)
from invoice_intelligence.application.services.source_evidence_resolution import trace_source_conflicts
from invoice_intelligence.application.services.text_review_batch import (
    build_field_summary, encode_payload, prepare_batch, validate_field_reviews,
)
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.extraction import OCRProviderStatus, RawOCRResult
from invoice_intelligence.domain.value_normalization import comparable_value, field_kind
from invoice_intelligence.domain.value_comparison import comparable_party_name
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ExtractionRunRow
from invoice_intelligence.infrastructure.qwen.client import QwenRemoteClient


TARGET = "run_ff1896092af6417e9214482dda99cd68"
CONTROLS = ("run_b1d85ae59a4d4f0e8cbcc1502ce94273",
            "run_1f6c14b762f443dd8b8c6dca019b81e8")


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, default=str,
                             separators=(",", ":")).encode("utf-8")).hexdigest()


def readonly(connection, record):
    with connection.cursor() as cursor:
        cursor.execute("SET default_transaction_read_only = on")
    connection.commit()


def install_guards(settings):
    """只允许配置内的本地基础设施；禁止外部出口及对象写入。"""
    import botocore.client
    import httpx

    allowed = set()
    urls = [settings.object_storage_endpoint_url, settings.milvus_uri,
            settings.local_embedding_base_url, settings.local_rerank_base_url]
    db = make_url(settings.resolved_business_database_url.get_secret_value())
    endpoints = [(db.host, db.port or 5432)]
    for url in urls:
        if url:
            parsed = urlsplit(url)
            endpoints.append((parsed.hostname, parsed.port or
                              (443 if parsed.scheme == "https" else 80)))
    checkpoint = settings.resolved_postgres_checkpoint_dsn
    if checkpoint:
        from psycopg.conninfo import conninfo_to_dict
        info = conninfo_to_dict(checkpoint.get_secret_value())
        endpoints.append((info.get("host"), int(info.get("port", 5432))))
    for host, port in endpoints:
        if not host:
            raise ValueError("Explicit infrastructure host required")
        for address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            ip = address[4][0]
            if not ipaddress.ip_address(ip).is_private:
                raise ValueError("Public infrastructure forbidden in replay")
            allowed.add((ip, port))

    counters = Counter()
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def check(address):
        if not isinstance(address, tuple):
            raise RuntimeError("Non-TCP network forbidden")
        resolved = socket.getaddrinfo(address[0], address[1], type=socket.SOCK_STREAM)
        if not resolved or any((a[4][0], address[1]) not in allowed for a in resolved):
            counters["blocked_network"] += 1
            raise RuntimeError("Replay network destination forbidden")

    def connect(sock, address):
        check(address)
        return original_connect(sock, address)

    def connect_ex(sock, address):
        check(address)
        return original_connect_ex(sock, address)

    async def reject(*args, **kwargs):
        counters["blocked_model"] += 1
        raise RuntimeError("Replay forbids remote model calls")

    send = httpx.AsyncClient.send
    sync_send = httpx.Client.send
    permitted = {(urlsplit(settings.local_embedding_base_url).netloc, "/embed"),
                 (urlsplit(settings.local_rerank_base_url).netloc, "/rerank")}

    def check_http(request):
        parsed = urlsplit(str(request.url))
        if (parsed.netloc, parsed.path) not in permitted or request.method != "POST":
            counters["blocked_http"] += 1
            raise RuntimeError("Only local embedding/rerank HTTP permitted")
        counters["local_" + parsed.path.lstrip("/")] += 1

    async def guarded_send(client, request, **kwargs):
        check_http(request)
        return await send(client, request, **kwargs)

    def guarded_sync_send(client, request, **kwargs):
        check_http(request)
        return sync_send(client, request, **kwargs)

    api_call = botocore.client.BaseClient._make_api_call

    def readonly_storage(client, operation, parameters):
        if operation not in {"GetObject", "HeadObject", "ListObjectsV2", "HeadBucket",
                              "GetBucketAcl", "GetBucketVersioning", "GetBucketPolicy"}:
            counters["blocked_storage_write"] += 1
            raise RuntimeError("Replay storage is read only")
        return api_call(client, operation, parameters)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    httpx.AsyncClient.send = guarded_send
    httpx.Client.send = guarded_sync_send
    botocore.client.BaseClient._make_api_call = readonly_storage
    for name in ("parse_chat", "create_chat", "create_embeddings", "rerank", "_execute"):
        if hasattr(QwenRemoteClient, name):
            setattr(QwenRemoteClient, name, reject)
    # libpq 与 Checkpointer 同样由服务端强制只读。
    os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on"
    event.listen(Engine, "connect", readonly)
    return counters


def load_helpers():
    path = Path(__file__).with_name("replay-current-layout.py")
    spec = importlib.util.spec_from_file_location("layout_replay_helpers", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def gate_report(container, result):
    return {d.field_path: {"route": d.route.value, "blockers": [
        s.rule for s in d.signals if s.verdict.value != "passed"]}
        for d in container.extraction_validator.validate(result).field_decisions}


def safe_context(context):
    if context is None:
        return None
    return {"version": context.version, "reason_codes": context.reason_codes,
            "value_reference": context.value_reference,
            "components": [{"reference_id": c.reference_id, "kind": c.kind,
                            "text_digest": digest(c.text), "bounding_box": c.bounding_box,
                            "verified": c.verified, "parent_reference": c.parent_reference,
                            "ocr_reference": c.ocr_reference, "text_span": c.text_span}
                           for c in context.components]}


def links(result, path):
    output = []
    for link in result.field_binding_evidence:
        decision = link.binding_decision
        if path not in link.candidate_field_paths and not (
                decision and decision.selected_canonical_field_path == path):
            continue
        output.append({"evidence_id": link.evidence_id,
                       "label_digest": digest(link.observed_label),
                       "label_box": link.bounding_box, "value_box": link.current_value_box,
                       "association_verified": link.association_verified,
                       "current_value_unique": link.current_value_unique,
                       "has_current_value": link.current_value_text is not None,
                       "role_support": link.role_support, "role_conflicts": link.role_conflicts,
                       "local_region_verified": link.local_region_verified,
                       "local_region_reason_codes": link.local_region_reason_codes,
                       "semantic_context": safe_context(link.semantic_context),
                       "association_reason_codes": link.association_reason_codes,
                       "binding_status": decision.status.value if decision else None,
                       "selected_field": decision.selected_canonical_field_path if decision else None,
                       "score": decision.top1_score if decision else None,
                       "margin": decision.score_margin if decision else None,
                       "binding_components": [asdict(c) for c in
                                              getattr(decision, "candidates", ())],
                       "binding_reason_codes": decision.reason_codes if decision else (),
                       "competition": [{k: v for k, v in asdict(c).items()
                                        if k not in {"value_text", "semantic_context"}} |
                                       {"value_digest": digest(c.value_text),
                                        "semantic_context": safe_context(c.semantic_context)}
                                       for c in link.association_candidates]})
    return output


def candidate_identity(candidate):
    data = asdict(candidate)
    data.pop("candidate_id")
    return digest(data)


async def saved_responses(artifacts, tenant, run, document):
    records = await artifacts._repository.list_for_document(
        tenant, document.document_id, limit=64, created_before=run.updated_at)
    responses = []
    for record in records:
        if (record.status.value != "available" or record.media_type != "application/json"
                or not record.size_bytes or record.size_bytes > 1024 * 1024):
            continue
        content = await artifacts._storage.read(record.storage_uri)
        if sha256(content).hexdigest() != record.checksum:
            raise ValueError("Saved artifact checksum mismatch")
        payload = json.loads(content)
        if (isinstance(payload, dict) and payload.get("run_id") == run.identity.run_id
                and "field_reviews" in payload):
            if payload.get("document_checksum") != document.checksum:
                raise ValueError("Saved response source mismatch")
            responses.append((record.checksum, payload))
    return responses


async def replay_one(container, engine, helpers, tenant, run_id, execute):
    before = helpers.facts(engine, tenant, run_id)
    run = await container.business_repository.get_run(run_id, tenant)
    if run is None:
        raise ValueError("Run unavailable")
    document = await container.business_repository.get_document(run.identity.document_id, tenant)
    if document is None:
        raise ValueError("Document unavailable")
    original, checksum = await read_snapshot(container, tenant, run_id, document.document_id)
    artifacts = container.isolated_extraction_binding_service._artifacts
    saved = await artifacts.load_run_binding(tenant, document.document_id, run_id)
    if (not saved or saved.get("document_checksum") != document.checksum
            or saved.get("run_id") != run_id
            or saved.get("document_id") != document.document_id
            or saved.get("binding", {}).get("tenant_id") != tenant):
        raise ValueError("Saved run binding mismatch")
    raw, refs = await artifacts.load_saved_ocr(
        tenant, document.document_id, created_before=run.updated_at)
    if not raw or not refs:
        raise ValueError("Saved OCR unavailable; new OCR forbidden")
    responses = await saved_responses(artifacts, tenant, run, document)
    report = {"run_id": run_id, "document_id": document.document_id,
              "document_checksum": document.checksum, "status": run.status.value,
              "snapshot_checksum": checksum, "saved_ocr_references": refs,
              "saved_ocr_digest": digest([asdict(o) for o in raw]),
              "saved_ocr_count": len(raw), "saved_response_checksums": [r[0] for r in responses],
              "historical_gate": gate_report(container, original), "replay_executed": execute}
    if execute:
        paths = tuple(type(original.invoice).model_fields)
        raw_ids = {ocr_binding_evidence_id(document.document_id, o) for o in raw}
        visual = tuple(link for link in original.field_binding_evidence
                       if link.evidence_id not in raw_ids
                       and not (link.current_value_source or "").startswith("ocr:"))
        comparison = container.vision_extraction_service._ocr_comparison_service
        if comparison is None:
            raise ValueError("Formal OCR comparison service required")
        binding = comparison._binding_service
        original_bind = binding.bind
        full_decisions = []

        async def capture_bind(request):
            decision = await original_bind(request)
            full_decisions.append({"evidence_id": request.evidence.evidence_id,
                                   "semantic_context": safe_context(request.evidence.semantic_context),
                                   "components": [asdict(c) for c in decision.candidates],
                                   "reason_codes": decision.reason_codes})
            return decision

        with isolated_binding_scope(saved["binding"]):
            binding.bind = capture_bind
            try:
                rebuilt = await comparison.compare(
                    tenant_id=tenant, document_id=document.document_id,
                    document_type="InvoiceExtraction",
                    result=replace(original, raw_ocr_observations=raw, ocr_observations=(),
                                   ocr_comparisons=(), field_binding_evidence=visual,
                                   current_evidence_reviews=()),
                    raw_results=(RawOCRResult(OCRProviderStatus.AVAILABLE, raw),),
                    label_matching_budget=FieldLabelMatchingBudget(0))
            finally:
                binding.bind = original_bind
            report["binding_decision_components"] = full_decisions
            report["rebuilt_before_conflict_retention"] = gate_report(container, rebuilt)
            old_payload = container.extraction_state_codec.dump(original)
            payload = container.extraction_state_codec.dump(rebuilt)
            report["current_buyer_conflict_trace"] = trace_source_conflicts(
                payload, payload, "buyer_name")[1]
            report["buyer_gate_before_history_retention"] = gate_report(
                container, rebuilt).get("buyer_name")
            retained = {}
            traces = {}
            for previous in old_payload.get("ocr_comparisons", []):
                if previous.get("outcome") == "conflicting" or previous.get("conflicting_sources"):
                    path = previous["canonical_field_path"]
                    reasons, trace = trace_source_conflicts(old_payload, payload, path)
                    traces[path] = trace
                    if reasons:
                        retained[path] = previous
            if retained:
                payload["ocr_comparisons"] = [
                    c for c in payload["ocr_comparisons"]
                    if c["canonical_field_path"] not in retained] + list(retained.values())
                rebuilt = replace(
                    container.extraction_state_codec.load(payload, type(original.invoice)),
                    raw_ocr_observations=raw,
                )
            report["retained_conflict_fields"] = sorted(retained)
            report["conflict_trace_digest"] = digest(traces)
            report["historical_conflict_traces"] = traces
            candidates = review_candidates(rebuilt, paths)
            catalog = await container.field_semantic_catalog.prompt_catalog(tenant)
            definitions = tuple({"field_path": d.canonical_field_path,
                                 "display_name": d.display_name, "description": d.description}
                                for d in catalog.definitions)
            summaries = build_field_summary(rebuilt, definitions, candidates,
                                             container.extraction_validator.validate(rebuilt))
            prepared = prepare_batch((), (), candidates, definitions, summaries, {},
                                     semantic_enabled=True)
            expressions = expression_map(prepared.review_candidates)
            summary_by_path = {s.field_path: s for s in prepared.field_summary}
            mock_items = []
            for path in paths:
                group = [c for c in prepared.review_candidates if c.field_path == path]
                eligible = [c for c in group if c.source_qualified and
                            comparable_value(c.current_value, field_kind(path)) ==
                            comparable_value(str(getattr(original.invoice, path)), field_kind(path))]
                unique = {c.value_reference for c in eligible}
                expression_refs = tuple(ref for ref, (p, _) in expressions.items() if p == path)
                values = tuple(expressions[ref][1] for ref in expression_refs)
                summary = summary_by_path[path]
                selected = (not summary.readonly and summary.coverage_status == "included"
                            and len(unique) == 1 and bool(eligible) and equivalent_expressions(
                                path, values, "format", None))
                outcome = ("selected" if selected else "consistent"
                           if summary.readonly and summary.gate == "accepted"
                           else "insufficient")
                mock_items.append(TextFieldReview(
                    field_path=path, outcome=outcome,
                    candidate_id=eligible[0].candidate_id if selected else None,
                    relation="format" if selected else None,
                    expression_references=expression_refs if selected else ()))
            reviews = validate_field_reviews(prepared.review_candidates, prepared.field_summary,
                                             tuple(mock_items), semantic_enabled=True)
            mock_result = await apply_review_choices(
                comparison, tenant, replace(rebuilt, current_evidence_reviews=reviews),
                prepared.review_candidates)
        report["stages"] = {"rebuilt": gate_report(container, rebuilt),
                             "fixed_conservative_text_mock": gate_report(container, mock_result)}
        report["counts"] = {
            "historical": dict(Counter(d["route"] for d in report["historical_gate"].values())),
            **{stage: dict(Counter(d["route"] for d in decisions.values()))
               for stage, decisions in report["stages"].items()},
        }
        report["comparisons"] = {
            stage: [{"field_path": c.canonical_field_path, "outcome": c.outcome.value,
                     "reason_codes": c.reason_codes,
                     "vision_count": len(c.vision_candidates), "ocr_count": len(c.ocr_candidates),
                     "review_required": c.review_required}
                    for c in result.ocr_comparisons]
            for stage, result in (("historical", original), ("rebuilt", rebuilt),
                                  ("fixed_conservative_text_mock", mock_result))
        }
        report["mock_application"] = [
            {"field_path": r.field_path, "applied": r.applied,
             "application_reason": r.application_reason, "reference_error": r.reference_error}
            for r in mock_result.current_evidence_reviews]
        report["fields"] = [{"field_path": path,
                              "value_changed": getattr(original.invoice, path) !=
                              getattr(mock_result.invoice, path),
                              "old_links": links(original, path), "new_links": links(rebuilt, path)}
                             for path in paths]
        report["budget"] = {"scope": "current_evidence_only_no_historical_patterns",
                            "diagnostics": [asdict(d) for d in
                                            getattr(prepared, "budget_diagnostics", ())],
                            "candidate_count_before": len(candidates),
                            "candidate_count_after": len(prepared.review_candidates),
                            "payload_chars": len(encode_payload(prepared.payload)),
                            "coverage": [{k: v for k, v in asdict(s).items()
                                          if k not in {"current_value", "comparison_value"}}
                                         for s in prepared.field_summary],
                            "groups": [{"field_path": path,
                                        "before": sum(c.field_path == path for c in candidates),
                                        "after": sum(c.field_path == path
                                                     for c in prepared.review_candidates)}
                                       for path in paths]}
        amount_candidates = [c for link in rebuilt.field_binding_evidence
                             for c in link.association_candidates
                             if c.field_path == "invoice_total_amount"]
        def is_target_amount(value):
            try:
                return Decimal(str(comparable_value(value, "amount"))) == Decimal("100000")
            except (InvalidOperation, ValueError, TypeError):
                return False
        report["target_checks"] = {
            "restored_raw_ocr_count": len(rebuilt.raw_ocr_observations),
            "saved_amount_matches_expected_100000": is_target_amount(
                str(original.invoice.invoice_total_amount)),
            "amount_candidates_expected_100000": sum(is_target_amount(c.value_text)
                                                       for c in amount_candidates),
            "amount_other_candidates": sum(not is_target_amount(c.value_text)
                                            for c in amount_candidates),
            "amount_accepted_matches_expected_100000": any(
                link.binding_decision and link.association_verified
                and link.binding_decision.selected_canonical_field_path == "invoice_total_amount"
                and is_target_amount(link.current_value_text)
                for link in rebuilt.field_binding_evidence),
            "batch_candidate_count": sum(c.field_path == "batch_code"
                                         for link in rebuilt.field_binding_evidence
                                         for c in link.association_candidates),
            "batch_accepted_boxes": [link.current_value_box
                                     for link in rebuilt.field_binding_evidence
                                     if link.binding_decision and link.association_verified
                                     and link.binding_decision.selected_canonical_field_path
                                     == "batch_code"],
            "batch_accepted_matches_saved_value": all(
                link.current_value_text == str(original.invoice.batch_code)
                for link in rebuilt.field_binding_evidence
                if link.binding_decision and link.association_verified
                and link.binding_decision.selected_canonical_field_path == "batch_code"),
            "dn_indicator_used_as_value": any(
                c.field_path == "is_seal" and "indicator" in c.value_text.casefold()
                for link in rebuilt.field_binding_evidence for c in link.association_candidates),
        }
        final_gate = report["stages"]["fixed_conservative_text_mock"]
        report["regressed_fields"] = [path for path in paths
                                      if report["historical_gate"][path]["route"] == "accepted"
                                      and final_gate[path]["route"] != "accepted"]
        # 旧响应必须先从旧证据重建，再严格匹配新候选的全部内容；不得重贴旧短引用。
        old_candidates = review_candidates(replace(original, raw_ocr_observations=raw), paths)
        report["saved_response_replay"] = []
        for response_checksum, response in responses:
            old_by_id = {}
            invalid = False
            for ref in response.get("sent_references", []):
                matches = [c for c in old_candidates if all(
                    getattr(c, key) == ref.get(key)
                    for key in ("evidence_id", "value_reference", "field_path"))]
                if len(matches) != 1:
                    invalid = True
                    break
                old_by_id[ref["candidate_id"]] = candidate_identity(matches[0])
            current_by_id = {c.candidate_id: candidate_identity(c)
                             for c in prepared.review_candidates}
            exact = not invalid and old_by_id == current_by_id
            stage = {"response_checksum": response_checksum, "references_exact": exact,
                     "status": "blocked_candidate_set_changed"}
            if exact and response.get("contract") == "current-evidence-review-v2":
                items = tuple(TextFieldReview.model_validate(x) for x in response["field_reviews"])
                validated = validate_field_reviews(prepared.review_candidates,
                                                   prepared.field_summary, items)
                with isolated_binding_scope(saved["binding"]):
                    applied = await apply_review_choices(
                        comparison, tenant, replace(rebuilt, current_evidence_reviews=validated),
                        prepared.review_candidates)
                stage.update(status="replayed_exact_v2", gate=gate_report(container, applied))
            report["saved_response_replay"].append(stage)
    after = helpers.facts(engine, tenant, run_id)
    _, final_checksum = await read_snapshot(container, tenant, run_id, document.document_id)
    report["history_before"] = before
    report["history_after"] = after
    report["history_unchanged"] = before == after and checksum == final_checksum
    report["new_model_send_events"] = after["model_sends"] - before["model_sends"]
    if not report["history_unchanged"]:
        raise ValueError("Historical facts or model audit changed during replay")
    return report


async def main(args):
    logging.disable(logging.CRITICAL)
    settings = get_settings()
    if settings.embedding_provider != "local" or settings.reranking_provider != "local":
        raise ValueError("Only local embedding/reranking configuration permitted")
    counters = install_guards(settings)
    helpers = load_helpers()
    container = build_container(settings)
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    if args.buyer_value_diagnostic:
        try:
            before = helpers.facts(engine, args.tenant_id, TARGET)
            run = await container.business_repository.get_run(TARGET, args.tenant_id)
            original, snapshot = await read_snapshot(
                container, args.tenant_id, TARGET, run.identity.document_id)
            raw, refs = await container.isolated_extraction_binding_service._artifacts.load_saved_ocr(
                args.tenant_id, run.identity.document_id, created_before=run.updated_at)
            comparison = container.vision_extraction_service._ocr_comparison_service
            vision = comparison._unscoped_vision_candidates(original).get("buyer_name", ())
            observations = [o for o in raw if o.bounding_box == (695, 333, 921, 348)]
            if len(observations) != 1 or not vision:
                raise ValueError("Unique saved buyer source required")
            ocr = observations[0].observed_text
            pairs = []
            for value in vision:
                left, right = comparable_party_name(value), comparable_party_name(ocr)
                edits = []
                for kind, start, end, other_start, other_end in SequenceMatcher(
                        None, left, right, autojunk=False).get_opcodes():
                    if kind == "equal":
                        continue
                    a, b = left[start:end], right[other_start:other_end]
                    edits.append({"kind": kind, "vision_characters": len(a),
                                  "ocr_characters": len(b),
                                  "vision_whitespace": sum(c.isspace() for c in a),
                                  "ocr_whitespace": sum(c.isspace() for c in b),
                                  "vision_cjk": sum("\u4e00" <= c <= "\u9fff" for c in a),
                                  "ocr_cjk": sum("\u4e00" <= c <= "\u9fff" for c in b)})
                pairs.append({"formal_comparison_equal": left == right,
                              "equal_after_removing_whitespace":
                              "".join(left.split()) == "".join(right.split()),
                              "equal_ignoring_case": left.casefold() == right.casefold(),
                              "vision_digest": digest(value), "ocr_digest": digest(ocr),
                              "edits": edits})
            after = helpers.facts(engine, args.tenant_id, TARGET)
            result = {"run_id": TARGET, "snapshot_checksum": snapshot,
                      "ocr_box": observations[0].bounding_box, "saved_ocr_references": refs,
                      "pairs": pairs, "history_unchanged": before == after,
                      "new_model_send_events": after["model_sends"] - before["model_sends"],
                      "network_counters": dict(counters)}
            Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
            print(json.dumps(result, ensure_ascii=True))
            return 0 if before == after else 2
        finally:
            await close_application_container(container)
            engine.dispose()
    report = {"version": "label-layout-readonly-v1", "created_at": datetime.now(UTC).isoformat(),
              "mode": "replay" if args.execute else "inventory", "runs": [],
              "formal_qualification": False, "production_audit_written": False,
              "limitations": ["未重跑Vision/OCR，保存视觉值保持不变。",
                              "不重新检索历史案例或生成模式建议；预算为当前证据组独立回放。",
                              "固定Mock仅验证文本格式等价，不代替真实模型质量评估。",
                              "无OS级网络命名空间隔离；Python出口白名单及本地Provider限定。",
                              "历史哈希覆盖既有脚本指定事实表和快照，不声称全库逐表校验。"]}
    report["source_manifest"] = {
        name: sha256(Path(importlib.import_module(name).__file__).read_bytes()).hexdigest()
        for name in (
            "invoice_intelligence.application.services.current_layout",
            "invoice_intelligence.application.services.field_association_contract",
            "invoice_intelligence.application.services.label_fragments",
            "invoice_intelligence.application.services.multi_source_ocr_comparison",
            "invoice_intelligence.application.services.field_semantic_binding",
            "invoice_intelligence.application.services.text_review_batch",
            "invoice_intelligence.application.services.current_evidence_review",
        )}
    report["script_checksum"] = sha256(Path(__file__).read_bytes()).hexdigest()
    try:
        with engine.connect() as connection:
            report["database_readonly"] = {
                key: connection.exec_driver_sql("SHOW " + key).scalar_one()
                for key in ("default_transaction_read_only", "transaction_read_only")}
            if set(report["database_readonly"].values()) != {"on"}:
                raise ValueError("Database read-only enforcement required")
            rows = [dict(row) for row in connection.execute(select(
                ExtractionRunRow.run_id, ExtractionRunRow.document_id, ExtractionRunRow.status,
                ExtractionRunRow.created_at, ExtractionRunRow.updated_at,
            ).where(ExtractionRunRow.tenant_id == args.tenant_id,
                    ExtractionRunRow.run_id.in_(CONTROLS)).order_by(
                        ExtractionRunRow.created_at.desc())).mappings()]
        report["control_candidates"] = rows
        for run_id in (TARGET, args.control_run_id):
            try:
                item = await asyncio.wait_for(
                    replay_one(container, engine, helpers, args.tenant_id, run_id, args.execute),
                    timeout=args.run_timeout_seconds)
            except Exception as exc:
                report["runs"].append({"run_id": run_id, "error_type": type(exc).__name__,
                                       "error_locations": [
                                           {"file": Path(f.filename).name,
                                            "line": f.lineno, "function": f.name}
                                           for f in traceback.extract_tb(exc.__traceback__)[-4:]],
                                       "status": "incomplete_no_raw_exception_logged"})
                continue
            report["runs"].append(item)
            if run_id != TARGET:
                report["selected_control_run"] = run_id
                break
        report["network_counters"] = dict(counters)
        report["complete"] = sum("history_unchanged" in r for r in report["runs"]) == 2
        if any(value for key, value in counters.items() if key.startswith("blocked_")):
            report["complete"] = False
        content = json.dumps(report, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("xb") as stream:
            stream.write(content)
        print(json.dumps({"report": str(output), "checksum": sha256(content).hexdigest(),
                          "complete": report["complete"], "mode": report["mode"]}))
        return 0 if report["complete"] else 2
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--buyer-value-diagnostic", action="store_true")
    parser.add_argument("--control-run-id", choices=CONTROLS, default=CONTROLS[1])
    parser.add_argument("--run-timeout-seconds", type=int, choices=range(30, 601), default=180)
    raise SystemExit(asyncio.run(main(parser.parse_args())))
