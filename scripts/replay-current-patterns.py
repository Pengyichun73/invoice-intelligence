"""保存Vision与当前本地OCR回放；模式建议为Mock，不构成正式收益。"""

import argparse
import asyncio
import json
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from urllib.parse import urlsplit

from evaluation_checkpoint_snapshot import read_snapshot
from sqlalchemy import create_engine, select

from invoice_intelligence.application.ports.field_label_matching import FieldPatternMatch
from invoice_intelligence.application.services.current_layout import header_kind
from invoice_intelligence.application.services.document_artifacts import (
    evaluation_extraction_payload,
)
from invoice_intelligence.application.services.extraction_validation import (
    current_field_link_status,
)
from invoice_intelligence.application.services.field_pattern_matching import (
    FieldPatternMatchingService,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldLabelMatchingBudget,
)
from invoice_intelligence.application.services.memory_benefit_evaluation import FrozenInvoiceGold
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.amounts import parse_amount
from invoice_intelligence.domain.document import UploadDocument
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.extraction import OCRProviderStatus, RawOCRResult
from invoice_intelligence.domain.field_semantics import compact_field_label
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.value_comparison import comparable_party_name
from invoice_intelligence.domain.workflow import SignalVerdict, ValidationRoute
from invoice_intelligence.infrastructure.ocr.paddlex_http import PaddleXOCRHttpAdapter
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    MemoryReviewRecoveryRow,
)


def original_snapshot(container, tenant, document_id, run_id):
    engine = create_engine(get_settings().resolved_business_database_url.get_secret_value())
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            payload = connection.scalar(select(MemoryReviewRecoveryRow.original_result_json)
                .where(MemoryReviewRecoveryRow.tenant_id == tenant,
                       MemoryReviewRecoveryRow.document_id == document_id,
                       MemoryReviewRecoveryRow.run_id == run_id)
                .order_by(MemoryReviewRecoveryRow.created_at).limit(1))
        if payload is None:
            raise ValueError("Original pre-review snapshot missing")
        result = container.extraction_state_codec.load(payload, InvoiceExtraction)
        if any(item.source.value == "human_correction" for item in result.field_evidence):
            raise ValueError("Original snapshot contains human values")
        digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"))
                        .encode("utf-8")).hexdigest()
        return result, digest
    finally:
        engine.dispose()


class ExactPatternMock:
    async def suggest_batch(self, *, document_id, candidates, patterns):
        matches = []
        for candidate in candidates:
            support = tuple(option.pattern_id for option in patterns
                            if option.label_type != "confirmed_incorrect"
                            and option.pattern.field_path == candidate.field_path
                            and compact_field_label(candidate.observed_label) in {
                                compact_field_label(label)
                                for label in option.pattern.label_variants
                            }
                            and candidate.local_relation in option.pattern.local_relations
                            and not option.pattern.role_conflicts
                            and (not option.pattern.role_support
                                 or option.pattern.role_support == candidate.role_support))
            matches.append(FieldPatternMatch(
                candidate.candidate_id, candidate.field_path,
                "equivalent" if support else "ambiguous", support,
            ))
        return tuple(matches)


def decisions(container, result):
    return {item.field_path: item.route.value
            for item in container.extraction_validator.validate(result).field_decisions
            if item.field_path is not None}


async def current_ocr(service, container, document, vision, tenant):
    content = await container.file_storage.read(document.storage_uri)
    if (len(content) > service._limits.max_upload_bytes
            or sha256(content).hexdigest() != document.checksum):
        raise ValueError("Replay original integrity failed")
    inspected = await service._document_processor.inspect(
        UploadDocument(None, document.mime_type, content), service._limits,
    )
    images = await service._document_processor.to_vision_images(
        content, inspected, replace(service._limits, image_preprocessing_enabled=False),
    )
    raw = []
    for provider in service._raw_ocr_providers:
        if (not isinstance(provider, PaddleXOCRHttpAdapter)
                or urlsplit(provider._url).hostname not in {
                    "localhost", "127.0.0.1", "host.docker.internal",
                }):
            raise ValueError("Only existing local OCR is allowed")
        raw.append(await provider.observe_raw(images))
    if not raw or not any(item.observations for item in raw):
        raise ValueError("Local OCR produced no observations")
    return await service._ocr_comparison_service.compare(
        tenant_id=tenant, document_id=document.document_id, document_type="InvoiceExtraction",
        result=vision, raw_results=tuple(raw), label_matching_budget=FieldLabelMatchingBudget(0),
    )


async def main(sample: str = "first", ocr_snapshot: str | None = None) -> None:
    if ocr_snapshot is not None and not ocr_snapshot.startswith("local-replay-"):
        raise ValueError("Only saved local diagnostic OCR may be reused")
    tenant = "demo-tenant"
    gold_document_id, document_id, source_run_id = {
        "first": ("66214643-c3a5-483b-8654-caab724be78c",
                  "66214643-c3a5-483b-8654-caab724be78c", None),
        "second": ("ff67192e-f8cf-4f82-9531-e786366b6b65",
                   "27871528-1512-4804-a1a8-43e70a454e2e",
                   "run_142f613b460c475fad043f579a37bacd"),
        "third": ("5fb21d7c-553f-4519-b1c9-c158df434e3f",
                  "5fb21d7c-553f-4519-b1c9-c158df434e3f",
                  "run_dc1e9a6d402c4a6cb7a910e028f23f73"),
    }[sample]
    excluded_documents = ("66214643-c3a5-483b-8654-caab724be78c",
                          "ff67192e-f8cf-4f82-9531-e786366b6b65",
                          "5fb21d7c-553f-4519-b1c9-c158df434e3f")
    container = build_container(get_settings())
    try:
        batch = container.memory_benefit_batch
        service = container.vision_extraction_service
        if batch is None or service is None:
            raise ValueError("Replay runtime unavailable")
        document = await container.business_repository.get_document(document_id, tenant)
        if document is None or document.storage_status != "available":
            raise ValueError("Replay document unavailable")
        gold_document = await container.business_repository.get_document(gold_document_id, tenant)
        if gold_document is None or gold_document.checksum != document.checksum:
            raise ValueError("Diagnostic source and frozen document checksum mismatch")
        if sample == "third":
            vision, vision_checksum = await read_snapshot(
                container, tenant, source_run_id, document_id,
            )
        elif source_run_id is not None:
            vision, vision_checksum = original_snapshot(
                container, tenant, document_id, source_run_id,
            )
        else:
            saved = await batch._evaluator._artifacts.load_evaluation_evidence(
                tenant_id=tenant, document_id=document_id,
                job_id="1f49ac5e3a9941778e4af3c6a1f7b7dc", stage="baseline",
            )
            if saved is None or saved[0].get("document_checksum") != document.checksum:
                raise ValueError("Saved Vision source mismatch")
            vision = container.extraction_state_codec.load(saved[0]["vision"], InvoiceExtraction)
            vision_checksum = saved[1]["checksum"]
        policy = batch.runtime_policy_digest()
        previous_diagnostic_id = "local-replay-" + policy[:32]
        diagnostic_id = (previous_diagnostic_id if source_run_id is None else "local-replay-"
                         + sha256((policy + ":vision-only-input-v1").encode()).hexdigest()[:32])
        artifact_service = batch._evaluator._artifacts
        replay = await artifact_service.load_evaluation_evidence(
            tenant_id=tenant, document_id=document_id, job_id=diagnostic_id, stage="baseline",
        )
        identity = {
            "tenant_id": tenant, "document_id": document_id, "job_id": diagnostic_id,
            "document_checksum": document.checksum, "policy_digest": policy,
            "saved_vision_checksum": vision_checksum, "diagnostic_only": True,
            **({"source_run_id": source_run_id, "gold_document_id": gold_document_id}
               if source_run_id is not None else {}),
            **({"raw_ocr_snapshot_id": ocr_snapshot} if ocr_snapshot is not None else {}),
        }
        if replay is not None:
            if any(replay[0].get(key) != value for key, value in identity.items()):
                raise ValueError("Diagnostic replay bindings changed")
            current = container.extraction_state_codec.load(replay[0]["current"], InvoiceExtraction)
            replay_ref = replay[1]
        else:
            previous = (await artifact_service.load_evaluation_evidence(
                tenant_id=tenant, document_id=document_id,
                job_id=ocr_snapshot or previous_diagnostic_id,
                stage="baseline",
            ) if source_run_id is not None or ocr_snapshot is not None else None)
            if ocr_snapshot is not None and previous is None:
                raise ValueError("Requested saved OCR snapshot missing")
            if source_run_id is not None:
                vision = replace(
                    vision, ocr_observations=(), ocr_comparisons=(), raw_ocr_observations=(),
                    field_binding_evidence=tuple(link for link in vision.field_binding_evidence
                        if link.current_value_source not in {"ocr:inline", "ocr:adjacent"}),
                )
            if previous is not None:
                if (previous[0].get("document_checksum") != document.checksum
                        or previous[0].get("saved_vision_checksum") != vision_checksum
                        or previous[0].get("source_run_id") != source_run_id
                        or previous[0].get("diagnostic_only") is not True
                        or ocr_snapshot is None and previous[0].get("policy_digest") != policy):
                    raise ValueError("Previous local OCR diagnostic identity mismatch")
                old_current = container.extraction_state_codec.load(
                    previous[0]["current"], InvoiceExtraction,
                )
                if not old_current.raw_ocr_observations:
                    raise ValueError("Previous local OCR observations missing")
                current = await service._ocr_comparison_service.compare(
                    tenant_id=tenant, document_id=document_id,
                    document_type="InvoiceExtraction", result=vision,
                    raw_results=(RawOCRResult(
                        OCRProviderStatus.AVAILABLE, old_current.raw_ocr_observations,
                    ),), label_matching_budget=FieldLabelMatchingBudget(0),
                )
            else:
                current = await current_ocr(service, container, document, vision, tenant)
            replay_ref = await artifact_service.store_evaluation_evidence(
                tenant_id=tenant, document_id=document_id, job_id=diagnostic_id, stage="baseline",
                payload={**identity, "current": evaluation_extraction_payload(
                    container.extraction_state_codec, current,
                )},
            )
        before = decisions(container, current)
        review_paths = {path for path, status in before.items()
                        if status == ValidationRoute.REVIEW_REQUIRED.value}
        excluded_checksums = []
        for key in excluded_documents:
            excluded = await container.business_repository.get_document(key, tenant)
            if excluded is None:
                raise ValueError("Evaluation exclusion document missing")
            excluded_checksums.append(excluded.checksum)
        reviewed = await batch._evaluator._retrieval.retrieve_for_extraction(
            tenant, current.invoice,
            tuple(item for item in current.field_evidence if item.field_path in review_paths),
            persist_telemetry=False, fail_on_error=True,
            binding_evidence=tuple(link for link in current.field_binding_evidence
                                  if set(link.candidate_field_paths) & review_paths),
            document_id=document_id,
            index_version=IndexVersion("isolated-pattern-4.0.0-20261007-v3"),
            excluded_document_ids=excluded_documents, excluded_checksums=tuple(excluded_checksums),
        )
        existing = service._pattern_matching_service
        matcher = FieldPatternMatchingService(
            provider=ExactPatternMock(), verify_reference=existing._verify_reference,
            documents=existing._documents,
            verify_current_label=existing._verify_current_label,
        )
        ranked = await matcher.apply(
            tenant_id=tenant, document=document, baseline=current, context=reviewed,
            excluded_document_ids=excluded_documents, excluded_checksums=tuple(excluded_checksums),
        )
        rescored = await service._ocr_comparison_service.requalify_patterns(
            tenant_id=tenant, document_type="InvoiceExtraction", result=ranked,
        )
        after = decisions(container, rescored)
        validation = container.extraction_validator.validate(rescored)
        case = await batch._gold_repository.get_case(tenant, gold_document_id)
        if case is None or case.status != "frozen":
            raise ValueError("Diagnostic Gold is not frozen")
        gold = FrozenInvoiceGold.from_row(json.loads(await batch._gold_objects.get(
            tenant, case.gold_ref, case.gold_checksum,
        )), gold_document)
        gate_counts = {}
        for name, result in (("baseline", current), ("mock_patterns", rescored)):
            judgment = batch._evaluator._judgments(
                gold=gold, variant="vision_ocr", result=result, elapsed_ms=0,
                retrieved_ids=(), runtime_bindings={},
            )
            fields = judgment["fields"]
            gate_counts[name] = {
                "correct_fields": sum(item["correct"] for item in fields.values()),
                "incorrect_fields": [path for path, item in fields.items()
                                     if not item["correct"]],
                "review_fields": sum(item["review_required"] for item in fields.values()),
                "wrong_auto_fields": [path for path, item in fields.items()
                                      if item["auto_accepted"] and not item["correct"]],
            }
        matches = [match for link in rescored.field_binding_evidence
                   for match in link.pattern_matches]
        name_equivalence = {}
        for path in ("buyer_name", "seller_name", "company_name"):
            actual = getattr(current.invoice, path, None)
            expected = getattr(gold.invoice, path, None)
            visual = tuple(value for item in current.field_evidence if item.field_path == path
                           for value in item.candidate_values)
            ocr = tuple(value for item in current.ocr_observations if item.field_path == path
                        for value in item.candidate_values)

            def equivalent(left, right):
                return (isinstance(left, str) and isinstance(right, str)
                        and comparable_party_name(left) == comparable_party_name(right))

            name_equivalence[path] = {
                "invoice_matches_gold": equivalent(actual, expected),
                "invoice_length": len(actual) if isinstance(actual, str) else None,
                "gold_length": len(expected) if isinstance(expected, str) else None,
                "whitespace_only_difference": (
                    isinstance(actual, str) and isinstance(expected, str)
                    and "".join(comparable_party_name(actual).split())
                    == "".join(comparable_party_name(expected).split())
                ),
                "case_only_difference": (
                    isinstance(actual, str) and isinstance(expected, str)
                    and comparable_party_name(actual).casefold()
                    == comparable_party_name(expected).casefold()
                ),
                "visual_matches_invoice": tuple(equivalent(value, actual) for value in visual),
                "visual_matches_gold": tuple(equivalent(value, expected) for value in visual),
                "ocr_matches_invoice": tuple(equivalent(value, actual) for value in ocr),
                "ocr_matches_gold": tuple(equivalent(value, expected) for value in ocr),
            }
        definitions = await container.field_semantic_catalog.list_definitions(
            tenant, document_type="InvoiceExtraction",
        )
        references = ((*reviewed.verified_correct_examples, *reviewed.reviewed_correction_examples,
                       *reviewed.reviewed_negative_examples) if reviewed else ())
        print(json.dumps({
            "diagnostic_only": True, "mock_matching": True, "paid_model_sends": 0,
            "name_equivalence": name_equivalence,
            "document_id": document_id, "document_checksum": document.checksum,
            "saved_vision_object_checksum": vision_checksum,
            "source_run_id": source_run_id, "gold_document_id": gold_document_id,
            "local_ocr_observations": len(current.raw_ocr_observations),
            "diagnostic_replay_checksum": replay_ref["checksum"],
            "diagnostic_replay_id": diagnostic_id,
            "diagnostic_replay_reused": replay is not None,
            "retrieved_patterns": len(references), "matches": len(matches),
            "ranking_applied": sum(item.applied_to_ranking for item in matches),
            "scoring_applied": sum(item.applied_to_scoring for item in matches),
            "pattern_uses": [{
                "field": item.field_path, "relation": item.relation,
                "support_count": len(item.supporting_example_ids),
                "conflict_count": len(item.conflicting_example_ids),
                "ranking_applied": item.applied_to_ranking,
                "scoring_applied": item.applied_to_scoring,
                "proposed_binding_status": item.proposed_binding_status,
                "rescored_top1": item.rescored_top1,
                "rescored_margin": item.rescored_margin,
                "reasons": item.reason_codes,
            } for item in matches],
            "rescored_links": [{
                "fields": link.candidate_field_paths,
                "reasons": link.binding_decision.reason_codes if link.binding_decision else (),
                "status": link.binding_decision.status.value if link.binding_decision else None,
            } for link in rescored.field_binding_evidence
                if any(match.applied_to_scoring for match in link.pattern_matches)],
            "matching_reasons": dict(Counter(code for link in rescored.field_binding_evidence
                                             for code in link.association_reason_codes
                                             if code.startswith("field_pattern."))),
            "before": before, "after": after,
            "current_link_status": {path: current_field_link_status(current, path)
                                    for path in before},
            "ocr_observation_counts": dict(Counter(
                item.field_path for item in current.ocr_observations
            )),
            "changes": {path: [before[path], after[path]] for path in before
                        if before[path] != after[path]},
            "diagnostic_gate_counts": gate_counts,
            "failed_rules": {item.field_path: sorted({signal.rule for signal in item.signals
                                                      if signal.verdict is SignalVerdict.FAILED})
                             for item in validation.field_decisions
                             if item.field_path is not None},
            "comparisons": [{"field": item.canonical_field_path,
                             "outcome": item.outcome.value, "reasons": item.reason_codes}
                            for item in current.ocr_comparisons],
            "semantic_decision_sources": [{
                "evidence_id": link.evidence_id,
                "fields": link.candidate_field_paths,
                "current_value_source": link.current_value_source,
                "status": link.binding_decision.status.value,
                "reasons": link.binding_decision.reason_codes,
                "top1_score": link.binding_decision.top1_score,
                "margin": link.binding_decision.score_margin,
                "requires_review": link.binding_decision.requires_review,
            } for link in current.field_binding_evidence if link.binding_decision is not None
                and link.binding_decision.status.value != "accepted"],
            "links": [{"fields": link.candidate_field_paths,
                       "verified": link.association_verified,
                       "unique": link.current_value_unique,
                       "role_support": link.role_support,
                       "role_conflicts": link.role_conflicts,
                       "reasons": link.association_reason_codes,
                       "binding_status": link.binding_decision.status.value
                       if link.binding_decision else None,
                       "binding_reasons": link.binding_decision.reason_codes
                       if link.binding_decision else ()}
                      for link in current.field_binding_evidence],
            "review_association_structure": [{
                "fields": link.candidate_field_paths,
                "label_box": link.bounding_box, "value_box": link.current_value_box,
                "observed_type": link.observed_value_type,
                "candidates": [{
                    "field": candidate.field_path, "box": candidate.value_box,
                    "relation": candidate.relation, "score": candidate.ranking_score,
                    "numeric": candidate.value_text.replace(",", "").replace(".", "").isdigit(),
                    "context": [{"kind": component.kind, "box": component.bounding_box,
                                 "verified": component.verified}
                                for component in candidate.semantic_context.components]
                        if candidate.semantic_context else [],
                } for candidate in link.association_candidates],
            } for link in current.field_binding_evidence
                if set(link.candidate_field_paths) & review_paths
                and link.current_value_source in {"ocr:inline", "ocr:adjacent"}],
            "raw_structure": [{
                "box": item.bounding_box,
                "header_kind": header_kind(item),
                "amount_parseable": parse_amount(item.observed_text) is not None,
                "label_fields": label.candidate_paths if (label := (
                    service._ocr_comparison_service._match_label(item.observed_text, definitions)
                )) else (),
            } for item in current.raw_ocr_observations],
        }))
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", choices=("first", "second", "third"), default="first")
    parser.add_argument("--ocr-snapshot")
    args = parser.parse_args()
    asyncio.run(main(args.sample, args.ocr_snapshot))
