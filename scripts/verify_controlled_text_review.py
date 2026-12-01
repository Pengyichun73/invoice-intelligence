"""保存证据的一次性文本复核；默认只准备，显式执行才允许文本模型发送。"""

import argparse
import asyncio
import copy
import importlib.util
import inspect
import json
import logging
import sys
from dataclasses import asdict, replace
from hashlib import sha256
from importlib import import_module
from itertools import permutations
from pathlib import Path
from time import perf_counter

from evaluation_checkpoint_snapshot import read_snapshot
from sqlalchemy import create_engine, select

from invoice_intelligence.application.services.current_evidence_review import review_candidates
from invoice_intelligence.application.services.document_artifacts import (
    evaluation_extraction_payload,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldLabelMatchingBudget,
)
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    ocr_binding_evidence_id,
)
from invoice_intelligence.application.services.source_evidence_resolution import (
    trace_source_conflicts,
)
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.extraction import OCRProviderStatus, RawOCRResult
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.value_normalization import comparable_value, field_kind
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow
from invoice_intelligence.workflow.state import (
    reviewed_example_context_from_state,
    reviewed_example_context_to_state,
)

VERSION = "controlled-text-verification-v2"


def runtime_fingerprint(service) -> dict[str, str]:
    modules = (
        type(service),
        type(service._pattern_matching_service),
        type(service._pattern_matching_service._provider),
        type(service._ocr_comparison_service),
        type(service._controlled_text_review),
        type(service._ocr_comparison_service._binding_service),
    )
    fingerprints = {
        kind.__module__: sha256(Path(inspect.getfile(kind)).read_bytes()).hexdigest()
        for kind in modules
    }
    for name in (
        "invoice_intelligence.application.services.field_association_contract",
        "invoice_intelligence.application.services.current_evidence_review",
        "invoice_intelligence.domain.temporal",
    ):
        source = Path(inspect.getfile(import_module(name))).read_bytes()
        fingerprints[name] = sha256(source).hexdigest()
    return fingerprints


def shadow_facts(codec, result):
    # 检索引用是只读诊断；其增加不能被误判为业务绑定变化。
    return codec.dump(
        replace(
            result,
            current_evidence_reviews=(),
            field_binding_evidence=tuple(
                replace(link, pattern_references=()) for link in result.field_binding_evidence
            ),
        )
    )


def digest(value: object) -> str:
    return sha256(
        json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def stable_policy(value):
    return json.loads(
        json.dumps(
            value,
            default=lambda item: (
                sorted(item, key=repr) if isinstance(item, (set, frozenset)) else str(item)
            ),
        )
    )


def policy_matches(saved, current):
    """兼容首次快照的集合repr；不把进程哈希顺序当成策略变更。"""
    if isinstance(current, dict):
        return (
            isinstance(saved, dict)
            and set(saved) == set(current)
            and all(policy_matches(saved[key], item) for key, item in current.items())
        )
    if isinstance(current, (set, frozenset)):
        if isinstance(saved, str):
            if not current:
                return saved == repr(current)
            if len(current) > 6:
                return False
            return saved in {
                "frozenset({" + ", ".join(items) + "})"
                for items in permutations(tuple(repr(item) for item in current))
            }
        return saved == stable_policy(current)
    if isinstance(current, (tuple, list)):
        return (
            isinstance(saved, list)
            and len(saved) == len(current)
            and all(policy_matches(left, right) for left, right in zip(saved, current, strict=True))
        )
    return saved == stable_policy(current)


def focus_paths(validator, baseline) -> tuple[str, ...]:
    """与正式节点一致：已通过字段只读，整体拒绝不触发增强。"""
    gate = validator.validate(baseline)
    if gate.rejected:
        return ()
    accepted = {d.field_path for d in gate.field_decisions if d.route.value == "accepted"}
    paths = {
        d.field_path
        for d in gate.field_decisions
        if d.route.value == "review_required" and d.field_path
    }
    paths.update(
        path
        for link in baseline.field_binding_evidence
        if link.binding_decision and link.binding_decision.requires_review
        for path in link.candidate_field_paths
    )
    return tuple(sorted(paths - accepted))


def history_facts(engine, tenant: str, run_id: str) -> dict:
    spec = importlib.util.spec_from_file_location(
        "layout_replay_facts",
        Path(__file__).with_name("replay-current-layout.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {k: v for k, v in module.facts(engine, tenant, run_id).items() if k != "model_sends"}


def send_events(engine, tenant: str, verification_id: str) -> list[dict]:
    with engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                select(
                    ModelCallEventRow.operation,
                    ModelCallEventRow.outcome,
                    ModelCallEventRow.attempt_number,
                    ModelCallEventRow.latency_ms,
                    ModelCallEventRow.input_tokens,
                    ModelCallEventRow.output_tokens,
                    ModelCallEventRow.estimated_cost,
                    ModelCallEventRow.model_version,
                )
                .where(
                    ModelCallEventRow.tenant_id == tenant,
                    ModelCallEventRow.source_type == "text_review_verification",
                    ModelCallEventRow.source_id == verification_id,
                )
                .order_by(ModelCallEventRow.event_id)
            ).mappings()
        ]


class StructuredResponseRecorder:
    """引用校验前保存结构化返回，不保存 Prompt 或原始远程响应体。"""

    def __init__(self, delegate, artifacts, tenant, document_id, job_id):
        self.delegate = delegate
        self.artifacts = artifacts
        self.tenant = tenant
        self.document_id = document_id
        self.job_id = job_id

    async def parse_chat(self, **kwargs):
        completion = await self.delegate.parse_chat(**kwargs)
        choices = getattr(completion, "choices", None)
        parsed = getattr(choices[0].message, "parsed", None) if choices else None
        if parsed is not None:
            supplied = json.loads(kwargs["messages"][-1]["content"])
            references = [
                {
                    key: candidate[key]
                    for key in (
                        "candidate_id",
                        "field_path",
                        "evidence_id",
                        "value_reference",
                    )
                }
                for candidate in supplied.get("current_evidence", [])
            ]
            await self.artifacts.store_evaluation_evidence(
                tenant_id=self.tenant,
                document_id=self.document_id,
                job_id=self.job_id,
                payload={
                    "version": VERSION,
                    "field_coverage": [
                        {
                            key: item.get(key)
                            for key in (
                                "field_path",
                                "candidate_ids",
                                "coverage_status",
                                "source_status",
                                "primary_blocker",
                                "readonly",
                                "truncated",
                            )
                        }
                        for item in supplied.get("field_summary", [])
                    ],
                    "structured_output": parsed.model_dump(mode="json"),
                    "candidate_references": references,
                },
            )
        return completion


class ReferenceDiagnostics(logging.Handler):
    def __init__(self):
        super().__init__()
        self.events = []

    def emit(self, record):
        if record.msg == "field_pattern_output_rejected":
            self.events.append(
                {
                    key: getattr(record, key, None)
                    for key in (
                        "error_code",
                        "reference_error_code",
                        "error_source_function",
                        "error_source_line",
                    )
                }
            )


class CaptureMatcher:
    """持久化真实建议和实际候选；离线应用只读这些证据，不再访问 Provider。"""

    def __init__(self, delegate, artifacts, codec, tenant, document_id, job_id, frozen=None):
        self.delegate = delegate
        self.artifacts = artifacts
        self.codec = codec
        self.tenant = tenant
        self.document_id = document_id
        self.job_id = job_id
        self.frozen = frozen
        self.payload = None

    @property
    def policy_identity(self):
        return self.delegate.policy_identity

    async def apply(self, **kwargs):
        candidates = [asdict(c) for c in kwargs["review_candidates"]]
        key = digest(candidates)
        if self.frozen is not None:
            if self.frozen["candidate_checksum"] != key:
                raise ValueError("Verification candidate snapshot changed")
            return self.codec.load(self.frozen["suggestion"], InvoiceExtraction)
        diagnostics = ReferenceDiagnostics()
        logger = logging.getLogger(
            "invoice_intelligence.application.services.field_pattern_matching"
        )
        logger.addHandler(diagnostics)
        try:
            result = await self.delegate.apply(**kwargs)
        finally:
            logger.removeHandler(diagnostics)
        self.payload = {
            "version": VERSION,
            "candidate_checksum": key,
            "candidates": candidates,
            "suggestion": evaluation_extraction_payload(self.codec, result),
            "diagnostics": diagnostics.events,
        }
        await self.artifacts.store_evaluation_evidence(
            tenant_id=self.tenant,
            document_id=self.document_id,
            job_id=self.job_id,
            payload=self.payload,
        )
        return result


async def fresh_visual_baseline(container, tenant, document, job_id, baseline, binding):
    """隔离身份先持久化；恢复只读完成结果，不重复识别。"""
    service = copy.copy(container.vision_extraction_service)
    service._label_matching_max_calls_per_run = 0
    service._raw_ocr_providers = ()
    service._ocr_provider = None
    service._targeted_reread_mode = "off"
    service._pattern_mode = "off"

    async def execute():
        return await service.extract(
            document,
            InvoiceExtraction,
            tenant,
            include_ocr=False,
            persist_artifacts=False,
            targeted_reread_mode="off",
        )

    with isolated_binding_scope(binding):
        async with container.model_call_recorder.bind(tenant, "text_review_verification", job_id):
            async with asyncio.timeout(300):
                result = await service._controlled_text_review.execute(
                    tenant_id=tenant,
                    run_id=job_id + "-vision",
                    document_id=document.document_id,
                    checksum=document.checksum,
                    baseline=baseline,
                    output_schema=InvoiceExtraction,
                    policy_snapshot={
                        "phase": "isolated_visual_baseline",
                        "binding": binding,
                        "runtime": runtime_fingerprint(service),
                    },
                    execute=execute,
                )
    if result.invoice is None or any(
        a.code == "text_review.execution_unconfirmed" for a in result.anomalies
    ):
        raise ValueError("Isolated visual baseline unavailable; automatic resend prohibited")
    return result


async def prepare(
    container, engine, tenant, run, document, job_id, *, fresh_vision=False,
    include_memory=True, binding_override=None,
):
    print("verification: loading_saved_evidence", file=sys.stderr, flush=True)
    codec = container.extraction_state_codec
    artifacts = container.isolated_extraction_binding_service._artifacts
    baseline, snapshot_checksum = await read_snapshot(
        container,
        tenant,
        run.identity.run_id,
        document.document_id,
    )
    saved = await artifacts.load_run_binding(tenant, document.document_id, run.identity.run_id)
    if (
        not saved
        or saved.get("document_checksum") != document.checksum
        or saved.get("run_id") != run.identity.run_id
        or saved.get("document_id") != document.document_id
        or saved.get("binding", {}).get("tenant_id") != tenant
    ):
        raise ValueError("Saved binding source mismatch")
    effective_binding = binding_override if binding_override is not None else saved["binding"]
    raw, references = await artifacts.load_saved_ocr(
        tenant,
        document.document_id,
        created_before=run.updated_at,
    )
    if not raw or not references:
        raise ValueError("Saved OCR unavailable; recognition fallback prohibited")
    historical = baseline
    if fresh_vision:
        print("verification: one_isolated_visual_baseline", file=sys.stderr, flush=True)
        baseline = await fresh_visual_baseline(
            container,
            tenant,
            document,
            job_id,
            baseline,
            saved["binding"],
        )
    raw_ids = {ocr_binding_evidence_id(document.document_id, observation) for observation in raw}
    service = container.vision_extraction_service
    comparison = service._ocr_comparison_service
    with isolated_binding_scope(effective_binding):
        print("verification: rebuilding_bindings_without_models", file=sys.stderr, flush=True)
        comparison_input = replace(
            baseline,
            raw_ocr_observations=raw,
            ocr_observations=(),
            ocr_comparisons=(),
            current_evidence_reviews=(),
            field_binding_evidence=tuple(
                link for link in baseline.field_binding_evidence
                if link.evidence_id not in raw_ids
                and not (link.current_value_source or "").startswith("ocr:")
            ),
        )
        if binding_override is not None:
            comparison_input = await service._bind_field_labels(
                comparison_input, tenant, label_matching_budget=FieldLabelMatchingBudget(0),
            )
        current = await comparison.compare(
            tenant_id=tenant,
            document_id=document.document_id,
            document_type="InvoiceExtraction",
            result=comparison_input,
            raw_results=(RawOCRResult(OCRProviderStatus.AVAILABLE, raw),),
            label_matching_budget=FieldLabelMatchingBudget(0),
        )
        rebuilt = codec.dump(current)
        old = codec.dump(historical)
        retained = {}
        traces = {}
        for previous in old.get("ocr_comparisons", []):
            if previous.get("outcome") == "conflicting" or previous.get("conflicting_sources"):
                path = previous["canonical_field_path"]
                reasons, traces[path] = trace_source_conflicts(old, rebuilt, path)
                if reasons:
                    retained[path] = previous
        payload = codec.dump(current)
        payload["ocr_comparisons"] = [
            c for c in payload["ocr_comparisons"] if c["canonical_field_path"] not in retained
        ] + list(retained.values())
        current = replace(codec.load(payload, InvoiceExtraction), raw_ocr_observations=raw)
        paths = focus_paths(container.extraction_validator, current)
        retrieval = container.example_retrieval_service
        print(
            "verification: retrieving_other_image_memory" if include_memory
            else "verification: memory_retrieval_skipped",
            file=sys.stderr, flush=True,
        )
        context = (
            await retrieval.retrieve_for_extraction(
                tenant,
                current.invoice,
                tuple(e for e in current.field_evidence if e.field_path in paths),
                persist_telemetry=False,
                fail_on_error=True,
                binding_evidence=tuple(
                    link
                    for link in current.field_binding_evidence
                    if set(link.candidate_field_paths) & set(paths)
                ),
                document_id=document.document_id,
                excluded_document_ids=(document.document_id,),
                excluded_checksums=(document.checksum,),
            )
            if include_memory and retrieval and paths
            else None
        )
    references_context = (
        (
            *context.verified_correct_examples,
            *context.reviewed_correction_examples,
            *context.reviewed_negative_examples,
        )
        if context
        else ()
    )
    if any(
        ref.field_pattern
        and (
            ref.field_pattern.source_checksum == document.checksum
            or ref.field_pattern.source_document_id == document.document_id
        )
        for ref in references_context
    ):
        raise ValueError("Same-image memory exclusion failed")
    result = {
        "version": VERSION,
        "tenant_id": tenant,
        "source_run_id": run.identity.run_id,
        "document_id": document.document_id,
        "document_checksum": document.checksum,
        "snapshot_checksum": snapshot_checksum,
        "binding": effective_binding,
        "ocr_references": references,
        "historical": evaluation_extraction_payload(codec, historical),
        "rebuilt": rebuilt,
        "baseline": evaluation_extraction_payload(codec, current),
        "focus_paths": paths,
        "memory": reviewed_example_context_to_state(context),
        "memory_reference_count": len(references_context),
        "conflict_traces": traces,
        "history": history_facts(engine, tenant, run.identity.run_id),
        "policy": {
            "mode": "shadow",
            "matching": service._pattern_matching_service.policy_identity,
            "binding_policy": stable_policy(
                asdict(container.field_semantic_binding_service._policy)
            ),
            "comparison_policy": stable_policy(asdict(comparison._policy)),
            "runtime": runtime_fingerprint(service),
        },
    }
    result = json.loads(json.dumps(result, ensure_ascii=False, default=str))
    await artifacts.store_evaluation_evidence(
        tenant_id=tenant,
        document_id=document.document_id,
        job_id=job_id,
        stage="baseline",
        payload=result,
    )
    print("verification: immutable_snapshot_saved", file=sys.stderr, flush=True)
    return result


def field_rows(validator, stages, checklist):
    gates = {
        name: {d.field_path: d for d in validator.validate(result).field_decisions}
        for name, result in stages.items()
    }
    rows = []
    for path, definition in InvoiceExtraction.model_fields.items():
        expected = checklist[path]
        candidate_reviews = [
            asdict(r)
            for r in stages["simulated_enabled"].current_evidence_reviews
            if r.field_path == path
        ]
        value = getattr(stages["simulated_enabled"].invoice, path)
        correct = (
            None
            if expected["certainty"] != "clear"
            else (
                value is None
                if expected["value"] is None
                else comparable_value(str(value), field_kind(path))
                == comparable_value(str(expected["value"]), field_kind(path))
                if value is not None
                else False
            )
        )
        rows.append(
            {
                "field_path": path,
                "display_name": definition.title,
                "value": str(value) if value is not None else None,
                "manual_check": expected,
                "matches_manual_check": correct,
                "stages": {
                    name: {
                        "route": gate[path].route.value,
                        "blockers": [
                            s.rule for s in gate[path].signals if s.verdict.value != "passed"
                        ],
                    }
                    for name, gate in gates.items()
                },
                "reviews": candidate_reviews,
            }
        )
    return rows


async def main(args):
    fresh_vision = getattr(args, "fresh_vision", False)
    if fresh_vision and not args.execute:
        raise ValueError("Fresh visual verification requires explicit execution")
    settings = get_settings()
    if settings.controlled_text_review_mode != "off":
        raise ValueError("Business text review must remain off during isolated verification")
    if settings.embedding_provider != "local" or settings.reranking_provider != "local":
        raise ValueError("Only local embedding and reranking permitted")
    checksum = sha256(Path(args.image).read_bytes()).hexdigest()
    checklist = json.loads(Path(args.checklist).read_text(encoding="utf-8"))
    if checklist["checksum"] != checksum or set(checklist["fields"]) != set(
        InvoiceExtraction.model_fields
    ):
        raise ValueError("Manual checklist image or Schema mismatch")
    container = build_container(
        settings.model_copy(
            update={"controlled_text_review_mode": "shadow", "qwen_timeout_seconds": 90.0}
        )
    )
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    try:
        tenant = args.tenant_id
        source_run = await container.business_repository.get_run(args.source_run_id, tenant)
        if source_run is None:
            raise ValueError("Source run unavailable")
        document = await container.business_repository.get_document(
            source_run.identity.document_id, tenant
        )
        if document is None or document.checksum != checksum:
            raise ValueError("Source document checksum mismatch")
        if sha256(await container.file_storage.read(document.storage_uri)).hexdigest() != checksum:
            raise ValueError("Stored original checksum mismatch")
        previous_job = digest((VERSION, tenant, source_run.identity.run_id, checksum))[:40]
        job_id = (
            digest((VERSION + "-end-to-end", tenant, source_run.identity.run_id, checksum))[:40]
            if fresh_vision
            else previous_job
        )
        suggestion_job = job_id + "-suggestion"
        service = container.vision_extraction_service
        if service is None or service._pattern_matching_service is None:
            raise ValueError("Text matching service unavailable")
        artifacts = container.isolated_extraction_binding_service._artifacts
        codec = container.extraction_state_codec
        if fresh_vision:
            prior = await artifacts.load_evaluation_evidence(
                tenant_id=tenant,
                document_id=document.document_id,
                job_id=previous_job + "-suggestion",
                stage="result",
            )
            prior_reviews = (
                codec.load(prior[0]["suggestion"], InvoiceExtraction).current_evidence_reviews
                if prior
                else ()
            )
            if len(prior_reviews) != 18 or any(r.reference_error for r in prior_reviews):
                raise ValueError(
                    "Text-only v2 contract validation must pass before visual verification"
                )
        before = history_facts(engine, tenant, source_run.identity.run_id)
        existing = await artifacts.load_evaluation_baseline(
            tenant_id=tenant, document_id=document.document_id, job_id=job_id
        )
        if fresh_vision and args.cached_only and existing is None:
            raise ValueError("Cached-only verification cannot create a visual baseline")
        prepared = (
            existing[0]
            if existing
            else await prepare(
                container,
                engine,
                tenant,
                source_run,
                document,
                job_id,
                fresh_vision=fresh_vision,
            )
        )
        _, snapshot_checksum = await read_snapshot(
            container, tenant, args.source_run_id, document.document_id
        )
        drift_checks = {
            "history": prepared["history"] != before,
            "source": prepared["snapshot_checksum"] != snapshot_checksum,
            "matching": prepared["policy"]["matching"]
            != service._pattern_matching_service.policy_identity,
            "binding": not policy_matches(
                prepared["policy"]["binding_policy"],
                asdict(container.field_semantic_binding_service._policy),
            ),
            "comparison": not policy_matches(
                prepared["policy"]["comparison_policy"],
                asdict(service._ocr_comparison_service._policy),
            ),
            "runtime": prepared["policy"].get("runtime", runtime_fingerprint(service))
            != runtime_fingerprint(service),
        }
        if any(drift_checks.values()):
            print(
                "verification: drift=" + ",".join(k for k, v in drift_checks.items() if v),
                file=sys.stderr,
            )
            raise ValueError("Verification source or policy drift; no additional request allowed")
        baseline = codec.load(prepared["baseline"], InvoiceExtraction)
        context = reviewed_example_context_from_state(prepared["memory"])
        paths = tuple(prepared["focus_paths"])
        available = review_candidates(baseline, paths)
        candidate_counts = {path: len(review_candidates(baseline, (path,))) for path in paths}
        available_paths = {candidate.field_path for candidate in available}
        report = {
            "version": VERSION,
            "verification_id": job_id,
            "source_run_id": args.source_run_id,
            "document_checksum": checksum,
            "business_mode": "off",
            "fresh_vision": fresh_vision,
            "policy": prepared["policy"],
            "focus_paths": paths,
            "preliminary_candidate_count": len(available),
            "field_candidate_counts_before_group_budget": candidate_counts,
            "memory_reference_count": prepared["memory_reference_count"],
            "input_snapshot_checksum": digest(prepared),
            "status": "prepared",
        }
        if args.execute:
            binding = await container.isolated_extraction_binding_service.load(
                tenant,
                document.document_id,
                args.source_run_id,
                checksum,
            )
            if binding != prepared["binding"]:
                raise ValueError("Verification catalog or index snapshot changed")
            recording_matcher = copy.copy(service._pattern_matching_service)
            recording_provider = copy.copy(recording_matcher._provider)
            recording_provider._client = StructuredResponseRecorder(
                recording_provider._client,
                artifacts,
                tenant,
                document.document_id,
                job_id + "-response",
            )
            recording_matcher._provider = recording_provider
            capture = CaptureMatcher(
                recording_matcher,
                artifacts,
                codec,
                tenant,
                document.document_id,
                suggestion_job,
            )
            shadow_service = copy.copy(service)
            shadow_service._pattern_matching_service = capture
            kwargs = dict(document=document, baseline=baseline, output_schema=InvoiceExtraction)
            execute_kwargs = dict(
                tenant_id=tenant,
                run_id=job_id,
                document_id=document.document_id,
                checksum=checksum,
                baseline=baseline,
                output_schema=InvoiceExtraction,
                policy_snapshot={
                    **prepared["policy"],
                    "input": digest(prepared),
                    "timeout_seconds": 90.0,
                    "total_timeout_seconds": 300,
                },
            )

            async def execute():
                if args.cached_only:
                    raise AssertionError("Offline report refresh cannot issue model requests")
                return await shadow_service.match_baseline_patterns(
                    kwargs["document"],
                    kwargs["baseline"],
                    tenant,
                    context,
                    excluded_document_ids=(document.document_id,),
                    excluded_checksums=(checksum,),
                    review_paths=paths,
                    current_run_id=job_id,
                )

            started = perf_counter()
            with isolated_binding_scope(prepared["binding"]):
                print("verification: cached_result_only" if args.cached_only
                      else "verification: one_logical_text_review", file=sys.stderr, flush=True)
                async with container.model_call_recorder.bind(
                    tenant, "text_review_verification", job_id
                ):
                    try:
                        async with asyncio.timeout(300):
                            shadow = await service._controlled_text_review.execute(
                                **execute_kwargs, execute=execute
                            )
                    except Exception as exc:
                        report.update(status="execution_failed", error_type=type(exc).__name__)
                        shadow = baseline
                if any(a.code == "text_review.execution_unconfirmed" for a in shadow.anomalies):
                    report.update(status="execution_unconfirmed", error_type="ExecutionUnconfirmed")
                    shadow = baseline
                events_before_cache = send_events(engine, tenant, job_id)

                async def forbidden():
                    raise AssertionError("Cache recovery attempted another model request")

                restored = await service._controlled_text_review.execute(
                    **execute_kwargs, execute=forbidden
                )
                if send_events(engine, tenant, job_id) != events_before_cache:
                    raise AssertionError("Cache read added model sends")
                if "error_type" not in report and codec.dump(restored) != codec.dump(shadow):
                    raise AssertionError("Saved shadow result differs")
                saved = await artifacts.load_evaluation_evidence(
                    tenant_id=tenant,
                    document_id=document.document_id,
                    job_id=suggestion_job,
                    stage="result",
                )
                wire = await artifacts.load_evaluation_evidence(
                    tenant_id=tenant,
                    document_id=document.document_id,
                    job_id=job_id + "-response",
                    stage="result",
                )
                if wire:
                    report["actual_field_coverage"] = wire[0].get("field_coverage", [])
                simulated = baseline
                if saved and "error_type" not in report:
                    frozen = dict(saved[0])
                    frozen["suggestion"]["current_evidence_reviews"] = codec.dump(shadow)[
                        "current_evidence_reviews"
                    ]
                    enabled_service = copy.copy(service)
                    enabled_service._controlled_text_review_mode = "enabled"
                    enabled_service._pattern_matching_service = CaptureMatcher(
                        capture.delegate,
                        artifacts,
                        codec,
                        tenant,
                        document.document_id,
                        suggestion_job,
                        frozen=frozen,
                    )
                    simulated = await enabled_service.match_baseline_patterns(
                        document,
                        baseline,
                        tenant,
                        context,
                        excluded_document_ids=(document.document_id,),
                        excluded_checksums=(checksum,),
                        review_paths=paths,
                        current_run_id=job_id,
                    )
                    report.update(
                        status="completed",
                        matching_input_candidates=saved[0]["candidates"],
                        suggestion_reference=saved[1],
                        cache_verified=True,
                    )
                    rejected_codes = [
                        a.code
                        for a in simulated.anomalies
                        if a.code.startswith("field_pattern.invalid_output")
                    ]
                    if rejected_codes:
                        report.update(
                            status="output_rejected",
                            rejection_codes=rejected_codes,
                            rejection_diagnostics=saved[0].get("diagnostics", []),
                        )
                    structured = await artifacts.load_evaluation_evidence(
                        tenant_id=tenant,
                        document_id=document.document_id,
                        job_id=job_id + "-response",
                        stage="result",
                    )
                    report["structured_response_reference"] = structured[1] if structured else None
                    report["structured_response_status"] = (
                        "saved_before_reference_validation"
                        if structured
                        else "not_retained_in_original_attempt_no_resend"
                    )
                if shadow_facts(codec, shadow) != shadow_facts(codec, baseline):
                    raise AssertionError("Shadow changed baseline")
                stages = {
                    "historical": codec.load(prepared["historical"], InvoiceExtraction),
                    "rebuilt": codec.load(prepared["rebuilt"], InvoiceExtraction),
                    "baseline": baseline,
                    "shadow": shadow,
                    "simulated_enabled": simulated,
                }
                report["fields"] = field_rows(
                    container.extraction_validator, stages, checklist["fields"]
                )
                report["counts"] = {
                    name: {
                        route: sum(
                            d.route.value == route
                            for d in container.extraction_validator.validate(result).field_decisions
                        )
                        for route in ("accepted", "review_required", "rejected")
                    }
                    for name, result in stages.items()
                }
                if simulated.invoice != baseline.invoice:
                    raise AssertionError("Text review changed original business values")
                report["elapsed_seconds"] = round(perf_counter() - started, 3)
                report["new_wrong_auto_fields"] = [
                    r["field_path"]
                    for r in report["fields"]
                    if r["stages"]["simulated_enabled"]["route"] == "accepted"
                    and r["stages"]["baseline"]["route"] != "accepted"
                    and r["matches_manual_check"] is not True
                ]
                coverage = {
                    item["field_path"]: item for item in report.get("actual_field_coverage", [])
                }
                report["reference_error_fields"] = [
                    r.field_path for r in shadow.current_evidence_reviews if r.reference_error
                ]
                report["applied_suggestions"] = sum(
                    r.applied for r in simulated.current_evidence_reviews
                )
                report["selected_suggestions"] = sum(
                    r.outcome == "selected" for r in shadow.current_evidence_reviews
                )
                report["wrong_auto_final_fields"] = [
                    r["field_path"]
                    for r in report["fields"]
                    if r["stages"]["simulated_enabled"]["route"] == "accepted"
                    and r["matches_manual_check"] is False
                ]
                sent_paths = {path for path, item in coverage.items() if item.get("candidate_ids")}
                for row in report["fields"]:
                    path = row["field_path"]
                    row["review_input_status"] = (
                        coverage[path]["coverage_status"]
                        if path in coverage
                        else "batch_output_rejected"
                        if path in sent_paths and report["status"] == "output_rejected"
                        else "candidate_submitted"
                        if path in sent_paths
                        else "candidate_group_budget_excluded"
                        if candidate_counts.get(path, 0) and path not in available_paths
                        else "no_eligible_candidate"
                    )
                    row["primary_reason"] = (
                        "模型返回的候选或证据引用不合规，本批建议未采用。"
                        if row["review_input_status"] == "batch_output_rejected"
                        else "只读摘要已复核，不修改原值或门禁。"
                        if row["review_input_status"] == "readonly"
                        else "没有满足本轮筛选规则的完整候选，继续核对来源关联。"
                        if row["review_input_status"] == "no_eligible_candidate"
                        else "完整竞争组未进入本轮有界预算，不是原图无法识别。"
                        if row["review_input_status"] == "budget_excluded"
                        else "当前来源关联仍不满足唯一性，不能仅凭模型值通过。"
                        if row["review_input_status"] == "source_unavailable"
                        else "文字超过边界，未将截断预览当作完整取值。"
                        if row["review_input_status"] == "text_too_long"
                        else "候选已提交；是否通过仍由来源、评分及最终校验决定。"
                    )
                report["new_auto_pass_count"] = sum(
                    row["stages"]["baseline"]["route"] != "accepted"
                    and row["stages"]["simulated_enabled"]["route"] == "accepted"
                    for row in report["fields"]
                )
        after = history_facts(engine, tenant, args.source_run_id)
        _, final_snapshot = await read_snapshot(
            container, tenant, args.source_run_id, document.document_id
        )
        if before != after or final_snapshot != snapshot_checksum:
            raise AssertionError("History or checkpoint changed")
        report["history_unchanged"] = True
        report["send_events"] = send_events(engine, tenant, job_id)
        report["actual_sends"] = sum(
            e["operation"] != "request_budget" for e in report["send_events"]
        )
        report["text_sends"] = sum(
            e["operation"] == "field_pattern_batch_matching" for e in report["send_events"]
        )
        report["vision_sends"] = sum(
            e["operation"] == "vision_extraction" for e in report["send_events"]
        )
        if report["text_sends"] > 3 or report["vision_sends"] > (3 if fresh_vision else 0):
            raise AssertionError("Text review send budget exceeded")
        if any(
            e["operation"]
            not in (
                {"request_budget", "field_pattern_batch_matching"}
                | ({"vision_extraction"} if fresh_vision else set())
            )
            for e in report["send_events"]
        ):
            raise AssertionError("Unexpected remote operation during text-only verification")
        reference = None
        if args.execute:
            # 报告修订另存，不覆盖首次执行报告或模型建议。
            reference = await artifacts.store_evaluation_evidence(
                tenant_id=tenant,
                document_id=document.document_id,
                job_id=job_id + "-r-" + digest(report)[:12],
                payload=report,
            )
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(
            json.dumps(
                {**report, "report_reference": reference}, ensure_ascii=False, default=str, indent=2
            ),
            encoding="utf-8",
        )
        print(
            json.dumps(
                {
                    key: report.get(key)
                    for key in (
                        "verification_id",
                        "status",
                        "preliminary_candidate_count",
                        "memory_reference_count",
                        "counts",
                        "actual_sends",
                        "history_unchanged",
                        "cache_verified",
                        "new_wrong_auto_fields",
                    )
                },
                ensure_ascii=True,
            )
        )
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--source-run-id", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--checklist", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--cached-only", action="store_true")
    parser.add_argument("--fresh-vision", action="store_true")
    try:
        asyncio.run(main(parser.parse_args()))
    except Exception as exc:
        frame = exc.__traceback__
        while frame is not None and frame.tb_next is not None:
            frame = frame.tb_next
        location = f"{frame.tb_frame.f_code.co_name}:{frame.tb_lineno}" if frame else "unknown"
        print(f"verification_failed: {type(exc).__name__} at {location}", file=sys.stderr)
        raise SystemExit(1) from None
