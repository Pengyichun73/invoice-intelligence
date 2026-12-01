"""可信运维的配对发布准备；每个动作独立执行，不自动发送或重试模型。"""

import argparse
import asyncio
import importlib.util
import json
import subprocess
import sys
import traceback
from collections import Counter
from contextlib import AsyncExitStack
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def source_report_item(member_id, example, admission, pattern, reasons):
    if pattern is not None and (
        example is None or admission is None or admission.status.value != "approved"
    ):
        raise RuntimeError("Source admission changed during preparation")
    return {
        "example_id": member_id,
        "run_id": example.run_id if example else None,
        "field_path": example.field_path if example else None,
        "example_fingerprint": example.fingerprint if example else None,
        "admission_revision": admission.revision if admission else None,
        "status": "eligible" if pattern is not None else "excluded",
        "reason_codes": reasons,
        "pattern_checksum": sha256(
            json.dumps(pattern.payload(), sort_keys=True).encode()
        ).hexdigest()
        if pattern is not None
        else None,
    }


async def execute(request):
    from invoice_intelligence.application.services.extraction_binding_context import (
        isolated_binding_scope,
    )
    from invoice_intelligence.bootstrap import build_container, close_application_container
    from invoice_intelligence.config.settings import get_settings
    from invoice_intelligence.domain.examples import IndexVersion
    from invoice_intelligence.domain.governance import MemoryPermission

    container = build_container(get_settings())
    reads = AsyncExitStack()
    try:
        reads.enter_context(
            container.memory_accuracy_validation_service._artifacts.saved_ocr_read_scope()
        )
        await reads.enter_async_context(container.field_semantic_catalog.read_scope())
        auth = await container.auth_context_provider.authenticate(request.pop("token"))
        context = container.authorization_policy.trusted_tenant_context(auth, trace_id=uuid4().hex)
        if MemoryPermission.REBUILD_INDEX not in context.permissions:
            raise RuntimeError("Publication permission required")
        state = request["state"]
        if state["tenant_id"] != context.tenant_id:
            raise RuntimeError("Publication tenant mismatch")
        acceptance = state["acceptance_reference"]
        accuracy = container.accuracy_publication_service
        accepted = await accuracy.require_record(context.tenant_id, acceptance, "catalog")
        binding = accepted["binding"]
        if binding["semantic_index_version"] != state["index_version"]:
            raise RuntimeError("Signed field index mismatch")
        publication = {
            key: binding[key]
            for key in (
                "tenant_id",
                "catalog_version",
                "semantic_index_version",
                "semantic_checksum",
            )
        }
        publication["schema_version"] = binding["runtime_versions"]["schema_version"]
        repo = container.reviewed_example_repository
        projection = container.example_index_projection_service
        manifests = container.pattern_index_manifest_service
        artifacts = container.memory_accuracy_validation_service._artifacts
        case_version = state.get("paired_index_version", "case-5.0.0-paired-1fdbcf2974d26105-v2")
        version = IndexVersion(case_version)
        action = request["action"]
        result = {**state, "paired_index_version": case_version}
        if action in {"start", "extract"}:
            reference = state.get("validation_budget_reference")
            budget = (
                await artifacts.load_pattern_acceptance(
                    context.tenant_id, reference["object_id"], reference["checksum"]
                )
                if reference
                else None
            )
            if (
                budget is None
                or budget.get("tenant_id") != context.tenant_id
                or budget.get("case_index_version") != case_version
                or budget.get("preview_reference") != state["paired_preview"]["preview_reference"]
                or budget.get("max_visual_sends") != 2
                or budget.get("max_text_sends") != 2
            ):
                raise RuntimeError("Persisted bounded validation budget required")
        if action == "probe-patterns":
            from types import SimpleNamespace

            from invoice_intelligence.application.ports.current_evidence_review import (
                CurrentEvidenceBatchResult,
                TextFieldReview,
            )
            from invoice_intelligence.application.ports.field_label_matching import (
                FieldPatternMatch,
            )
            from invoice_intelligence.bootstrap import open_invoice_workflow_runner
            from invoice_intelligence.domain.invoice import InvoiceExtraction
            from invoice_intelligence.workflow.state import reviewed_example_context_from_state

            run_id = state["paired_validation"]["run_id"]
            run = await container.business_repository.get_run(run_id, context.tenant_id)
            if run is None:
                raise RuntimeError("Probe source run unavailable")
            saved = await artifacts.load_isolated_run_stage(
                context.tenant_id, run.identity.document_id, run_id, "baseline"
            )
            async with open_invoice_workflow_runner(container) as runner:
                checkpoint = await runner.get_state(run.identity)
            examples = reviewed_example_context_from_state(checkpoint["reviewed_example_context"])
            baseline = container.extraction_state_codec.load(saved["extraction"], InvoiceExtraction)
            document = await container.business_repository.get_document(
                run.identity.document_id, context.tenant_id
            )
            capture = {}

            async def simulate(**kwargs):
                capture.update(candidate_count=len(kwargs["candidates"]),
                               pattern_count=len(kwargs["patterns"]))
                matches = []
                for candidate in kwargs["candidates"]:
                    supports = tuple(
                        p.pattern_id for p in kwargs["patterns"]
                        if p.pattern.field_path == candidate.field_path
                        and candidate.observed_label in p.pattern.label_variants
                        and candidate.local_relation in p.pattern.local_relations
                        and not p.pattern.role_conflicts
                        and p.label_type != "confirmed_incorrect"
                    )
                    if supports:
                        matches.append(FieldPatternMatch(candidate.candidate_id,
                            candidate.field_path, "equivalent", supports, ()))
                return CurrentEvidenceBatchResult((), tuple(matches), tuple(
                    TextFieldReview(field_path=s.field_path, outcome="consistent")
                    for s in kwargs["field_summary"]
                ))

            service = container.vision_extraction_service
            matcher = service._pattern_matching_service
            matcher._provider = SimpleNamespace(suggest_review_batch=simulate)
            matcher._artifacts = None
            with isolated_binding_scope(saved["binding"]):
                result_probe = await service.match_baseline_patterns(
                    document, baseline, context.tenant_id, examples, current_run_id=run_id,
                )
            if result_probe.invoice != baseline.invoice or any(
                new.binding_decision != old.binding_decision
                or new.current_value_box != old.current_value_box
                or new.current_value_text != old.current_value_text
                for old, new in zip(baseline.field_binding_evidence,
                                    result_probe.field_binding_evidence, strict=True)
            ):
                raise RuntimeError("Readonly probe changed an accepted fact")
            capture["applied_fields"] = sorted({
                m.field_path for link in result_probe.field_binding_evidence
                for m in link.pattern_matches if m.applied_to_ranking
            })
            capture.update(new_model_sends=0, accepted_facts_unchanged=True,
                           note="Mock可行性检查，不作为签发证据")
            result["pattern_probe"] = capture
        elif action == "inspect-gold":
            from datetime import UTC, datetime

            rows, more = await container.memory_gold_service.sources(
                context, 0, 30, None, None, None, None, gold_status="frozen"
            )
            inspection = []
            seen = set()
            for row in rows:
                document_id = row["document_id"]
                if document_id in seen:
                    continue
                seen.add(document_id)
                from invoice_intelligence.application.errors import ResourceConflictError

                unavailable = False
                try:
                    observations, references = await artifacts.load_saved_ocr(
                        context.tenant_id, document_id, created_before=datetime.now(UTC)
                    )
                except ResourceConflictError:
                    observations, references, unavailable = (), (), True
                frozen = await container.memory_gold_service.frozen_detail(context, document_id)
                inspection.append(
                    {
                        "document_id": document_id,
                        "saved_ocr_count": len(observations),
                        "saved_ocr_artifact_count": len(references),
                        "saved_ocr_unavailable": unavailable,
                        "supported_fields": [
                            key
                            for key, field in frozen["fields"].items()
                            if field.get("state") == "present" and field.get("value") is not None
                        ],
                    }
                )
            baseline = await artifacts.load_isolated_run_stage(
                context.tenant_id,
                "360ae47a-99dc-514b-a8da-5005bf7afdbb",
                "run_47a34811ba3c52bb8208c1c938f13363",
                "baseline",
            )
            result["gold_inspection"] = {
                "items": inspection,
                "more": more,
                "previous_baseline_raw_ocr_count": len(
                    baseline["extraction"].get("raw_ocr_observations", [])
                ),
                "previous_baseline_binding_count": len(
                    baseline["extraction"].get("field_binding_evidence", [])
                ),
            }
        elif action == "inspect-validation":
            from dataclasses import asdict
            from datetime import UTC, datetime

            from invoice_intelligence.application.services.text_review_batch import (
                build_field_summary,
            )
            from invoice_intelligence.domain.invoice import InvoiceExtraction

            run_id = state["paired_validation"]["run_id"]
            run = await container.business_repository.get_run(run_id, context.tenant_id)
            if run is None:
                raise RuntimeError("Validation run unavailable")
            persisted_binding = await artifacts.load_run_binding(
                context.tenant_id, run.identity.document_id, run_id,
            )
            preview_reference = (
                persisted_binding.get("binding", {}).get("validation_preview_reference")
                if persisted_binding else None
            )
            persisted_preview = (
                await artifacts.load_pattern_acceptance(
                    context.tenant_id, preview_reference["object_id"], preview_reference["checksum"]
                ) if isinstance(preview_reference, dict) else None
            )
            stages = {}
            expected_binding = None
            baseline_extraction = None
            for name in ("baseline", "suggestion", "memory"):
                saved = await artifacts.load_isolated_run_stage(
                    context.tenant_id, run.identity.document_id, run_id, name
                )
                if saved["run_id"] != run_id or saved["document_id"] != run.identity.document_id:
                    raise RuntimeError("Validation stage source mismatch")
                if expected_binding is not None and saved["binding"] != expected_binding:
                    raise RuntimeError("Validation stage binding mismatch")
                expected_binding = saved["binding"]
                extraction = container.extraction_state_codec.load(
                    saved["extraction"], InvoiceExtraction
                )
                gate = container.extraction_validator.validate(extraction)
                if baseline_extraction is None:
                    baseline_extraction = extraction
                original_links = {
                    link.evidence_id: link for link in baseline_extraction.field_binding_evidence
                    if link.binding_decision is not None
                    and link.binding_decision.status.value == "accepted"
                }
                current_links = {
                    link.evidence_id: link for link in extraction.field_binding_evidence
                }
                readonly_facts_unchanged = all(
                    key in current_links and all(
                        getattr(current_links[key], attribute) == getattr(old, attribute)
                        for attribute in (
                            "binding_decision", "current_value_box", "current_value_text",
                            "current_value_unique", "association_verified",
                        )
                    )
                    for key, old in original_links.items()
                ) and extraction.invoice == baseline_extraction.invoice
                summaries = build_field_summary(
                    extraction,
                    tuple({"field_path": path} for path in InvoiceExtraction.model_fields),
                    (), gate,
                )
                uses = [
                    m for link in extraction.field_binding_evidence for m in link.pattern_matches
                ]
                stages[name] = {
                    "gate_counts": dict(Counter(d.route.value for d in gate.field_decisions)),
                    "readonly_fields": [s.field_path for s in summaries if s.readonly],
                    "pattern_match_count": len(uses),
                    "baseline_values_and_accepted_bindings_unchanged": readonly_facts_unchanged,
                    "applied_matches": [asdict(m) for m in uses
                                        if m.applied_to_ranking or m.applied_to_scoring],
                    "review_outcomes": dict(Counter(
                        r.outcome for r in extraction.current_evidence_reviews
                    )),
                    "review_reference_errors": dict(Counter(
                        r.reference_error for r in extraction.current_evidence_reviews
                        if r.reference_error
                    )),
                }
            model_calls = container.memory_accuracy_validation_service._model_calls
            result["validation_inspection"] = {
                "run_id": run_id, "run_status": run.status.value, "stages": stages,
                "attempt_number": persisted_preview.get("attempt_number")
                if persisted_preview else None,
                "has_validation_preview_reference": isinstance(preview_reference, dict),
                "model_sends": await model_calls.summarize(
                    context.tenant_id,
                    since=run.created_at.replace(tzinfo=UTC), until=datetime.now(UTC),
                    source_type=None, source_id=None, run_id=run_id, batch_id=None,
                    model_version=None, outcome=None,
                ),
                "new_model_sends": 0,
            }
        elif action == "inspect":
            configured = container.settings.memory_pattern_release_objects[context.tenant_id]
            previous = await accuracy.require_record(
                context.tenant_id,
                {"object_id": configured[0], "checksum": configured[1]},
                "memory",
                require_active=True,
            )
            result.update(
                paired_status="inspected",
                previous_gold={
                    key: previous[key] for key in ("gold_document_id", "targets", "run_id")
                },
            )
        elif action == "preparation-status":
            from dataclasses import asdict

            sealed = await manifests.is_sealed(context.tenant_id, version)
            report = await manifests.source_report(context.tenant_id, version)
            result["paired_status"] = "prepared" if sealed else "preparing"
            governance = await projection.get_index_governance(context.tenant_id, version)
            if governance is not None:
                counts = governance.projection_counts
                result["projection_counts"] = asdict(counts)
                if counts.failed and not (counts.pending or counts.processing):
                    result["paired_status"] = "projection_failed"
            if report is not None:
                result["source_report"] = {
                    "items": report["items"],
                    "reference": report["artifact_reference"],
                    "eligible_count": sum(i["status"] == "eligible" for i in report["items"]),
                    "excluded_count": sum(i["status"] != "eligible" for i in report["items"]),
                }
            if sealed:
                await manifests.require_ready(
                    context.tenant_id, version, publication["schema_version"], "InvoiceExtraction"
                )
        elif action == "prepare":
            old = await repo.get_active_version(context.tenant_id)
            if old == version:
                raise RuntimeError("Cannot prepare active index")
            record = await repo.get_index_governance(context.tenant_id, old)
            await projection.register_index_version(
                context.tenant_id,
                version,
                publication["schema_version"],
                record.dense_model_version,
                record.sparse_model_version,
                record.rerank_model_version,
                record.prompt_version,
                schedule_existing=False,
            )
            if not await manifests.is_sealed(context.tenant_id, version):
                await manifests.register(
                    context.tenant_id,
                    accepted["document_id"],
                    version,
                    publication["schema_version"],
                    "InvoiceExtraction",
                    publication["catalog_version"],
                )
                revalidation = container.memory_governance_service._source_evidence._revalidation
                previous_report = await manifests.source_report(context.tenant_id, old)
                if previous_report is None:
                    raise RuntimeError("Previous sealed membership report required")
                member_ids = tuple(
                    sorted(
                        i["example_id"]
                        for i in previous_report["items"]
                        if i["status"] == "eligible"
                    )
                )
                if (
                    not member_ids
                    or len(member_ids) != len(set(member_ids))
                    or len(member_ids) > 100
                ):
                    raise RuntimeError("Bounded unique previous membership required")
                cases = await repo.get_eligible_by_ids(
                    context.tenant_id,
                    publication["schema_version"],
                    member_ids,
                )
                approved = set(
                    await container.memory_admission_repository.filter_approved_example_ids(
                        context.tenant_id, tuple(e.example_id for e in cases)
                    )
                )
                outcomes = []
                for example in cases:
                    if example.example_id not in approved:
                        continue
                    try:
                        saved = await revalidation.preview_publication(
                            context, example, publication
                        )
                        outcomes.append(
                            {
                                "example_id": example.example_id,
                                "field": example.field_path,
                                "status": saved.get("status", "replayed"),
                            }
                        )
                    except Exception as exc:
                        from invoice_intelligence.application.errors import ResourceConflictError

                        if not isinstance(exc, ResourceConflictError):
                            raise
                        outcomes.append(
                            {
                                "example_id": example.example_id,
                                "field": example.field_path,
                                "status": "unavailable",
                            }
                        )
                with isolated_binding_scope({**binding, **publication}):
                    items, eligible = [], []
                    by_id = {e.example_id: e for e in cases}
                    for member_id in member_ids:
                        example = by_id.get(member_id)
                        pattern = None
                        reasons = ["source.member_no_longer_eligible"]
                        if example is not None and member_id in approved:
                            pattern = await projection._pattern_source.resolve_pattern(
                                example,
                                index_version=version,
                            )
                            reasons = (
                                list(
                                    await projection._pattern_source.ineligibility_reasons(
                                        example,
                                        version,
                                    )
                                )
                                if pattern is None
                                else []
                            )
                        if pattern is not None:
                            eligible.append(member_id)
                        admission = await container.memory_admission_repository.get(
                            context.tenant_id, member_id
                        )
                        items.append(
                            source_report_item(member_id, example, admission, pattern, reasons)
                        )
                    fixed = await manifests.resolve(
                        context.tenant_id,
                        version,
                        publication["schema_version"],
                        "InvoiceExtraction",
                    )
                    payload = {
                        "version": "index-source-report-v1",
                        "tenant_id": context.tenant_id,
                        "index_version": case_version,
                        "schema_version": publication["schema_version"],
                        "manifest_checksum": fixed.manifest_checksum,
                        "items": items,
                    }
                    reference = await manifests.register_source_report(
                        context.tenant_id,
                        accepted["document_id"],
                        version,
                        payload,
                    )
                    report = {
                        "eligible_count": len(eligible),
                        "excluded_count": len(items) - len(eligible),
                        "items": items,
                        "reference": reference,
                    }
                    if not report["eligible_count"]:
                        result.update(
                            paired_status="blocked", source_report=report, source_replays=outcomes
                        )
                        return result
                    await repo.schedule(context.tenant_id, tuple(eligible), version)
                    counts = await projection.project_pending(
                        context.tenant_id, version, limit=report["eligible_count"]
                    )
                    result["projection_result"] = {
                        "indexed": counts.indexed,
                        "failed": counts.failed,
                    }
                    result["ready_checksum"] = await manifests.seal(
                        context.tenant_id,
                        version,
                        publication["schema_version"],
                        "InvoiceExtraction",
                    )
                result.update(source_report=report, source_replays=outcomes)
            else:
                await manifests.require_ready(
                    context.tenant_id, version, publication["schema_version"], "InvoiceExtraction"
                )
                report = await manifests.source_report(context.tenant_id, version)
                if report is None:
                    raise RuntimeError("Sealed source report required")
                result["source_report"] = {
                    "items": report["items"],
                    "reference": report["artifact_reference"],
                    "eligible_count": sum(i["status"] == "eligible" for i in report["items"]),
                    "excluded_count": sum(i["status"] != "eligible" for i in report["items"]),
                }
            result.update(paired_status="prepared", previous_case_index=old.value)
        elif action == "preview":
            preview = await container.memory_accuracy_validation_service.preview(
                context,
                case_version,
                request["gold_document_id"],
                tuple(request["targets"]),
                catalog_acceptance=acceptance,
            )
            result.update(paired_preview=preview, paired_status=preview["status"])
        elif action == "reuse-gold-ocr":
            from datetime import UTC, datetime

            from invoice_intelligence.domain.extraction import OCRProviderStatus, RawOCRResult
            from invoice_intelligence.domain.invoice import InvoiceExtraction

            configured = container.settings.memory_pattern_release_objects[context.tenant_id]
            previous = await accuracy.require_record(
                context.tenant_id,
                {"object_id": configured[0], "checksum": configured[1]},
                "memory",
                require_active=True,
            )
            document_id = state["paired_preview"]["gold"]["document_id"]
            if previous["gold_document_id"] != document_id:
                raise RuntimeError("Signed original Gold baseline required")
            stage = await artifacts.load_isolated_run_stage(
                context.tenant_id, document_id, previous["run_id"], "baseline"
            )
            if stage["binding"] != previous["binding"]:
                raise RuntimeError("Signed baseline binding differs")
            extraction = container.extraction_state_codec.load(
                stage["extraction"], InvoiceExtraction
            )
            if not extraction.raw_ocr_observations:
                raise RuntimeError("Saved baseline raw OCR missing")
            document = await container.business_repository.get_document(
                document_id, context.tenant_id
            )
            if (
                document is None
                or document.checksum != state["paired_preview"]["gold"]["document_checksum"]
                or not await artifacts.verify_original_content(
                    document.storage_uri, document.checksum
                )
            ):
                raise RuntimeError("Saved Gold original differs")
            generation = "saved-baseline:" + previous["run_id"]
            await artifacts.store_ocr(
                context.tenant_id,
                document_id,
                (RawOCRResult(OCRProviderStatus.AVAILABLE, extraction.raw_ocr_observations),),
                generation,
            )
            observations, references = await artifacts.load_saved_ocr(
                context.tenant_id, document_id, created_before=datetime.now(UTC)
            )
            if observations != extraction.raw_ocr_observations:
                from invoice_intelligence.application.services.current_layout import reference

                if {reference(item) for item in observations} != {
                    reference(item) for item in extraction.raw_ocr_observations
                }:
                    raise RuntimeError("Restored OCR source differs")
            result["gold_ocr_reuse"] = {
                "source_run_id": previous["run_id"],
                "observation_count": len(observations),
                "references": references,
                "new_recognition_calls": 0,
            }
        elif action == "arm":
            settings = container.settings
            if (
                state.get("paired_status") != "ready"
                or settings.controlled_text_review_mode != "enabled"
                or settings.qwen_max_retries
                or settings.qwen_vision_schema_max_retries
                or settings.field_label_matching_max_calls_per_run
                or settings.memory_targeted_reread_mode != "off"
                or not settings.ocr_reuse_saved_artifacts
                or settings.embedding_provider != "local"
                or settings.reranking_provider != "local"
            ):
                raise RuntimeError("Bounded validation send controls required")
            from datetime import UTC, datetime

            observations, references = await artifacts.load_saved_ocr(
                context.tenant_id,
                state["paired_preview"]["gold"]["document_id"],
                created_before=datetime.now(UTC),
            )
            if not observations or not references:
                raise RuntimeError("Saved Gold OCR required; recognition fallback forbidden")
            payload = {
                "version": "paired-validation-budget-v1",
                "tenant_id": context.tenant_id,
                "case_index_version": case_version,
                "preview_reference": state["paired_preview"]["preview_reference"],
                "field_acceptance": acceptance,
                "max_visual_sends": 2,
                "max_text_sends": 2,
                "max_sends_per_stage": 1,
                "automatic_retries": 0,
                "validation_identity": "paired-validation:" + case_version
                + ":" + state.get("validation_attempt", "initial"),
                "extraction_identity": "paired-single-extraction:" + case_version
                + ":" + state.get("validation_attempt", "initial"),
            }
            object_id, checksum = await artifacts.store_pattern_acceptance(
                context.tenant_id, accepted["document_id"], payload
            )
            result["validation_budget_reference"] = {"object_id": object_id, "checksum": checksum}
        elif action == "start":
            if state.get("paired_status") != "ready":
                raise RuntimeError("Ready paired preview required")
            validation = await container.memory_accuracy_validation_service.start(
                context,
                case_version,
                state["paired_preview"]["preview_reference"],
                "新字段目录配对发布受控验收",
                budget["validation_identity"],
            )
            result.update(paired_validation=validation, paired_status=validation["status"])
        elif action == "status":
            validation = await container.memory_accuracy_validation_service.status(
                context, case_version, state["paired_preview"]["preview_reference"]
            )
            result.update(paired_validation=validation, paired_status=validation["status"])
        elif action == "repair-preview":
            previous_run_id = request.get("previous_run_id")
            if not isinstance(previous_run_id, str) or not previous_run_id:
                raise RuntimeError("Previous validation Run is required")
            preview = await container.memory_accuracy_validation_service.create_completed_repair_preview(
                context,
                case_version,
                previous_run_id,
                "修复验收模式应用门禁后仅创建一次新预览",
            )
            if not preview.get("preview_reference"):
                raise RuntimeError("Repaired paired preview has no reference")
            result.update(paired_preview=preview, paired_status=preview.get("status", "ready"))
        elif action == "repair-authorize":
            previous_run_id = request.get("previous_run_id")
            if not isinstance(previous_run_id, str) or not previous_run_id:
                raise RuntimeError("Previous validation Run is required")
            repaired = await container.memory_accuracy_validation_service.authorize_repaired_preview(
                context,
                case_version,
                previous_run_id,
                "修复验证模式应用门禁后仅授权一次独立复验",
            )
            result.update(paired_preview=repaired, paired_status=repaired["status"])
        elif action == "activate":
            configured = container.settings.memory_pattern_release_objects.get(context.tenant_id)
            if configured is None:
                raise RuntimeError("Previous published pair required")
            previous = {"object_id": configured[0], "checksum": configured[1]}
            switched = await container.paired_index_publication_service.activate(
                context,
                previous,
                state["paired_acceptance"],
            )
            result.update(paired_status="switched", pair_switch=switched)
        elif action == "rollback":
            restored = await container.paired_index_publication_service.rollback(
                context, state["paired_acceptance"]
            )
            result.update(paired_status="restored", pair_rollback=restored)
        elif action == "extract":
            source_run = await container.business_repository.get_run(
                "run_eabb0a23cc4b47f6ae8cbb52d7b41087",
                context.tenant_id,
            )
            if source_run is None:
                raise RuntimeError("Source run missing")
            document = await container.business_repository.get_document(
                source_run.identity.document_id,
                context.tenant_id,
            )
            if document is None or document.checksum != (
                "8eb66339bb6cd51e82ae4ceb7450e58c12cb72b4df453ce8c0596fecd9e15350"
            ):
                raise RuntimeError("Source checksum mismatch")
            await accuracy.require_record(
                context.tenant_id,
                state["paired_acceptance"],
                "memory",
                require_active=True,
            )
            settings = container.settings
            if (
                settings.controlled_text_review_mode != "enabled"
                or settings.qwen_max_retries
                or settings.qwen_vision_schema_max_retries
                or settings.field_label_matching_max_calls_per_run
                or settings.memory_targeted_reread_mode != "off"
                or not settings.ocr_reuse_saved_artifacts
            ):
                raise RuntimeError("Single extraction send controls not installed")
            from datetime import UTC, datetime

            observations, references = await artifacts.load_saved_ocr(
                context.tenant_id,
                document.document_id,
                created_before=datetime.now(UTC),
            )
            if not observations or not references:
                raise RuntimeError("Verified saved OCR required")
            run = await container.memory_accuracy_validation_service._extraction.extract_document(
                document.document_id,
                context.tenant_id,
                context.trace_id,
                budget["extraction_identity"],
                context.actor_id,
            )
            result.update(extraction_run_id=run.identity.run_id, paired_status="extraction_started")
        elif action == "report":
            from dataclasses import asdict
            from datetime import UTC, datetime

            from invoice_intelligence.application.services.extraction_validation import (
                current_field_link_status,
            )
            from invoice_intelligence.domain.invoice import InvoiceExtraction

            run_id = state["extraction_run_id"]
            current = await container.business_repository.get_run(run_id, context.tenant_id)
            if current is None:
                raise RuntimeError("Extraction run unavailable")
            saved_binding = await artifacts.load_run_binding(
                context.tenant_id, current.identity.document_id, run_id
            )
            if (
                saved_binding is None
                or saved_binding.get("run_id") != run_id
                or saved_binding.get("document_id") != current.identity.document_id
            ):
                raise RuntimeError("Extraction binding unavailable")
            fields = {}
            for name, source_id in (
                ("historical", "run_eabb0a23cc4b47f6ae8cbb52d7b41087"),
                ("current", run_id),
            ):
                saved = await container.business_repository.get_result(source_id, context.tenant_id)
                if saved is None:
                    source_run = await container.business_repository.get_run(
                        source_id, context.tenant_id
                    )
                    if source_run is None or source_run.status.value != "pending_review":
                        continue
                    if source_run.identity.document_id != current.identity.document_id:
                        raise RuntimeError("Compared document differs")
                    from invoice_intelligence.bootstrap import open_extraction_workflow_service

                    async with open_extraction_workflow_service(container) as service:
                        payload = await service.get_review_extraction(source_id, context.tenant_id)
                else:
                    if saved.document_id != current.identity.document_id:
                        raise RuntimeError("Compared document differs")
                    payload = saved.payload
                extraction = container.extraction_state_codec.load(payload, InvoiceExtraction)
                gate = container.extraction_validator.validate(extraction)
                fields[name] = [
                    {
                        "field": decision.field_path,
                        "value": getattr(extraction.invoice, decision.field_path),
                        "route": decision.route.value,
                        "source_status": current_field_link_status(extraction, decision.field_path),
                        "blockers": [
                            signal.rule
                            for signal in decision.signals
                            if signal.verdict.value != "passed"
                        ],
                        "bindings": [
                            {
                                "evidence_id": link.evidence_id,
                                "label": link.observed_label,
                                "label_box": link.bounding_box,
                                "value_box": link.current_value_box,
                                "semantic_context": asdict(link.semantic_context)
                                if link.semantic_context
                                else None,
                                "decision": asdict(link.binding_decision),
                                "structure_verified": link.association_verified,
                                "reasons": link.association_reason_codes,
                            }
                            for link in extraction.field_binding_evidence
                            if link.binding_decision is not None
                            and link.binding_decision.selected_canonical_field_path
                            == decision.field_path
                        ],
                    }
                    for decision in gate.field_decisions
                ]
            sends = await container.memory_accuracy_validation_service._model_calls.summarize(
                context.tenant_id,
                since=current.created_at.replace(tzinfo=UTC),
                until=datetime.now(UTC),
                source_type=None,
                source_id=None,
                run_id=run_id,
                batch_id=None,
                model_version=None,
                outcome=None,
            )
            result["extraction_report"] = {
                "run_id": run_id,
                "run_status": current.status.value,
                "binding": saved_binding,
                "fields": fields,
                "historical_note": "历史保存值按当前Validator只读计算，不改写历史门禁。",
                "model_sends": sends,
            }
        elif action == "issue":
            validation = await container.memory_accuracy_validation_service.status(
                context, case_version, state["paired_preview"]["preview_reference"]
            )
            result.update(paired_validation=validation, paired_status=validation["status"])
            if validation["status"] == "ready_to_issue":
                reference = await container.memory_accuracy_validation_service.issue(
                    context,
                    case_version,
                    run_id=validation["run_id"],
                    gold_document_id=state["paired_preview"]["gold"]["document_id"],
                    targets=tuple(state["paired_preview"]["targets"]),
                )
                result.update(paired_acceptance=reference, paired_status="issued")
            elif validation["status"] in {"issued", "active"}:
                result["paired_acceptance"] = validation["acceptance_reference"]
        else:
            raise RuntimeError("Unknown action")
        audit = {
            "version": "paired-index-operation-v1",
            "actor_id": context.actor_id,
            "action": action,
            "tenant_id": context.tenant_id,
            "semantic_index_version": publication["semantic_index_version"],
            "case_index_version": case_version,
            "status": result["paired_status"],
        }
        result["operation_reference"] = await artifacts.store_pattern_acceptance(
            context.tenant_id, accepted["document_id"], audit
        )
        return result
    finally:
        await reads.aclose()
        await close_application_container(container)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "prepare",
            "preview",
            "start",
            "status",
            "issue",
            "activate",
            "extract",
            "inspect",
            "report",
            "rollback",
            "preparation-status",
            "arm",
            "inspect-gold",
            "inspect-validation",
            "probe-patterns",
            "reuse-gold-ocr",
            "repair-preview",
            "repair-authorize",
        ),
    )
    parser.add_argument("--state", default=".data/run/paired-index-publication-v2-20261017.json")
    parser.add_argument("--source-state")
    parser.add_argument("--attempt")
    parser.add_argument("--gold-document-id")
    parser.add_argument("--targets", nargs="+")
    parser.add_argument("--container", action="store_true")
    parser.add_argument("--container-pythonpath")
    parser.add_argument("--container-name", default="invoice-intelligence-api-1")
    parser.add_argument("--previous-run-id")
    args = parser.parse_args()
    if args.container:
        try:
            print(
                json.dumps(
                    asyncio.run(execute(json.load(sys.stdin))), ensure_ascii=True, default=str
                )
            )
        except Exception as exc:
            print(
                json.dumps(
                    {
                        "error_type": type(exc).__name__,
                        "error_message": str(exc)[:256],
                        "frames": [
                            {"file": Path(f.filename).name, "line": f.lineno, "function": f.name}
                            for f in traceback.extract_tb(exc.__traceback__)[-7:]
                        ],
                    }
                )
            )
            raise SystemExit(1) from None
        return
    path = ROOT / args.state
    source = path if path.exists() else ROOT / (
        args.source_state or ".data/run/field-index-publication-20261017.json"
    )
    state = json.loads(source.read_text(encoding="utf-8"))
    if args.attempt:
        if not args.attempt.isascii() or not args.attempt.replace("-", "").isalnum():
            raise ValueError("Invalid bounded validation attempt")
        if state.get("validation_attempt", args.attempt) != args.attempt:
            raise ValueError("Validation attempt cannot change")
        state["validation_attempt"] = args.attempt
    spec = importlib.util.spec_from_file_location(
        "auth_helpers", ROOT / "scripts/verify-acceptance-auth.py"
    )
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    token = helper.token_for(
        "admin", (ROOT / "secrets/acceptance_admin_password.txt").read_text().strip()
    )
    request = {
        "action": args.action,
        "token": token,
        "state": state,
        "gold_document_id": args.gold_document_id,
        "targets": args.targets,
        "previous_run_id": args.previous_run_id,
    }
    command = ["docker", "exec", "-i"]
    if args.container_pythonpath:
        command += ["-e", "PYTHONPATH=" + args.container_pythonpath]
    command += [
        args.container_name,
        "python",
        "/tmp/publish-paired-index.py",
        args.action,
        "--container",
    ]
    try:
        operation = subprocess.run(
            command,
            input=json.dumps(request),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=1800,
        )
    except subprocess.TimeoutExpired:
        print(
            json.dumps(
                {
                    "status": "wait_timeout",
                    "action": args.action,
                    "next_action": "inspect_existing_process_and_saved_status_only",
                }
            )
        )
        raise SystemExit(2) from None
    if operation.returncode:
        print(operation.stdout[-3000:])
        raise SystemExit(operation.returncode)
    result = json.loads(operation.stdout)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                "status": result.get("paired_status"),
                "case_index": result.get("paired_index_version"),
                "source_counts": dict(
                    Counter(i["status"] for i in result.get("source_report", {}).get("items", []))
                ),
                "validation": {
                    k: result.get("paired_validation", {}).get(k)
                    for k in ("status", "run_id", "failure_code")
                },
                "checks": result.get("paired_preview", {}).get("checks"),
                "previous_gold": result.get("previous_gold"),
                "gold_inspection": result.get("gold_inspection")
                if args.action == "inspect-gold"
                else None,
                "validation_inspection": result.get("validation_inspection")
                if args.action == "inspect-validation"
                else None,
                "pattern_probe": result.get("pattern_probe") if args.action == "probe-patterns"
                else None,
            },
            ensure_ascii=True,
        )
    )


if __name__ == "__main__":
    main()
