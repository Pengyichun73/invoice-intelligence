"""只使用合成数据和 SQLite 验证基准边界。"""

import copy
import importlib.util
import json
import sys
from contextlib import nullcontext
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from invoice_intelligence.application.services.execution_optimization import optimization_enabled
from invoice_intelligence.domain.examples import RetrievalScore
from invoice_intelligence.infrastructure.embeddings.local_bge import LocalBGEEmbeddingProvider
from invoice_intelligence.infrastructure.reranking.local_bge import LocalBGERerankingProvider

SPEC = importlib.util.spec_from_file_location(
    "benchmark_execution_optimization",
    Path(__file__).parents[1] / "scripts/benchmark-execution-optimization.py",
)
benchmark_module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = benchmark_module
SPEC.loader.exec_module(benchmark_module)


@dataclass
class SyntheticGate:
    field_decisions: tuple = ("accepted",) * 18


def test_database_guard_rejects_writes_and_keeps_reads(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'readonly.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE facts (id INTEGER)"))
        connection.execute(text("INSERT INTO facts VALUES (1)"))
    engine.dispose()
    try:
        with benchmark_module.readonly_database(), engine.connect() as connection:
            assert connection.scalar(text("SELECT COUNT(*) FROM facts")) == 1
            with pytest.raises(DBAPIError):
                connection.execute(text("INSERT INTO facts VALUES (2)"))
    finally:
        engine.dispose()


def test_postgres_readonly_setting_is_committed_for_all_future_transactions(monkeypatch):
    listeners = {}
    removed = []
    monkeypatch.setattr(
        benchmark_module.event, "listen", lambda target, name, fn: listeners.update({name: fn})
    )
    monkeypatch.setattr(
        benchmark_module.event, "remove", lambda target, name, fn: removed.append(name)
    )
    connection = Mock()
    with benchmark_module.readonly_database():
        listeners["connect"](connection, None)
    connection.cursor.return_value.execute.assert_called_once_with(
        "SET default_transaction_read_only = on"
    )
    connection.commit.assert_called_once_with()
    connection.cursor.return_value.close.assert_called_once_with()
    assert set(removed) == {"connect", "before_cursor_execute", "after_cursor_execute"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "missing", "payload", "checksum"])
async def test_validation_artifact_preserves_only_existing_exact_reference(change):
    payload = {"tenant_id": "tenant", "verified": True, "version": "reviewed_source_validation_v1"}
    checksum = sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    saved = {**payload, "artifact_reference": {"object_id": "saved", "checksum": checksum}}
    if change == "missing":
        saved = None
    elif change == "payload":
        saved["verified"] = False
    elif change == "checksum":
        saved["artifact_reference"]["checksum"] = "b" * 64
    artifacts = SimpleNamespace(load_reviewed_source_validation=AsyncMock(return_value=saved))
    if change == "none":
        assert await benchmark_module.existing_validation(
            artifacts, "tenant", "document", "key", payload
        ) == {
            "object_id": "saved",
            "checksum": checksum,
            "version": "reviewed_source_validation_v1",
        }
    else:
        with pytest.raises(RuntimeError):
            await benchmark_module.existing_validation(
                artifacts, "tenant", "document", "key", payload
            )
    artifacts.load_reviewed_source_validation.assert_awaited_once_with("tenant", "document", "key")


@pytest.mark.asyncio
async def test_provider_replay_requires_exact_query_and_candidates():
    candidate = SimpleNamespace(example_id="example", redacted_index_text="synthetic")
    payload = {
        "dimensions": 2,
        "dense": {benchmark_module.query_key("query"): [0.5, 0.2]},
        "rerank": {benchmark_module.rerank_key("query", (candidate,), 1): [["example", 0.9]]},
    }
    replay = benchmark_module.ProviderReplay(payload, "dense")
    assert await replay.embed(("query",)) == ((0.5, 0.2),)
    assert await replay.rerank("query", (candidate,), 1) == (("example", 0.9),)
    with pytest.raises(RuntimeError):
        await replay.embed(("different",))
    candidate.redacted_index_text = "changed"
    with pytest.raises(RuntimeError):
        await replay.rerank("query", (candidate,), 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [False, True])
@pytest.mark.parametrize("source_only", [False, True])
async def test_eight_independent_scopes_keep_formal_source_path_and_disable_telemetry(
    drift, source_only
):
    modes = []
    pattern = SimpleNamespace(payload=lambda: {"field": "invoice_number"})
    reference = SimpleNamespace(
        example_id="example-0",
        label_type=SimpleNamespace(value="confirmed_correct"),
        index_version=SimpleNamespace(value="index"),
        field_pattern=pattern,
    )
    context = SimpleNamespace(
        verified_correct_examples=(reference,),
        reviewed_correction_examples=(),
        reviewed_negative_examples=(),
        conflicting_field_paths=(),
        retrieval_policy_version=SimpleNamespace(value="policy"),
    )
    members = tuple(f"example-{index}" for index in range(85))

    async def source_facts(tenant, binding, ids):
        assert tenant == "tenant" and ids == members
        checksum = (
            "changed" if drift and source_only and optimization_enabled(tenant) else "synthetic"
        )
        return [{"example_id": item, "pattern_checksum": checksum} for item in ids]

    async def retrieve(*args, **kwargs):
        assert kwargs["persist_telemetry"] is False
        assert kwargs["fail_on_error"] is True
        assert kwargs["current_run_id"] == benchmark_module.RUN_ID
        modes.append(optimization_enabled("tenant"))
        if drift and modes[-1]:
            context.conflicting_field_paths = ("invoice_number",)
        return context

    retrieval = SimpleNamespace(retrieve_for_extraction=AsyncMock(side_effect=retrieve))
    container = SimpleNamespace(
        example_retrieval_service=retrieval,
        reviewed_source_validation_service=SimpleNamespace(
            _artifacts=SimpleNamespace(saved_ocr_read_scope=nullcontext)
        ),
        accuracy_publication_service=SimpleNamespace(
            source_facts=AsyncMock(side_effect=source_facts)
        ),
        extraction_validator=SimpleNamespace(validate=lambda result: SyntheticGate()),
        field_semantic_catalog=SimpleNamespace(),
    )
    baseline = SimpleNamespace(invoice=object(), field_evidence=(), field_binding_evidence=())
    document = SimpleNamespace(document_id="document", checksum="checksum")
    binding = {
        "tenant_id": "tenant",
        "index_version": "index",
        "runtime_versions": {"schema_version": "5.0.0"},
    }
    if drift:
        with pytest.raises(RuntimeError, match="results differ"):
            await benchmark_module.benchmark(
                container, "tenant", baseline, document, binding, members, source_only=source_only
            )
        return
    samples = await benchmark_module.benchmark(
        container, "tenant", baseline, document, binding, members, source_only=source_only
    )
    assert modes == ([] if source_only else [False] * 4 + [True] * 4)
    assert len(samples) == 8
    assert container.accuracy_publication_service.source_facts.await_count == 8
    assert [sample["warmup"] for sample in samples] == [True, False, False, False] * 2
    assert all(sample["source_count"] == 85 for sample in samples)
    assert all(sample["artifact_byte_cache"] is None for sample in samples)
    summary = benchmark_module.summarize(samples)
    assert len(summary["off"]["source_scan"]["samples_ms"]) == 3
    if source_only:
        assert "retrieval" not in summary["on"]
        retrieval.retrieve_for_extraction.assert_not_awaited()
    else:
        assert len(summary["on"]["retrieval"]["samples_ms"]) == 3


@pytest.mark.parametrize("change", ["none", "remote_url", "provider_type", "sparse_provider"])
def test_provider_whitelist_allows_only_local_bge_classes(change):
    dense = LocalBGEEmbeddingProvider(base_url="http://local-bge-embedding:8078")
    rerank = LocalBGERerankingProvider(base_url="http://local-bge-rerank:8078", max_documents=100)
    retrieval = SimpleNamespace(_dense_embeddings=dense, _reranker=rerank, _sparse_embeddings=None)
    if change == "remote_url":
        dense._url = "https://example.com/embed"
    elif change == "provider_type":
        retrieval._dense_embeddings = SimpleNamespace(_url="http://local-bge-embedding:8078/embed")
    elif change == "sparse_provider":
        retrieval._sparse_embeddings = SimpleNamespace()
    container = SimpleNamespace(example_retrieval_service=retrieval)
    if change == "none":
        benchmark_module.require_local_providers(container)
    else:
        with pytest.raises(ValueError):
            benchmark_module.require_local_providers(container)


@pytest.mark.asyncio
async def test_instrumentation_blocks_real_ports_and_signs_all_candidate_scores():
    candidate = SimpleNamespace(example_id="example", redacted_index_text="synthetic")
    item = SimpleNamespace(
        candidate=candidate,
        rank=1,
        score=RetrievalScore(0.8, None, 0.7, 0.9),
        recall_sources=(SimpleNamespace(value="dense"),),
    )
    context = SimpleNamespace(
        scope=SimpleNamespace(field_path="invoice_number"), examples=(item,), hard_negatives=()
    )
    source = SimpleNamespace(resolve_pattern=AsyncMock())
    artifacts = SimpleNamespace(
        store_reviewed_source_validation=AsyncMock(),
        store_other=AsyncMock(),
        _store=AsyncMock(),
        load_saved_ocr=AsyncMock(),
        _read_artifact_content=AsyncMock(),
        _parse_verified_json=AsyncMock(),
    )
    retrieval = SimpleNamespace(
        retrieve=AsyncMock(return_value=context),
        _pattern_source=source,
        _dense_embeddings=SimpleNamespace(embed=AsyncMock()),
        _sparse_embeddings=None,
        _reranker=SimpleNamespace(rerank=AsyncMock(return_value=(("example", 0.9),))),
    )
    qwen = SimpleNamespace(
        create_chat=AsyncMock(),
        parse_chat=AsyncMock(),
        create_embeddings=AsyncMock(),
        rerank=AsyncMock(),
        _execute=AsyncMock(),
    )
    vision = SimpleNamespace(extract=AsyncMock())
    ocr = SimpleNamespace(observe_raw=AsyncMock())
    storage = SimpleNamespace(save=AsyncMock(), save_object=AsyncMock(), delete=AsyncMock())
    index = SimpleNamespace(hybrid_search=AsyncMock(return_value=(item,)), upsert=AsyncMock())
    integrity = SimpleNamespace(
        verified_example_digest=AsyncMock(), verified_field_digest=AsyncMock()
    )
    container = SimpleNamespace(
        reviewed_source_validation_service=SimpleNamespace(_artifacts=artifacts),
        qwen_client=qwen,
        query_rewrite_provider=SimpleNamespace(rewrite=AsyncMock()),
        file_storage=storage,
        example_index_store=index,
        raw_ocr_providers=(ocr,),
        example_retrieval_service=retrieval,
        pattern_index_manifest_service=SimpleNamespace(_integrity=integrity),
        accuracy_publication_service=SimpleNamespace(_source=source),
        vision_extraction_service=SimpleNamespace(_provider=vision),
    )
    records = []
    token = benchmark_module._CANDIDATES.set(records)
    try:
        with benchmark_module.instrumentation(container):
            for blocked in (
                qwen.create_chat,
                qwen.parse_chat,
                qwen.create_embeddings,
                qwen.rerank,
                qwen._execute,
                vision.extract,
                ocr.observe_raw,
                storage.save,
                storage.save_object,
                index.upsert,
                artifacts._store,
                artifacts.store_other,
                container.query_rewrite_provider.rewrite,
            ):
                with pytest.raises(RuntimeError, match="prohibited"):
                    await blocked()
            await index.hybrid_search(context.scope, "query")
            await retrieval._reranker.rerank("query", (candidate,), 1)
            await retrieval.retrieve(None)
            first = benchmark_module.digest(records[-1])
            item.score = replace(item.score, rerank=0.9000000000001)
            await retrieval.retrieve(None)
            assert benchmark_module.digest(records[-1]) != first
            assert {record.get("stage") for record in records[:2]} == {"recall", "rerank"}
    finally:
        benchmark_module._CANDIDATES.reset(token)


@pytest.mark.asyncio
async def test_async_timing_records_failure_without_exception_text():
    async def fail():
        raise RuntimeError("PRIVATE-SYNTHETIC")

    with benchmark_module.phase() as measurements:
        with pytest.raises(RuntimeError):
            await benchmark_module.timed("read", fail)()
    assert measurements.report()["read"]["count"] == 1
    assert "PRIVATE" not in str(measurements.report())


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("source_only", [False, True])
def test_cli_optional_replay_samples_and_partial_report_survive_failure(
    tmp_path,
    monkeypatch,
    failure,
    source_only,
):
    output = tmp_path / "independent-report.json"
    arguments = ["benchmark", "--tenant", "synthetic", "--samples", "2", "--report", str(output)]
    if source_only:
        arguments.append("--source-only")
    monkeypatch.setattr(sys, "argv", arguments)

    async def execute(args, report):
        assert args.provider_replay is None
        assert args.samples == 2
        assert args.source_only is source_only
        report["samples"].append({"mode": "off", "iteration": 0, "completed": True})
        if failure:
            raise RuntimeError("PRIVATE-SYNTHETIC-RESPONSE")

    monkeypatch.setattr(benchmark_module, "execute", execute)
    assert benchmark_module.main() == (1 if failure else 0)
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["status"] == ("failed" if failure else "completed")
    assert saved["samples"] == [{"mode": "off", "iteration": 0, "completed": True}]
    assert "PRIVATE" not in output.read_text(encoding="utf-8")
    assert saved["remote_model_calls"] == 0
    assert saved["measurement_scope"] == ("source-only" if source_only else "local-bge-live")
    with pytest.raises(SystemExit):
        benchmark_module.main()


def baseline_reference():
    current = dict(
        version=benchmark_module.VERSION,
        run_id=benchmark_module.RUN_ID,
        measurement_scope="source-only",
        binding_checksum="a" * 64,
        baseline_checksum="b" * 64,
        source_members_checksum="c" * 64,
        provider_replay_checksum=None,
    )
    signature = dict(
        sources="d" * 64,
        baseline_gate_checksum="e" * 64,
        retrieval=dict(count=0, checksum=benchmark_module.digest(None)),
        candidates_checksum=benchmark_module.digest([]),
    )
    rows = [
        dict(
            mode="off",
            warmup=i == 0,
            iteration=i,
            source_count=85,
            source_scan=dict(phase_total=dict(count=1, duration_ms=10.0 + i)),
            retrieval=dict(status="not_measured"),
            result=copy.deepcopy(signature),
        )
        for i in range(4)
    ]
    reference = dict(
        **current,
        status="completed",
        remote_model_calls=0,
        business_writes=0,
        samples=rows,
        summary=dict(off=dict(source_scan=dict(median_ms=12.0, samples_ms=[11.0, 12.0, 13.0]))),
    )
    return current, reference


def test_baseline_reference_loads_exact_four_off_and_records_file_hash(tmp_path):
    current, reference = baseline_reference()
    # on行绝不能混入复用样本或作为off计量依据。
    reference["samples"].append({**copy.deepcopy(reference["samples"][0]), "mode": "on"})
    path = tmp_path / "reference.json"
    path.write_text(json.dumps(reference), encoding="utf-8")
    before = path.read_bytes()
    rows, provenance = benchmark_module.load_baseline_report(path, current, samples=3)
    assert len(rows) == 4 and all(row["mode"] == "off" for row in rows)
    assert provenance["sha256"] == sha256(before).hexdigest()
    assert provenance["measured_samples"] == 3
    assert provenance["warmup_samples"] == 1
    assert provenance["source_code_equality_verified"] is False
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "change",
    [
        "version",
        "run_id",
        "binding_checksum",
        "baseline_checksum",
        "source_members_checksum",
        "provider_replay_checksum",
        "measurement_scope",
        "status",
        "remote_model_calls",
        "business_writes",
        "missing_input",
        "missing_sample",
        "extra_sample",
        "iteration",
        "warmup",
        "source_count",
        "signature",
        "missing_signature",
        "score_signature",
        "missing_result_key",
        "mismatch_flag",
        "summary",
        "missing_summary",
        "sample_count",
        "nonfinite_duration",
        "boolean_counter",
    ],
)
def test_baseline_reference_rejects_every_incomplete_or_drifting_contract(tmp_path, change):
    current, reference = baseline_reference()
    samples = 3
    if change in current:
        reference[change] = "changed"
    elif change == "status":
        reference[change] = "failed"
    elif change in {"remote_model_calls", "business_writes"}:
        reference[change] = 1
    elif change == "missing_input":
        del reference["provider_replay_checksum"]
    elif change == "missing_sample":
        reference["samples"].pop()
    elif change == "extra_sample":
        reference["samples"].append(copy.deepcopy(reference["samples"][0]))
    elif change == "iteration":
        reference["samples"][2]["iteration"] = 1
    elif change == "warmup":
        reference["samples"][1]["warmup"] = True
    elif change == "source_count":
        reference["samples"][0]["source_count"] = 84
    elif change in {"signature", "score_signature"}:
        key = "sources" if change == "signature" else "candidates_checksum"
        reference["samples"][3]["result"][key] = "f" * 64
    elif change == "missing_signature":
        del reference["samples"][0]["result"]
    elif change == "missing_result_key":
        for row in reference["samples"]:
            del row["result"]["candidates_checksum"]
    elif change == "mismatch_flag":
        reference["samples"][0]["result_mismatch"] = True
    elif change == "summary":
        reference["summary"]["off"]["source_scan"]["median_ms"] = 0
    elif change == "missing_summary":
        del reference["summary"]
    elif change == "sample_count":
        samples = 2
    elif change == "nonfinite_duration":
        reference["samples"][0]["source_scan"]["phase_total"]["duration_ms"] = float("nan")
    elif change == "boolean_counter":
        reference["remote_model_calls"] = False
    path = tmp_path / "reference.json"
    path.write_text(json.dumps(reference), encoding="utf-8")
    with pytest.raises(ValueError):
        benchmark_module.load_baseline_report(path, current, samples=samples)


def test_baseline_rejects_drift_in_nonreused_on_reference(tmp_path):
    current, reference = baseline_reference()
    row = {**copy.deepcopy(reference["samples"][0]), "mode": "on"}
    row["result"]["baseline_gate_checksum"] = "f" * 64
    reference["samples"].append(row)
    path = tmp_path / "reference.json"
    path.write_text(json.dumps(reference), encoding="utf-8")
    with pytest.raises(ValueError, match="signatures differ"):
        benchmark_module.load_baseline_report(path, current)


@pytest.mark.parametrize("samples", [2, 3])
def test_cli_baseline_option_requires_three_measured_samples(tmp_path, monkeypatch, samples):
    output = tmp_path / "new-report.json"
    reference = tmp_path / "unchanged-reference.json"
    reference.write_text("synthetic", encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark",
            "--tenant",
            "tenant",
            "--report",
            str(output),
            "--baseline-report",
            str(reference),
            "--samples",
            str(samples),
        ],
    )

    async def execute(args, report):
        assert args.baseline_report == str(reference)
        assert args.samples == 3

    monkeypatch.setattr(benchmark_module, "execute", execute)
    if samples == 2:
        with pytest.raises(SystemExit):
            benchmark_module.main()
        assert not output.exists()
    else:
        assert benchmark_module.main() == 0
    assert reference.read_text(encoding="utf-8") == "synthetic"


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [False, True])
@pytest.mark.parametrize("source_only", [False, True])
async def test_baseline_runs_only_four_on_and_retains_samples_on_signature_failure(
    drift, source_only
):
    members = tuple(f"example-{index}" for index in range(85))
    calls = []

    async def facts(tenant, binding, ids):
        calls.append(optimization_enabled(tenant))
        return [
            {"example_id": member, "checksum": "changed" if drift and source_only else "synthetic"}
            for member in ids
        ]

    context = SimpleNamespace(
        verified_correct_examples=(
            SimpleNamespace(
                example_id="example-0",
                label_type=SimpleNamespace(value="confirmed_correct"),
                index_version=SimpleNamespace(value="index"),
                field_pattern=None,
            ),
        ),
        reviewed_correction_examples=(),
        reviewed_negative_examples=(),
        conflicting_field_paths=(),
        retrieval_policy_version=SimpleNamespace(value="policy"),
    )

    async def retrieve(*args, **kwargs):
        # 检索引用相同，候选分数仍必须逐轮严格一致。
        benchmark_module._CANDIDATES.get().append(
            {"stage": "recall", "score": 0.8 + (1e-12 if drift else 0)}
        )
        return context

    cache = SimpleNamespace(tasks={"one": object()}, reserved_bytes=123)
    artifacts = SimpleNamespace(
        saved_ocr_read_scope=nullcontext, _ocr_read_scope=SimpleNamespace(get=lambda: cache)
    )
    container = SimpleNamespace(
        example_retrieval_service=SimpleNamespace(
            retrieve_for_extraction=AsyncMock(side_effect=retrieve)
        ),
        reviewed_source_validation_service=SimpleNamespace(_artifacts=artifacts),
        accuracy_publication_service=SimpleNamespace(source_facts=AsyncMock(side_effect=facts)),
        extraction_validator=SimpleNamespace(validate=lambda result: SyntheticGate()),
        field_semantic_catalog=SimpleNamespace(),
    )
    _, reference = baseline_reference()
    rows = copy.deepcopy(reference["samples"])
    for row in rows:
        row["result"]["baseline_gate_checksum"] = benchmark_module.digest(
            {"field_decisions": SyntheticGate().field_decisions}
        )
        row["result"]["sources"] = benchmark_module.digest(
            [{"example_id": member, "checksum": "synthetic"} for member in members]
        )
        if not source_only:
            row["result"]["retrieval"] = benchmark_module.context_signature(context)
            row["result"]["candidates_checksum"] = benchmark_module.digest(
                [{"stage": "recall", "score": 0.8}]
            )
            row["retrieval"] = copy.deepcopy(row["source_scan"])
    results = []
    invocation = benchmark_module.benchmark(
        container,
        "tenant",
        SimpleNamespace(invoice=object(), field_evidence=(), field_binding_evidence=()),
        SimpleNamespace(document_id="document", checksum="a" * 64),
        {"tenant_id": "tenant", "index_version": "index"},
        members,
        source_only=source_only,
        baseline_samples=rows,
        results=results,
    )
    if drift:
        with pytest.raises(RuntimeError, match="results differ"):
            await invocation
        assert len(results) == 5 and results[-1]["result_mismatch"] is True
    else:
        await invocation
        assert len(results) == 8
        assert calls == [True] * 4
        assert all(row["reused_from_baseline"] for row in results[:4])
        assert all(
            row["artifact_byte_cache"] == {"entries": 1, "reserved_bytes": 123}
            for row in results[4:]
        )
    assert container.example_retrieval_service.retrieve_for_extraction.await_count == (
        0 if source_only else 1 if drift else 4
    )
