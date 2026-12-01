"""固定 Run 的只读基准；仅白名单本地 BGE 或响应回放，报告不含业务值。"""

import argparse
import asyncio
import inspect
import json
import math
import sys
from collections import Counter
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import wraps
from hashlib import sha256
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch
from urllib.parse import urlparse

from sqlalchemy import event
from sqlalchemy.engine import Engine

RUN_ID = "run_1f6c14b762f443dd8b8c6dca019b81e8"
VERSION = "execution-optimization-benchmark-v1"


def _valid_checksum(value):
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _validate_signature(signature, source_only):
    if not isinstance(signature, dict) or set(signature) != {
        "sources",
        "baseline_gate_checksum",
        "retrieval",
        "candidates_checksum",
    }:
        raise ValueError("Baseline result signature contract invalid")
    if any(
        not _valid_checksum(signature[key])
        for key in ("sources", "baseline_gate_checksum", "candidates_checksum")
    ):
        raise ValueError("Baseline result checksum invalid")
    retrieval = signature["retrieval"]
    if (
        not isinstance(retrieval, dict)
        or set(retrieval) != {"count", "checksum"}
        or type(retrieval["count"]) is not int
        or retrieval["count"] < 0
        or not _valid_checksum(retrieval["checksum"])
    ):
        raise ValueError("Baseline retrieval signature invalid")
    if source_only:
        if retrieval != context_signature(None) or signature["candidates_checksum"] != digest([]):
            raise ValueError("Baseline source-only signature invalid")
    elif retrieval["count"] == 0:
        raise ValueError("Baseline retrieval cannot be empty")


def _validate_off_samples(rows, source_only):
    if not isinstance(rows, list) or len(rows) != 4:
        raise ValueError("Baseline requires exactly four off samples")
    for iteration, row in enumerate(rows):
        if (
            not isinstance(row, dict)
            or row.get("mode") != "off"
            or type(row.get("iteration")) is not int
            or row["iteration"] != iteration
            or row.get("warmup") is not (iteration == 0)
            or type(row.get("source_count")) is not int
            or row["source_count"] != 85
            or row.get("result_mismatch", False) is not False
        ):
            raise ValueError("Baseline off sample contract invalid")
        _validate_signature(row.get("result"), source_only)
        if row["result"] != rows[0]["result"]:
            raise ValueError("Baseline result signatures differ")
        for stage in ("source_scan",) if source_only else ("source_scan", "retrieval"):
            measured = row.get(stage)
            total = measured.get("phase_total") if isinstance(measured, dict) else None
            if not isinstance(total, dict):
                raise ValueError("Baseline sample timing missing")
            duration = total.get("duration_ms")
            if (
                type(total.get("count")) is not int
                or total["count"] != 1
                or type(duration) not in (int, float)
                or not math.isfinite(duration)
                or duration < 0
            ):
                raise ValueError("Baseline sample timing invalid")
        if source_only and row.get("retrieval") != {"status": "not_measured"}:
            raise ValueError("Baseline measurement scope invalid")


def load_baseline_report(path, current, *, samples=3):
    """只核对契约及输入相等；文件摘要不证明两次运行使用相同源码。"""
    if samples != 3:
        raise ValueError("Baseline reuse requires exactly three measured samples")
    path = Path(path)
    if path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("Baseline report exceeds bounds")
    content = path.read_bytes()
    if len(content) > 16 * 1024 * 1024:
        raise ValueError("Baseline report exceeds bounds")
    reference = json.loads(content)
    if (
        not isinstance(reference, dict)
        or reference.get("status") != "completed"
        or any(
            type(reference.get(key)) is not int or reference[key] != 0
            for key in ("remote_model_calls", "business_writes")
        )
    ):
        raise ValueError("Baseline must be completed without remote calls or writes")
    for key in (
        "version",
        "run_id",
        "measurement_scope",
        "binding_checksum",
        "baseline_checksum",
        "source_members_checksum",
        "provider_replay_checksum",
    ):
        if key not in current or key not in reference or reference[key] != current[key]:
            raise ValueError("Baseline contract or input checksum differs")
    if reference["version"] != VERSION or reference["run_id"] != RUN_ID:
        raise ValueError("Baseline version or Run invalid")
    if reference["measurement_scope"] not in {"source-only", "provider-replay", "local-bge-live"}:
        raise ValueError("Baseline measurement scope invalid")
    for key in ("binding_checksum", "baseline_checksum", "source_members_checksum"):
        if not _valid_checksum(reference[key]):
            raise ValueError("Baseline input checksum invalid")
    if reference["provider_replay_checksum"] is not None and not _valid_checksum(
        reference["provider_replay_checksum"]
    ):
        raise ValueError("Baseline provider checksum invalid")
    all_rows = reference.get("samples")
    if not isinstance(all_rows, list) or any(not isinstance(row, dict) for row in all_rows):
        raise ValueError("Baseline sample collection invalid")
    rows = [row for row in all_rows if row.get("mode") == "off"]
    source_only = reference["measurement_scope"] == "source-only"
    _validate_off_samples(rows, source_only)
    for row in all_rows:
        _validate_signature(row.get("result"), source_only)
        if (
            row.get("mode") not in {"off", "on"}
            or row.get("result_mismatch", False) is not False
            or row["result"] != rows[0]["result"]
        ):
            raise ValueError("Baseline result signatures differ")
    stages = ("source_scan",) if source_only else ("source_scan", "retrieval")
    expected_summary = {
        stage: {"median_ms": median(values), "samples_ms": values}
        for stage in stages
        for values in [[row[stage]["phase_total"]["duration_ms"] for row in rows[1:]]]
    }
    summary = reference.get("summary")
    if not isinstance(summary, dict) or summary.get("off") != expected_summary:
        raise ValueError("Baseline off summary differs from the three measured samples")
    return rows, {
        "path": str(path.resolve()),
        "sha256": sha256(content).hexdigest(),
        "warmup_samples": 1,
        "measured_samples": 3,
        "source_code_equality_verified": False,
        "explanation": (
            "复用契约版本与输入checksum相同的off4；新on4逐轮严格比较完整result，不证明源码相同。"
        ),
    }


def require_local_providers(container):
    from invoice_intelligence.infrastructure.embeddings.local_bge import LocalBGEEmbeddingProvider
    from invoice_intelligence.infrastructure.reranking.local_bge import LocalBGERerankingProvider

    retrieval = container.example_retrieval_service
    for provider, expected, hosts in (
        (
            retrieval._dense_embeddings,
            LocalBGEEmbeddingProvider,
            {"local-bge-embedding", "localhost", "127.0.0.1", "::1"},
        ),
        (
            retrieval._reranker,
            LocalBGERerankingProvider,
            {"local-bge-rerank", "localhost", "127.0.0.1", "::1"},
        ),
    ):
        if type(provider) is not expected or urlparse(provider._url).hostname not in hosts:
            raise ValueError("Only allowlisted local BGE development providers are permitted")
    if retrieval._sparse_embeddings is not None:
        raise ValueError("Only existing Milvus BM25 sparse path is permitted")


def digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def query_key(text):
    return sha256(text.encode("utf-8")).hexdigest()


def rerank_key(query, candidates, limit):
    return digest(
        {
            "query": query_key(query),
            "limit": limit,
            "candidates": [
                [candidate.example_id, query_key(candidate.redacted_index_text)]
                for candidate in candidates
            ],
        }
    )


@dataclass
class Measurements:
    counts: Counter = field(default_factory=Counter)
    duration_ms: Counter = field(default_factory=Counter)

    def record(self, name, started):
        self.counts[name] += 1
        self.duration_ms[name] += (perf_counter() - started) * 1000

    def report(self):
        return {
            name: {"count": self.counts[name], "duration_ms": self.duration_ms[name]}
            for name in sorted(self.counts)
        }


_MEASUREMENTS = ContextVar("benchmark_measurements", default=None)
_CANDIDATES = ContextVar("benchmark_candidates", default=None)


def scored_candidates(items):
    return [
        {
            "example_id": item.candidate.example_id,
            "rank": item.rank,
            "scores": asdict(item.score),
            "recall": [source.value for source in item.recall_sources],
        }
        for item in items
    ]


def timed(name, function):
    if inspect.iscoroutinefunction(function):

        @wraps(function)
        async def asynchronous(*args, **kwargs):
            started = perf_counter()
            try:
                return await function(*args, **kwargs)
            finally:
                if meter := _MEASUREMENTS.get():
                    meter.record(name, started)

        return asynchronous

    @wraps(function)
    def synchronous(*args, **kwargs):
        started = perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            if meter := _MEASUREMENTS.get():
                meter.record(name, started)

    return synchronous


@contextmanager
def phase():
    measurements = Measurements()
    token = _MEASUREMENTS.set(measurements)
    started = perf_counter()
    try:
        yield measurements
    finally:
        measurements.record("phase_total", started)
        _MEASUREMENTS.reset(token)


@contextmanager
def readonly_database():
    """在 bootstrap 创建连接前设置只读；不运行 migration 或 Checkpointer setup。"""

    def connect(connection, record):
        cursor = connection.cursor()
        try:
            if type(connection).__module__.startswith("sqlite3"):
                cursor.execute("PRAGMA query_only = ON")
            else:
                cursor.execute("SET default_transaction_read_only = on")
                connection.commit()
        finally:
            cursor.close()

    def before(connection, cursor, statement, parameters, context, executemany):
        context._benchmark_started = perf_counter()

    def after(connection, cursor, statement, parameters, context, executemany):
        if meter := _MEASUREMENTS.get():
            meter.record("sql", context._benchmark_started)

    listeners = [
        ("connect", connect),
        ("before_cursor_execute", before),
        ("after_cursor_execute", after),
    ]
    for name, listener in listeners:
        event.listen(Engine, name, listener)
    try:
        yield
    finally:
        for name, listener in listeners:
            event.remove(Engine, name, listener)


async def forbidden(*args, **kwargs):
    raise RuntimeError("Benchmark prohibited a write or live model/OCR call")


async def existing_validation(artifacts, tenant_id, document_id, fingerprint, payload):
    """保持正式 Artifact 引用相等；不存在或内容漂移时拒绝，绝不创建替代对象。"""
    saved = await artifacts.load_reviewed_source_validation(tenant_id, document_id, fingerprint)
    if saved is None:
        raise RuntimeError("Existing source validation artifact required")
    reference = saved.get("artifact_reference")
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    checksum = sha256(content.encode("utf-8")).hexdigest()
    if (
        len(content.encode("utf-8")) > 65_536
        or not isinstance(reference, dict)
        or not isinstance(reference.get("object_id"), str)
        or reference.get("checksum") != checksum
        or {key: value for key, value in saved.items() if key != "artifact_reference"} != payload
    ):
        raise RuntimeError("Existing source validation artifact changed")
    return {**reference, "version": "reviewed_source_validation_v1"}


class ProviderReplay:
    """仅消费预先保存响应；缺少精确查询/候选快照时不回退真实 Provider。"""

    def __init__(self, payload, kind):
        self.payload = payload
        self.kind = kind
        self.DIMENSIONS = payload["dimensions"]

    async def embed(self, texts):
        values = []
        for text in texts:
            try:
                row = self.payload[self.kind][query_key(text)]
            except KeyError:
                raise RuntimeError("Saved provider query response missing") from None
            if self.kind == "dense":
                vector = tuple(float(value) for value in row)
                if len(vector) != self.DIMENSIONS or any(not math.isfinite(v) for v in vector):
                    raise ValueError("Invalid saved dense response")
            else:
                vector = tuple((int(index), float(weight)) for index, weight in row)
                if any(index < 0 or not math.isfinite(weight) for index, weight in vector) or len(
                    {index for index, _ in vector}
                ) != len(vector):
                    raise ValueError("Invalid saved sparse response")
            values.append(vector)
        return tuple(values)

    async def rerank(self, query, candidates, limit):
        try:
            row = self.payload["rerank"][rerank_key(query, candidates, limit)]
        except KeyError:
            raise RuntimeError("Saved provider reranking response missing") from None
        result = tuple((example_id, float(score)) for example_id, score in row)
        allowed = {candidate.example_id for candidate in candidates}
        if (
            len(result) > limit
            or len({item[0] for item in result}) != len(result)
            or any(item not in allowed or not math.isfinite(score) for item, score in result)
        ):
            raise ValueError("Invalid saved reranking response")
        return result


@contextmanager
def instrumentation(container):
    from invoice_intelligence.application.services import reviewed_source_validation

    artifacts = container.reviewed_source_validation_service._artifacts
    with ExitStack() as stack:

        async def readonly_store(*args, **kwargs):
            return await existing_validation(artifacts, *args, **kwargs)

        stack.enter_context(
            patch.object(
                artifacts,
                "store_reviewed_source_validation",
                timed("validation_artifact_read", readonly_store),
            )
        )
        # 捕获所有其他 Artifact 写入口，包括内部 best-effort store。
        for name in dir(artifacts):
            if (
                name == "_store" or name.startswith("store_")
            ) and name != "store_reviewed_source_validation":
                stack.enter_context(patch.object(artifacts, name, forbidden))
        for target, methods in (
            (
                container.qwen_client,
                ("parse_chat", "create_chat", "create_embeddings", "rerank", "_execute"),
            ),
            (container.query_rewrite_provider, ("rewrite",)),
            (container.file_storage, ("put", "save", "save_object", "delete")),
            (getattr(container.vision_extraction_service, "_provider", None), ("extract",)),
            (
                container.example_index_store,
                ("upsert", "delete", "delete_tenant", "register_version"),
            ),
            *(
                (provider, ("recognize", "extract", "ocr", "observe_raw", "observe"))
                for provider in container.raw_ocr_providers
            ),
        ):
            for method in methods:
                if target is not None and hasattr(target, method):
                    stack.enter_context(patch.object(target, method, forbidden))
        retrieval = container.example_retrieval_service
        original_retrieve = retrieval.retrieve

        async def capture_retrieve(*args, **kwargs):
            context = await original_retrieve(*args, **kwargs)
            if (captured := _CANDIDATES.get()) is not None:
                captured.append(
                    {
                        "field": context.scope.field_path,
                        "candidates": scored_candidates(
                            (*context.examples, *context.hard_negatives)
                        ),
                    }
                )
            return context

        stack.enter_context(patch.object(retrieval, "retrieve", capture_retrieve))
        original_search = container.example_index_store.hybrid_search
        original_rerank = retrieval._reranker.rerank

        async def capture_search(*args, **kwargs):
            items = await original_search(*args, **kwargs)
            if (captured := _CANDIDATES.get()) is not None:
                captured.append(
                    {
                        "stage": "recall",
                        "field": args[0].field_path,
                        "candidates": scored_candidates(items),
                    }
                )
            return items

        async def capture_rerank(query, candidates, limit):
            items = await original_rerank(query, candidates, limit)
            if (captured := _CANDIDATES.get()) is not None:
                captured.append(
                    {
                        "stage": "rerank",
                        "input": rerank_key(query, candidates, limit),
                        "scores_and_order": items,
                    }
                )
            return items

        stack.enter_context(
            patch.object(container.example_index_store, "hybrid_search", capture_search)
        )
        stack.enter_context(patch.object(retrieval._reranker, "rerank", capture_rerank))
        for target, method, label in (
            (retrieval._pattern_source, "resolve_pattern", "resolve_pattern"),
            (
                container.accuracy_publication_service._source,
                "resolve_pattern",
                "formal_resolve_pattern",
            ),
            (artifacts, "load_saved_ocr", "saved_ocr_read"),
            (artifacts, "_read_artifact_content", "artifact_content_read"),
            (artifacts, "_parse_verified_json", "artifact_json_parse"),
            (
                container.pattern_index_manifest_service._integrity,
                "verified_example_digest",
                "projection_digest",
            ),
            (
                container.pattern_index_manifest_service._integrity,
                "verified_field_digest",
                "semantic_projection_digest",
            ),
            (container.example_index_store, "hybrid_search", "hybrid_search"),
            (retrieval._dense_embeddings, "embed", "dense_inference"),
            (retrieval._sparse_embeddings, "embed", "sparse_inference"),
            (retrieval._reranker, "rerank", "rerank_inference"),
            (reviewed_source_validation, "verify_current_structure", "source_structure"),
        ):
            if target is not None:
                stack.enter_context(
                    patch.object(target, method, timed(label, getattr(target, method)))
                )
        yield


def context_signature(context):
    if context is None:
        return {"count": 0, "checksum": digest(None)}
    items = [
        [
            reference.example_id,
            reference.label_type.value,
            reference.index_version.value,
            reference.field_pattern.payload() if reference.field_pattern else None,
        ]
        for reference in (
            *context.verified_correct_examples,
            *context.reviewed_correction_examples,
            *context.reviewed_negative_examples,
        )
    ]
    return {
        "count": len(items),
        "checksum": digest(
            {
                "references": items,
                "conflicts": context.conflicting_field_paths,
                "policy": context.retrieval_policy_version.value,
            }
        ),
    }


async def benchmark(
    container,
    tenant,
    baseline,
    document,
    binding,
    member_ids,
    *,
    source_only=False,
    samples=3,
    results=None,
    baseline_samples=None,
):
    from invoice_intelligence.application.services.execution_optimization import (
        execution_optimization_scope,
    )
    from invoice_intelligence.application.services.extraction_binding_context import (
        isolated_binding_scope,
    )
    from invoice_intelligence.domain.examples import IndexVersion

    version = IndexVersion(binding["index_version"])
    retrieval = container.example_retrieval_service
    artifacts = container.reviewed_source_validation_service._artifacts
    results = results if results is not None else []
    reference = None
    if baseline_samples is not None:
        if samples != 3 or results:
            raise ValueError("Baseline reuse requires three samples and an empty results list")
        _validate_off_samples(baseline_samples, source_only)
        results.extend({**deepcopy(row), "reused_from_baseline": True} for row in baseline_samples)
        reference = deepcopy(baseline_samples[0]["result"])
    for enabled in (True,) if baseline_samples is not None else (False, True):
        for iteration in range(samples + 1):
            print(
                f"benchmark: mode={'on' if enabled else 'off'} iteration={iteration}",
                file=sys.stderr,
                flush=True,
            )
            with isolated_binding_scope(binding), ExitStack() as reads:
                if enabled:
                    reads.enter_context(artifacts.saved_ocr_read_scope())
                async with execution_optimization_scope(tenant, RUN_ID, enabled=enabled) as scope:
                    scope.catalog = container.field_semantic_catalog
                    gate = container.extraction_validator.validate(baseline)
                    if len(gate.field_decisions) != 18:
                        raise RuntimeError("Expected exactly 18 baseline field gates")
                    gate_checksum = digest(asdict(gate))
                    with phase() as scan:
                        facts = await container.accuracy_publication_service.source_facts(
                            tenant,
                            binding,
                            member_ids,
                        )
                        if len(facts) != 85 or {item["example_id"] for item in facts} != set(
                            member_ids
                        ):
                            raise RuntimeError("Expected exactly 85 formal source facts")
                        source_checksum = digest(facts)
                    candidates = []
                    token = _CANDIDATES.set(candidates)
                    try:
                        with phase() as search:
                            context = (
                                None
                                if source_only
                                else await retrieval.retrieve_for_extraction(
                                    tenant,
                                    baseline.invoice,
                                    baseline.field_evidence,
                                    persist_telemetry=False,
                                    fail_on_error=True,
                                    binding_evidence=baseline.field_binding_evidence,
                                    document_id=document.document_id,
                                    index_version=version,
                                    excluded_document_ids=(document.document_id,),
                                    excluded_checksums=(document.checksum,),
                                    current_run_id=RUN_ID,
                                )
                            )
                    finally:
                        _CANDIDATES.reset(token)
                    signature = {
                        "sources": source_checksum,
                        "baseline_gate_checksum": gate_checksum,
                        "retrieval": context_signature(context),
                        "candidates_checksum": digest(sorted(candidates, key=digest)),
                    }
                    if not source_only and signature["retrieval"]["count"] == 0:
                        raise RuntimeError("Empty retrieval is not a valid performance comparison")
                    if (
                        digest(asdict(container.extraction_validator.validate(baseline)))
                        != gate_checksum
                    ):
                        raise RuntimeError("Baseline gate changed during retrieval")
                    row = {
                        "mode": "on" if enabled else "off",
                        "warmup": iteration == 0,
                        "iteration": iteration,
                        "source_count": 85,
                        "source_scan": scan.report(),
                        "retrieval": search.report()
                        if not source_only
                        else {"status": "not_measured"},
                        "result": signature,
                        "scope_metrics": dict(scope.metrics),
                    }
                    cache_context = getattr(artifacts, "_ocr_read_scope", None)
                    cache = cache_context.get() if cache_context is not None else None
                    row["artifact_byte_cache"] = (
                        {"entries": len(cache.tasks), "reserved_bytes": cache.reserved_bytes}
                        if cache is not None
                        else None
                    )
                    results.append(row)
                    paired_reference = (
                        baseline_samples[iteration]["result"]
                        if baseline_samples is not None
                        else reference
                    )
                    if paired_reference is not None and signature != paired_reference:
                        row["result_mismatch"] = True
                        raise RuntimeError("Benchmark results differ across modes or samples")
                    reference = signature
                    print(
                        f"benchmark: completed mode={row['mode']} iteration={iteration} "
                        f"source_ms={scan.duration_ms['phase_total']:.1f}",
                        file=sys.stderr,
                        flush=True,
                    )
    return results


def summarize(samples, count=3):
    summary = {}
    stages = (
        ("source_scan",)
        if samples[0]["retrieval"].get("status") == "not_measured"
        else ("source_scan", "retrieval")
    )
    for mode in ("off", "on"):
        measured = [sample for sample in samples if sample["mode"] == mode and not sample["warmup"]]
        if len(measured) != count:
            raise ValueError("Measured sample count differs from request")
        summary[mode] = {
            stage: {
                "median_ms": median(
                    sample[stage]["phase_total"]["duration_ms"] for sample in measured
                ),
                "samples_ms": [sample[stage]["phase_total"]["duration_ms"] for sample in measured],
            }
            for stage in stages
        }
    for stage in stages:
        before, after = summary["off"][stage]["median_ms"], summary["on"][stage]["median_ms"]
        summary["on"][stage]["ratio_to_off"] = after / before if before else None
    return summary


async def execute(args, report):
    from invoice_intelligence.bootstrap import build_container, close_application_container
    from invoice_intelligence.config.settings import get_settings
    from invoice_intelligence.domain.examples import IndexVersion, ModelVersion
    from invoice_intelligence.domain.invoice import InvoiceExtraction

    replay = None
    versions = None
    overrides = {}
    if args.provider_replay:
        replay_path = Path(args.provider_replay)
        if replay_path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("Provider replay exceeds bounds")
        replay = json.loads(replay_path.read_text(encoding="utf-8"))
        if (
            replay.get("run_id") != RUN_ID
            or replay.get("tenant_id") != args.tenant
            or not isinstance(replay.get("dimensions"), int)
            or replay["dimensions"] <= 0
        ):
            raise ValueError("Provider replay scope invalid")
        versions = replay["model_versions"]
        overrides = dict(
            dense_embedding_provider=ProviderReplay(replay, "dense"),
            sparse_embedding_provider=ProviderReplay(replay, "sparse"),
            reranking_provider=ProviderReplay(replay, "rerank"),
            dense_model_version=ModelVersion(versions["dense_model_version"]),
            sparse_model_version=ModelVersion(versions["sparse_model_version"]),
            rerank_model_version=ModelVersion(versions["rerank_model_version"]),
        )
    settings = get_settings().model_copy(update={"execution_optimization_enabled": True})
    if settings.environment.value != "development":
        raise ValueError("Benchmark requires development environment")
    with readonly_database():
        container = build_container(settings, **overrides)
        try:
            retrieval = container.example_retrieval_service
            if retrieval is None:
                raise ValueError("Retrieval service unavailable")
            if replay is None:
                require_local_providers(container)
            elif retrieval.evaluation_model_versions() != versions:
                raise ValueError("Provider replay runtime versions differ")
            with instrumentation(container):
                run = await container.business_repository.get_run(RUN_ID, args.tenant)
                if run is None:
                    raise ValueError("Fixed source Run unavailable")
                document = await container.business_repository.get_document(
                    run.identity.document_id, args.tenant
                )
                if document is None:
                    raise ValueError("Fixed source document unavailable")
                artifacts = container.reviewed_source_validation_service._artifacts
                saved = await artifacts.load_isolated_run_stage(
                    args.tenant,
                    document.document_id,
                    RUN_ID,
                    "baseline",
                )
                bound = await artifacts.load_run_binding(args.tenant, document.document_id, RUN_ID)
                if (
                    saved is None
                    or bound is None
                    or saved.get("run_id") != RUN_ID
                    or saved.get("document_id") != document.document_id
                    or bound.get("document_checksum") != document.checksum
                    or bound.get("run_id") != RUN_ID
                    or bound.get("document_id") != document.document_id
                    or saved.get("binding") != bound.get("binding")
                    or bound["binding"].get("tenant_id") != args.tenant
                ):
                    raise ValueError("Saved source binding changed")
                binding = bound["binding"]
                if replay is not None and replay.get("binding_checksum") != digest(binding):
                    raise ValueError("Provider replay binding changed")
                baseline = container.extraction_state_codec.load(
                    saved["extraction"], InvoiceExtraction
                )
                sealed = await container.pattern_index_manifest_service.source_report(
                    args.tenant,
                    IndexVersion(binding["index_version"]),
                )
                if sealed is None:
                    raise ValueError("Sealed source report unavailable")
                members = tuple(
                    sorted(
                        item["example_id"]
                        for item in sealed["items"]
                        if item.get("status") == "eligible"
                    )
                )
                if len(members) != 85 or len(set(members)) != 85:
                    raise ValueError("Expected exactly 85 sealed members")
                report.update(
                    binding_checksum=digest(binding),
                    baseline_checksum=digest(saved["extraction"]),
                    source_members_checksum=digest(members),
                    provider_replay_checksum=digest(replay) if replay is not None else None,
                )
                baseline_samples = None
                if getattr(args, "baseline_report", None):
                    report["baseline_reuse"] = {"status": "validating"}
                    try:
                        baseline_samples, provenance = load_baseline_report(
                            args.baseline_report,
                            report,
                            samples=args.samples,
                        )
                    except Exception as exc:
                        report["baseline_reuse"].update(
                            status="rejected",
                            error_type=type(exc).__name__,
                        )
                        raise
                    report["baseline_reuse"] = {"status": "accepted", **provenance}
                report["samples"] = await benchmark(
                    container,
                    args.tenant,
                    baseline,
                    document,
                    binding,
                    members,
                    source_only=args.source_only,
                    samples=args.samples,
                    results=report["samples"],
                    baseline_samples=baseline_samples,
                )
                report["summary"] = summarize(report["samples"], args.samples)
        finally:
            await close_application_container(container)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument(
        "--provider-replay",
        help="已保存 dense/sparse/rerank 响应；查询以 query_key/rerank_key 摘要索引",
    )
    parser.add_argument("--report", required=True, help="独立本地 JSON 路径，禁止覆盖已有文件")
    parser.add_argument(
        "--baseline-report",
        help="只读复用已完成报告的off4；严格核对输入和完整签名，仅运行on4",
    )
    parser.add_argument(
        "--source-only", action="store_true", help="仅正式85来源扫描，不进行向量化及检索"
    )
    parser.add_argument("--samples", type=int, default=3, help="每种模式计量次数，另固定预热1次")
    parser.add_argument(
        "--timeout-seconds", type=int, default=7200, help="完整八轮上限，默认7200秒"
    )
    args = parser.parse_args()
    output = Path(args.report)
    if (
        output.exists()
        or not output.parent.is_dir()
        or args.timeout_seconds <= 0
        or not 1 <= args.samples <= 10
        or (args.baseline_report is not None and args.samples != 3)
    ):
        parser.error("报告路径必须不存在，且父目录必须已存在")
    report = {
        "version": VERSION,
        "run_id": RUN_ID,
        "created_at": datetime.now(UTC).isoformat(),
        "status": "failed",
        "remote_model_calls": 0,
        "business_writes": 0,
        "measurement_scope": (
            "source-only"
            if args.source_only
            else "provider-replay"
            if args.provider_replay
            else "local-bge-live"
        ),
        "limitations": ["计量项包含嵌套耗时，不能直接相加"],
        "samples": [],
    }
    try:
        asyncio.run(asyncio.wait_for(execute(args, report), timeout=args.timeout_seconds))
        report["status"] = "completed"
    except Exception as exc:
        # 远程异常正文可能包含业务值或地址，报告只保存异常类型。
        report["error_type"] = type(exc).__name__
    with output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps({"status": report["status"], "report": str(output.resolve())}))
    return 0 if report["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
