"""通过真实admin登录执行准确性发布；凭据不进入参数、状态文件或输出。"""

import argparse
import asyncio
import importlib.util
import json
from hashlib import sha256
import subprocess
import sys
from collections import Counter
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".data/run/accuracy-publication-20261007.json"
TENANT = "demo-tenant"
CANDIDATE = "6c4e3885028e92e845a1ec36db2d7b9a71c2d34466b6f44cdeef8d9eedfd4a2b"
SOURCE_RUN = "run_0b57d7b7300244458c7cb3b132bca524"
SEMANTIC_INDEX = "semantics-4.0.0-20261007-accuracy-v1"
PATTERN_INDEX = "case-4.0.0-20261007-accuracy-v2-storage"


async def execute(payload):
    from invoice_intelligence.application.errors import ResourceConflictError
    from invoice_intelligence.bootstrap import build_container, close_application_container
    from invoice_intelligence.config.settings import get_settings
    from invoice_intelligence.domain.examples import IndexVersion
    from invoice_intelligence.domain.governance import MemoryPermission
    from invoice_intelligence.domain.temporal import parse_current_date

    c = build_container(get_settings())
    try:
        auth = await c.auth_context_provider.authenticate(payload.pop("token"))
        context = c.authorization_policy.trusted_tenant_context(auth, trace_id=uuid4().hex)
        if context.tenant_id != TENANT or MemoryPermission.REBUILD_INDEX not in context.permissions:
            raise RuntimeError("Trusted formal admin required")
        action = payload["action"]
        service = c.accuracy_publication_service
        schema_version = payload["schema_version"]
        if (schema_version != service._runtime_versions["schema_version"]
                or payload["strategy"] != service._runtime_versions["strategy"]):
            raise RuntimeError("Publication runtime differs from explicit version binding")
        semantic_index = payload["semantic_index_version"]
        pattern_index = payload["index_version"]
        if action == "stage":
            result = await c.schema_publication_preparation_service.stage(
                context, source_example_id=payload["source_example_id"],
                validation_catalog_version=payload["source_catalog_version"],
                source_gold_document_id=payload["source_gold_document_id"],
            )
            from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion
            old_semantic = await c.field_semantic_projection_repository.get_active_version(
                TENANT, "4.0.0"
            )
            if old_semantic is None:
                raise RuntimeError("Local semantic model source is missing")
            base_index = IndexVersion(semantic_index + "-base")
            semantic = c.field_semantic_index_projection_service
            count = await semantic.register_index_version(
                TENANT, base_index, schema_version,
                FieldSemanticCatalogVersion("field-semantics-base-v5"),
                old_semantic.dense_model_version, old_semantic.sparse_model_version,
            )
            projected = await semantic.project_pending(TENANT, base_index, limit=32)
            digest = await semantic.verified_index_digest(TENANT, base_index)
            health = await semantic.check_index_health(TENANT, base_index)
            record = await semantic.get_index_version(TENANT, base_index)
            result.update(base_semantic_index=base_index.value, base_semantic_checksum=digest,
                          base_field_count=count, base_projection_failures=projected.failed,
                          base_projection_claimed=projected.claimed,
                          base_projection_indexed=projected.indexed,
                          base_index_health=health.status,
                          base_index_reason=health.reason_code,
                          base_index_ready=record.ready_for_activation if record else False)
            return result
        if action == "compensate":
            from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion
            await c.field_alias_learning_service.invalidate_catalog_version(
                context, FieldSemanticCatalogVersion(payload["catalog_version"]),
                "案例索引发布失败，撤销未完成的新Schema发布",
            )
            return {"compensated": True}
        if action == "prepare":
            old_semantic = await c.field_semantic_projection_repository.get_active_version(
                TENANT, schema_version
            )
            old_pattern = await c.reviewed_example_repository.get_active_version(TENANT)
            source_run = await c.business_repository.get_run(SOURCE_RUN, TENANT)
            model_semantic = old_semantic or await c.field_semantic_projection_repository.get_active_version(
                TENANT, "4.0.0"
            )
            if model_semantic is None or old_pattern is None or source_run is None:
                raise RuntimeError("Formal source or active bindings missing")
            document = await c.business_repository.get_document(
                source_run.identity.document_id, TENANT
            )
            if schema_version == "5.0.0":
                from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion
                catalog = FieldSemanticCatalogVersion(payload["catalog_version"])
                targets = payload.get("target_sources", [])
                if not targets or catalog.value == "field-semantics-base-v5":
                    raise RuntimeError("New admission and governed catalog are required")
                for target_id in targets:
                    admitted = await c.memory_admission_repository.get(TENANT, target_id)
                    if admitted is None or admitted.status.value != "approved":
                        raise RuntimeError("New Schema admission has not been approved")
                gold = await c.memory_gold_service.frozen_detail(context, payload["gold_document_id"])
                if gold["versions"]["schema_version"] != schema_version:
                    raise RuntimeError("New Schema Gold has not been frozen")
                if payload.get("previous_gold_document_id"):
                    await c.memory_gold_service.verify_revision_source(
                        context, payload["gold_document_id"], payload["previous_gold_document_id"],
                    )
                    previous_gold = await c.business_repository.get_document(
                        payload["previous_gold_document_id"], TENANT,
                    )
                    if previous_gold is None or gold["document_checksum"] != previous_gold.checksum:
                        raise RuntimeError("Revised Gold original checksum changed")
            else:
                catalog = await c.field_alias_learning_service.revise_approved_context(
                context,
                CANDIDATE,
                10,
                "用户授权移除DN/CN历史值following锚点，保留当前关联门禁",
                "dncn-context-revision-20261007-v1",
            )
            semantic = c.field_semantic_index_projection_service
            count = await semantic.register_index_version(
                TENANT,
                IndexVersion(semantic_index),
                schema_version,
                catalog,
                model_semantic.dense_model_version,
                model_semantic.sparse_model_version,
            )
            projected = await semantic.project_pending(
                TENANT, IndexVersion(semantic_index), limit=32
            )
            digest = await semantic.verified_index_digest(TENANT, IndexVersion(semantic_index))
            if count != 18 or not digest or projected.failed:
                record = await semantic.get_index_version(TENANT, IndexVersion(semantic_index))
                return {
                    "blocked": "semantic_coverage_or_integrity",
                    "catalog_version": catalog.value,
                    "registered": count,
                    "claimed": projected.claimed,
                    "indexed": record.indexed_count,
                    "failed": record.failed_count,
                    "pending": record.pending_count,
                    "processing": record.processing_count,
                    "digest_valid": bool(digest),
                    "remote_recognition_sends": 0,
                }
            old = await c.reviewed_example_repository.get_index_governance(TENANT, old_pattern)
            version = IndexVersion(pattern_index)
            await c.example_index_projection_service.register_index_version(
                TENANT,
                version,
                schema_version,
                old.dense_model_version,
                old.sparse_model_version,
                old.rerank_model_version,
                old.prompt_version,
                schedule_existing=False,
            )
            manifest = c.pattern_index_manifest_service
            await manifest.register(
                TENANT, document.document_id, version, schema_version, "InvoiceExtraction", catalog.value
            )
            counts = Counter()
            selected = []
            target = []
            after = None
            while True:
                examples = await c.reviewed_example_repository.list_for_governance(
                    TENANT,
                    schema_version=schema_version,
                    field_path=None,
                    label_type=None,
                    is_valid=True,
                    limit=100,
                    after_example_id=after,
                )
                if not examples:
                    break
                approved = set(
                    await c.memory_admission_repository.filter_approved_example_ids(
                        TENANT, tuple(e.example_id for e in examples)
                    )
                )
                for e in examples:
                    if e.example_id not in approved or e.label_type.value not in {
                        "confirmed_correct",
                        "corrected",
                    }:
                        counts["not_positive_approved"] += 1
                        continue
                    try:
                        pattern = await service._source.resolve_pattern(e, index_version=version)
                    except ResourceConflictError:
                        counts["source_evidence_contract_blocked"] += 1
                        continue
                    if pattern is None:
                        counts["source_unqualified"] += 1
                        continue
                    selected.append(e.example_id)
                    counts["qualified"] += 1
                    if (e.run_id == SOURCE_RUN and e.field_path == "is_seal"
                            and (schema_version == "4.0.0" or e.example_id in targets)):
                        target.append(e.example_id)
                after = examples[-1].example_id
            result = {
                "tenant": TENANT,
                "document_id": document.document_id,
                "document_checksum": document.checksum,
                "source_run_id": SOURCE_RUN,
                "catalog_version": catalog.value,
                "semantic_index_version": semantic_index,
                "semantic_checksum": digest,
                "index_version": pattern_index,
                "old_catalog_version": old_semantic.catalog_version.value if old_semantic else None,
                "old_semantic_index": old_semantic.index_version.value if old_semantic else None,
                "old_pattern_index": old_pattern.value,
                "source_counts": dict(counts),
                "target_sources": target,
                "remote_recognition_sends": 0,
                "activated": False,
            }
            if not target:
                result["target_sources"] = targets if schema_version == "5.0.0" else []
                result["blocked"] = "formal_dncn_source_unqualified"
                return result
            await c.reviewed_example_repository.schedule(TENANT, tuple(sorted(selected)), version)
            projected = await c.example_index_projection_service.project_pending(
                TENANT, version, limit=len(selected)
            )
            if projected.failed:
                raise RuntimeError("Qualified source projection failed")
            record = await c.reviewed_example_repository.get_index_governance(TENANT, version)
            result["projection_counts"] = {
                k: getattr(record.projection_counts, k)
                for k in ("indexed", "failed", "pending", "processing", "invalidated")
            }
            if record.projection_counts.pending or record.projection_counts.processing:
                result["blocked"] = "projection_in_progress"
                return result
            verifier = manifest._integrity
            expected = await asyncio.to_thread(verifier._example_manifest, TENANT, version, False)
            actual = await c.example_index_store.projection_manifest(TENANT, version)
            if not expected or expected != actual:
                result["blocked"] = "projection_digest_mismatch"
                result["integrity"] = {
                    "expected": len(expected or {}),
                    "actual": len(actual),
                    "missing": len(set(expected or {}) - set(actual)),
                    "extra": len(set(actual) - set(expected or {})),
                    "changed": len(
                        [k for k in expected or {} if k in actual and expected[k] != actual[k]]
                    ),
                }
                failures = Counter()
                for example_id in selected:
                    rows = await c.reviewed_example_repository.list_example_projections(
                        TENANT,
                        example_id,
                        index_version=version,
                        status=None,
                        limit=1,
                    )
                    for row in rows:
                        if row.status.value == "failed":
                            failures[row.last_error_code or "unknown"] += 1
                result["failure_codes"] = dict(failures)
                return result
            await manifest.seal(TENANT, version, schema_version, "InvoiceExtraction")
            fixed = await manifest.require_ready(TENANT, version, schema_version, "InvoiceExtraction")
            ready = await service._artifacts.load_pattern_index_manifest(
                TENANT, pattern_index, stage="ready"
            )
            result.update(
                manifest_checksum=fixed.manifest_checksum,
                projection_checksum=ready[0]["projection_checksum"],
                indexed=record.projection_counts.indexed,
            )
            if schema_version == "5.0.0":
                result["gold_document_id"] = payload["gold_document_id"]
                return result
            gold_id = None
            fallback_gold = None
            offset = 0
            while gold_id is None:
                sources, more = await c.memory_gold_service.sources(
                    context, offset, 100, None, None, None, None, gold_status="frozen"
                )
                for item in sources:
                    d = await c.business_repository.get_document(item["document_id"], TENANT)
                    if d is not None and fallback_gold is None:
                        frozen = await c.memory_gold_service.frozen_detail(context, d.document_id)
                        if frozen["fields"]["is_seal"]["value"] is not None:
                            fallback_gold = d
                    if d is not None and d.checksum == document.checksum:
                        gold_id = d.document_id
                        break
                if not more:
                    break
                offset += len(sources)
            if gold_id is None:
                if fallback_gold is None:
                    result["blocked"] = "frozen_gold_for_target_missing"
                else:
                    result["gold_document_id"] = fallback_gold.document_id
                    result["source_document_id"] = document.document_id
                    result["document_id"] = fallback_gold.document_id
                    result["document_checksum"] = fallback_gold.checksum
                    result["validation_scope"] = "formal_frozen_image_with_qualified_source_pattern"
            else:
                result["gold_document_id"] = gold_id
            return result
        if action == "issue":
            return {
                kind: await service.issue(
                    context,
                    run_id=payload["run_id"],
                    gold_document_id=payload["gold_document_id"],
                    targets=("is_seal",),
                    kind=kind,
                    gold_service=c.memory_gold_service,
                    validator=c.extraction_validator,
                    codec=c.extraction_state_codec,
                )
                for kind in ("catalog", "memory")
            }
        if action in {"inspect", "replay-summary"}:
            from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
            from invoice_intelligence.domain.value_comparison import (
                PARTY_NAME_FIELDS,
                comparable_party_name,
            )

            def equal_value(field, actual, expected):
                if field in AMOUNT_FIELDS and actual is not None and expected is not None:
                    return parse_amount(str(actual)) == parse_amount(str(expected))
                if (field in PARTY_NAME_FIELDS and isinstance(actual, str)
                        and isinstance(expected, str)):
                    return comparable_party_name(actual) == comparable_party_name(expected)
                return actual == expected

            run = await c.business_repository.get_run(payload["run_id"], TENANT)
            output = {"run_id": payload["run_id"], "status": run.status.value}
            if run.status.value not in {"pending_review", "completed"}:
                return output
            gold = await c.memory_gold_service.frozen_detail(context, payload["gold_document_id"])
            stages = {}
            replay_bindings = {}
            replay_ocr = {}
            for stage in ("baseline", "suggestion", "memory"):
                evidence = await service._artifacts.load_isolated_run_stage(
                    TENANT, run.identity.document_id, run.identity.run_id, stage
                )
                result = c.extraction_state_codec.load(
                    evidence["extraction"], c.field_semantic_catalog._output_schema
                )
                if action == "replay-summary":
                    from dataclasses import replace
                    from invoice_intelligence.application.services.field_semantic_binding import (
                        FieldLabelMatchingBudget,
                        FieldSemanticBindingRequest,
                    )
                    from invoice_intelligence.application.services.extraction_binding_context import (
                        isolated_binding_scope,
                    )
                    with isolated_binding_scope(evidence["binding"]):
                        comparison = c.ocr_comparison_service
                        definitions = comparison._runtime_definitions(tuple(
                            await c.field_semantic_catalog.list_definitions(
                                TENANT, document_type="InvoiceExtraction",
                            )
                        ), result)
                        raw_key = repr((result.raw_ocr_observations, definitions))
                        if raw_key not in replay_ocr:
                            replay_ocr[raw_key] = await comparison._bind_raw_observations(
                                tenant_id=TENANT, document_id=run.identity.document_id,
                                document_type="InvoiceExtraction", definitions=definitions,
                                observations=result.raw_ocr_observations,
                                label_matching_budget=FieldLabelMatchingBudget(0),
                            )
                        observations, _, raw_links = replay_ocr[raw_key]
                        by_id = {link.evidence_id: link for link in raw_links}
                        links = []
                        for link in result.field_binding_evidence:
                            rebuilt = by_id.pop(link.evidence_id, None)
                            if rebuilt is not None:
                                matches = link.pattern_matches if (
                                    rebuilt.current_value_box == link.current_value_box
                                    and rebuilt.current_value_text == link.current_value_text
                                    and rebuilt.image_reference == link.image_reference
                                ) else ()
                                links.append(replace(rebuilt, pattern_matches=matches))
                                continue
                            key = repr(replace(link, binding_decision=None, pattern_matches=()))
                            if key not in replay_bindings:
                                replay_bindings[key] = (
                                    await c.ocr_comparison_service._binding_service.bind(
                                        FieldSemanticBindingRequest(
                                            TENANT, "InvoiceExtraction", schema_version, link,
                                            FieldLabelMatchingBudget(0),
                                        )
                                    )
                                )
                            decision = replay_bindings[key]
                            links.append(replace(link, binding_decision=decision.to_summary()))
                        links.extend(by_id.values())
                        result = replace(result, field_binding_evidence=tuple(links),
                                         ocr_observations=tuple(observations))
                        result = await c.ocr_comparison_service.requalify_patterns(
                            tenant_id=TENANT, document_type="InvoiceExtraction", result=result,
                        )
                        for path in c.field_semantic_catalog._output_schema.model_fields:
                            result = await c.ocr_comparison_service.compare_bound(
                                tenant_id=TENANT, document_type="InvoiceExtraction",
                                result=result, field_path=path,
                            )
                validated = c.extraction_validator.validate(result)
                accepted_paths = {
                    d.field_path for d in validated.field_decisions if d.route.value == "accepted"
                }
                review_paths = {
                    d.field_path for d in validated.field_decisions
                    if d.route.value == "review_required" and d.field_path is not None
                }
                review_paths.update(
                    path for e in result.field_binding_evidence
                    if e.binding_decision is not None and e.binding_decision.requires_review
                    for path in e.candidate_field_paths
                )
                stages[stage] = {
                    "binding_scores": [
                        {"evidence_id": e.evidence_id, "fields": e.candidate_field_paths,
                         "verified": e.association_verified,
                         "value_type": e.observed_value_type,
                         "has_current_value": e.current_value_text is not None,
                         "has_value_box": e.current_value_box is not None,
                         "association_count": len(e.association_candidates),
                         "association_reasons": e.association_reason_codes,
                         "context_digest": sha256(repr(e.semantic_context).encode()).hexdigest(),
                         "score": e.binding_decision.top1_score,
                         "selected_field": e.binding_decision.selected_canonical_field_path,
                         "margin": e.binding_decision.score_margin,
                         "status": e.binding_decision.status.value,
                         "reasons": e.binding_decision.reason_codes}
                        for e in result.field_binding_evidence if e.binding_decision is not None
                    ],
                    "calendar_day_policy": {
                        "accepted": "bookkeeping_datetime" in accepted_paths,
                        "stored_at_day_precision": (
                            result.invoice.bookkeeping_datetime is not None
                            and len(result.invoice.bookkeeping_datetime.isoformat()) == 10
                        ),
                        "current_ocr_matches": (
                            result.invoice.bookkeeping_datetime is not None
                            and any(
                                o.field_path == "bookkeeping_datetime"
                                and o.binding_status.value == "accepted"
                                and parse_current_date(v) == result.invoice.bookkeeping_datetime
                                for o in result.ocr_observations for v in o.candidate_values
                            )
                        ),
                        "old_gold_is_null": gold["fields"]["bookkeeping_datetime"]["value"] is None,
                        "other_accepted_match_gold": all(
                            equal_value(path, result.invoice.model_dump(mode="json")[path],
                                        gold["fields"][path]["value"])
                            for path in accepted_paths if path != "bookkeeping_datetime"
                        ),
                    },
                    "current_review": [
                        {"field": r.field_path, "outcome": r.outcome,
                         "applied": r.applied, "reason": r.reason}
                        for r in result.current_evidence_reviews
                    ],
                    "amount_diagnostic": [
                        {"field": e.field_path, "readability": e.readability.value,
                         "ambiguous": e.ambiguous, "signals": e.validation_signals,
                         "candidate_count": len(e.candidate_values),
                         "invoice_matches_gold": equal_value(
                             e.field_path, result.invoice.model_dump(mode="json")[e.field_path],
                             gold["fields"][e.field_path]["value"],
                         )}
                        for e in result.field_evidence
                        if e.field_path in AMOUNT_FIELDS
                    ],
                    "amount_comparison": [
                        {"field": o.canonical_field_path, "outcome": o.outcome.value,
                         "reasons": o.reason_codes, "same": o.vision_candidates == o.ocr_candidates}
                        for o in result.ocr_comparisons if o.canonical_field_path in AMOUNT_FIELDS
                    ],
                    "amount_links": [
                        {"label": e.observed_label, "reference": e.image_reference,
                         "box": e.bounding_box, "value_box": e.current_value_box,
                         "verified": e.association_verified,
                         "reasons": e.association_reason_codes,
                         "binding_reasons": e.binding_decision.reason_codes,
                         "context_references": (
                             [(c.kind, c.reference_id, c.verified, c.parent_reference,
                               c.text if c.kind in {"label", "qualifier"} else None,
                               c.source_scope)
                              for c in e.semantic_context.components]
                             if e.semantic_context else []
                         )}
                        for e in result.field_binding_evidence
                        if e.binding_decision is not None and (
                            e.observed_label in {"价税合计", "价税合计（小写）", "（小写）", "(小写)", "小写"}
                            or "小写" in e.observed_label
                            or e.binding_decision.selected_canonical_field_path == "invoice_total_tax_price"
                        )
                    ],
                    "target_comparisons": [
                        {
                            "field": item.canonical_field_path,
                            "outcome": item.outcome.value,
                            "reasons": item.reason_codes,
                            "vision_count": len(item.vision_candidates),
                            "ocr_count": len(item.ocr_candidates),
                            "candidates_equal": item.vision_candidates == item.ocr_candidates,
                            "support_count": len(item.supporting_sources),
                            "conflict_count": len(item.conflicting_sources),
                        }
                        for item in result.ocr_comparisons
                        if item.canonical_field_path in {
                            "invoice_collection_type_desc", "invoice_number",
                        }
                    ],
                    "target_ocr_states": [
                        {"field": item.field_path, "status": item.binding_status.value,
                         "reasons": item.binding_reason_codes,
                         "anomalies": item.anomalies, "box": item.bounding_box}
                        for item in result.ocr_observations
                        if item.field_path in {"invoice_collection_type_desc", "invoice_number"}
                    ],
                    "target_unresolved_labels": [
                        {
                            "label": item.observed_label,
                            "image_reference": item.image_reference,
                            "page": item.page_number,
                            "label_box": item.bounding_box,
                            "value_box": item.current_value_box,
                            "association_verified": item.association_verified,
                            "association_reasons": item.association_reason_codes,
                            "status": item.binding_decision.status.value,
                            "reasons": item.binding_decision.reason_codes,
                        }
                        for item in result.field_binding_evidence
                        if item.binding_decision is not None
                        and item.binding_decision.requires_review
                        and item.observed_label in {"采购方式", "发票号"}
                    ],
                    "target_links": [
                        {
                            "fields": item.candidate_field_paths,
                            "label": item.observed_label,
                            "image_reference": item.image_reference,
                            "verified": item.association_verified,
                            "reasons": item.association_reason_codes,
                            "binding_reasons": (
                                item.binding_decision.reason_codes if item.binding_decision else ()
                            ),
                            "value_box": item.current_value_box,
                            "unique": item.current_value_unique,
                        }
                        for item in result.field_binding_evidence
                        if set(item.candidate_field_paths) & {
                            "invoice_collection_type_desc", "invoice_number",
                        }
                        and any(code.startswith(("current_catalog_label:",
                                                "current_schema_semantic_label:"))
                                for code in item.association_reason_codes)
                    ],
                    "replayed_review_scope": sorted(review_paths - accepted_paths),
                    "accepted": [
                        d.field_path
                        for d in validated.field_decisions
                        if d.route.value == "accepted"
                    ],
                    "review": {
                        d.field_path: [s.rule for s in d.signals if s.verdict.value != "passed"]
                        for d in validated.field_decisions
                        if d.route.value != "accepted"
                    },
                    "pattern_scoring": sum(
                        m.applied_to_scoring
                        for e in result.field_binding_evidence
                        for m in e.pattern_matches
                    ),
                    "pattern_ranking": sum(
                        m.applied_to_ranking
                        for e in result.field_binding_evidence
                        for m in e.pattern_matches
                    ),
                    "pattern_application_fields": sorted({
                        m.field_path for e in result.field_binding_evidence
                        for m in e.pattern_matches
                        if m.applied_to_ranking or m.applied_to_scoring
                    }),
                    "pattern_matches": [
                        {"evidence_id": e.evidence_id, "field": m.field_path,
                         "relation": m.relation, "reasons": m.reason_codes,
                         "source_ids": m.supporting_example_ids,
                         "ranking": m.applied_to_ranking, "scoring": m.applied_to_scoring}
                        for e in result.field_binding_evidence for m in e.pattern_matches
                    ],
                    "auto_values_match_gold": all(
                        equal_value(
                            d.field_path, result.invoice.model_dump(mode="json")[d.field_path],
                            gold["fields"][d.field_path]["value"],
                        )
                        for d in validated.field_decisions
                        if d.route.value == "accepted"
                    ),
                    "wrong_automatic_fields": [
                        d.field_path for d in validated.field_decisions
                        if d.route.value == "accepted" and not equal_value(
                            d.field_path, result.invoice.model_dump(mode="json")[d.field_path],
                            gold["fields"][d.field_path]["value"],
                        )
                    ],
                }
            output["stages"] = stages
            audit = await c.model_effectiveness_service.events(
                context, run_id=run.identity.run_id, limit=100
            )
            sends = Counter(e.operation for e in audit["events"]
                            if e.provider == "qwen" and e.operation != "request_budget")
            output["model_audit"] = dict(sends)
            output["model_events"] = [
                {"operation": e.operation, "attempt": e.attempt_number, "outcome": e.outcome}
                for e in audit["events"]
                if e.provider == "qwen" and e.operation != "request_budget"
            ]
            return output
        raise RuntimeError("Unknown controlled action")
    finally:
        await close_application_container(c)


def main():
    global STATE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "stage",
            "compensate",
            "prepare",
            "issue",
            "inspect",
            "replay-summary",
            "review-submit",
            "review-inspect",
            "review-issue",
            "review-replay",
            "amount-submit",
            "amount-inspect",
            "date-submit",
            "date-inspect",
            "submit",
            "status",
            "publish",
            "post-submit",
            "post-inspect",
            "post-fix-submit",
            "post-scope-submit",
        ),
    )
    parser.add_argument("--container", action="store_true")
    parser.add_argument("--schema-version", required=True, choices=("4.0.0", "5.0.0"))
    parser.add_argument("--strategy", required=True)
    parser.add_argument("--gold-document-id")
    parser.add_argument("--source-example-id")
    parser.add_argument("--source-catalog-version")
    parser.add_argument("--source-gold-document-id")
    parser.add_argument("--catalog-version")
    parser.add_argument("--run-id")
    args = parser.parse_args()
    if args.container:
        payload = json.load(sys.stdin)
        try:
            print(json.dumps(asyncio.run(execute(payload)), ensure_ascii=True))
        except Exception as exc:
            # 不输出可能含业务值或凭据的原始异常正文。
            frame = exc.__traceback__
            frames = []
            while frame is not None:
                frames.append(
                    {
                        "function": frame.tb_frame.f_code.co_name,
                        "line": frame.tb_lineno,
                        "file": Path(frame.tb_frame.f_code.co_filename).name,
                    }
                )
                frame = frame.tb_next
            print(json.dumps({"error_type": type(exc).__name__, "frames": frames[-5:]}))
            raise SystemExit(1) from None
        return
    spec = importlib.util.spec_from_file_location(
        "auth_helpers", ROOT / "scripts/verify-acceptance-auth.py"
    )
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    token = helpers.token_for(
        "admin",
        (ROOT / "secrets/acceptance_admin_password.txt").read_text(encoding="utf-8").strip(),
    )
    suffix = sha256(args.strategy.encode()).hexdigest()[:12]
    STATE = ROOT / f".data/run/accuracy-publication-{args.schema_version}-{suffix}.json"
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    runtime_binding = {"schema_version": args.schema_version, "strategy": args.strategy}
    if state and state.get("runtime_binding") != runtime_binding:
        raise RuntimeError("Publication state has incompatible runtime bindings")
    state["runtime_binding"] = runtime_binding
    payload = {
        "action": args.action,
        "token": token,
        **runtime_binding,
        "semantic_index_version": state.get("semantic_index_version",
            f"semantics-{args.schema_version}-{suffix}"),
        "index_version": state.get("index_version", f"case-{args.schema_version}-{suffix}"),
        **{k: state[k] for k in ("run_id", "gold_document_id") if k in state},
    }
    if args.action == "stage":
        for name in ("source_example_id", "source_catalog_version", "source_gold_document_id"):
            if not getattr(args, name):
                parser.error(f"stage requires --{name.replace('_', '-')}")
            payload[name] = getattr(args, name)
    if args.action == "prepare":
        payload.update(target_sources=state.get("target_sources", []),
                       catalog_version=args.catalog_version or state.get("catalog_version"))
        if args.gold_document_id and args.gold_document_id != state.get("gold_document_id"):
            if not state.get("gold_document_id"):
                parser.error("prepare requires an existing Gold source before revision")
            if state.get("run_id") or state.get("acceptance") or state.get("activated"):
                parser.error("Gold is locked after validation; use an independent publication state")
            payload.update(previous_gold_document_id=state["gold_document_id"],
                           gold_document_id=args.gold_document_id)
    elif args.gold_document_id:
        parser.error("--gold-document-id is only supported by prepare")
    if args.action in {"post-inspect", "replay-summary"}:
        payload.update(
            action="replay-summary" if args.action == "replay-summary" else "inspect",
            run_id=(args.run_id or state.get("post_scope_run_id")
                    or state.get("post_fix_run_id") or state.get("post_run_id")
                    or state.get("run_id")),
        )
    if args.action in {"review-inspect", "review-issue", "review-replay"}:
        payload.update(action={"review-inspect": "inspect", "review-issue": "issue",
                               "review-replay": "replay-summary"}[args.action],
                       run_id=state["evidence_review_run_id"])
    if args.action == "amount-inspect":
        payload.update(action="inspect", run_id=state["amount_renderings_run_id"])
    if args.action == "date-inspect":
        payload.update(action="inspect", run_id=state["calendar_day_run_id"])
    if args.run_id:
        if args.action not in {"inspect", "replay-summary", "issue"}:
            parser.error("--run-id is only supported by inspect, replay-summary and issue")
        payload["run_id"] = args.run_id
    if args.action == "publish":
        if not state.get("acceptance"):
            raise RuntimeError("Both controlled acceptance references are required")
        import httpx

        with httpx.Client(
            base_url="http://127.0.0.1:8200",
            headers={"Authorization": "Bearer " + token},
            timeout=190,
        ) as client:
            catalog = client.post(
                f"/api/v1/field-semantics/indexes/{state['semantic_index_version']}/activate",
                json={
                    "acceptance_reference": state["acceptance"]["catalog"],
                    "reason": "准确性验收通过，发布授权DN/CN修订",
                },
                headers={"Idempotency-Key": f"accuracy-publication-{args.schema_version}-{suffix}"},
            )
            catalog.raise_for_status()
            cases = client.post(
                f"/api/v1/memory/indexes/{state['index_version']}/activate",
                json={"acceptance_reference": state["acceptance"]["memory"]},
            )
            if not cases.is_success:
                if state.get("old_semantic_index"):
                    rollback = client.post(
                        f"/api/v1/field-semantics/indexes/{state['old_semantic_index']}/rollback"
                    )
                    rollback.raise_for_status()
                else:
                    compensate = {**payload, "action": "compensate",
                                  "catalog_version": state["catalog_version"]}
                    run_controlled_operation(compensate, args)
                raise RuntimeError("Case activation rejected; semantic publication rolled back")
        state["activated"] = True
        STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")
        print(
            json.dumps(
                {
                    "catalog_published": True,
                    "case_index_active": True,
                    "tenant_apply_configured": False,
                }
            )
        )
        return
    if args.action in {"submit", "status", "post-submit", "post-fix-submit", "post-scope-submit",
                       "review-submit", "amount-submit", "date-submit"}:
        import httpx

        with httpx.Client(
            base_url="http://127.0.0.1:8200",
            headers={"Authorization": "Bearer " + token},
            timeout=190,
        ) as client:
            if args.action in {"submit", "post-submit", "post-fix-submit", "post-scope-submit",
                               "review-submit", "amount-submit", "date-submit"}:
                run_key = ("calendar_day_run_id" if args.action == "date-submit" else
                           "amount_renderings_run_id" if args.action == "amount-submit" else
                           "evidence_review_run_id" if args.action == "review-submit" else
                           "post_scope_run_id" if args.action == "post-scope-submit" else
                           "post_fix_run_id" if args.action == "post-fix-submit" else
                           "post_run_id" if args.action == "post-submit" else "run_id")
                if run_key in state:
                    raise RuntimeError("Current publication version already submitted")
                if not state.get("prepared"):
                    raise RuntimeError("Publication prerequisites are not ready")
                response = client.post(
                    f"/api/v1/documents/{state['document_id']}/extract",
                    headers={
                        "Idempotency-Key": f"accuracy-publication-{args.schema_version}-{suffix}-{args.action}"
                    },
                )
            else:
                response = client.get(f"/api/v1/runs/{state['run_id']}")
            response.raise_for_status()
            result = response.json()
        if args.action in {"submit", "post-submit", "post-fix-submit", "post-scope-submit",
                           "review-submit", "amount-submit", "date-submit"}:
            state[run_key] = result["run_id"]
            STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")
        print(json.dumps({k: result.get(k) for k in ("run_id", "status")}))
        return
    result = run_controlled_operation(payload, args)
    if args.action == "stage":
        state.update(result)
    elif args.action == "prepare":
        state.update(result)
        state["prepared"] = "blocked" not in result
        if "blocked" not in result:
            state.pop("blocked", None)
    elif args.action in {"issue", "review-issue"}:
        if args.action == "review-issue":
            state.setdefault("previous_acceptance", state.get("acceptance"))
        state["acceptance"] = result
        state["acceptance_run_id"] = payload["run_id"]
    elif args.action == "replay-summary":
        state.setdefault("replays", {})[payload["run_id"]] = result
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    print(json.dumps(result))


def run_controlled_operation(payload, args):
    subprocess.run(["docker", "cp", str(Path(__file__).resolve()),
                    "invoice-intelligence-api-1:/tmp/accuracy-publication-admin.py"],
                   check=True, capture_output=True)
    completed = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            "-e",
            "PYTHONPATH=/app/src",
            "invoice-intelligence-api-1",
            "python",
            "/tmp/accuracy-publication-admin.py",
            args.action,
            "--container",
            "--schema-version", args.schema_version,
            "--strategy", args.strategy,
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        encoding="utf-8",
        timeout=900,
    )
    lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    if not lines:
        raise RuntimeError("Controlled operation produced no technical result")
    result = json.loads(lines[-1])
    if completed.returncode:
        print(json.dumps(result))
        raise SystemExit(1)
    return result


if __name__ == "__main__":
    main()
